import asyncio
import base64
import binascii
import html
import json
import logging
import os
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from google import genai
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from pydantic import BaseModel, Field

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("onix-flow")

GMAIL_SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/calendar",
]
DEFAULT_META_PHONE_NUMBER_ID = "1526420437217924"
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
PROJECT_TIME_ZONE = "Africa/Khartoum"


def env(name: str, default: str | None = None, required: bool = True) -> str:
    value = os.getenv(name, default)
    if required and not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value or ""


def google_credentials() -> Credentials:
    credentials = Credentials(
        token=None,
        refresh_token=env("GOOGLE_REFRESH_TOKEN"),
        token_uri="https://oauth2.googleapis.com/token",
        client_id=env("GOOGLE_CLIENT_ID"),
        client_secret=env("GOOGLE_CLIENT_SECRET"),
        scopes=GMAIL_SCOPES,
    )
    if not credentials.valid or credentials.expired:
        credentials.refresh(GoogleAuthRequest())
    return credentials


def gmail_service():
    return build("gmail", "v1", credentials=google_credentials(), cache_discovery=False)


def calendar_service():
    return build("calendar", "v3", credentials=google_credentials(), cache_discovery=False)


def header(headers: list[dict[str, str]], name: str) -> str:
    return next((h.get("value", "") for h in headers if h.get("name", "").lower() == name.lower()), "")


def decode_body(data: str) -> str:
    if not data:
        return ""
    try:
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", errors="replace")
    except (binascii.Error, ValueError):
        return ""


def extract_text(payload: dict[str, Any]) -> str:
    mime = payload.get("mimeType", "")
    body = payload.get("body", {}).get("data", "")
    if body and (mime == "text/plain" or not payload.get("parts")):
        return decode_body(body)
    chunks = [extract_text(part) for part in payload.get("parts", [])]
    text = "\n".join(x for x in chunks if x)
    if not text and body:
        return html.unescape(re.sub(r"<[^>]+>", " ", decode_body(body)))
    return text


def clean_text(text: str, limit: int = 12000) -> str:
    return re.sub(r"\s+", " ", text).strip()[:limit]


def generate_gemini(prompt: str) -> str:
    """Generate text with the configured model, then retry known stable models."""
    configured = os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL)
    models = list(dict.fromkeys([configured, "gemini-2.5-flash", "gemini-2.0-flash"]))
    client = genai.Client(api_key=env("GEMINI_API_KEY"))
    last_error: Exception | None = None
    for model in models:
        try:
            logger.info("Calling Gemini model=%s", model)
            response = client.models.generate_content(model=model, contents=prompt)
            text = (response.text or "").strip()
            logger.info("Gemini response model=%s text=%s", model, text[:4000])
            return text
        except Exception as exc:
            last_error = exc
            logger.exception("Gemini model failed model=%s; trying fallback", model)
    raise RuntimeError("All configured Gemini models failed") from last_error


def get_message(message_id: str) -> dict[str, Any]:
    return gmail_service().users().messages().get(userId="me", id=message_id, format="full").execute()


def list_primary_unread() -> list[dict[str, Any]]:
    response = gmail_service().users().messages().list(
        userId="me", q="category:primary is:unread", maxResults=int(os.getenv("GMAIL_MAX_MESSAGES_PER_CHECK", "10"))
    ).execute()
    return response.get("messages", [])


def mark_read(message_id: str) -> None:
    gmail_service().users().messages().modify(
        userId="me", id=message_id, body={"removeLabelIds": ["UNREAD"]}
    ).execute()


def classify_with_gemini(message: dict[str, Any]) -> dict[str, Any]:
    headers = message.get("payload", {}).get("headers", [])
    sender = header(headers, "From")
    subject = header(headers, "Subject")
    date = header(headers, "Date")
    body = clean_text(extract_text(message.get("payload", {})))
    prompt = f"""أنت مساعد تنفيذي. حلل البريد التالي بالعربية وأعد JSON فقط بالمفاتيح:
important (boolean), summary (string مختصر من 2-4 جمل), reason (string قصيرة).
اعتبره مهماً إذا كان من عميل حقيقي أو يتطلب رداً أو إجراءً. اعتبره غير مهم إذا كان آلياً أو إعلاناً أو تسويقياً.

From: {sender}\nSubject: {subject}\nDate: {date}\nBody: {body}"""
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", generate_gemini(prompt), flags=re.IGNORECASE)
    try:
        result = json.loads(text)
    except json.JSONDecodeError:
        logger.warning("Gemini returned non-JSON response; treating as unimportant")
        return {"important": False, "summary": "", "reason": "تعذر قراءة تصنيف Gemini"}
    return {
        "important": bool(result.get("important")),
        "summary": str(result.get("summary", ""))[:2000],
        "reason": str(result.get("reason", ""))[:500],
    }


def personal_assistant_response(user_text: str) -> dict[str, Any]:
    prompt = f"""أنت مساعد شخصي تنفيذي ذكي. تحدث بالعربية الفصحى الواضحة والمختصرة.
أعد JSON فقط بهذه المفاتيح: reply, create_meeting, title, start, end, description.
إذا طلب المالك إنشاء اجتماع أو رابط Google Meet فاجعل create_meeting=true.
استخرج الوقت بصيغة ISO 8601 مع المنطقة الزمنية Africa/Khartoum إن وُجد.
إذا لم يحدد وقتاً، اجعل start وend فارغين؛ سيضع النظام موعداً افتراضياً بعد ساعة لمدة ساعة.
إذا لم يحدد عنواناً، استخدم "اجتماع Onix Flow". لا تخترع رابطاً.
في غير ذلك اجعل create_meeting=false وأجب عن الرسالة مباشرة.

رسالة المالك:
{user_text[:6000]}"""
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", generate_gemini(prompt), flags=re.IGNORECASE)
    try:
        result = json.loads(raw)
    except json.JSONDecodeError:
        return {"reply": response.text.strip()[:4000], "create_meeting": False}
    return {
        "reply": str(result.get("reply", "حسناً، كيف يمكنني مساعدتك؟"))[:4000],
        "create_meeting": bool(result.get("create_meeting")),
        "title": str(result.get("title", "اجتماع Onix Flow"))[:250],
        "start": str(result.get("start", "")),
        "end": str(result.get("end", "")),
        "description": str(result.get("description", ""))[:2000],
    }


async def send_whatsapp(text: str, recipient: str | None = None) -> None:
    version = os.getenv("META_GRAPH_API_VERSION", "v20.0")
    phone_number_id = os.getenv("META_PHONE_NUMBER_ID", DEFAULT_META_PHONE_NUMBER_ID)
    url = f"https://graph.facebook.com/{version}/{phone_number_id}/messages"
    payload = {
        "messaging_product": "whatsapp",
        "to": recipient or env("MY_PHONE_NUMBER"),
        "type": "text",
        "text": {"preview_url": False, "body": text[:4096]},
    }
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(url, headers={"Authorization": f"Bearer {env('META_ACCESS_TOKEN')}"}, json=payload)
    logger.info("WhatsApp API response status=%s text=%s", response.status_code, response.text[:4000])
    if response.is_error:
        logger.error("WhatsApp API error %s: %s", response.status_code, response.text[:1000])
        response.raise_for_status()


def create_meet_event(details: dict[str, Any]) -> dict[str, Any]:
    tz = ZoneInfo(PROJECT_TIME_ZONE)
    now = datetime.now(tz).replace(second=0, microsecond=0)
    start_value = details.get("start") or (now + timedelta(hours=1)).isoformat()
    try:
        start_dt = datetime.fromisoformat(start_value).astimezone(tz)
    except ValueError:
        start_dt = now + timedelta(hours=1)
    end_value = details.get("end")
    try:
        end_dt = datetime.fromisoformat(end_value).astimezone(tz) if end_value else start_dt + timedelta(hours=1)
    except ValueError:
        end_dt = start_dt + timedelta(hours=1)
    body: dict[str, Any] = {
        "summary": details.get("title") or "اجتماع Onix Flow",
        "description": details.get("description", ""),
        "start": {"dateTime": start_dt.isoformat(), "timeZone": PROJECT_TIME_ZONE},
        "end": {"dateTime": end_dt.isoformat(), "timeZone": PROJECT_TIME_ZONE},
        "conferenceData": {"createRequest": {"requestId": uuid.uuid4().hex, "conferenceSolutionKey": {"type": "hangoutsMeet"}}},
    }
    return calendar_service().events().insert(
        calendarId=os.getenv("GOOGLE_CALENDAR_ID", "primary"), body=body,
        conferenceDataVersion=1, sendUpdates="all"
    ).execute()


def extract_meeting_link(event: dict[str, Any]) -> str:
    for entry in event.get("conferenceData", {}).get("entryPoints", []):
        if entry.get("entryPointType") == "video" and entry.get("uri"):
            return entry["uri"]
    return event.get("hangoutLink", "")


async def process_incoming_whatsapp(payload: dict[str, Any]) -> None:
    try:
        for entry in payload.get("entry", []):
            for change in entry.get("changes", []):
                for message in change.get("value", {}).get("messages", []):
                    if message.get("type") != "text":
                        continue
                    sender = re.sub(r"\D", "", message.get("from", ""))
                    if not sender:
                        continue
                    text = message.get("text", {}).get("body", "").strip()
                    if not text:
                        continue
                    logger.info("WhatsApp incoming message sender=%s text=%s", sender, text[:4000])
                    result = await asyncio.to_thread(personal_assistant_response, text)
                    if result.get("create_meeting"):
                        try:
                            event = await asyncio.to_thread(create_meet_event, result)
                            link = extract_meeting_link(event)
                            start = event.get("start", {}).get("dateTime", "")
                            reply = (
                                "تم إنشاء الاجتماع بنجاح.\n\n"
                                f"العنوان: {event.get('summary', result.get('title'))}\n"
                                f"الوقت: {start} ({PROJECT_TIME_ZONE})\n"
                                f"رابط Google Meet: {link or 'سيظهر في تقويم Google قريباً'}"
                            )
                        except Exception:
                            logger.exception("Failed to create Google Meet event")
                            reply = "تعذر إنشاء اجتماع Google Meet حالياً. تحقق من صلاحيات Google Calendar ثم حاول مجدداً."
                    else:
                        reply = result["reply"]
                    logger.info("WhatsApp Gemini reply recipient=%s text=%s", sender, reply[:4000])
                    await send_whatsapp(reply, recipient=sender)
    except Exception:
        logger.exception("Failed to process WhatsApp webhook payload")


async def process_unread_mail() -> None:
    try:
        messages = await asyncio.to_thread(list_primary_unread)
        if not messages:
            return
        logger.info("Found %s unread primary message(s)", len(messages))
        for item in messages:
            try:
                message = await asyncio.to_thread(get_message, item["id"])
                result = await asyncio.to_thread(classify_with_gemini, message)
                headers = message.get("payload", {}).get("headers", [])
                if result["important"]:
                    await send_whatsapp(
                        f"📧 بريد مهم جديد\n\nمن: {header(headers, 'From')}\nالموضوع: {header(headers, 'Subject')}\n\n{result['summary']}"
                    )
                await asyncio.to_thread(mark_read, item["id"])
            except Exception:
                logger.exception("Failed to process Gmail message %s; leaving it unread for retry", item["id"])
    except HttpError:
        logger.exception("Gmail API error during polling")
    except Exception:
        logger.exception("Unexpected mail polling error")


async def mail_poll_loop() -> None:
    interval = max(60, int(os.getenv("MAIL_POLL_SECONDS", "60")))
    while True:
        await process_unread_mail()
        await asyncio.sleep(interval)


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(mail_poll_loop())
    yield
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


app = FastAPI(title="Onix Flow", version="1.1.0", lifespan=lifespan)


class CalendarEvent(BaseModel):
    summary: str = Field(min_length=1, max_length=250)
    start: str
    end: str
    description: str = ""
    attendees: list[str] = []


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "onix-flow"}


@app.get("/calendar/events")
async def list_calendar_events(
    time_min: str | None = Query(None, description="ISO-8601 start time"),
    time_max: str | None = Query(None, description="ISO-8601 end time"),
) -> dict[str, Any]:
    service = await asyncio.to_thread(calendar_service)
    params: dict[str, Any] = {"calendarId": os.getenv("GOOGLE_CALENDAR_ID", "primary"), "singleEvents": True, "orderBy": "startTime", "maxResults": 50, "timeZone": PROJECT_TIME_ZONE}
    if time_min:
        params["timeMin"] = time_min
    if time_max:
        params["timeMax"] = time_max
    result = await asyncio.to_thread(lambda: service.events().list(**params).execute())
    return {"events": result.get("items", [])}


@app.post("/calendar/events")
async def create_calendar_event(event: CalendarEvent) -> dict[str, Any]:
    body: dict[str, Any] = {
        "summary": event.summary, "description": event.description,
        "start": {"dateTime": event.start, "timeZone": PROJECT_TIME_ZONE},
        "end": {"dateTime": event.end, "timeZone": PROJECT_TIME_ZONE},
    }
    if event.attendees:
        body["attendees"] = [{"email": email} for email in event.attendees]
    service = await asyncio.to_thread(calendar_service)
    return await asyncio.to_thread(lambda: service.events().insert(calendarId=os.getenv("GOOGLE_CALENDAR_ID", "primary"), body=body, sendUpdates="all").execute())


@app.get("/webhook", response_class=PlainTextResponse)
async def verify_webhook(
    hub_mode: str = Query("", alias="hub.mode"),
    hub_verify_token: str = Query("", alias="hub.verify_token"),
    hub_challenge: str = Query("", alias="hub.challenge"),
):
    if hub_mode == "subscribe" and hub_verify_token == env("META_VERIFY_TOKEN"):
        return hub_challenge
    raise HTTPException(status_code=403, detail="Verification failed")


@app.post("/webhook")
async def receive_webhook(request: Request, background_tasks: BackgroundTasks) -> dict[str, bool]:
    payload = await request.json()
    background_tasks.add_task(process_incoming_whatsapp, payload)
    return {"ok": True}
