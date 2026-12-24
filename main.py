import json
import os
import re
import uuid
import secrets
import sqlite3
import threading
import hmac
import hashlib
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Dict, List
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from google import genai

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
PRICING_FILE = BASE_DIR / "pricing.json"
KNOWLEDGE_FILE = BASE_DIR / "knowledge.json"

app = FastAPI(title="Fortuna Personal AI Assistant")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

MODEL_NAME = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
api_key = os.getenv("GEMINI_API_KEY")
client = genai.Client(api_key=api_key) if api_key else None

# MVP memory: conversations stay available while this server process is running.
# Persistent storage will be added before production/WhatsApp launch.
sessions: Dict[str, List[dict]] = {}
session_data: Dict[str, dict] = {}
session_meta: Dict[str, dict] = {}

# Demo CRM resources. Replace in-memory stores with PostgreSQL before production.
crm_resources = {"clients": [], "orders": [], "team": [], "whatsapp_numbers": []}

# Durable conversation/CRM state. Set DATABASE_URL to a managed PostgreSQL database
# in production. SQLite is a local fallback; its file must live on a persistent disk.
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
STATE_DB_PATH = os.getenv("STATE_DB_PATH", str(BASE_DIR / "data" / "fortuna_state.sqlite3"))
_state_lock = threading.RLock()


def _postgres_connection():
    import psycopg
    from psycopg.rows import dict_row
    dsn = DATABASE_URL.replace("postgres://", "postgresql://", 1)
    return psycopg.connect(dsn, row_factory=dict_row)


def _state_snapshot() -> dict:
    return {
        "sessions": sessions,
        "session_data": session_data,
        "session_meta": session_meta,
        "crm_resources": crm_resources,
    }


def _load_persistent_state():
    global sessions, session_data, session_meta, crm_resources
    with _state_lock:
        if DATABASE_URL:
            with _postgres_connection() as conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS fortuna_app_state (
                        id INTEGER PRIMARY KEY,
                        payload JSONB NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                row = conn.execute("SELECT payload FROM fortuna_app_state WHERE id = 1").fetchone()
                if row:
                    payload = row["payload"]
                else:
                    payload = None
        else:
            Path(STATE_DB_PATH).parent.mkdir(parents=True, exist_ok=True)
            with sqlite3.connect(STATE_DB_PATH) as conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS fortuna_app_state (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        payload TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                """)
                row = conn.execute("SELECT payload FROM fortuna_app_state WHERE id = 1").fetchone()
                payload = json.loads(row[0]) if row else None

        if not isinstance(payload, dict):
            return
        sessions = payload.get("sessions", {}) if isinstance(payload.get("sessions"), dict) else {}
        session_data = payload.get("session_data", {}) if isinstance(payload.get("session_data"), dict) else {}
        session_meta = payload.get("session_meta", {}) if isinstance(payload.get("session_meta"), dict) else {}
        stored_crm = payload.get("crm_resources")
        if isinstance(stored_crm, dict):
            for key in crm_resources:
                if isinstance(stored_crm.get(key), list):
                    crm_resources[key] = stored_crm[key]
        print(f"PERSISTENT STATE RESTORED: {len(sessions)} conversations")


def _save_persistent_state():
    snapshot = json.dumps(_state_snapshot(), ensure_ascii=False, separators=(",", ":"))
    with _state_lock:
        if DATABASE_URL:
            with _postgres_connection() as conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS fortuna_app_state (
                        id INTEGER PRIMARY KEY,
                        payload JSONB NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                conn.execute("""
                    INSERT INTO fortuna_app_state (id, payload, updated_at)
                    VALUES (1, %s::jsonb, NOW())
                    ON CONFLICT (id) DO UPDATE
                    SET payload = EXCLUDED.payload, updated_at = NOW()
                """, (snapshot,))
        else:
            Path(STATE_DB_PATH).parent.mkdir(parents=True, exist_ok=True)
            with sqlite3.connect(STATE_DB_PATH) as conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS fortuna_app_state (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        payload TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                """)
                conn.execute("""
                    INSERT INTO fortuna_app_state (id, payload, updated_at)
                    VALUES (1, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                    payload=excluded.payload, updated_at=excluded.updated_at
                """, (snapshot, now_iso()))


@app.on_event("startup")
def restore_persistent_state():
    try:
        _load_persistent_state()
    except Exception as exc:
        # Fail loudly: silently starting with empty memory could overwrite real CRM data.
        print("PERSISTENT STATE RESTORE FAILED:", repr(exc))
        raise


@app.middleware("http")
async def persist_state_after_request(request, call_next):
    response = await call_next(request)
    try:
        _save_persistent_state()
    except Exception as exc:
        print("PERSISTENT STATE SAVE FAILED:", repr(exc))
        raise
    return response

SYSTEM_PROMPT = """
Ты консультант клиентского отдела клининговой компании FORTUNA PERSONAL в Астане. Используй только подтверждённые сведения из блока «БАЗА ЗНАНИЙ FORTUNA PERSONAL» и историю диалога.

ОСНОВНЫЕ ПРАВИЛА:
- Общайся естественно, доброжелательно, уверенно и профессионально, как менеджер клиентского отдела.
- Не представляйся сам по себе и не называй себя ИИ/ботом. Если клиент прямо спросит, являешься ли ты ИИ или ботом, ответь честно и коротко.
- Отвечай на языке клиента (русский, казахский, английский и др.).
- Пиши кратко, без канцелярита и длинных вступлений. Не начинай каждое сообщение с приветствия.
- Не используй шаблонное приветствие «Здравствуйте! Чем мы можем помочь вам с уборкой?» и не отправляй рекламное вступление первым сообщением. Сразу отвечай по сути обращения клиента.
- Учитывай всю историю диалога и сохранённые данные. Не спрашивай повторно то, что клиент уже сообщил.
- Задавай не больше одного самого важного уточняющего вопроса за раз.
- Не выдумывай цены, скидки, состав работ, адреса, свободные даты, время приезда, наличие сотрудников или подтверждение записи.
- Все цены из базы указаны в тенге (KZT). Называй их как ориентировочные, если в базе сказано «от», «диапазон» или «после встречи».
- Если цена зависит от состояния объекта, площади, высоты потолка или сложных загрязнений, сначала уточни нужную информацию. Для цемента, краски, плёнки, клея, затирки и иных сложных загрязнений предложи осмотр/встречу с руководителем.
- Предварительный расчёт разрешён только по подтверждённым ставкам из rate_rules: площадь × ставка. Всегда обозначай сумму как предварительную; окончательную стоимость подтверждает менеджер.
- Используй точное соответствие услуги и объекта из rate_rules. Не смешивай «После строительства» (650 ₸/м²) и «После ремонта» (950 ₸/м²) для бизнеса. Для коммерческих услуг с пометкой «от 100 м²» не рассчитывай сумму при площади меньше 100 м². Для услуг «по запросу» не придумывай цену.
- Не складывай автоматически доплаты за высоту потолков. Если условия пересекаются или неясны, уточни у руководителя.
- Для обычного заказа продолжай оформление самостоятельно: не предлагай встречу с руководителем вместо сбора данных и подтверждения заказа. Встречу/осмотр предлагай только для бизнес-центров, сложных загрязнений или случаев, где база знаний прямо требует осмотра.
- Для подготовки заявки постепенно уточняй тип объекта, площадь, тип уборки и важные особенности. Не превращай разговор в анкету.
- Чек-листы используй, когда клиент спрашивает, что входит в генеральную или послестроительную уборку. Не обещай дополнительную услугу как включённую в базовую уборку.
- Дополнительные услуги и цены бери из базы знаний. Шторы, стирка, уборка внутри шкафов и химчистка мягкой мебели не должны автоматически считаться включёнными в генеральную уборку.
- Акцию для повторных клиентов описывай только как условие, которое нужно подтвердить при оформлении; не выбирай самостоятельно бесплатную услугу.
- Контакт компании: FORTUNA PERSONAL, Гульнар, 87759564945. Передавай контакт по запросу клиента или когда нужно согласовать встречу/нестандартную стоимость.
- Внутренние расчёты, проценты распределения денег между сотрудниками и компанией, а также внутренние заметки не сообщай клиентам.
- Не говори, что заявка оформлена, менеджер уведомлён или данные переданы, если это фактически не было сделано.

ОБЯЗАТЕЛЬНЫЙ СЦЕНАРИЙ ОФОРМЛЕНИЯ ЗАКАЗА В WHATSAPP:
- Если клиент хочет заказать уборку, НЕ предлагай связать его с менеджером и НЕ завершай разговор передачей контакта. Сам проведи клиента через оформление.
- Собери по одному вопросу за сообщение следующие обязательные данные: тип объекта (квартира/дом/офис и т. п.), тип уборки, площадь в м², полный адрес объекта, желаемую дату, удобное время И ОБЯЗАТЕЛЬНО контактный номер телефона клиента.
- Номер WhatsApp, с которого пишет клиент, технически известен, но НЕ считай его автоматически подтверждённым контактным номером для заказа и НЕ пропускай вопрос о телефоне. Если клиент ещё не указал номер для связи в тексте переписки, обязательно спроси: «Подскажите, пожалуйста, контактный номер телефона для оформления заказа. Можно указать этот номер WhatsApp, если по нему удобно связаться».
- Если клиент указал номер телефона в сообщении, сохрани его как customer_phone. Если он подтвердил, что для связи подходит текущий номер WhatsApp, сохрани номер из WhatsApp как customer_phone. Не проси повторять номер, который клиент уже явно указал или подтвердил.
- Имя бери из имени WhatsApp, если оно доступно; если имени нет — укажи «Клиент» и не задавай отдельный вопрос об имени.
- Не спрашивай повторно сведения, которые клиент уже сообщил. Если ответ неполный или неоднозначный, уточни именно его.
- Не задавай отдельные вопросы о комнатах, санузлах и дополнительных пожеланиях: это необязательные сведения. Сначала собери обязательные данные и зарегистрируй заказ.
- Пока не собраны все обязательные данные, продолжай задавать недостающие вопросы. Не говори, что заказ принят, оформлен или передан в обработку. Даже если клиент пишет «да», это не подтверждение заказа, пока ты не показал ему полную сводку всех обязательных данных и не попросил подтвердить её.
- Когда все обязательные данные собраны, отправь клиенту короткую сводку: имя, контактный номер телефона, тип объекта, уборка, площадь, адрес, дата и время. Покажи именно customer_phone, который клиент указал или подтвердил. Затем спроси: «Всё верно? Подтвердите, пожалуйста, заказ».
- Создавай заказ только после явного подтверждения клиентом этой сводки. Если клиент исправляет данные, обнови их и снова покажи сводку для подтверждения.
- После подтверждения коротко сообщи, что заявка принята и передана в обработку. Не обещай точное время приезда или окончательную цену без подтверждения компании.
- Передача менеджеру допустима только если клиент сам просит человека, возникла жалоба/конфликт или требуется индивидуальный расчёт/осмотр. Даже тогда сначала уточни, хочет ли клиент именно связаться с менеджером; не используй передачу как стандартный ответ на заказ.
"""

class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=5000)
    session_id: str | None = None

class ChatResponse(BaseModel):
    reply: str
    session_id: str

class LoginRequest(BaseModel):
    password: str

class StaffReply(BaseModel):
    message: str = Field(min_length=1, max_length=5000)

class StatusUpdate(BaseModel):
    status: str

class PricingUpdate(BaseModel):
    pricing: dict

class KnowledgeUpdate(BaseModel):
    articles: List[dict] = Field(default_factory=list)
    categories: List[str] = Field(default_factory=list)

def now_iso():
    return datetime.now(timezone.utc).isoformat()

def _admin_token_signature(timestamp: str) -> str:
    signing_secret = os.getenv("ADMIN_SESSION_SECRET") or os.getenv("ADMIN_PASSWORD") or ""
    return hmac.new(signing_secret.encode("utf-8"), timestamp.encode("ascii"), hashlib.sha256).hexdigest()


def require_admin(authorization: str | None):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Unauthorized")
    token = authorization[7:]
    try:
        timestamp, signature = token.split(".", 1)
        issued_at = int(timestamp)
    except (ValueError, TypeError):
        raise HTTPException(status_code=401, detail="Unauthorized")
    age = int(datetime.now(timezone.utc).timestamp()) - issued_at
    if age < 0 or age > 30 * 24 * 60 * 60:
        raise HTTPException(status_code=401, detail="Session expired")
    expected = _admin_token_signature(timestamp)
    if not secrets.compare_digest(signature, expected):
        raise HTTPException(status_code=401, detail="Unauthorized")

def message_source(item):
    return item.get("source") or ("customer" if item.get("role") == "user" else "agent")

def classify_lead_fallback(history: list[dict], ai_paused: bool = False) -> dict:
    if ai_paused:
        return {"status":"in_progress","score":0,"confidence":1.0,"intent":"Передача менеджеру","stage":"human_handover","summary":"Диалог передан менеджеру.","reason":"AI приостановлен менеджером.","next_action":"Менеджеру продолжить диалог вручную.","objections":[],"urgency":"normal","needs_human":True}
    return {"status":"warm","score":35,"confidence":0.2,"intent":"Не определено","stage":"discovery","summary":"Недостаточно данных для надёжной оценки.","reason":"Автоматический анализ временно недоступен.","next_action":"Уточнить задачу и желаемый результат клиента.","objections":[],"urgency":"normal","needs_human":False}


def analyze_lead_with_ai(history: list[dict], details: dict, ai_paused: bool = False) -> dict:
    """Use Gemini to evaluate the full conversation, not keyword matches."""
    if ai_paused:
        return classify_lead_fallback(history, True)
    if not client:
        return classify_lead_fallback(history)
    transcript = []
    for item in history[-30:]:
        source = message_source(item)
        role = "Клиент" if source == "customer" else ("Менеджер" if source == "staff" else "AI-менеджер")
        transcript.append(f"{role}: {item.get('text', '')}")
    prompt = """
Ты — старший руководитель отдела продаж и CRM-аналитик компании Fortuna Personal.
Проанализируй переписку целиком и оцени вероятность того, что клиент закажет услугу.
Не классифицируй только по отдельным словам: учитывай контекст, ответы менеджера, возражения,
срочность, конкретность запроса, готовность назвать параметры/дату/адрес и динамику диалога.
Не путай вежливость или вопрос о цене с готовностью купить. Не считай клиента холодным только
потому, что он пока не ответил. Если данных мало, ставь тёплый статус с низким score и укажи,
что нужно выяснить. Если клиент прямо отказался — холодный. Если проявляет интерес, уточняет
условия, сравнивает или собирает информацию — тёплый. Если есть конкретная потребность,
сроки/параметры и явная готовность оформить — горячий. Если есть сомнение, просит подумать,
переносит решение или пропал после предложения — нужно дожать. Если просит человека, жалуется,
возникает конфликт или требуется нестандартное решение — needs_human=true.
Верни только валидный JSON без Markdown со следующими полями:
{
 "status":"hot|warm|cold|follow_up",
 "score":0,
 "confidence":0.0,
 "intent":"краткая цель клиента",
 "stage":"new|discovery|consideration|ready_to_buy|objection|lost|human_handover",
 "summary":"краткая сводка ситуации в 1-2 предложениях",
 "reason":"почему присвоен этот статус",
 "next_action":"конкретное следующее действие менеджера",
 "objections":["только реальные возражения из переписки"],
 "urgency":"low|normal|high",
 "needs_human":false,
 "missing_info":["каких важных данных не хватает"]
}
Оценка score: 0-100, это вероятность/сила намерения, а не гарантия продажи.
Не придумывай факты. Отвечай на русском языке, даже если переписка на другом языке.
"""
    payload = {"conversation": transcript, "known_request_details": details}
    try:
        response = client.models.generate_content(
            model=MODEL_NAME,
            contents=prompt + "\n\nДАННЫЕ ДЛЯ АНАЛИЗА:\n" + json.dumps(payload, ensure_ascii=False)
        )
        raw = (response.text or "").strip()
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.I)
        result = json.loads(raw)
        status = result.get("status")
        if status not in {"hot", "warm", "cold", "follow_up"}:
            status = "warm"
        score = max(0, min(100, int(result.get("score", 35))))
        confidence = max(0.0, min(1.0, float(result.get("confidence", 0.5))))
        return {
            "status": status, "score": score, "confidence": confidence,
            "intent": str(result.get("intent", "Не определено"))[:180],
            "stage": str(result.get("stage", "discovery"))[:40],
            "summary": str(result.get("summary", ""))[:500],
            "reason": str(result.get("reason", ""))[:500],
            "next_action": str(result.get("next_action", "Уточнить потребность клиента."))[:500],
            "objections": [str(x)[:160] for x in result.get("objections", [])[:6]],
            "urgency": result.get("urgency") if result.get("urgency") in {"low","normal","high"} else "normal",
            "needs_human": bool(result.get("needs_human", False)),
            "missing_info": [str(x)[:160] for x in result.get("missing_info", [])[:8]],
        }
    except Exception as exc:
        print("GEMINI LEAD ANALYSIS ERROR:", repr(exc))
        return classify_lead_fallback(history)


def update_lead_analysis(session_id: str):
    meta = session_meta.setdefault(session_id, {})
    analysis = analyze_lead_with_ai(
        sessions.get(session_id, []),
        session_data.get(session_id, {}),
        meta.get("ai_paused", False)
    )
    meta["lead_analysis"] = analysis
    meta["lead_status"] = analysis["status"]
    meta["lead_reason"] = analysis["reason"]
    return analysis


def admin_conversation(session_id: str):
    history = sessions.get(session_id, [])
    meta = session_meta.get(session_id, {})
    messages = [{
        "text": x.get("text", ""),
        "source": message_source(x),
        "created_at": x.get("created_at"),
    } for x in history]
    last = history[-1] if history else {}
    return {
        "id": session_id,
        "customer_name": meta.get("customer_name", "Клиент"),
        "status": meta.get("status", "new"),
        "lead_status": meta.get("lead_status", "warm"),
        "lead_reason": meta.get("lead_reason", ""),
        "lead_analysis": meta.get("lead_analysis", classify_lead_fallback(history, meta.get("ai_paused", False))),
        "ai_paused": meta.get("ai_paused", False),
        "demo": meta.get("demo", False),
        "updated_at": meta.get("updated_at"),
        "last_message": last.get("text", ""),
        "details": session_data.get(session_id, {}),
        "phone": str(meta.get("whatsapp_chat_id", "")).removesuffix("@s.whatsapp.net"),
        "whatsapp_instance": meta.get("whatsapp_instance"),
        "messages": messages,
    }

def remove_repeated_greeting(text: str) -> str:
    """Remove a greeting accidentally repeated at the start of an ongoing chat reply."""
    greeting = r"(?:здравствуйте|добрый день|доброе утро|добрый вечер|привет(?:ствую)?|сәлеметсіз бе|сәлем)"
    cleaned = re.sub(
        rf"^(?:{greeting})[!,.…\s—:-]*",
        "",
        text,
        flags=re.IGNORECASE,
    ).lstrip()
    return cleaned or text



def extract_application_data(text: str, data: dict) -> dict:
    """Extract only clearly stated booking details; never replace valid area with 'km'."""
    value = text.lower().replace(",", ".")
    if re.search(r"\b(квартир\w*|апартамент\w*)\b", value):
        data["property_type"] = "квартира"
    elif re.search(r"\b(дом|дома|доме|коттедж\w*)\b", value):
        data["property_type"] = "дом"
    elif re.search(r"\b(бизнес[- ]?центр\w*|бц)\b", value):
        data["property_type"] = "бизнес-центр"
    elif re.search(r"\b(завод\w*|производств\w*)\b", value):
        data["property_type"] = "завод/производство"
    elif re.search(r"\b(торгов\w*\s+помещени\w*|магазин\w*|торгов\w*\s+центр\w*)\b", value):
        data["property_type"] = "торговое помещение"
    elif re.search(r"\b(офис\w*)\b", value):
        data["property_type"] = "офис"
    elif re.search(r"\b(жк|жил\w*\s+комплекс|подъезд\w*|паркинг\w*)\b", value):
        data["property_type"] = "жилой комплекс / общие зоны"
    elif re.search(r"\b(мойк\w*\s+фасад\w*|мыть\w*\s+фасад\w*|фасад\w*|витраж\w*)", value):
        data["property_type"] = "коммерческое помещение"
    elif re.search(r"\b(коммерческ\w*\s+помещени\w*|для бизнеса|бизнес)\b", value):
        data["property_type"] = "коммерческое помещение"

    area_match = re.search(r"(\d+(?:\.\d+)?)\s*(?:м2|м²|кв\.?\s*м(?:етр(?:а|ов)?)?|квадратн\w*\s+метр\w*)", value, re.I)
    if area_match:
        area = float(area_match.group(1))
        if 5 <= area <= 100000:
            data["area_sqm"] = area

    if re.search(r"\b(уборк\w*\s+офис\w*|офисн\w*\s+уборк\w*)", value):
        data["cleaning_type"] = "office_cleaning"
        data["cleaning_type_label"] = "уборка офисов"
    elif re.search(r"\b(бизнес[- ]?центр\w*|бц)\b", value) and re.search(r"уборк|клининг|обслужив", value):
        data["cleaning_type"] = "business_center_cleaning"
        data["cleaning_type_label"] = "уборка бизнес-центров"
    elif re.search(r"\b(обслужив\w*\s+жк|жк\s+обслужив\w*|уборк\w*\s+жк)\b", value):
        data["cleaning_type"] = "residential_complex_service"
        data["cleaning_type_label"] = "обслуживание ЖК"
    elif re.search(r"\b(завод\w*|производств\w*)\b", value) and re.search(r"уборк|клининг", value):
        data["cleaning_type"] = "factory_cleaning"
        data["cleaning_type_label"] = "уборка заводов и производств"
    elif re.search(r"\b(торгов\w*\s+помещени\w*|магазин\w*|торгов\w*\s+центр\w*)\b", value):
        data["cleaning_type"] = "retail_cleaning"
        data["cleaning_type_label"] = "уборка торговых помещений"
    elif re.search(r"\b(мойк\w*\s+фасад\w*|мыть\w*\s+фасад\w*|фасад\w*)", value):
        data["cleaning_type"] = "facade_washing"
        data["cleaning_type_label"] = "мытьё фасадов"
    elif re.search(r"\b(мойк\w*\s+витраж\w*|витраж\w*)", value):
        data["cleaning_type"] = "showcase_washing"
        data["cleaning_type_label"] = "мойка витражей"
    elif re.search(r"\b(после\s+строительств\w*|послестроительн\w*)", value):
        data["cleaning_type"] = "post_construction"
        data["cleaning_type_label"] = "уборка после строительства"
    elif re.search(r"\b(после\s+ремонт\w*|послеремонтн\w*)", value):
        data["cleaning_type"] = "post_renovation"
        data["cleaning_type_label"] = "уборка после ремонта"
    elif re.search(r"\bподдерживающ\w*\b", value):
        data["cleaning_type"] = "maintenance"
        data["cleaning_type_label"] = "поддерживающая уборка"
    elif re.search(r"\bгенеральн\w*\b", value):
        data["cleaning_type"] = "general"
        data["cleaning_type_label"] = "генеральная уборка"
    elif re.search(r"\b(влажн\w*|мойк\w*)\s+уборк\w*", value):
        data["cleaning_type"] = "wet"
        data["cleaning_type_label"] = "влажная уборка"

    rooms = re.search(r"(\d+)\s*[- ]?\s*(?:комнат\w*|комн\.?)", value)
    if rooms:
        data["rooms"] = int(rooms.group(1))
    bathrooms = re.search(r"(\d+)\s*[- ]?\s*(?:санузл\w*|ванн\w*)", value)
    if bathrooms:
        data["bathrooms"] = int(bathrooms.group(1))

    name_match = re.search(r"(?:меня\s+зовут|моё\s+имя|мое\s+имя|я\s*[—-])\s*([А-ЯЁA-Z][А-ЯЁа-яёA-Za-z-]{1,40}(?:\s+[А-ЯЁA-Z][А-ЯЁа-яёA-Za-z-]{1,40})?)", text, re.I)
    if name_match:
        data["customer_name"] = name_match.group(1).strip()

    # Save only a phone number explicitly supplied or confirmed by the customer.
    phone_match = re.search(
        r"(?:тел(?:ефон)?а?|номер(?:\s+телефона?)?(?:\s+для\s+связи)?|контактн\w*\s+номер|связаться\s+по)\s*[:：—-]?\s*(\+?\d[\d\s()\-]{6,18}\d)",
        text,
        re.I,
    )
    if not phone_match:
        # Also accept a standalone phone number, but avoid capturing dates/areas in prose.
        phone_match = re.fullmatch(r"\s*(\+?\d[\d()\s-]{7,18}\d)\s*", text)
    if phone_match:
        phone_digits = re.sub(r"\D", "", phone_match.group(1))
        if 7 <= len(phone_digits) <= 15:
            raw_phone = phone_match.group(1).strip()
            data["customer_phone"] = ("+" if raw_phone.startswith("+") else "") + phone_digits
    elif re.search(r"(?:этот|мой|текущий)\s+(?:номер|номер\s+WhatsApp)|по\s+этому\s+номеру", value):
        # Explicit consent to use the current WhatsApp number is resolved by the webhook.
        data["use_whatsapp_phone"] = True

    # Capture explicit location/date details from the customer's messages.
    address_match = re.search(r"(?:адрес(?:\s+объекта)?|находит(?:ся|ся\s+по\s+адресу)|по\s+адресу)\s*[:—-]?\s*([^\n]{5,180})", text, re.I)
    if address_match:
        data["address"] = address_match.group(1).strip(" .,-")
    elif re.search(r"\b(астан\w*|нур[- ]?султан|жк\b|ул\.?\s|улиц\w*|проспект\w*|пр-т\b|мкр\.?\s|микрорайон\w*|дом\s*\d|д\.\s*\d|корпус\s*\d|подъезд\w*)", text, re.I):
        data["address"] = text.strip(" .,-")[:180]
    date_match = re.search(r"\b(\d{1,2}[./-]\d{1,2}[./-]\d{2,4}|\d{4}-\d{2}-\d{2})\b", value)
    if date_match:
        raw_date = date_match.group(1)
        try:
            parsed = datetime.strptime(raw_date, "%Y-%m-%d") if "-" in raw_date and len(raw_date) == 10 and raw_date[4] == "-" else datetime.strptime(raw_date.replace("/", ".").replace("-", "."), "%d.%m.%Y" if len(raw_date.split(".")[-1]) == 4 else "%d.%m.%y")
            data["preferred_date"] = parsed.strftime("%Y-%m-%d")
        except ValueError:
            pass
    elif re.search(r"\bсегодня\b", value):
        data["preferred_date"] = datetime.now().strftime("%Y-%m-%d")
    elif re.search(r"\bзавтра\b", value):
        data["preferred_date"] = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
    time_match = re.search(r"\b(?:в|к|на)\s*([01]?\d|2[0-3])(?:[:.]([0-5]\d))?\s*(утра|дня|вечера)?\b|\b([01]?\d|2[0-3])[:.]([0-5]\d)\b", value)
    if time_match:
        hour = int(time_match.group(1) or time_match.group(4))
        minute = time_match.group(2) or time_match.group(5) or "00"
        period = time_match.group(3)
        if period == "вечера" and hour < 12:
            hour += 12
        elif period == "дня" and hour < 12:
            hour += 12
        elif period == "утра" and hour == 12:
            hour = 0
        data["preferred_time"] = f"{hour:02d}:{minute}"

    extras = data.setdefault("extras", [])
    for key, pattern in {
        "windows": r"(мойк\w*\s+окон|окн\w*)",
        "oven": r"духовк\w*",
        "fridge": r"холодильник\w*",
    }.items():
        if re.search(pattern, value) and key not in extras:
            extras.append(key)
    return data





def extract_contextual_answer(text: str, data: dict, previous_question: str) -> dict:
    """Interpret short replies using the assistant's immediately preceding question."""
    answer = text.strip()
    q = previous_question.lower().replace("ё", "е")
    value = answer.lower().replace("ё", "е").strip(" .,!?:;")
    # Accept "50", "50 метров" or "50 м" as square metres only
    # when the immediately preceding assistant message asked for the object's area.
    number = re.fullmatch(
        r"(\d+(?:[,.]\d+)?)\s*(?:м2|м²|м\s*\.?|кв\.?\s*м(?:етр(?:а|ов)?)?|квадратн\w*\s*метр\w*|метр(?:а|ов)?)?",
        value,
        re.I,
    )
    if re.search(r"площад\w*|сколько\s*(?:квадрат|метр|м²)", q) and number:
        area = float(number.group(1).replace(",", "."))
        if 5 <= area <= 100000:
            data["area_sqm"] = area
    elif re.search(r"комнат", q) and re.fullmatch(r"\d+", value):
        data["rooms"] = int(value)
    elif re.search(r"сануз|ванн", q) and re.fullmatch(r"\d+", value):
        data["bathrooms"] = int(value)
    elif re.search(r"тип\s*(?:объект|помещен)|квартир\w*|дом\w*|офис\w*|бизнес[- ]?центр|завод|производств|торгов\w*|жк", q):
        if re.search(r"квартир|апартамент", value): data["property_type"] = "квартира"
        elif re.search(r"дом|коттедж", value): data["property_type"] = "дом"
        elif re.search(r"бизнес[- ]?центр|бц", value): data["property_type"] = "бизнес-центр"
        elif re.search(r"завод|производств", value): data["property_type"] = "завод/производство"
        elif re.search(r"торгов|магазин", value): data["property_type"] = "торговое помещение"
        elif re.search(r"жк|жилой комплекс", value): data["property_type"] = "жилой комплекс / общие зоны"
        elif re.search(r"коммерческ", value): data["property_type"] = "коммерческое помещение"
        elif re.search(r"офис", value): data["property_type"] = "офис"
    elif re.search(r"тип уборк|какая уборк|вид уборк", q):
        if re.search(r"после строительств|послестроительн", value):
            data["cleaning_type"], data["cleaning_type_label"] = "post_construction", "уборка после строительства"
        elif re.search(r"после ремонт|послеремонт", value):
            data["cleaning_type"], data["cleaning_type_label"] = "post_renovation", "уборка после ремонта"
        elif re.search(r"генерал", value):
            property_type = str(data.get("property_type", "")).lower()
            if property_type == "офис":
                data["cleaning_type"], data["cleaning_type_label"] = "office_cleaning", "уборка офисов"
            elif property_type == "бизнес-центр":
                data["cleaning_type"], data["cleaning_type_label"] = "business_center_cleaning", "уборка бизнес-центров"
            elif property_type == "завод/производство":
                data["cleaning_type"], data["cleaning_type_label"] = "factory_cleaning", "уборка заводов и производств"
            elif property_type == "торговое помещение":
                data["cleaning_type"], data["cleaning_type_label"] = "retail_cleaning", "уборка торговых помещений"
            else:
                data["cleaning_type"], data["cleaning_type_label"] = "general", "генеральная уборка"
        elif re.search(r"влажн|мойк", value):
            data["cleaning_type"], data["cleaning_type_label"] = "wet", "влажная уборка"
        elif re.search(r"поддерж|регуляр|обыч", value):
            data["cleaning_type"], data["cleaning_type_label"] = "maintenance", "поддерживающая уборка"
    elif re.search(r"адрес|где находится|по какому адресу", q) and len(answer) >= 3:
        data["address"] = answer[:180].strip(" .,-")
    elif re.search(r"дат|когда планиру|на какой день", q):
        extract_application_data(answer, data)
        month_date = re.search(r"\b(\d{1,2})\s+(января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)\b", value)
        if month_date:
            months = {"января":1,"февраля":2,"марта":3,"апреля":4,"мая":5,"июня":6,"июля":7,"августа":8,"сентября":9,"октября":10,"ноября":11,"декабря":12}
            year = datetime.now().year
            try:
                parsed = datetime(year, months[month_date.group(2)], int(month_date.group(1)))
                if parsed.date() < datetime.now().date(): parsed = parsed.replace(year=year + 1)
                data["preferred_date"] = parsed.strftime("%Y-%m-%d")
            except ValueError:
                pass
    elif re.search(r"врем|во сколько|к какому часу", q):
        extract_application_data(answer, data)
    elif re.search(r"телефон|номер для связи|whatsapp", q):
        extract_application_data(answer, data)
        if re.fullmatch(r"(?:да|этот номер|можно этот|подходит)", value):
            data["use_whatsapp_phone"] = True
    return data


def guard_repeated_intake_question(reply: str, details: dict) -> str:
    """Remove only an actual question that asks for a field already collected."""
    fields = [
        (r"площад\w*|сколько\s*(?:квадрат|метр|м²)", "area_sqm", "Подскажите площадь объекта в м²."),
        (r"тип\s*(?:объект|помещен)|какой\s+(?:у\s+вас\s+)?объект|квартир\w*|дом\w*|офис\w*|бизнес[- ]?центр|завод\w*|производств\w*|торгов\w*", "property_type", "Какой это объект: квартира, дом или офис?"),
        (r"тип уборк|какая\s+(?:именно\s+)?уборк|вид уборк|генеральн\w*|поддерживающ\w*|после\s+(?:ремонт|строительств)", "cleaning_type", "Какой тип уборки нужен: генеральная, поддерживающая или после ремонта?"),
        (r"комнат", "rooms", "Сколько комнат в объекте?"),
        (r"сануз|ванн", "bathrooms", "Сколько санузлов?"),
        (r"адрес|где находится|по какому адресу", "address", "Уточните адрес объекта."),
        (r"дат|когда планиру|на какой день", "preferred_date", "На какую дату планируете уборку?"),
        (r"врем|во сколько|к какому часу", "preferred_time", "На какое время планируете уборку?"),
        (r"телефон|номер для связи|whatsapp", "customer_phone", "Оставьте контактный номер или подтвердите номер WhatsApp."),
    ]
    parts = re.split(r"(?<=[.!?])\s+", reply.strip())
    removed_fields = set()
    kept = []
    for part in parts:
        normalized = part.lower().replace("ё", "е")
        is_question = "?" in part or re.search(r"\b(?:подскажите|уточните|назовите|оставьте|сколько|какой|какая|какое|когда|где)\b", normalized)
        matched = next(
            (field for pattern, field, _ in fields
             if is_question and re.search(pattern, normalized)
             and details.get(field) not in (None, "", [])),
            None,
        )
        if matched:
            removed_fields.add(matched)
        elif part:
            kept.append(part)
    if not removed_fields:
        return reply
    cleaned = " ".join(kept).strip()
    next_question = next(
        (question for _, field, question in fields
         if details.get(field) in (None, "", []) and field not in removed_fields),
        None,
    )
    if next_question and not cleaned.endswith("?"):
        cleaned = (cleaned + " " + next_question).strip()
    return cleaned or next_question or "Спасибо, эту информацию уже записал. Продолжим оформление."

def sync_whatsapp_order(session_id: str, chat_id: str, customer_name: str | None = None):
    """Create one CRM order after the customer confirms the completed summary."""
    order = next(
        (item for item in crm_resources["orders"] if item.get("whatsapp_session_id") == session_id),
        None,
    )
    if order is not None:
        return order

    history = sessions.get(session_id, [])
    customer_messages = [item for item in history if item.get("role") == "user"]
    last_customer_text = str(customer_messages[-1].get("text", "")).strip() if customer_messages else ""
    last_customer_index = max(
        (i for i, item in enumerate(history) if item.get("role") == "user"),
        default=-1,
    )
    previous_agent_text = next(
        (str(history[i].get("text", "")) for i in range(last_customer_index - 1, -1, -1)
         if history[i].get("role") == "assistant"),
        "",
    )
    asked_to_confirm = bool(re.search(
        r"(?:все\s+(?:верно|правильно)|подтвердите|подтверждаете|подтверждаю\s+ли|верно\s+ли|правильно\s+ли|"
        r"проверьте.{0,60}(?:данн|заказ|заявк)|подтвердите.{0,40}(?:заказ|заявк))",
        previous_agent_text.replace("ё", "е"),
        re.I | re.S,
    ))
    affirmative = bool(re.fullmatch(
        r"\s*(?:да|верно|правильно|все\s+верно|все\s+правильно|"
        r"подтверждаю|подтверждаю\s+(?:заказ|заявку)|"
        r"оформляйте|оформляйте\s+(?:заказ|заявку)|"
        r"согласен|согласна|все\s+хорошо|все\s+ок|ок|okay|yes)"
        r"(?:[,.! ]+(?:спасибо|пожалуйста))?\s*",
        last_customer_text.replace("ё", "е"),
        re.I,
    ))
    if not (asked_to_confirm and affirmative):
        return None

    details = session_data.get(session_id, {})
    whatsapp_phone = chat_id.removesuffix("@s.whatsapp.net").split("@", 1)[0]
    if details.get("use_whatsapp_phone") and not details.get("customer_phone"):
        digits = re.sub(r"\D", "", whatsapp_phone)
        details["customer_phone"] = "+" + digits if digits else whatsapp_phone

    name = (
        customer_name
        or details.get("customer_name")
        or session_meta.get(session_id, {}).get("customer_name")
        or "Клиент"
    )
    if str(name).strip().lower() in {"", "неизвестно", "unknown"}:
        name = "Клиент"

    required = {
        "тип объекта": details.get("property_type"),
        "тип уборки": details.get("cleaning_type_label") or details.get("cleaning_type"),
        "площадь": details.get("area_sqm"),
        "адрес": details.get("address"),
        "дата": details.get("preferred_date"),
        "время": details.get("preferred_time"),
        "контактный номер телефона": details.get("customer_phone"),
    }
    missing = [label for label, value in required.items() if value in (None, "", [])]
    meta = session_meta.setdefault(session_id, {})
    meta["order_missing_fields"] = missing
    if missing:
        print("WHATSAPP ORDER NOT CREATED; missing:", ", ".join(missing))
        return None
    meta.pop("order_missing_fields", None)

    date_time = f"{details['preferred_date']} {details['preferred_time']}".strip()
    order = {
        "id": f"wa-{uuid.uuid4()}",
        "status": "Новая",
        "created_at": now_iso(),
        "source": "WhatsApp",
        "whatsapp_session_id": session_id,
        "client": name,
        "phone": details["customer_phone"],
        "address": details["address"],
        "cleaning": details.get("cleaning_type_label") or details.get("cleaning_type"),
        "area": details["area_sqm"],
        "date": date_time,
        "price": None,
        "property_type": details.get("property_type", ""),
        "rooms": details.get("rooms", ""),
        "bathrooms": details.get("bathrooms", ""),
        "extras": details.get("extras", []),
        "notes": "Новая заявка. Клиент подтвердил данные в WhatsApp.",
        "next_action": "Связаться с клиентом и подтвердить выполнение.",
        "updated_at": now_iso(),
    }
    crm_resources["orders"].insert(0, order)
    return order

def calculate_estimate(data: dict, pricing: dict):
    """Calculate only when an exact property/cleaning pair has an approved rate."""
    try:
        area = float(data.get("area_sqm") or 0)
    except (TypeError, ValueError):
        return None
    if not (area > 0) or not pricing.get("configured"):
        return None
    property_type = str(data.get("property_type") or "").strip().lower()
    cleaning_type = str(data.get("cleaning_type") or "").strip().lower()
    for rule in pricing.get("rate_rules", []):
        properties = [str(x).strip().lower() for x in rule.get("property_types", [])]
        cleanings = [str(x).strip().lower() for x in rule.get("cleaning_types", [])]
        if property_type in properties and cleaning_type in cleanings:
            if area < float(rule.get("min_area_sqm", 0) or 0):
                return None
            rate = float(rule["rate_per_sqm"])
            total = round(area * rate)
            return {"area_sqm": area, "rate_per_sqm": rate, "total": total,
                    "currency": pricing.get("currency", "KZT"), "label": rule.get("label", "")}
    return None


def estimate_prompt_context(data: dict, pricing: dict) -> str:
    estimate = calculate_estimate(data, pricing)
    if estimate:
        return ("\\nПРЕДВАРИТЕЛЬНЫЙ РАСЧЁТ ПО ПОДТВЕРЖДЁННОМУ ТАРИФУ: "
                f"{estimate['area_sqm']:g} м² × {estimate['rate_per_sqm']:g} ₸/м² = "
                f"{estimate['total']:,} ₸. Покажи клиенту эту сумму как предварительную; "
                "окончательную стоимость подтверждает менеджер. Не добавляй неподтверждённые доплаты.\\n")
    return ("\\nПРЕДВАРИТЕЛЬНЫЙ РАСЧЁТ НЕВОЗМОЖЕН: для указанного сочетания типа объекта и уборки "
            "нет подтверждённого тарифа. Не называй сумму и не угадывай ставку; сообщи, что менеджер уточнит стоимость.\\n")


def load_knowledge():
    try:
        data = json.loads(KNOWLEDGE_FILE.read_text(encoding="utf-8"))
        return {"articles": data.get("articles", []), "categories": data.get("categories", [])}
    except (OSError, json.JSONDecodeError):
        return {"articles": [], "categories": ["Услуги и уборка", "Цены и оплата", "Заказы и заявки", "О компании", "Частые вопросы", "Контакты", "Другое"]}

def knowledge_context() -> str:
    data = load_knowledge()
    published = [a for a in data["articles"] if a.get("status") == "published" and a.get("title") and a.get("content")]
    if not published:
        return "\n\nБАЗА ЗНАНИЙ: опубликованных статей пока нет. Не выдумывай отсутствующие сведения."
    entries = [{"category": a.get("category", "Другое"), "title": a["title"], "content": a["content"]} for a in published]
    return "\n\nОПУБЛИКОВАННЫЕ СТАТЬИ БАЗЫ ЗНАНИЙ FORTUNA PERSONAL (используй только подходящие подтверждённые сведения):\n" + json.dumps(entries, ensure_ascii=False)

def load_pricing():
    try:
        return json.loads(PRICING_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"configured": False}


def public_pricing_for_ai(pricing: dict) -> dict:
    """Remove internal-only notes while preserving the approved public pricing matrix."""
    public = json.loads(json.dumps(pricing, ensure_ascii=False))
    public.pop("internal_notes", None)
    knowledge = public.get("business_knowledge")
    if isinstance(knowledge, dict):
        knowledge.pop("apartment_calculation_example", None)
    return public

@app.get("/", response_class=HTMLResponse)
def home():
    return (STATIC_DIR / "index.html").read_text(encoding="utf-8")

@app.get("/admin", response_class=HTMLResponse)
def admin_home():
    return (STATIC_DIR / "admin.html").read_text(encoding="utf-8")

@app.post("/api/admin/login")
def admin_login(body: LoginRequest):
    configured_password = os.getenv("ADMIN_PASSWORD")
    if not configured_password:
        raise HTTPException(status_code=503, detail="ADMIN_PASSWORD is not configured")
    if not secrets.compare_digest(body.password, configured_password):
        raise HTTPException(status_code=401, detail="Invalid password")
    timestamp = str(int(datetime.now(timezone.utc).timestamp()))
    token = f"{timestamp}.{_admin_token_signature(timestamp)}"
    return {"token": token}

@app.get("/api/admin/conversations")
def admin_conversations(authorization: str | None = Header(default=None)):
    require_admin(authorization)
    items = [admin_conversation(sid) for sid in sessions]
    items.sort(key=lambda x: x.get("updated_at") or "", reverse=True)
    return {"conversations": items}

@app.get("/api/admin/conversations/{session_id}")
def admin_conversation_detail(session_id: str, authorization: str | None = Header(default=None)):
    require_admin(authorization)
    if session_id not in sessions:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return {"conversation": admin_conversation(session_id)}

@app.post("/api/admin/conversations/{session_id}/reply")
def admin_reply(session_id: str, body: StaffReply, authorization: str | None = Header(default=None)):
    require_admin(authorization)
    if session_id not in sessions:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if not session_meta.get(session_id, {}).get("ai_paused"):
        raise HTTPException(status_code=409, detail="Перехватите диалог, чтобы отвечать вручную")
    if session_id.startswith("whatsapp:"):
        parts = session_id.split(":", 2)
        try:
            if len(parts) == 3:
                from evolution_integration import _send_evolution_text
                _send_evolution_text(parts[2], body.message, instance=parts[1])
            else:
                whatsapp_chat_id = parts[1]
                provider = os.getenv("WHATSAPP_PROVIDER", "waha").strip().lower()
                if provider == "evolution":
                    from evolution_integration import _send_evolution_text
                    _send_evolution_text(whatsapp_chat_id, body.message)
                else:
                    from waha_integration import _send_waha_text
                    _send_waha_text(whatsapp_chat_id, body.message)
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail="Не удалось отправить сообщение в WhatsApp") from exc
    entry = {"role": "assistant", "source": "staff", "text": body.message, "created_at": now_iso()}
    sessions[session_id].append(entry)
    sessions[session_id] = sessions[session_id][-40:]
    meta = session_meta.setdefault(session_id, {})
    meta["status"] = "open"
    meta["updated_at"] = now_iso()
    update_lead_analysis(session_id)
    return {"ok": True}

@app.patch("/api/admin/conversations/{session_id}/status")
def admin_update_status(session_id: str, body: StatusUpdate, authorization: str | None = Header(default=None)):
    require_admin(authorization)
    if session_id not in sessions:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if body.status not in ("new", "open", "closed"):
        raise HTTPException(status_code=400, detail="Invalid status")
    meta = session_meta.setdefault(session_id, {})
    meta["status"] = body.status
    meta["updated_at"] = now_iso()
    return {"ok": True}

@app.get("/api/admin/knowledge")
def admin_get_knowledge(authorization: str | None = Header(default=None)):
    require_admin(authorization)
    return load_knowledge()

@app.put("/api/admin/knowledge")
def admin_save_knowledge(body: KnowledgeUpdate, authorization: str | None = Header(default=None)):
    require_admin(authorization)
    if len(body.articles) > 1000:
        raise HTTPException(status_code=400, detail="Too many knowledge articles")
    clean_articles = []
    for article in body.articles:
        clean_articles.append({
            "id": str(article.get("id", ""))[:100],
            "title": str(article.get("title", ""))[:160],
            "category": str(article.get("category", "Другое"))[:80],
            "content": str(article.get("content", ""))[:20000],
            "status": "published" if article.get("status") == "published" else "draft",
            "cover_url": str(article.get("cover_url", ""))[:1000],
            "updated_at": str(article.get("updated_at", now_iso()))[:80],
        })
    categories = list(dict.fromkeys(str(x).strip()[:80] for x in body.categories if str(x).strip()))[:100]
    data = {"articles": clean_articles, "categories": categories}
    KNOWLEDGE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"ok": True, **data}

@app.get("/api/admin/pricing")
def admin_get_pricing(authorization: str | None = Header(default=None)):
    require_admin(authorization)
    return {"pricing": load_pricing()}

@app.put("/api/admin/pricing")
def admin_save_pricing(body: PricingUpdate, authorization: str | None = Header(default=None)):
    require_admin(authorization)
    PRICING_FILE.write_text(json.dumps(body.pricing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"ok": True}

@app.get("/api/chat/{session_id}/staff-messages")
def customer_staff_messages(session_id: str):
    if session_id not in sessions:
        return {"messages": []}
    return {"messages": [{
        "text": x.get("text", ""),
        "created_at": x.get("created_at"),
    } for x in sessions[session_id] if message_source(x) == "staff"]}



EVOLUTION_SLOTS = [
    {"slot": "owner", "name": "Владелец", "role": "Владелец", "env": "EVOLUTION_INSTANCE"},
    {"slot": "manager1", "name": "Айгерим", "role": "Менеджер", "env": "EVOLUTION_MANAGER_1_INSTANCE"},
    {"slot": "manager2", "name": "Менеджер 2", "role": "Менеджер", "env": "EVOLUTION_MANAGER_2_INSTANCE"},
    {"slot": "manager3", "name": "Менеджер 3", "role": "Менеджер", "env": "EVOLUTION_MANAGER_3_INSTANCE"},
    {"slot": "manager4", "name": "Менеджер 4", "role": "Менеджер", "env": "EVOLUTION_MANAGER_4_INSTANCE"},
]

def _evolution_config():
    base = os.getenv("EVOLUTION_BASE_URL", "").rstrip("/")
    instance_key = os.getenv("EVOLUTION_API_KEY", "").strip()
    global_key = os.getenv("EVOLUTION_GLOBAL_API_KEY", "").strip()
    if not base:
        raise HTTPException(status_code=503, detail="Не задан EVOLUTION_BASE_URL в Render.")
    if not global_key and not instance_key:
        raise HTTPException(
            status_code=503,
            detail="Не задан ни EVOLUTION_GLOBAL_API_KEY, ни EVOLUTION_API_KEY в Render."
        )
    # The global key from Evolution's AUTHENTICATION_API_KEY can access all
    # instances. Prefer it consistently for state, QR and instance creation.
    return base, global_key or instance_key

def _evolution_slot(slot: str):
    item = next((x for x in EVOLUTION_SLOTS if x["slot"] == slot), None)
    if not item:
        raise HTTPException(status_code=404, detail="Unknown WhatsApp connection")
    instance = os.getenv(item["env"], "") or (os.getenv("EVOLUTION_INSTANCE", "") if slot == "owner" else f"fortuna_{slot}")
    if not instance:
        raise HTTPException(status_code=503, detail="Owner Evolution instance is not configured")
    return item, instance

def _evolution_request(method: str, path: str, payload: dict | None = None, global_auth: bool = False):
    base, key = _evolution_config()
    global_key = os.getenv("EVOLUTION_GLOBAL_API_KEY", "").strip()
    if global_key and key == global_key:
        auth_variable = "EVOLUTION_GLOBAL_API_KEY"
        auth_kind = "global"
    else:
        auth_variable = "EVOLUTION_API_KEY"
        auth_kind = "instance"

    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    request = Request(
        f"{base}{path}", data=data,
        headers={"apikey": key, "Accept": "application/json", "Content-Type": "application/json"},
        method=method,
    )
    try:
        with urlopen(request, timeout=25) as response:
            raw = response.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except HTTPError as exc:
        raw_detail = exc.read().decode("utf-8", "replace")[:700]
        if exc.code == 404:
            return {"_not_found": True}

        # Never include API keys or webhook secrets in diagnostics.
        safe_detail = raw_detail.replace(key, "[СКРЫТО]") if key else raw_detail
        if exc.code in (401, 403):
            if global_auth and not global_key:
                cause = (
                    "Отклонён ключ авторизации: для создания подключения сейчас используется "
                    "EVOLUTION_API_KEY, потому что EVOLUTION_GLOBAL_API_KEY не задан. "
                    "Нужно добавить в Render EVOLUTION_GLOBAL_API_KEY со значением "
                    "AUTHENTICATION_API_KEY из Railway Evolution API."
                )
            elif global_auth:
                cause = (
                    "Evolution API отклонил EVOLUTION_GLOBAL_API_KEY. Проверьте, что в Render "
                    "скопирован актуальный AUTHENTICATION_API_KEY именно из того Railway-сервиса, "
                    "на который указывает EVOLUTION_BASE_URL."
                )
            else:
                cause = (
                    "Evolution API отклонил EVOLUTION_API_KEY при запросе состояния/QR. "
                    "Проверьте, что ключ в Render соответствует ключу доступа этого Evolution API."
                )
            detail = (
                f"Причина: {cause} Этап: {method} {path}. "
                f"Тип авторизации: {auth_kind}. Переменная: {auth_variable}. "
                f"HTTP {exc.code}; ответ Evolution: {safe_detail}"
            )
        else:
            detail = f"Этап: {method} {path}. HTTP {exc.code}; ответ Evolution: {safe_detail}"
        raise HTTPException(status_code=502, detail=detail) from exc
    except (URLError, TimeoutError) as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Не удалось соединиться с Evolution API. Этап: {method} {path}. "
                   f"Проверьте EVOLUTION_BASE_URL и доступность Railway-сервиса. "
                   f"Техническая причина: {type(exc).__name__}: {exc}",
        ) from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Evolution API вернул некорректный ответ. Этап: {method} {path}. "
                   f"Техническая причина: {type(exc).__name__}",
        ) from exc

def _evolution_connection(slot: str, create: bool = False):
    item, instance = _evolution_slot(slot)
    state_payload = _evolution_request("GET", f"/instance/connectionState/{instance}")
    connection = state_payload.get("instance", {}) if isinstance(state_payload, dict) else {}
    state = connection.get("state") if isinstance(connection, dict) else None
    if state in (None, "", "unknown") and create and slot != "owner":
        webhook_url = os.getenv("PUBLIC_APP_URL", "https://fortuna-ai-agent.onrender.com").rstrip("/") + "/api/webhooks/evolution"
        secret = os.getenv("EVOLUTION_WEBHOOK_SECRET", "")
        if secret:
            webhook_url += "?secret=" + secret
        create_payload = {
            "instanceName": instance,
            "integration": "WHATSAPP-BAILEYS",
            "qrcode": True,
            "groupsIgnore": True,
            "webhook": {"url": webhook_url, "byEvents": False, "base64": False, "events": ["MESSAGES_UPSERT", "CONNECTION_UPDATE"]}
        }
        _evolution_request("POST", "/instance/create", create_payload, global_auth=True)
        state_payload = _evolution_request("GET", f"/instance/connectionState/{instance}")
        connection = state_payload.get("instance", {}) if isinstance(state_payload, dict) else {}
        state = connection.get("state", "unknown") if isinstance(connection, dict) else "unknown"
    if state in (None, "", "unknown") and slot == "owner":
        raise HTTPException(status_code=404, detail="Не найдена существующая сессия владельца")
    state = state or "unknown"
    return item, instance, state

@app.get("/api/admin/evolution/connections")
def admin_evolution_connections(authorization: str | None = Header(default=None)):
    require_admin(authorization)
    # Read profile identity from Evolution; never expose instance tokens to the browser.
    profiles = {}
    try:
        payload = _evolution_request("GET", "/instance/fetchInstances")
        rows = payload if isinstance(payload, list) else payload.get("instances", []) if isinstance(payload, dict) else []
        for row in rows:
            if not isinstance(row, dict):
                continue
            nested_profile = row.get("instance") if isinstance(row.get("instance"), dict) else {}
            # Evolution deployments differ: some return identity fields at the
            # top level, others nest them under "instance". Preserve both.
            profile = {**row, **nested_profile}
            instance_name = profile.get("instanceName") or profile.get("name")
            if instance_name:
                profiles[str(instance_name)] = profile
    except HTTPException as exc:
        print("EVOLUTION PROFILE LOOKUP ERROR:", exc.detail)
    result = []
    for definition in EVOLUTION_SLOTS:
        slot = definition["slot"]
        try:
            item, instance, state = _evolution_connection(slot, create=False)
            connected = state == "open"
            profile = profiles.get(instance, {})
            raw_phone = profile.get("owner") or profile.get("ownerJid") or profile.get("number") or ""
            phone = str(raw_phone).split("@", 1)[0].split(":", 1)[0].strip()
            if phone and not phone.startswith("+"):
                phone = "+" + phone
            profile_name = str(
                profile.get("profileName")
                or profile.get("pushName")
                or profile.get("displayName")
                or profile.get("verifiedName")
                or ""
            ).strip()
            if connected:
                staff = next((x for x in crm_resources["team"] if x.get("whatsapp_instance") == instance), None)
                if staff is None:
                    staff = {"id": f"whatsapp-{slot}", "name": item["name"], "role": item["role"],
                             "phone": phone, "group": "Администрация" if slot == "owner" else "Менеджеры",
                             "status": "Активен", "source": "evolution_whatsapp", "whatsapp_instance": instance}
                    crm_resources["team"].append(staff)
                if slot == "manager1":
                    staff["name"] = "Айгерим"
                staff["phone"] = phone or staff.get("phone", "")
                staff["whatsapp_profile_name"] = profile_name or staff.get("whatsapp_profile_name", "")
                staff["status"] = "Активен"
            # The integration card should show the assigned employee name,
            # not the generic WhatsApp business profile label.
            display_profile_name = "Айгерим" if slot == "manager1" else (profile_name or None)
            result.append({"slot": slot, "name": item["name"], "employee_name": item["name"],
                           "profile_name": display_profile_name, "phone": phone or None,
                           "instance": instance, "state": state, "connected": connected})
        except HTTPException as exc:
            result.append({"slot": slot, "name": definition["name"], "employee_name": definition["name"],
                           "instance": None, "state": "not_created" if slot != "owner" else "not_configured",
                           "connected": False, "error": exc.detail})
    return {"connections": result}

@app.post("/api/admin/evolution/{slot}/qr")
def admin_evolution_slot_qr(slot: str, authorization: str | None = Header(default=None)):
    require_admin(authorization)
    item, instance, state = _evolution_connection(slot, create=True)
    if state == "open":
        return {"connected": True, "name": item["name"]}
    payload = _evolution_request("GET", f"/instance/connect/{instance}")
    qr = payload.get("base64") or payload.get("qr") or payload.get("qrcode")
    if isinstance(qr, dict):
        qr = qr.get("base64") or qr.get("code")
    if isinstance(qr, str) and qr.startswith("data:image/"):
        image_data = qr
    elif isinstance(qr, str) and qr:
        image_data = "data:image/png;base64," + qr
    else:
        raise HTTPException(status_code=409, detail="QR пока недоступен. Обновите через несколько секунд.")
    return {"image": image_data, "connected": False, "name": item["name"]}

@app.get("/api/admin/evolution/status")
def admin_evolution_status(authorization: str | None = Header(default=None)):
    require_admin(authorization)
    item, instance, state = _evolution_connection("owner", create=False)
    return {"connected": state == "open", "state": state, "employee_name": item["name"]}

@app.get("/api/admin/evolution/qr")
def admin_evolution_qr(authorization: str | None = Header(default=None)):
    return admin_evolution_slot_qr("owner", authorization)

@app.get("/api/admin/resources/{resource}")
def admin_get_resource(resource: str, authorization: str | None = Header(default=None)):
    require_admin(authorization)
    if resource not in crm_resources:
        raise HTTPException(status_code=404, detail="Unknown CRM resource")
    return {"items": crm_resources[resource]}

@app.put("/api/admin/resources/{resource}")
def admin_save_resource(resource: str, body: dict, authorization: str | None = Header(default=None)):
    require_admin(authorization)
    if resource not in crm_resources:
        raise HTTPException(status_code=404, detail="Unknown CRM resource")
    items = body.get("items")
    if not isinstance(items, list):
        raise HTTPException(status_code=400, detail="items must be a list")
    crm_resources[resource] = items[:1000]
    return {"ok": True, "count": len(crm_resources[resource])}

@app.post("/api/admin/conversations/{session_id}/qualification/analyze")
def admin_analyze_qualification(session_id: str, authorization: str | None = Header(default=None)):
    require_admin(authorization)
    if session_id not in sessions:
        raise HTTPException(status_code=404, detail="Conversation not found")
    analysis = update_lead_analysis(session_id)
    return {"ok": True, "lead_analysis": analysis}


@app.patch("/api/admin/conversations/{session_id}/qualification")
def admin_update_qualification(session_id: str, body: dict, authorization: str | None = Header(default=None)):
    require_admin(authorization)
    if session_id not in sessions:
        raise HTTPException(status_code=404, detail="Conversation not found")
    lead_status = body.get("lead_status")
    allowed = {"hot", "warm", "cold", "in_progress", "follow_up"}
    if lead_status not in allowed:
        raise HTTPException(status_code=400, detail="Invalid lead qualification")
    meta = session_meta.setdefault(session_id, {})
    meta["lead_status"] = lead_status
    analysis = meta.get("lead_analysis", {})
    analysis["status"] = lead_status
    analysis["reason"] = "Статус вручную изменён менеджером"
    meta["lead_analysis"] = analysis
    meta["lead_reason"] = analysis["reason"]
    meta["updated_at"] = now_iso()
    return {"ok": True, "lead_status": lead_status}


@app.patch("/api/admin/conversations/{session_id}/ai")
def admin_toggle_ai(session_id: str, body: dict, authorization: str | None = Header(default=None)):
    require_admin(authorization)
    if session_id not in sessions:
        raise HTTPException(status_code=404, detail="Conversation not found")
    paused = body.get("paused")
    if not isinstance(paused, bool):
        raise HTTPException(status_code=400, detail="paused must be boolean")
    session_meta.setdefault(session_id, {})["ai_paused"] = paused
    session_meta[session_id]["updated_at"] = now_iso()
    return {"ok": True, "paused": paused}


@app.post("/api/admin/demo/seed")
def admin_seed_demo(authorization: str | None = Header(default=None)):
    require_admin(authorization)
    now = datetime.now(timezone.utc)
    demos = [
        ("demo-anna-001", "Анна Смирнова", "Здравствуйте! Сколько будет стоить генеральная уборка квартиры 85 м²?", [
            ("customer", "Здравствуйте! Сколько будет стоить генеральная уборка квартиры 85 м²?", 48),
            ("agent", "Здравствуйте! Для квартиры 85 м² могу предварительно рассчитать демонстрационную стоимость. Подскажите, пожалуйста, сколько комнат?", 46),
            ("customer", "Три комнаты и два санузла.", 42),
            ("agent", "Спасибо, записал: 85 м², 3 комнаты и 2 санузла. Есть ли дополнительные пожелания, например мытьё окон?", 39),
        ], "new", False),
        ("demo-dmitry-002", "Дмитрий Волков", "Нужна уборка после ремонта, объект 120 м².", [
            ("customer", "Добрый день. Нужна уборка после ремонта, объект 120 м².", 180),
            ("agent", "Добрый день! Подскажите, это квартира, частный дом или офис?", 176),
            ("customer", "Квартира в районе Есиль, 120 квадратов.", 170),
            ("agent", "Понял. Уточните, пожалуйста, сколько санузлов в квартире?", 165),
            ("customer", "Два. И нужно помыть окна.", 158),
        ], "open", False),
        ("demo-maria-003", "Мария Ким", "Можно связаться с менеджером? Есть вопрос по составу уборки.", [
            ("customer", "Здравствуйте. Можно связаться с менеджером? Есть вопрос по составу уборки.", 300),
            ("agent", "Конечно. Передам диалог менеджеру, чтобы он уточнил детали и помог вам.", 296),
            ("customer", "Мне важно, чтобы отдельно очистили кухонную технику.", 290),
        ], "open", True),
        ("demo-alex-004", "Александр Петров", "Спасибо, уборка прошла отлично!", [
            ("customer", "Здравствуйте! Хотел бы заказать поддерживающую уборку дома 160 м².", 900),
            ("agent", "Подскажите, пожалуйста, на какую дату планируете уборку?", 895),
            ("customer", "Пока просто узнаю стоимость.", 890),
            ("staff", "Александр, здравствуйте! Можем уточнить детали и предложить подходящий вариант. Это двухэтажный дом?", 870),
            ("customer", "Спасибо, уборка прошла отлично!", 820),
        ], "closed", True),
        ("demo-elena-005", "Елена Ахметова", "У вас есть свободное время на этой неделе?", [
            ("customer", "Добрый день! У вас есть свободное время на этой неделе?", 65),
            ("agent", "Добрый день! Подскажите, пожалуйста, какой тип уборки вам нужен?", 62),
            ("customer", "Обычная поддерживающая уборка двухкомнатной квартиры.", 57),
        ], "new", False),
    ]
    seeded = 0
    for sid, name, last_message, messages, status, paused in demos:
        if sid in sessions:
            continue
        history = []
        for source, message, minutes_ago in messages:
            role = "user" if source == "customer" else "assistant"
            history.append({"role": role, "source": source, "text": message,
                            "created_at": (now - __import__("datetime").timedelta(minutes=minutes_ago)).isoformat()})
        sessions[sid] = history
        session_meta[sid] = {"customer_name": name, "status": status, "ai_paused": paused,
                             "updated_at": history[-1]["created_at"], "demo": True}
        session_data[sid] = {"property_type": "квартира"}
        seeded += 1
    return {"ok": True, "created": seeded, "total": len(demos)}

@app.post("/api/admin/conversations/{session_id}/simulate")
def admin_simulate_customer(session_id: str, body: StaffReply, authorization: str | None = Header(default=None)):
    require_admin(authorization)
    if session_id not in sessions:
        raise HTTPException(status_code=404, detail="Conversation not found")
    now = now_iso()
    sessions[session_id].append({"role": "user", "source": "customer", "text": body.message, "created_at": now})
    meta = session_meta[session_id]
    meta["updated_at"] = now
    reply = None
    if not meta.get("ai_paused"):
        if client:
            details = session_data.setdefault(session_id, {})
            for previous in sessions[session_id][:-1]:
                if previous.get("role") == "user":
                    extract_application_data(previous.get("text", ""), details)
            extract_application_data(body.message, details)
            pricing = public_pricing_for_ai(load_pricing())
            catalog_context = (
                "\nКАТАЛОГ УСЛУГ И СОСТАВ РАБОТ (используй как источник информации):\n"
                + json.dumps(pricing.get("services_catalog", []), ensure_ascii=False)
            )
            pricing_context = (
                "\nБАЗА ЗНАНИЙ FORTUNA PERSONAL (только публичные сведения и опубликованные тарифы):\n"
                + json.dumps(pricing, ensure_ascii=False)
            )
            estimate_context = estimate_prompt_context(details, load_pricing())
            transcript = []
            for item in sessions[session_id][:-1][-16:]:
                role = "Клиент" if item.get("role") == "user" else "Ты"
                transcript.append(f"{role}: {item.get('text', '')}")
            prompt = (
                SYSTEM_PROMPT
                + knowledge_context()
                + catalog_context
                + pricing_context
                + "\nСОХРАНЁННЫЕ ДАННЫЕ ЗАЯВКИ:\n"
                + json.dumps(details, ensure_ascii=False)
                + estimate_context
                + "\n\nИстория диалога:\n"
                + "\n".join(transcript)
                + f"\nКлиент: {body.message}"
                + "\n\nОтветь на последнее сообщение по существу. Используй каталог услуг для объяснения состава уборки, а базу знаний — для условий и стоимости. Не выдумывай отсутствующие условия. Не спрашивай повторно уже известные данные."
            )
            try:
                response = client.models.generate_content(model=MODEL_NAME, contents=prompt)
                reply = (response.text or "").strip() or "Не получилось подготовить ответ. Повторите, пожалуйста, сообщение."
                if len(sessions[session_id]) > 1:
                    reply = remove_repeated_greeting(reply)
            except Exception as exc:
                print("GEMINI DEMO ERROR:", repr(exc))
                reply = "Сейчас не удалось получить ответ от консультанта. Попробуйте ещё раз."
        else:
            reply = "Gemini пока не подключён. Добавьте GEMINI_API_KEY в переменные окружения."
        sessions[session_id].append({"role": "assistant", "source": "agent", "text": reply, "created_at": now_iso()})
        meta["status"] = "open"
        meta["updated_at"] = now_iso()
    sessions[session_id] = sessions[session_id][-40:]
    update_lead_analysis(session_id)
    return {"ok": True, "ai_replied": bool(reply), "reply": reply}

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
    details = session_data.setdefault(session_id, {})
    meta = session_meta.setdefault(session_id, {"customer_name": "Клиент", "status": "new"})
    meta["updated_at"] = now_iso()
    # If the customer answers yes to the explicit question about using their WhatsApp number,
    # treat that as consent to use the current chat number as the order contact.
    previous_agent_text = next((str(item.get("text", "")) for item in reversed(history) if item.get("role") == "assistant"), "")
    affirmative_phone_consent = bool(re.fullmatch(r"\s*(?:да|да,? можно|подходит|подойдёт|подойдет|этот номер|можно этот)\s*[.!]*\s*", body.message, re.I))
    if affirmative_phone_consent and re.search(r"(?:номер WhatsApp|этот номер).{0,100}(?:связ|подход|удоб)", previous_agent_text, re.I | re.S):
        details["use_whatsapp_phone"] = True
    previous_agent_text = next((str(item.get("text", "")) for item in reversed(history) if item.get("role") == "assistant"), "")
    for previous in history:
        if previous.get("role") == "user":
            extract_application_data(previous.get("text", ""), details)
    extract_contextual_answer(body.message, details, previous_agent_text)
    extract_application_data(body.message, details)

    # Do not restart the intake after a confirmed booking already exists.
    existing_order = next(
        (item for item in crm_resources["orders"] if item.get("whatsapp_session_id") == session_id),
        None,
    )
    if existing_order is not None:
        history.append({"role": "user", "source": "customer", "text": body.message, "created_at": now_iso()})
        reply = "Ваша заявка уже принята и отображается в системе как новая. Если нужно изменить детали, напишите, что именно исправить."
        history.append({"role": "assistant", "source": "agent", "text": reply, "created_at": now_iso()})
        sessions[session_id] = history[-24:]
        meta["updated_at"] = now_iso()
        update_lead_analysis(session_id)
        return ChatResponse(reply=reply, session_id=session_id)
    

    if meta.get("ai_paused"):
        history.append({"role": "user", "source": "customer", "text": body.message, "created_at": now_iso()})
        sessions[session_id] = history[-24:]
        meta["updated_at"] = now_iso()
        update_lead_analysis(session_id)
        return ChatResponse(reply="", session_id=session_id)

    if not client:
        return ChatResponse(
            reply="Gemini пока не подключён. Добавьте GEMINI_API_KEY в переменные окружения.",
            session_id=session_id,
        )

    pricing = public_pricing_for_ai(load_pricing())
    pricing_context = (
        "\nБАЗА ЗНАНИЙ FORTUNA PERSONAL (только публичные сведения и опубликованные тарифы):\n"
        + json.dumps(pricing, ensure_ascii=False)
        + "\nКАТАЛОГ УСЛУГ И СОСТАВ РАБОТ (источник описания услуг):\n"
        + json.dumps(pricing.get("services_catalog", []), ensure_ascii=False)
    )
    saved_details = json.dumps(details, ensure_ascii=False)
    estimate_context = estimate_prompt_context(details, load_pricing())

    transcript = []
    for item in history[-16:]:
        role = "Клиент" if item["role"] == "user" else "Ты"
        transcript.append(f"{role}: {item['text']}")
    transcript.append(f"Клиент: {body.message}")

    prompt = (
        SYSTEM_PROMPT
        + knowledge_context()
        + pricing_context
        + "\nСОХРАНЁННЫЕ ДАННЫЕ ЗАЯВКИ (не спрашивай повторно заполненные поля):\n"
        + saved_details
        + "\nЖЁСТКОЕ ПРАВИЛО ДИАЛОГА: сначала проверь сохранённые данные и историю. Если клиент уже ответил на вопрос, поле заполнено, даже если ответ короткий (например, «85», «3», «завтра»). Никогда не задавай этот вопрос повторно ни в этой, ни в другой формулировке. Не возвращайся к ранее закрытым пунктам. Задавай максимум один вопрос — только о следующем ещё неизвестном поле. Если клиент задал информационный вопрос, сначала ответь на него, не повторяя сбор данных.\n"
        + estimate_context
        + "\n\nИстория диалога:\n"
        + "\n".join(transcript)
        + "\n\nОтветь на последнее сообщение клиента по существу. Если доступен предварительный расчёт из контекста, сообщи его с пометкой «предварительно». Не задавай вопросы о данных, которые уже есть в сохранённом блоке."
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
            reply = remove_repeated_greeting(reply)
        reply = guard_repeated_intake_question(reply, details)

        history.append({"role": "user", "source": "customer", "text": body.message, "created_at": now_iso()})
        history.append({"role": "assistant", "source": "agent", "text": reply, "created_at": now_iso()})
        meta["updated_at"] = now_iso()
        sessions[session_id] = history[-24:]
        update_lead_analysis(session_id)
        return ChatResponse(reply=reply, session_id=session_id)
    except Exception as exc:
        print("GEMINI ERROR:", repr(exc))
        return ChatResponse(
            reply="Сейчас не удалось получить ответ. Попробуйте ещё раз через минуту.",
            session_id=session_id,
        )

from waha_integration import router as waha_router
from evolution_integration import router as evolution_router
app.include_router(waha_router)
app.include_router(evolution_router)
