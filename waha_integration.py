import hashlib
import json
import os
import re
import secrets
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from fastapi import APIRouter, Header, HTTPException

router = APIRouter()
# In-memory retry protection. Production should persist these IDs with CRM messages.
_completed_message_ids: set[str] = set()
_pending_replies: dict[str, tuple[str, str]] = {}


def _send_waha_text(chat_id: str, text: str) -> None:
    base_url = os.getenv("WAHA_BASE_URL", "").rstrip("/")
    api_key = os.getenv("WAHA_API_KEY", "")
    session = os.getenv("WAHA_SESSION", "test")
    if not base_url or not api_key:
        raise RuntimeError("WAHA_BASE_URL and WAHA_API_KEY must be configured")

    body = json.dumps(
        {"session": session, "chatId": chat_id, "text": text},
        ensure_ascii=False,
    ).encode("utf-8")
    request = Request(
        f"{base_url}/api/sendText",
        data=body,
        headers={
            "X-Api-Key": api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=25) as response:
            response.read()
    except (HTTPError, URLError, TimeoutError) as exc:
        # Do not log the request headers or API key.
        raise RuntimeError(f"WAHA sendText failed: {type(exc).__name__}") from exc


@router.post("/api/webhooks/waha")
def receive_waha_event(
    event: dict,
    x_fortuna_webhook_secret: str | None = Header(default=None),
):
    expected_secret = os.getenv("WAHA_WEBHOOK_SECRET", "")
    if not expected_secret or not x_fortuna_webhook_secret or not secrets.compare_digest(
        x_fortuna_webhook_secret, expected_secret
    ):
        raise HTTPException(status_code=401, detail="Invalid webhook secret")

    if event.get("event") != "message":
        return {"ok": True, "ignored": "event"}

    expected_session = os.getenv("WAHA_SESSION", "test")
    if event.get("session") != expected_session:
        return {"ok": True, "ignored": "session"}

    payload = event.get("payload") or {}
    if payload.get("fromMe") is True:
        return {"ok": True, "ignored": "outgoing"}

    chat_id = payload.get("from") or payload.get("chatId")
    if not isinstance(chat_id, str) or not chat_id:
        return {"ok": True, "ignored": "missing_chat_id"}
    if chat_id.endswith(("@g.us", "@newsletter", "@broadcast")) or chat_id == "status@broadcast":
        return {"ok": True, "ignored": "non_direct_chat"}

    message_text = payload.get("body") or payload.get("text") or ""
    if not isinstance(message_text, str) or not message_text.strip():
        return {"ok": True, "ignored": "no_text"}

    raw_message_id = payload.get("id")
    if isinstance(raw_message_id, dict):
        raw_message_id = raw_message_id.get("_serialized") or raw_message_id.get("id")
    message_id = str(raw_message_id or hashlib.sha256(
        f"{event.get('session')}|{chat_id}|{payload.get('timestamp')}|{message_text}".encode("utf-8")
    ).hexdigest())

    if message_id in _completed_message_ids:
        return {"ok": True, "duplicate": True}

    pending = _pending_replies.get(message_id)
    if pending:
        pending_chat_id, reply_text = pending
        chat_id = pending_chat_id
    else:
        # Import at request time to avoid a circular import with main.py.
        from main import ChatRequest, chat, session_meta

        session_id = f"whatsapp:{chat_id}"
        response = chat(ChatRequest(message=message_text.strip(), session_id=session_id))
        reply_text = response.reply or ""
        sender_name = (
            (payload.get("_data") or {}).get("notifyName")
            or payload.get("pushName")
        )
        meta = session_meta.setdefault(session_id, {})
        if sender_name:
            meta["customer_name"] = str(sender_name)[:120]

        from main import sync_whatsapp_order, sessions
        order = sync_whatsapp_order(session_id, chat_id, str(sender_name)[:120] if sender_name else None)
        history = sessions.get(session_id, [])
        if order is not None:
            reply_text = "Спасибо! Ваша заявка принята и зарегистрирована в CRM как новая. Менеджер свяжется с вами для подтверждения деталей."
        else:
            missing = meta.get("order_missing_fields") or []
            labels = {
                "тип объекта": "тип объекта (квартира, дом, офис и т. п.)",
                "тип уборки": "тип уборки",
                "площадь": "площадь в м²",
                "адрес": "полный адрес объекта",
                "дата": "желаемую дату",
                "время": "удобное время",
                "контактный номер телефона": "контактный номер телефона или подтверждение номера WhatsApp",
            }
            if missing:
                reply_text = "Чтобы зарегистрировать заказ в CRM, уточните, пожалуйста, " + labels.get(missing[0], missing[0]) + "."
            elif re.search(r"(?:все\\s+(?:верно|правильно)|подтверждаю|верно|правильно)", message_text.lower().replace("ё", "е")):
                reply_text = "Не удалось подтвердить регистрацию заявки. Пожалуйста, напишите, что именно нужно оформить, и я продолжу."
        if history and history[-1].get("role") == "assistant":
            history[-1]["text"] = reply_text

        if not reply_text:
            # AI is paused for manager takeover; the customer message is stored in CRM.
            _completed_message_ids.add(message_id)
            return {"ok": True, "ai_paused": True}

        _pending_replies[message_id] = (chat_id, reply_text)

    try:
        _send_waha_text(chat_id, reply_text)
    except RuntimeError as exc:
        # Keep the prepared reply so WAHA's webhook retry won't generate a second AI answer.
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    _pending_replies.pop(message_id, None)
    _completed_message_ids.add(message_id)
    if len(_completed_message_ids) > 5000:
        _completed_message_ids.clear()
    return {"ok": True, "sent": True}
