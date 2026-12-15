# محرك دوبلاجي (Dublagy Engine)

بياخد لينك فيديو (أو ملف مرفوع)، يجيبه بـ yt-dlp، يفرّغ الكلام بـ
faster-whisper، يترجم للعربي ويقرّبه للمصري، ينطقه بصوت مصري
(ar-EG: سلمى / شاكر)، ويركّبه على الفيديو. الناتج MP4 + ترجمة SRT.

## التشغيل محلياً
```sh
pip install -r requirements.txt   # ولازم ffmpeg يكون متثبت
uvicorn app:app --port 8000
```

## النشر المجاني (Render)
1. ارفع المجلد ده على GitHub.
2. في Render: New → Blueprint واختار الريبو (هيقرأ render.yaml)،
   أو New → Web Service → Docker واختار الخطة Free.
3. بعد النشر جرّب: `GET /health`

الخطة المجانية 512MB رام وبتنام بعد 15 دقيقة خمول، فالحد الافتراضي
للفيديو 3 دقايق (`MAX_SECONDS`) وشغلانة واحدة في المرة.

## الـ API
- `POST /dub` بجسم `{"url": "...", "language": "auto|en|es|it|tl|fr|de|pt|nl", "voice": "female|male"}`
- `POST /dub/upload` بملف فيديو
- `GET /jobs/{id}` للحالة والجمل المترجمة
- `GET /jobs/{id}/video` لتنزيل الـ MP4 المدبلج
- `GET /jobs/{id}/subtitles` لتنزيل الترجمة SRT

ملحوظة: استخدم فيديوهات ليك حق استخدامها. الفيديوهات الخاصة أو
المحمية بـ DRM (Netflix وغيرها) مش هتشتغل.
