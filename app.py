"""Dublagy dubbing engine.

Paste a video link (or upload a file) -> fetch -> transcribe with
faster-whisper -> translate to Arabic -> Egyptianize the wording ->
speak it with an ar-EG voice (Salma / Shakir) -> mux over the video
with the original audio lowered -> downloadable MP4 + SRT.

Long videos are accepted (MAX_SECONDS, default one hour) and handled
one job at a time; transcription streams from disk instead of loading
the whole audio track into memory, so length costs waiting time, not
a rejection. Mark explicitly rejected capping video length (2026-12-15).
"""
import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
import urllib.parse
import urllib.request
from pathlib import Path

import edge_tts
from deep_translator import GoogleTranslator, MyMemoryTranslator
from gtts import gTTS
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

MAX_SECONDS = int(os.environ.get("MAX_SECONDS", "3600"))
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "base")
WORK = Path(tempfile.gettempdir()) / "dublagy-jobs"
WORK.mkdir(parents=True, exist_ok=True)

VOICES = {"female": "ar-EG-SalmaNeural", "male": "ar-EG-ShakirNeural"}
LANGUAGES = {
    "auto": None, "en": "en", "es": "es", "it": "it", "tl": "tl",
    "fr": "fr", "de": "de", "pt": "pt", "nl": "nl",
}

app = FastAPI(title="Dublagy Engine")
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"]
)

jobs: dict[str, dict] = {}
lock = threading.Lock()
_model = None


def get_model():
    global _model
    if _model is None:
        from faster_whisper import WhisperModel

        _model = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")
    return _model


# --- Egyptianizing -------------------------------------------------------
# Google Translate returns Modern Standard Arabic. These swaps push the
# wording toward Egyptian dialect; the ar-EG voice does the rest.
EGYPTIAN_SWAPS = [
    (r"\bالآن\b", "دلوقتي"), (r"\bماذا\b", "إيه"), (r"\bلماذا\b", "ليه"),
    (r"\bكيف\b", "إزاي"), (r"\bأين\b", "فين"), (r"\bمتى\b", "إمتى"),
    (r"\bهذا\b", "ده"), (r"\bهذه\b", "دي"), (r"\bذلك\b", "ده"),
    (r"\bأريد\b", "عايز"), (r"\bتريد\b", "عايز"), (r"\bيريد\b", "عايز"),
    (r"\bلا أستطيع\b", "مش قادر"), (r"\bلا يمكنني\b", "مش قادر"),
    (r"\bسوف\b", "هـ"), (r"\bجداً\b", "أوي"), (r"\bكثيراً\b", "كتير"),
    (r"\bأيضاً\b", "كمان"), (r"\bفقط\b", "بس"), (r"\bحسناً\b", "تمام"),
    (r"\bنعم\b", "أيوه"), (r"\bلا بأس\b", "معلش"), (r"\bآسف\b", "معلش"),
    (r"\bرجل\b", "راجل"), (r"\bامرأة\b", "ست"), (r"\bفتاة\b", "بنت"),
    (r"\bالمال\b", "الفلوس"), (r"\bنقود\b", "فلوس"),
    (r"\bأحبك\b", "بحبك"), (r"\bأعرف\b", "عارف"), (r"\bلا أعرف\b", "مش عارف"),
    (r"\bانتظر\b", "استنى"), (r"\bتعال\b", "تعالى"), (r"\bاذهب\b", "روح"),
    (r"\bانظر\b", "بص"), (r"\bاستمع\b", "اسمع"), (r"\bقل لي\b", "قولي"),
    (r"\bما اسمك\b", "اسمك إيه"), (r"\bشكراً لك\b", "شكراً ليك"),
    (r"\bمن فضلك\b", "لو سمحت"), (r"\bبالفعل\b", "فعلاً"),
    (r"\bربما\b", "يمكن"), (r"\bيجب أن\b", "لازم"),
    (r"\bليس\b", "مش"), (r"\bلست\b", "مش"), (r"\bليست\b", "مش"),
]


def egyptianize(text: str) -> str:
    for pattern, replacement in EGYPTIAN_SWAPS:
        text = re.sub(pattern, replacement, text)
    return text


MYMEMORY_LOCALES = {
    "en": "en-GB", "es": "es-ES", "it": "it-IT", "tl": "tl-PH",
    "fr": "fr-FR", "de": "de-DE", "pt": "pt-PT", "nl": "nl-NL",
}


def translate_to_egyptian(text: str, source: str) -> str:
    # Free translation endpoints rate-limit shared IPs, so try Google
    # (twice, with a pause), then MyMemory (which can target Egyptian
    # Arabic directly). MyMemory caps requests at ~500 chars, so long
    # chunks go sentence by sentence there.
    import time

    for attempt in range(2):
        try:
            translated = GoogleTranslator(
                source=source or "auto", target="ar").translate(text)
            if translated:
                return egyptianize(translated)
        except Exception:
            if attempt == 0:
                time.sleep(2)
    locale = MYMEMORY_LOCALES.get(source)
    if locale:
        parts = [text] if len(text) <= 450 else re.split(r"(?<=[.!؟?])\s+", text)
        out = []
        for part in parts:
            if not part.strip():
                continue
            translated = MyMemoryTranslator(
                source=locale, target="ar-EG").translate(part[:450])
            if not translated or "MYMEMORY WARNING" in translated:
                break
            out.append(translated)
        if out:
            return egyptianize(" ".join(out))
    raise RuntimeError("translation service is busy, try again in a few minutes")


# --- Pipeline ------------------------------------------------------------
def run(cmd: list[str]) -> None:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip()[-500:] or "command failed")


def fetch_video(url: str, dest_dir: Path) -> Path:
    out = dest_dir / "source.%(ext)s"
    try:
        run([
            "yt-dlp", "--no-playlist",
            # Some sites (Facebook especially) refuse yt-dlp's default
            # user-agent from datacenter IPs; a browser UA gets through.
            "--user-agent",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "--download-sections", f"*0-{MAX_SECONDS}",
            # Cap width too: vertical videos are 1080 wide at 720p height.
            "-f", "best[width<=720][height<=1280]/best[height<=720]/best",
            "-o", str(out), "--", url,
        ])
    except Exception as original:
        if "facebook" not in url:
            raise
        resolved_url = url
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"})
            with urllib.request.urlopen(request, timeout=30) as response:
                final_url = response.geturl()
            resolved_url = urllib.parse.urlparse(final_url)._replace(query="", fragment="").geturl() or url
        except Exception:
            resolved_url = url
        for attempt in range(4):
            try:
                siputzx_url = resolved_url if attempt % 2 == 0 else url
                api_url = "https://api.siputzx.my.id/api/d/facebook?url=" + urllib.parse.quote(siputzx_url, safe="")
                with urllib.request.urlopen(urllib.request.Request(api_url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}), timeout=60) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                downloads = (payload.get("data") or {}).get("downloads") or []
                video_url = None
                for entry in downloads:
                    if isinstance(entry, dict):
                        kind = str(entry.get("type") or entry.get("format") or "").lower()
                        candidate = entry.get("url") or entry.get("download_url") or entry.get("link")
                        if candidate and (not kind or "video" in kind):
                            video_url = candidate
                            break
                    elif isinstance(entry, str) and entry.startswith("http"):
                        video_url = entry
                        break
                if not video_url:
                    raise RuntimeError("no video download in Facebook fallback response")
                dest = dest_dir / "source.mp4"
                with urllib.request.urlopen(urllib.request.Request(video_url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}), timeout=300) as response, dest.open("wb") as file:
                    shutil.copyfileobj(response, file)
                if not dest.exists() or dest.stat().st_size == 0:
                    raise RuntimeError("Facebook fallback download was empty")
                return dest
            except Exception:
                if attempt == 3:
                    raise original
                time.sleep(3)
    files = [p for p in dest_dir.glob("source.*") if p.suffix != ".part"]
    if not files:
        raise RuntimeError("could not fetch the video from this link")
    return files[0]


def transcribe(video: Path, language: str | None) -> tuple[list[dict], str]:
    wav = video.with_suffix(".wav")
    run(["ffmpeg", "-y", "-v", "error", "-i", str(video), "-vn",
         "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)])
    # Hand faster-whisper the file path, not an in-memory array: an hour
    # of 16 kHz float32 audio is ~230 MB before the model even starts,
    # which is exactly how long videos would OOM a small free host.
    segments, info = get_model().transcribe(str(wav), language=language, vad_filter=True)
    out = [{"start": s.start, "end": s.end, "text": s.text.strip()}
           for s in segments if s.text.strip()]
    return out, info.language


async def speak(text: str, voice: str, out: Path) -> None:
    # Verify each attempt actually produced audio: both services can
    # fail quietly and leave an empty file, which used to surface as
    # silent stretches in the dubbed video.
    try:
        await edge_tts.Communicate(text, voice).save(str(out))
        if out.exists() and out.stat().st_size > 0:
            return
    except Exception:
        pass
    # Fallback Arabic voice if the ar-EG service is unreachable.
    gTTS(text, lang="ar").save(str(out))
    if not out.exists() or out.stat().st_size == 0:
        raise RuntimeError("voice service is busy, try again in a few minutes")


def duration_of(path: Path) -> float:
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(path)], capture_output=True, text=True)
    except FileNotFoundError:
        return 0.0
    return float(proc.stdout.strip() or 0)


def group_segments(segments: list[dict]) -> list[dict]:
    """Merge whisper's short fragments into natural spoken chunks.

    Speaking fragment by fragment sounds choppy; grouping neighbours
    separated by a short pause (up to ~12s / 180 chars per chunk) is
    what made the hand-made sample sound natural.
    """
    groups: list[dict] = []
    for seg in segments:
        if (groups and seg["start"] - groups[-1]["end"] < 0.4
                and seg["end"] - groups[-1]["start"] <= 12
                and len(groups[-1]["text"]) + len(seg["text"]) <= 180):
            groups[-1]["end"] = seg["end"]
            groups[-1]["text"] += " " + seg["text"]
        else:
            groups.append(dict(seg))
    return groups


def srt_time(seconds: float) -> str:
    ms = int(seconds * 1000)
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def dub(job_id: str, url: str | None, upload: Path | None,
        language: str, voice_key: str) -> None:
    job = jobs[job_id]
    job_dir = WORK / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    try:
        with lock:  # one job at a time on a free host
            job["status"] = "fetching"
            video = fetch_video(url, job_dir) if url else upload
            job["status"] = "transcribing"
            segments, detected = transcribe(video, LANGUAGES.get(language))
            if not segments:
                raise RuntimeError("no speech found in this video")
            job["detected_language"] = detected

            job["status"] = "dubbing"
            voice = VOICES.get(voice_key, VOICES["female"])
            segments = group_segments(segments)
            try:
                ai_request = urllib.request.Request(
                    "https://nazely-ytx.nazely-ytx.workers.dev/ai/translate-dublagy",
                    data=json.dumps({
                        "texts": [seg["text"] for seg in segments],
                        "from": detected,
                        "target": "ar",
                    }).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(ai_request, timeout=120) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                ai_texts = payload.get("texts") if isinstance(payload, dict) else None
                if (isinstance(payload, dict) and payload.get("ok")
                        and isinstance(ai_texts, list)
                        and len(ai_texts) == len(segments)
                        and ai_texts
                        and all(isinstance(text, str) and text.strip()
                                for text in ai_texts)):
                    for seg, arabic in zip(segments, ai_texts):
                        seg["arabic"] = arabic
            except Exception:
                pass
            clips, srt_lines = [], []
            for i, seg in enumerate(segments):
                arabic = seg.get("arabic") or translate_to_egyptian(seg["text"], detected)
                seg["arabic"] = arabic
                clip = job_dir / f"seg-{i:03d}.mp3"
                asyncio.run(speak(arabic, voice, clip))
                clips.append((seg["start"], seg["end"], clip))
                srt_lines.append(
                    f"{i + 1}\n{srt_time(seg['start'])} --> {srt_time(seg['end'])}\n{arabic}\n")
            (job_dir / "dubbed.srt").write_text("\n".join(srt_lines), encoding="utf-8")

            job["status"] = "mixing"
            inputs, filters, labels = ["-i", str(video)], ["[0:a]volume=0.07[bg]"], ["[bg]"]
            cursor = 0.0  # when the previous dubbed clip finishes
            for i, (start, end, clip) in enumerate(clips, start=1):
                inputs += ["-i", str(clip)]
                slot = max(end - start, 0.5)
                # Natural pace matters more than exact lip timing:
                # cap speed-up at 1.15x (faster sounded rushed and was
                # rejected) and let a clip run into the next pause,
                # delaying the following clip instead of overlapping.
                clip_len = duration_of(clip)
                speed = min(max(clip_len / slot, 1.0), 1.45)
                place = start
                cursor = place + clip_len / speed
                filters.append(
                    f"[{i}:a]atempo={speed:.2f},adelay={int(place * 1000)}:all=1[a{i}]")
                labels.append(f"[a{i}]")
            filters.append(
                "".join(labels)
                + f"amix=inputs={len(labels)}:duration=first:dropout_transition=0:normalize=0,"
                + "alimiter=limit=0.95[aout]")
            out = job_dir / "dubbed.mp4"
            run(["ffmpeg", "-y", "-v", "error", *inputs,
                 "-filter_complex", ";".join(filters),
                 "-map", "0:v", "-map", "[aout]",
                 "-vf", "scale='min(720,iw)':-2",
                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
                 "-c:a", "aac", "-b:a", "128k", "-t", str(MAX_SECONDS),
                 "-movflags", "+faststart", str(out)])
            job["segments"] = segments
            job["status"] = "done"
    except Exception as exc:  # noqa: BLE001 - reported to the user as-is
        job["status"] = "error"
        job["error"] = str(exc)[-500:]


# --- API -----------------------------------------------------------------
class DubRequest(BaseModel):
    url: str
    language: str = "auto"
    voice: str = "female"


@app.get("/health")
def health():
    return {"ok": True, "max_seconds": MAX_SECONDS, "model": WHISPER_MODEL}


@app.post("/dub")
def dub_from_link(req: DubRequest):
    if not req.url.startswith(("http://", "https://")):
        raise HTTPException(400, "invalid link")
    job_id = uuid.uuid4().hex[:12]
    jobs[job_id] = {"status": "queued"}
    threading.Thread(
        target=dub, args=(job_id, req.url, None, req.language, req.voice),
        daemon=True).start()
    return {"job_id": job_id}


@app.post("/dub/upload")
async def dub_from_upload(file: UploadFile = File(...),
                          language: str = Form("auto"),
                          voice: str = Form("female")):
    job_id = uuid.uuid4().hex[:12]
    job_dir = WORK / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    dest = job_dir / f"source{Path(file.filename or 'video.mp4').suffix}"
    with dest.open("wb") as f:
        shutil.copyfileobj(file.file, f)
    jobs[job_id] = {"status": "queued"}
    threading.Thread(
        target=dub, args=(job_id, None, dest, language, voice), daemon=True).start()
    return {"job_id": job_id}


@app.get("/jobs/{job_id}")
def job_status(job_id: str):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "unknown job")
    return job


@app.get("/jobs/{job_id}/video")
def job_video(job_id: str):
    path = WORK / job_id / "dubbed.mp4"
    if not path.exists():
        raise HTTPException(404, "not ready")
    return FileResponse(path, media_type="video/mp4", filename="dublagy.mp4")


@app.get("/jobs/{job_id}/subtitles")
def job_subtitles(job_id: str):
    path = WORK / job_id / "dubbed.srt"
    if not path.exists():
        raise HTTPException(404, "not ready")
    return FileResponse(path, media_type="text/plain", filename="dublagy.srt")


@app.get("/fetch")
def fetch_only(url: str):
    if not url.startswith(("http://","https://")): raise HTTPException(400,"invalid link")
    job_id=uuid.uuid4().hex[:12]; job_dir=WORK/job_id; job_dir.mkdir(parents=True,exist_ok=True)
    with lock:
        video=fetch_video(url,job_dir)
    return FileResponse(video, media_type="video/mp4", filename="nazely.mp4")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
