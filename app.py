import asyncio
import base64
import binascii
import html
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from email.utils import parseaddr
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field
from google import genai
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("onix-flow")

GMAIL_SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/calendar",
]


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
    chunks = []
    for part in payload.get("parts", []):
        chunks.append(extract_text(part))
    text = "\n".join(x for x in chunks if x)
    if not text and body:
        return html.unescape(re.sub(r"<[^>]+>", " ", decode_body(body)))
    return text


def clean_text(text: str, limit: int = 12000) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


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
اعتبره مهماً إذا كان من عميل/عميلة حقيقي/ة أو يتطلب رداً أو إجراءً. اعتبره غير مهم إذا كان آلياً، إعلاناً، إشعاراً تسويقياً، فاتورة آلية، أو رسالة لا تتطلب تدخلاً.

From: {sender}
Subject: {subject}
Date: {date}
Body: {body}
"""
    client = genai.Client(api_key=env("GEMINI_API_KEY"))
    response = client.models.generate_content(model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash"), contents=prompt)
    text = (response.text or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE)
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


async def send_whatsapp(text: str) -> None:
    version = os.getenv("META_GRAPH_API_VERSION", "v20.0")
    phone_id = env("META_PHONE_NUMBER_ID")
    token = env("META_ACCESS_TOKEN")
    recipient = env("MY_PHONE_NUMBER")
    url = f"https://graph.facebook.com/{version}/{phone_id}/messages"
    payload = {
        "messaging_product": "whatsapp",
        "to": recipient,
        "type": "text",
        "text": {"preview_url": False, "body": text[:4096]},
    }
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(url, headers={"Authorization": f"Bearer {token}"}, json=payload)
    if response.is_error:
        logger.error("WhatsApp API error %s: %s", response.status_code, response.text[:1000])
        response.raise_for_status()


async def process_unread_mail() -> None:
    try:
        messages = await asyncio.to_thread(list_primary_unread)
        if not messages:
            return
        logger.info("Found %s unread primary message(s)", len(messages))
        for item in messages:
            message_id = item["id"]
            try:
                message = await asyncio.to_thread(get_message, message_id)
                result = await asyncio.to_thread(classify_with_gemini, message)
                headers = message.get("payload", {}).get("headers", [])
                sender = header(headers, "From")
                subject = header(headers, "Subject")
                if result["important"]:
                    await send_whatsapp(
                        f"📧 بريد مهم جديد\n\nمن: {sender}\nالموضوع: {subject}\n\n{result['summary']}"
                    )
                await asyncio.to_thread(mark_read, message_id)
            except Exception:
                logger.exception("Failed to process Gmail message %s; leaving it unread for retry", message_id)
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


app = FastAPI(title="Onix Flow", version="1.0.0", lifespan=lifespan)


class CalendarEvent(BaseModel):
    summary: str = Field(min_length=1, max_length=250)
    start: str = Field(description="ISO-8601 datetime, e.g. 2026-12-10T10:00:00+03:00")
    end: str = Field(description="ISO-8601 datetime, e.g. 2026-12-10T11:00:00+03:00")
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
    params: dict[str, Any] = {
        "calendarId": os.getenv("GOOGLE_CALENDAR_ID", "primary"),
        "singleEvents": True,
        "orderBy": "startTime",
        "maxResults": 50,
        "timeZone": "Asia/Riyadh",
    }
    if time_min:
        params["timeMin"] = time_min
    if time_max:
        params["timeMax"] = time_max
    result = await asyncio.to_thread(lambda: service.events().list(**params).execute())
    return {"events": result.get("items", [])}


@app.post("/calendar/events")
async def create_calendar_event(event: CalendarEvent) -> dict[str, Any]:
    calendar_id = os.getenv("GOOGLE_CALENDAR_ID", "primary")
    body: dict[str, Any] = {
        "summary": event.summary,
        "description": event.description,
        "start": {"dateTime": event.start, "timeZone": "Asia/Riyadh"},
        "end": {"dateTime": event.end, "timeZone": "Asia/Riyadh"},
    }
    if event.attendees:
        body["attendees"] = [{"email": email} for email in event.attendees]
    service = await asyncio.to_thread(calendar_service)
    result = await asyncio.to_thread(
        lambda: service.events().insert(calendarId=calendar_id, body=body, sendUpdates="all").execute()
    )
    return result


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
async def receive_webhook(request: Request) -> dict[str, bool]:
    # Incoming WhatsApp events are accepted for Meta webhook compatibility.
    # Notifications from Gmail are sent as ordinary text messages.
    payload = await request.json()
    logger.info("Received WhatsApp webhook event: %s", json.dumps(payload)[:1000])
    return {"ok": True}
