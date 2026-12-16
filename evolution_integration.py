import hashlib
import json
import os
import secrets
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from fastapi import APIRouter, Header, HTTPException, Query

router = APIRouter()
_completed_message_ids: set[str] = set()
_pending_replies: dict[str, tuple[str, str]] = {}


def _send_evolution_text(chat_id: str, text: str) -> None:
    base_url = os.getenv("EVOLUTION_BASE_URL", "").rstrip("/")
    api_key = os.getenv("EVOLUTION_API_KEY", "")
    instance = os.getenv("EVOLUTION_INSTANCE", "")
    if not base_url or not api_key or not instance:
        raise RuntimeError("Evolution API environment is not fully configured")

    number = chat_id
    if number.endswith("@s.whatsapp.net"):
        number = number.removesuffix("@s.whatsapp.net")
    body = json.dumps({"number": number, "text": text}, ensure_ascii=False).encode("utf-8")
    request = Request(
        f"{base_url}/message/sendText/{instance}",
        data=body,
        headers={"apikey": api_key, "Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=25) as response:
            response.read()
    except (HTTPError, URLError, TimeoutError) as exc:
        raise RuntimeError(f"Evolution sendText failed: {type(exc).__name__}") from exc


def _extract_text(message: dict) -> str:
    for key in ("conversation", "extendedTextMessage", "imageMessage", "videoMessage", "documentMessage"):
        value = message.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict):
            text = value.get("text") or value.get("caption")
            if isinstance(text, str) and text.strip():
                return text.strip()
    return ""


@router.post("/api/webhooks/evolution")
def receive_evolution_event(
    event: dict,
    secret: str | None = Query(default=None),
):
    expected_secret = os.getenv("EVOLUTION_WEBHOOK_SECRET", "")
    if expected_secret and (not secret or not secrets.compare_digest(secret, expected_secret)):
        raise HTTPException(status_code=401, detail="Invalid webhook secret")

    event_name = str(event.get("event", "")).lower().replace("_", ".")
    if event_name != "messages.upsert":
        return {"ok": True, "ignored": "event"}

    expected_instance = os.getenv("EVOLUTION_INSTANCE", "")
    if expected_instance and event.get("instance") != expected_instance:
        return {"ok": True, "ignored": "instance"}

    data = event.get("data") or {}
    key = data.get("key") or {}
    if key.get("fromMe") is True:
        return {"ok": True, "ignored": "outgoing"}

    chat_id = key.get("remoteJid")
    if not isinstance(chat_id, str) or not chat_id:
        return {"ok": True, "ignored": "missing_chat_id"}
    if chat_id.endswith(("@g.us", "@newsletter", "@broadcast")) or chat_id == "status@broadcast":
        return {"ok": True, "ignored": "non_direct_chat"}

    message = data.get("message") or {}
    message_text = _extract_text(message)
    if not message_text:
        return {"ok": True, "ignored": "no_supported_text"}

    raw_message_id = key.get("id")
    message_id = str(raw_message_id or hashlib.sha256(
        f"{event.get('instance')}|{chat_id}|{data.get('messageTimestamp')}|{message_text}".encode("utf-8")
    ).hexdigest())
    if message_id in _completed_message_ids:
        return {"ok": True, "duplicate": True}

    pending = _pending_replies.get(message_id)
    if pending:
        chat_id, reply_text = pending
    else:
        from main import ChatRequest, chat, session_meta
        session_id = f"whatsapp:{chat_id}"
        response = chat(ChatRequest(message=message_text, session_id=session_id))
        reply_text = response.reply or ""
        sender_name = data.get("pushName")
        if sender_name:
            session_meta.setdefault(session_id, {})["customer_name"] = str(sender_name)[:120]
        if not reply_text:
            _completed_message_ids.add(message_id)
            return {"ok": True, "ai_paused": True}
        _pending_replies[message_id] = (chat_id, reply_text)

    try:
        _send_evolution_text(chat_id, reply_text)
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    _pending_replies.pop(message_id, None)
    try:
        from main import sync_whatsapp_order, session_meta
        sender_name = data.get("pushName")
        if sender_name:
            session_meta.setdefault(f"whatsapp:{chat_id}", {})["customer_name"] = str(sender_name)[:120]
        sync_whatsapp_order(f"whatsapp:{chat_id}", chat_id, str(sender_name)[:120] if sender_name else None)
    except Exception as exc:
        print("WHATSAPP ORDER SYNC ERROR:", repr(exc))
    _completed_message_ids.add(message_id)
    if len(_completed_message_ids) > 5000:
        _completed_message_ids.clear()
    return {"ok": True, "sent": True}
