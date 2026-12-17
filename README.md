# Subloc server (2 vCPU / 1 GB)

نسخة ويب خفيفة من [Subloc](https://github.com/Faadred/Subloc) (GPL-3.0): ترفع فيديو وتنزّل ملف SRT مترجم.
التفريغ الصوتي والترجمة عبر API خارجي، يعني **صوت الفيديو ونصه بيتبعتوا للمزوّد** (عكس البرنامج الأصلي).

## التشغيل
1. اعمل مفتاح API من https://console.groq.com
2. حط `APP_PASSWORD` و `API_KEY` في متغيرات البيئة عند الاستضافة (شوف `.env.example`).
3. بالـ Docker:

       docker build -t subloc-server .
       docker run -d --env-file .env -p 8000:8000 subloc-server

   من غير Docker (محتاج Python 3.12 و ffmpeg):

       pip install -r requirements.txt
       set -a; . ./.env; set +a
       uvicorn server.app:app --host 0.0.0.0 --port 8000

افتح الموقع، اكتب أي اسم مستخدم مع الباسورد. استخدمه ورا HTTPS، وإلا الباسورد بيتبعت مكشوف.

## اللي اتشال من البرنامج الأصلي
الموديلات المحلية، التعرف على المتحدثين وجنسهم، قاموس الأسماء، الأنماط وحرق الترجمة، ومعالجة المسارات المتعددة
(بياخد أول مسار صوت). المهام بتتمسح لو السيرفر اتعمله restart.

## إضافة المتصفح (Chrome / Edge / Brave على الكمبيوتر)
1. `chrome://extensions` ← Developer mode ← Load unpacked ← مجلد `extension`.
2. افتح الفيديو واضغط أيقونة الإضافة، وحط لينكه واضغط "اعمل الملف".
3. لما يجهز اضغط "ركّب الملف"، أو اختار أي ملف SRT / VTT من جهازك.

تنزيل الصوت بيتم بـ yt-dlp، ويوتيوب محتاج Deno متسطّب. حدّثه باستمرار: `pip install -U "yt-dlp[default]"`.
