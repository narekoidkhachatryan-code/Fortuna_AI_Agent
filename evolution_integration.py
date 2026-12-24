import hashlib
import json
import os
import re
import secrets
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from fastapi import APIRouter, Header, HTTPException, Query

router = APIRouter()
_completed_message_ids: set[str] = set()
_pending_replies: dict[str, tuple[str, str, str]] = {}


def _configured_instances() -> set[str]:
    names = {os.getenv("EVOLUTION_INSTANCE", "")}
    names.update(os.getenv(f"EVOLUTION_MANAGER_{i}_INSTANCE", "") or f"fortuna_manager{i}" for i in range(1, 5))
    return {name for name in names if name}


def _send_evolution_text(chat_id: str, text: str, instance: str | None = None) -> None:
    base_url = os.getenv("EVOLUTION_BASE_URL", "").rstrip("/")
    # Prefer the Evolution global key so every configured manager instance
    # can send replies; fall back to an instance key if no global key is set.
    api_key = os.getenv("EVOLUTION_GLOBAL_API_KEY", "").strip() or os.getenv("EVOLUTION_API_KEY", "").strip()
    instance = instance or os.getenv("EVOLUTION_INSTANCE", "")
    if not base_url or not api_key or not instance:
        raise RuntimeError("Evolution API environment is not fully configured")
    number = chat_id.removesuffix("@s.whatsapp.net") if chat_id.endswith("@s.whatsapp.net") else chat_id
    body = json.dumps({"number": number, "text": text}, ensure_ascii=False).encode("utf-8")
    request = Request(
        f"{base_url}/message/sendText/{instance}", data=body,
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
def receive_evolution_event(event: dict, secret: str | None = Query(default=None)):
    expected_secret = os.getenv("EVOLUTION_WEBHOOK_SECRET", "")
    if expected_secret and (not secret or not secrets.compare_digest(secret, expected_secret)):
        raise HTTPException(status_code=401, detail="Invalid webhook secret")

    instance = str(event.get("instance") or "")
    if instance not in _configured_instances():
        return {"ok": True, "ignored": "unknown_instance"}
    event_name = str(event.get("event", "")).lower().replace("_", ".")
    if event_name != "messages.upsert":
        return {"ok": True, "ignored": "event"}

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
        f"{instance}|{chat_id}|{data.get('messageTimestamp')}|{message_text}".encode("utf-8")
    ).hexdigest())
    dedupe_key = f"{instance}:{message_id}"
    if dedupe_key in _completed_message_ids:
        return {"ok": True, "duplicate": True}

    session_id = f"whatsapp:{instance}:{chat_id}"
    pending = _pending_replies.get(dedupe_key)
    if pending:
        _, chat_id, reply_text = pending
    else:
        from main import ChatRequest, chat, session_meta
        response = chat(ChatRequest(message=message_text, session_id=session_id))
        reply_text = response.reply or ""
        sender_name = data.get("pushName")
        meta = session_meta.setdefault(session_id, {})
        meta.update({"whatsapp_instance": instance, "whatsapp_chat_id": chat_id, "whatsapp_slot": instance})
        if sender_name:
            meta["customer_name"] = str(sender_name)[:120]
        if not reply_text:
            _completed_message_ids.add(dedupe_key)
            return {"ok": True, "ai_paused": True}
        _pending_replies[dedupe_key] = (instance, chat_id, reply_text)

    # Register the order before telling the customer it has been accepted.
    try:
        from main import sync_whatsapp_order, session_meta, sessions
        sender_name = data.get("pushName")
        meta = session_meta.setdefault(session_id, {})
        meta.update({"whatsapp_instance": instance, "whatsapp_chat_id": chat_id, "whatsapp_slot": instance})
        if sender_name:
            meta["customer_name"] = str(sender_name)[:120]
        order = sync_whatsapp_order(session_id, chat_id, str(sender_name)[:120] if sender_name else None)
        history = sessions.get(session_id, [])
        if order is not None:
            reply_text = "Спасибо! Ваша заявка принята и зарегистрирована в CRM как новая. Менеджер свяжется с вами для подтверждения деталей."
        else:
            meta = session_meta.setdefault(session_id, {})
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
        _pending_replies[dedupe_key] = (instance, chat_id, reply_text)
    except Exception as exc:
        print("WHATSAPP ORDER SYNC ERROR:", repr(exc))

    try:
        _send_evolution_text(chat_id, reply_text, instance=instance)
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    _pending_replies.pop(dedupe_key, None)
    _completed_message_ids.add(dedupe_key)
    if len(_completed_message_ids) > 5000:
        _completed_message_ids.clear()
    return {"ok": True, "sent": True, "instance": instance}
