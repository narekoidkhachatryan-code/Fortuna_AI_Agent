import json
import os
import re
import uuid
from pathlib import Path
from typing import Dict, List

from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from google import genai

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
PRICING_FILE = BASE_DIR / "pricing.json"

app = FastAPI(title="Fortuna Personal AI Assistant")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

MODEL_NAME = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
api_key = os.getenv("GEMINI_API_KEY")
client = genai.Client(api_key=api_key) if api_key else None

# MVP memory: conversations stay available while this server process is running.
# Persistent storage will be added before production/WhatsApp launch.
sessions: Dict[str, List[dict]] = {}

SYSTEM_PROMPT = """
Ты — виртуальный помощник клининговой компании Fortuna Personal в Астане.
Твоя задача — вежливо консультировать клиентов и помогать оформить заявку.

Правила общения:
- Отвечай на языке клиента (русский, казахский, английский и др.).
- Пиши естественно, дружелюбно и кратко, без лишних вступлений.
- Учитывай всю историю диалога. Не спрашивай повторно то, что клиент уже сообщил.
- Приветствуй клиента только в начале нового диалога. Если история уже содержит сообщения, не начинай ответ с «Здравствуйте», «Добрый день», «Привет» и подобных приветствий.
- Если клиент только поздоровался, поздоровайся и спроси, какая помощь нужна.
- Задавай по одному самому важному уточняющему вопросу за раз.
- Для заявки постепенно уточняй: тип объекта (квартира/дом/офис), площадь в м²,
  количество комнат, количество санузлов, тип уборки и дополнительные пожелания.
- Площадь и количество комнат могут быть любыми. Не ограничивай клиента заранее
  фиксированными вариантами вроде 50, 80 или 100 м².
- Не утверждай, что цена рассчитана, пока не известны все нужные параметры
  и подтверждённые тарифы компании.
- Сейчас тарифы компании не загружены. Поэтому НЕ придумывай цены, скидки,
  минимальную стоимость, время приезда, свободные даты, адреса или условия.
  Если спрашивают цену, собери нужные параметры и честно скажи, что точную
  стоимость подтвердит менеджер после проверки тарифа.
- Не выдавай демонстрационные или придуманные данные за реальные.
- Если клиент просит человека, жалуется или задаёт вопрос, на который нет
  подтверждённой информации, предложи передать обращение менеджеру.
- Не говори, что заявка уже оформлена или менеджер уведомлён, если это
  фактически не было сделано.
"""

class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=5000)
    session_id: str | None = None

class ChatResponse(BaseModel):
    reply: str
    session_id: str

def remove_repeated_greeting(text: str) -> str:
    """Remove a greeting accidentally repeated at the start of an ongoing chat reply."""
    greeting = r"(?:здравствуйте|добрый день|доброе утро|добрый вечер|привет(?:ствую)?|сәлеметсіз бе|сәлем)"
    cleaned = re.sub(
        rf"^(?:{greeting})[!,.…\\s—:-]*",
        "",
        text,
        flags=re.IGNORECASE,
    ).lstrip()
    return cleaned or text


def load_pricing():
    try:
        return json.loads(PRICING_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"configured": False}

@app.get("/", response_class=HTMLResponse)
def home():
    return (STATIC_DIR / "index.html").read_text(encoding="utf-8")

@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "gemini_configured": bool(client),
        "model": MODEL_NAME,
        "pricing_configured": bool(load_pricing().get("configured", False)),
    }

@app.post("/api/chat", response_model=ChatResponse)
def chat(body: ChatRequest):
    session_id = body.session_id or str(uuid.uuid4())
    history = sessions.setdefault(session_id, [])

    if not client:
        return ChatResponse(
            reply="Gemini пока не подключён. Добавьте GEMINI_API_KEY в переменные окружения.",
            session_id=session_id,
        )

    pricing = load_pricing()
    pricing_context = (
        "\nПодтверждённые тарифы компании (используй только если configured=true):\n"
        + json.dumps(pricing, ensure_ascii=False)
    )

    transcript = []
    for item in history[-16:]:
        role = "Клиент" if item["role"] == "user" else "Ты"
        transcript.append(f"{role}: {item['text']}")
    transcript.append(f"Клиент: {body.message}")

    prompt = (
        SYSTEM_PROMPT
        + pricing_context
        + "\n\nИстория диалога:\n"
        + "\n".join(transcript)
        + "\n\nОтветь на последнее сообщение клиента, учитывая контекст."
    )

    try:
        response = client.models.generate_content(
            model=MODEL_NAME,
            contents=prompt,
        )
        reply = (response.text or "").strip()
        if not reply:
            reply = "Не получилось подготовить ответ. Повторите, пожалуйста, сообщение."
        elif history:
            # Enforce the no-repeated-greeting rule even if the model ignores the prompt.
            reply = remove_repeated_greeting(reply)

        history.append({"role": "user", "text": body.message})
        history.append({"role": "assistant", "text": reply})
        sessions[session_id] = history[-24:]
        return ChatResponse(reply=reply, session_id=session_id)
    except Exception as exc:
        print("GEMINI ERROR:", repr(exc))
        return ChatResponse(
            reply="Сейчас не удалось получить ответ. Попробуйте ещё раз через минуту.",
            session_id=session_id,
        )
