# Onix Flow

مساعد تنفيذي يعمل على FastAPI، ويراقب البريد الأساسي في Gmail كل 60 ثانية، ويستخدم Gemini لتصنيف الرسائل المهمة، ثم يرسل ملخص الرسائل المهمة عبر WhatsApp Cloud API. يتضمن أيضاً نقاطاً لقراءة وإنشاء مواعيد Google Calendar بتوقيت الرياض `Asia/Riyadh`.

## تنبيه أمني

لا تضع أي Access Token أو API Key أو `credentials.json` داخل Git. المفاتيح التي تم إرسالها في المحادثة تعتبر مكشوفة؛ يوصى بإلغائها/تدويرها من Google وMeta ثم وضع القيم الجديدة في متغيرات Render فقط.

## التشغيل المحلي

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
uvicorn app:app --reload --port 8000
```

## استخراج GOOGLE_REFRESH_TOKEN مرة واحدة

1. فعّل **Gmail API** و **Google Calendar API** في مشروع Google Cloud.
2. من OAuth consent screen أضف حسابك كمستخدم تجريبي إن كان التطبيق في وضع Testing.
3. انسخ ملف OAuth Client من Google Cloud باسم `credentials.json` إلى مجلد المشروع محلياً. لا ترفعه إلى GitHub.
4. شغّل:

```bash
python get_token.py --credentials credentials.json
```

5. افتح الرابط الذي يطبعه السكربت من متصفح الهاتف، وافق على الصلاحيات، ثم انسخ عنوان الصفحة كاملاً والصقه في الطرفية. إذا ظهرت صفحة localhost غير متاحة فهذا طبيعي؛ المطلوب هو نسخ العنوان من شريط المتصفح.
6. انسخ قيمة `GOOGLE_REFRESH_TOKEN` الناتجة إلى متغير البيئة في Render.

إذا رفض Google عنوان إعادة التوجيه، أضف `http://localhost` إلى Authorized redirect URIs للـ OAuth client أو أنشئ Desktop OAuth client جديداً.

## متغيرات البيئة في Render

أضف كل المفاتيح التالية في Render Environment:

- `GOOGLE_CLIENT_ID` و`GOOGLE_CLIENT_SECRET`: من `credentials.json` المرفق.
- `GOOGLE_REFRESH_TOKEN`: الناتج من `get_token.py`.
- `GEMINI_API_KEY`.
- `META_ACCESS_TOKEN`، `META_PHONE_NUMBER_ID`، `META_VERIFY_TOKEN`، `MY_PHONE_NUMBER`.
- اختيارياً: `GOOGLE_CALENDAR_ID` (الافتراضي `primary`)، `GEMINI_MODEL`، `MAIL_POLL_SECONDS`.

لا تحتاج الخدمة إلى قاعدة بيانات. الرسائل التي تمت معالجتها تُعلّم كمقروءة، ولذلك لا يعاد إرسال إشعارها في الفحص التالي. Gemini لا يُستدعى إذا لم توجد رسائل `category:primary is:unread`.

## النشر على Render

1. أنشئ Web Service من مستودع GitHub.
2. Build command: `pip install -r requirements.txt`.
3. Start command: `uvicorn app:app --host 0.0.0.0 --port $PORT`.
4. Health check path: `/health`.
5. أضف متغيرات البيئة، ثم أعد النشر.
6. في إعدادات Meta WhatsApp Webhooks استخدم:
   - Callback URL: `https://YOUR-RENDER-DOMAIN/webhook`
   - Verify Token: نفس قيمة `META_VERIFY_TOKEN`

> رسالة WhatsApp النصية العادية للإشعار تعمل عندما تكون نافذة محادثة العميل البالغة 24 ساعة مفتوحة. خارجها ستحتاج إلى WhatsApp Template معتمد من Meta.

## نقاط API

- `GET /health`
- `GET /calendar/events?time_min=...&time_max=...`
- `POST /calendar/events` بجسم مثل:

```json
{
  "summary": "اجتماع عميل",
  "start": "2026-12-10T10:00:00+03:00",
  "end": "2026-12-10T11:00:00+03:00",
  "description": "مناقشة المتطلبات",
  "attendees": ["client@example.com"]
}
```

- `GET /webhook` للتحقق من Meta.
- `POST /webhook` لاستقبال أحداث WhatsApp وتسجيلها.

## ملاحظة تشغيلية

على خطة Render المجانية قد تدخل الخدمة في وضع السكون. اربط UptimeRobot مع `https://YOUR-RENDER-DOMAIN/health`، مع العلم أن ذلك لا يضمن دائماً توافر خدمة مجانية مستمرّاً، وقد يتطلب التنبيه الفوري خطة استضافة لا تنام.
