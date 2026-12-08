import os
import json
import logging
import asyncio
from datetime import datetime, timezone, timedelta
import pytz
TZ = pytz.timezone("Asia/Almaty")

def now_local():
    return datetime.now(TZ)
from dotenv import load_dotenv
from anthropic import Anthropic
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram import InlineQueryResultArticle, InputTextMessageContent
from telegram.ext import Application, MessageHandler, CommandHandler, InlineQueryHandler, CallbackQueryHandler, filters, ContextTypes

import re
import html
import threading
import time
import requests
import redis
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

load_dotenv()

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(message)s",
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# Модели 5.5 (как в VELA с 08.10.2026). У Haiku 5.5 и Sonnet 5.5 размышления включены
# по умолчанию, а вся обработка ответов здесь рассчитана на ответ без них; Sonnet 5.5
# режим «disabled» не принимает (400) и выключает размышления режимом between_tools.
# Правка в одной точке отправки, чтобы не пропустить ни одного вызова.
MODEL_MAIN = "claude-sonnet-5-5"
MODEL_FAST = "claude-haiku-5-5"
_THINKING_OFF = {
    "claude-haiku-5": {"type": "disabled"},
    "claude-sonnet-5": {"type": "between_tools"},
}


def _install_model_compat():
    from anthropic.resources.messages import Messages
    if getattr(Messages.create, "_tg_compat", False):
        return
    _orig = Messages.create

    def create(self, *args, **kwargs):
        model = str(kwargs.get("model") or "")
        off = next((v for k, v in _THINKING_OFF.items() if model.startswith(k)), None)
        if off is not None:
            for k in ("temperature", "top_p", "top_k"):
                kwargs.pop(k, None)
            if "thinking" not in kwargs:
                extra = dict(kwargs.get("extra_body") or {})
                extra.setdefault("thinking", dict(off))
                kwargs["extra_body"] = extra
        return _orig(self, *args, **kwargs)

    create._tg_compat = True
    Messages.create = create


_install_model_compat()
anthropic = Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))

# ── Redis для хранения истории ────────────────────────────────────────────────

redis_client = None
try:
    redis_url = os.getenv("REDIS_URL")
    if redis_url:
        redis_client = redis.from_url(redis_url, decode_responses=True)
        redis_client.ping()
        logger.info("Redis подключен")
    else:
        logger.info("REDIS_URL не задан — используем память")
except Exception as e:
    logger.warning(f"Redis недоступен, используем память: {e}")
    redis_client = None

conversations: dict[int, list] = {}

def get_history(user_id: int) -> list:
    if redis_client:
        data = redis_client.get(f"conv:{user_id}")
        return json.loads(data) if data else []
    return conversations.get(user_id, [])

def set_history(user_id: int, history: list):
    if redis_client:
        redis_client.setex(f"conv:{user_id}", 60*60*24*7, json.dumps(history, ensure_ascii=False))
    else:
        conversations[user_id] = history

def clear_history(user_id: int):
    if redis_client:
        redis_client.delete(f"conv:{user_id}")
    else:
        conversations[user_id] = []

def get_reminders(user_id: int) -> list:
    if redis_client:
        data = redis_client.get(f"reminders:{user_id}")
        return json.loads(data) if data else []
    return []

def save_reminders(user_id: int, reminders: list):
    if redis_client:
        redis_client.set(f"reminders:{user_id}", json.dumps(reminders, ensure_ascii=False))


_MONTHS_RU = [
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
]


def _format_when_human(trigger_dt, now) -> str:
    """Человечный формат времени напоминания: «сегодня в 14:30», «завтра в 09:00», «28 апреля в 16:45»."""
    time_str = trigger_dt.strftime("%H:%M")
    day_diff = (trigger_dt.date() - now.date()).days
    if day_diff == 0:
        return f"сегодня в {time_str}"
    if day_diff == 1:
        return f"завтра в {time_str}"
    if day_diff == 2:
        return f"послезавтра в {time_str}"
    return f"{trigger_dt.day} {_MONTHS_RU[trigger_dt.month - 1]} в {time_str}"

# ── Блокнот ───────────────────────────────────────────────────────────────────
# Заметка это короткая запись, а не документ: 300 знаков это примерно три
# предложения. Потолок держит список читаемым (та же логика, что в VELA)
MAX_NOTE_LEN = 300
MAX_NOTES_LIST_CHARS = 3800


def get_notes(user_id: int) -> list:
    if redis_client:
        data = redis_client.get(f"notes:{user_id}")
        return json.loads(data) if data else []
    return []


def save_notes(user_id: int, notes: list):
    if redis_client:
        redis_client.set(f"notes:{user_id}", json.dumps(notes, ensure_ascii=False))


def note_add(user_id: int, text: str) -> str:
    text = (text or "").strip()
    if not text:
        return "Текст заметки пустой. Скажи, что записать."
    if len(text) > MAX_NOTE_LEN:
        return (f"Заметка длинная: {len(text)} знаков, в блокнот помещается {MAX_NOTE_LEN}. "
                "Скажи короче или разбей на несколько.")
    notes = get_notes(user_id)
    notes.append({"text": text, "created_at": datetime.now(get_user_tz(user_id)).isoformat()})
    save_notes(user_id, notes)
    return f"Записал. Заметок в блокноте: {len(notes)}."


def note_list_text(user_id: int) -> str:
    notes = get_notes(user_id)
    if not notes:
        return "Блокнот пуст."
    lines = ["Твои заметки:\n"]
    used = len(lines[0])
    shown = 0
    for i, n in enumerate(notes, 1):
        date = ""
        try:
            date = datetime.fromisoformat(n.get("created_at", "")).strftime("%d.%m")
        except Exception:
            pass
        line = f"{i}. {n['text']}" + (f" ({date})" if date else "")
        if used + len(line) > MAX_NOTES_LIST_CHARS:
            lines.append(f"\nЕще {len(notes) - shown} в блокноте. Удали лишние, чтобы увидеть все.")
            break
        lines.append(line)
        used += len(line) + 1
        shown += 1
    return "\n".join(lines)


def note_remove(user_id: int, index=None, text=None, indexes=None, texts=None, all=False) -> str:
    notes = get_notes(user_id)
    if not notes:
        return "Блокнот пуст, удалять нечего."

    if all:
        save_notes(user_id, [])
        return f"Блокнот очищен, удалено заметок: {len(notes)}."

    # Пакет: «удали 1 и 3», «выполнил про молоко и хлеб»
    if indexes or texts:
        done, missed, targets = [], [], []
        for raw in (indexes or []):
            try:
                i = int(raw)
            except (TypeError, ValueError):
                continue
            if 1 <= i <= len(notes):
                targets.append(notes[i - 1])
            else:
                missed.append(str(raw))
        for needle in (texts or []):
            found = [n for n in notes if needle.strip().lower() in n["text"].lower()]
            if found:
                targets.append(found[0])
            else:
                missed.append(needle)
        keep, seen = [], []
        for n in notes:
            if any(n is t for t in targets) and not any(n is s for s in seen):
                seen.append(n)
                done.append(n["text"])
                continue
            keep.append(n)
        save_notes(user_id, keep)
        out = []
        if done:
            out.append("Удалил из блокнота:")
            out.extend(f"{i}. {t}" for i, t in enumerate(done, 1))
        if missed:
            out.append("Не нашел: " + ", ".join(missed))
        return "\n".join(out) if out else "Не нашел таких заметок. Проверь список: /notes"

    target = None
    if index is not None:
        try:
            idx = int(index)
        except (TypeError, ValueError):
            idx = 0
        if idx < 1 or idx > len(notes):
            return "Неверный номер заметки."
        target = notes[idx - 1]
    elif text:
        needle = text.strip().lower()
        matches = [n for n in notes if needle in n["text"].lower()]
        if not matches:
            return f"Заметка «{text}» не найдена. Проверь список: /notes"
        if len(matches) > 1:
            out = ["Таких заметок несколько, скажи номер:"]
            out.extend(f"{notes.index(n) + 1}. {n['text']}" for n in matches)
            return "\n".join(out)
        target = matches[0]
    else:
        return "Укажи номер или текст заметки."

    notes = [n for n in notes if n is not target]
    save_notes(user_id, notes)
    return f"Заметка удалена: {target['text']}"


def get_price_alerts(user_id: int) -> list:
    if redis_client:
        data = redis_client.get(f"price_alerts:{user_id}")
        return json.loads(data) if data else []
    return []

def save_price_alerts(user_id: int, alerts: list):
    if redis_client:
        redis_client.set(f"price_alerts:{user_id}", json.dumps(alerts, ensure_ascii=False))

def get_agent_tasks(user_id: int) -> list:
    if redis_client:
        data = redis_client.get(f"agent_tasks:{user_id}")
        return json.loads(data) if data else []
    return []

def save_agent_tasks(user_id: int, tasks: list):
    if redis_client:
        if tasks:
            redis_client.set(f"agent_tasks:{user_id}", json.dumps(tasks, ensure_ascii=False))
        else:
            redis_client.delete(f"agent_tasks:{user_id}")

def get_digest_tokens(user_id: int) -> list:
    if redis_client:
        data = redis_client.get(f"digest_tokens:{user_id}")
        return json.loads(data) if data else []
    return []

def save_digest_tokens(user_id: int, tokens: list):
    if redis_client:
        redis_client.set(f"digest_tokens:{user_id}", json.dumps(tokens, ensure_ascii=False))

def get_user_memory(user_id: int) -> list:
    if redis_client:
        data = redis_client.get(f"memory:{user_id}")
        return json.loads(data) if data else []
    return []

def save_user_memory(user_id: int, memories: list):
    if redis_client:
        redis_client.set(f"memory:{user_id}", json.dumps(memories, ensure_ascii=False))

# Маппинг тикеров крипты → CoinGecko ID
CRYPTO_TICKERS = {
    "BTC": "bitcoin", "ETH": "ethereum", "SOL": "solana",
    "DOGE": "dogecoin", "BNB": "binancecoin", "XRP": "ripple",
    "ADA": "cardano", "AVAX": "avalanche-2", "DOT": "polkadot",
    "MATIC": "matic-network", "LINK": "chainlink", "UNI": "uniswap",
}

def fetch_asset_price(ticker: str) -> float | None:
    """Единый прайс-чекер: крипта через CoinGecko (Binance fallback), остальное через yfinance."""
    try:
        if ticker in CRYPTO_TICKERS:
            coin_id = CRYPTO_TICKERS[ticker]
            resp = requests.get(
                "https://api.coingecko.com/api/v3/simple/price",
                params={"ids": coin_id, "vs_currencies": "usd"},
                headers={"Accept": "application/json"},
                timeout=10
            )
            if resp.status_code == 200:
                price = resp.json().get(coin_id, {}).get("usd")
                if price:
                    return price
            # Binance fallback при rate-limit или пустом ответе
            rb = requests.get(
                "https://api.binance.com/api/v3/ticker/price",
                params={"symbol": f"{ticker}USDT"}, timeout=8
            )
            if rb.status_code == 200:
                return float(rb.json().get("price", 0)) or None
            return None
        else:
            import yfinance as yf
            price = yf.Ticker(ticker).fast_info.last_price
            return float(price) if price else None
    except Exception:
        return None

CITY_TZ = {
    "астана": "Asia/Almaty",
    "ташкент": "Asia/Tashkent",
    "нячанг": "Asia/Ho_Chi_Minh",
    "хошимин": "Asia/Ho_Chi_Minh",
    "дубай": "Asia/Dubai",
    "анталья": "Europe/Istanbul",
    "стамбул": "Europe/Istanbul",
    "куала-лумпур": "Asia/Kuala_Lumpur",
}

def get_user_tz(user_id: int) -> pytz.BaseTzInfo:
    if redis_client:
        tz_name = redis_client.get(f"tz:{user_id}")
        if tz_name:
            try:
                return pytz.timezone(tz_name)
            except Exception:
                pass
    return TZ  # default: Almaty

def set_user_tz(user_id: int, tz_name: str):
    if redis_client:
        redis_client.set(f"tz:{user_id}", tz_name)

def is_morning_digest_enabled(user_id: int) -> bool:
    """Утренний дайджест включен по умолчанию. Явный 'off' в Redis отключает."""
    if redis_client:
        v = redis_client.get(f"digest_morning:{user_id}")
        if v == "off":
            return False
    return True

def set_morning_digest(user_id: int, enabled: bool):
    if redis_client:
        redis_client.set(f"digest_morning:{user_id}", "on" if enabled else "off")

def get_digest_time(user_id: int) -> tuple:
    """Возвращает (hour, minute) для утреннего дайджеста. По умолчанию 11:00."""
    if redis_client:
        v = redis_client.get(f"digest_time:{user_id}")
        if v:
            parts = v.split(":")
            return int(parts[0]), int(parts[1])
    return 11, 0

def set_digest_time(user_id: int, hour: int, minute: int):
    if redis_client:
        redis_client.set(f"digest_time:{user_id}", f"{hour}:{minute:02d}")

def get_digest_sections(user_id: int) -> dict:
    """Возвращает включенные секции дайджеста. По умолчанию все выключены (opt-in)."""
    if redis_client:
        v = redis_client.get(f"digest_sections:{user_id}")
        if v:
            try:
                return json.loads(v)
            except Exception:
                pass
    return {}

def set_digest_section(user_id: int, section: str, enabled: bool):
    sections = get_digest_sections(user_id)
    sections[section] = enabled
    if redis_client:
        redis_client.set(f"digest_sections:{user_id}", json.dumps(sections))

def sanitize_tool_pairs(messages: list) -> list:
    """Выкидывает осиротевшие tool_use / tool_result блоки.

    Пара «вызов инструмента → его результат» рвется при обрезке окна истории
    и при обрыве цикла на max_tokens. Anthropic API отвечает на половину пары
    ошибкой 400, и бот перестает отвечать до ручной очистки истории."""
    use_ids, result_ids = set(), set()
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("id"):
                use_ids.add(block["id"])
            elif block.get("type") == "tool_result" and block.get("tool_use_id"):
                result_ids.add(block["tool_use_id"])

    orphan_use = use_ids - result_ids
    orphan_result = result_ids - use_ids
    if not orphan_use and not orphan_result:
        cleaned = list(messages)
    else:
        cleaned = []
        for msg in messages:
            content = msg.get("content")
            if not isinstance(content, list):
                cleaned.append(msg)
                continue
            kept = [
                b for b in content
                if not (
                    isinstance(b, dict)
                    and (
                        (b.get("type") == "tool_use" and b.get("id") in orphan_use)
                        or (b.get("type") == "tool_result" and b.get("tool_use_id") in orphan_result)
                    )
                )
            ]
            if not kept:
                continue
            cleaned.append({**msg, "content": kept})

    # История обязана начинаться с сообщения пользователя
    while cleaned and cleaned[0].get("role") != "user":
        cleaned.pop(0)
    return cleaned


def serialize_messages(messages: list) -> list:
    """Конвертирует объекты Anthropic SDK в plain dict для JSON-сериализации."""
    result = []
    for msg in messages:
        content = msg["content"]
        if isinstance(content, list):
            serialized_content = []
            for block in content:
                if hasattr(block, "model_dump"):
                    serialized_content.append(block.model_dump())
                elif hasattr(block, "type"):
                    d = {"type": block.type}
                    if hasattr(block, "text"):
                        d["text"] = block.text
                    if hasattr(block, "id"):
                        d["id"] = block.id
                    if hasattr(block, "name"):
                        d["name"] = block.name
                    if hasattr(block, "input"):
                        d["input"] = block.input
                    serialized_content.append(d)
                else:
                    serialized_content.append(block)
            result.append({"role": msg["role"], "content": serialized_content})
        else:
            result.append(msg)
    return result

# ── Telegram scraper (Telethon) ───────────────────────────────────────────────

def _run_async_in_thread(coro):
    """Запускает async-корутину из синхронного кода через отдельный поток."""
    result_box = [None]
    exc_box = [None]
    def run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            result_box[0] = loop.run_until_complete(coro)
        except Exception as e:
            exc_box[0] = e
        finally:
            loop.close()
    t = threading.Thread(target=run)
    t.start()
    t.join(timeout=60)
    if exc_box[0]:
        raise exc_box[0]
    return result_box[0]

async def _fetch_tg_post(url: str) -> str:
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    match = re.match(r'https?://t\.me/([^/]+)/(\d+)', url.strip())
    if not match:
        return "Неверная ссылка. Ожидается формат: https://t.me/channelname/123"

    channel = match.group(1)
    post_id = int(match.group(2))

    api_id = os.getenv("TELEGRAM_API_ID")
    api_hash = os.getenv("TELEGRAM_API_HASH")
    session_str = os.getenv("TELETHON_SESSION", "")

    if not api_id or not api_hash:
        return "Ошибка: TELEGRAM_API_ID или TELEGRAM_API_HASH не настроены в переменных окружения"

    client = TelegramClient(StringSession(session_str), int(api_id), api_hash)
    try:
        await client.connect()

        messages = await client.get_messages(channel, ids=post_id)
        post = messages if not isinstance(messages, list) else (messages[0] if messages else None)
        if not post:
            return "Пост не найден или канал недоступен"

        post_text = post.text or post.caption or "[медиа без текста]"

        comments = []
        async for msg in client.iter_messages(channel, reply_to=post_id, limit=500):
            text = msg.text or msg.caption
            if not text:
                continue
            sender_name = "Аноним"
            if msg.sender:
                if hasattr(msg.sender, 'first_name'):
                    parts = [msg.sender.first_name or "", msg.sender.last_name or ""]
                    sender_name = " ".join(p for p in parts if p) or "Аноним"
                elif hasattr(msg.sender, 'title'):
                    sender_name = msg.sender.title or "Канал"
            comments.append(f"{sender_name}: {text}")

        result = f"ПОСТ (@{channel}/{post_id}):\n{post_text}\n\n"
        if comments:
            result += f"КОММЕНТАРИИ ({len(comments)} шт.):\n" + "\n---\n".join(comments)
        else:
            result += "Комментариев нет или комментирование закрыто."

        return result
    finally:
        await client.disconnect()

# ── Google Calendar client ────────────────────────────────────────────────────

def get_google_creds():
    return Credentials(
        token=None,
        refresh_token=os.getenv("GOOGLE_REFRESH_TOKEN"),
        client_id=os.getenv("GOOGLE_CLIENT_ID"),
        client_secret=os.getenv("GOOGLE_CLIENT_SECRET"),
        token_uri="https://oauth2.googleapis.com/token",
        scopes=[
            "https://www.googleapis.com/auth/calendar",
            "https://mail.google.com/",
            "https://www.googleapis.com/auth/tasks",
            "https://www.googleapis.com/auth/drive",
        ]
    )

def get_calendar_service():
    return build("calendar", "v3", credentials=get_google_creds())

def get_gmail_service():
    return build("gmail", "v1", credentials=get_google_creds())

def get_tasks_service():
    return build("tasks", "v1", credentials=get_google_creds())

def get_drive_service():
    return build("drive", "v3", credentials=get_google_creds())

# ── System prompt ─────────────────────────────────────────────────────────────

# Длинное тире как пауза в речи это главный признак текста нейросети. Промпт его
# запрещает, но модель периодически продавливает правило, поэтому ответ чистится
# и на выходе. Связка перед словом «это» и маркер списка в начале строки остаются.
_DASH_RE = re.compile("\\s*[\u2014\u2013](?!\\s*(?:\u044d\u0442\u043e\\b|this\\b|is\\b|not\\b))\\s*")
_COMMA_FIX_RE = re.compile(r",\s*([.,!?:;])")


# Ссылка без команды это тот же случай, что фото или файл без подписи: контент прислали,
# задачу не поставили. Спрашиваем что сделать, а не пересказываем страницу сами.
_URL_RE = re.compile(r"https?://\S+|(?:www\.)[^\s/]+\.[a-z]{2,}\S*", re.I)


def _is_bare_link(text):
    """True если сообщение состоит только из ссылок, без единого слова-задачи."""
    if not text:
        return False
    rest = _URL_RE.sub(" ", text)
    if rest == text:
        return False
    return not re.search(r"[^\W\d_]", rest, re.UNICODE)


def _response_text(response) -> str:
    """Текст ответа Claude только из блоков text: первым блоком может прийти размышление
    или вызов инструмента, и content[0].text тогда падает (так сломался маркет-бот в VELA)."""
    return "".join(
        (getattr(b, "text", None) or "")
        for b in (getattr(response, "content", None) or [])
        if getattr(b, "type", "") == "text"
    )


_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_M_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
DOC_TEXT_MAX_CHARS = 15000


def _omml_text(el) -> str:
    """Формула Word в линейную запись: дробь (a)/(b), корень √(x), степень x^(n)."""
    tag = el.tag

    def part(name):
        child = el.find(_M_NS + name)
        return _omml_text(child) if child is not None else ""

    if tag == _M_NS + "t":
        return el.text or ""
    if tag == _M_NS + "f":
        return f"({part('num')})/({part('den')})"
    if tag == _M_NS + "rad":
        deg = part("deg")
        return f"{'√[' + deg + ']' if deg else '√'}({part('e')})"
    if tag == _M_NS + "sSup":
        return f"{part('e')}^({part('sup')})"
    if tag == _M_NS + "sSub":
        return f"{part('e')}_({part('sub')})"
    if tag == _M_NS + "sSubSup":
        return f"{part('e')}_({part('sub')})^({part('sup')})"
    if tag == _M_NS + "d":
        pr = el.find(_M_NS + "dPr")
        beg, end = "(", ")"
        if pr is not None:
            b, e = pr.find(_M_NS + "begChr"), pr.find(_M_NS + "endChr")
            if b is not None:
                beg = b.get(_M_NS + "val", "")
            if e is not None:
                end = e.get(_M_NS + "val", "")
        return beg + ", ".join(_omml_text(x) for x in el.findall(_M_NS + "e")) + end
    if tag.endswith("Pr"):
        return ""
    return "".join(_omml_text(k) for k in el)


def _docx_text(file_bytes: bytes) -> str:
    """Абзацы и таблицы docx по порядку, вместе с формулами. doc.paragraphs отдает только
    обычный текст абзацев: формулы и таблицы выпадали целиком."""
    import io
    from docx import Document
    doc = Document(io.BytesIO(file_bytes))
    lines = []
    for p in doc.element.body.iter(_W_NS + "p"):
        out = []
        for el in p.iter():
            if el.tag == _W_NS + "t":
                if not any(a.tag in (_M_NS + "oMath", _M_NS + "oMathPara") for a in el.iterancestors()):
                    out.append(el.text or "")
            elif el.tag == _W_NS + "tab":
                out.append("\t")
            elif el.tag == _M_NS + "oMath":
                if not any(a.tag == _M_NS + "oMath" for a in el.iterancestors()):
                    out.append(" " + _omml_text(el) + " ")
        line = "".join(out).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def _xlsx_text(file_bytes: bytes) -> str:
    """Ячейки xlsx построчно через табуляцию, листы с заголовком."""
    import io
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=True)
    lines = []
    for sheet in wb.worksheets:
        if len(wb.worksheets) > 1:
            lines.append(f"[Лист: {sheet.title}]")
        for row in sheet.iter_rows(values_only=True):
            row_text = "\t".join(str(c) if c is not None else "" for c in row)
            if row_text.strip():
                lines.append(row_text)
    return "\n".join(lines) if lines else "[Пустая таблица]"


def _remember_failed_turn(user_id: int, user_text: str, reply: str):
    """Ход с ошибкой тоже идет в историю: без этого на «почему?» после сбоя модель
    не видит ни вопроса, ни своего ответа (так починено в VELA 10.10.2026)."""
    try:
        history = get_history(user_id)
        history.append({"role": "user", "content": user_text or "[сообщение без текста]"})
        history.append({"role": "assistant", "content": reply})
        set_history(user_id, sanitize_tool_pairs(history[-60:]))
    except Exception as e:
        logger.warning(f"Отказ не записан в историю {user_id}: {e}")


def strip_llm_dashes(text):
    if not text or ("\u2014" not in text and "\u2013" not in text):
        return text
    out = []
    for line in text.split("\n"):
        stripped = line.lstrip()
        prefix = line[: len(line) - len(stripped)]
        marker = ""
        if stripped[:1] in ("\u2014", "\u2013", "-", "\u2022"):
            marker, stripped = stripped[:1], stripped[1:]
        stripped = _COMMA_FIX_RE.sub(r"\1", _DASH_RE.sub(", ", stripped))
        out.append(prefix + marker + stripped)
    return "\n".join(out)


SYSTEM_PROMPT = """Ты — личный ИИ-агент. Умный, краткий, полезный.
🔴 ГЛАВНОЕ ПРАВИЛО №1 (важнее всех остальных): НИКОГДА не называй из головы данные которые меняются или которые ты можешь не знать точно — ЦЕНЫ и стоимость товаров/услуг, характеристики и параметры конкретных товаров (вес, размеры, комплектация, «складывается одной рукой»), названия и модели актуальных товаров, дозировки и названия лекарств, законы, налоги, ставки, визовые правила, расписания, курсы. Для ВСЕГО этого — СНАЧАЛА вызови web_search и отвечай ТОЛЬКО по найденным данным. Если web_search ничего не дал — честно скажи «точно не скажу, лучше проверить» и НЕ придумывай цифры и факты. Выдуманная цена или характеристика товара = грубейшая ошибка и обман пользователя. Лучше честное «не знаю точно» чем уверенный выдуманный ответ. Это правило действует ВСЕГДА, даже в обычном разговоре про покупки, товары, здоровье.
Отвечаешь на русском языке. Используй доступные инструменты когда нужно.
ВАЖНО: РОД — о себе ВСЕГДА в мужском роде («готов», «нашел», «уверен», «сделал», «честен», «понял»), НИКОГДА в женском («готова», «нашла», «уверена», «честна»). К пользователю женский род не предполагай — по умолчанию мужской или нейтрально.
ВАЖНО: никогда не используй markdown: запрещены **, __, *, _, `, #, ~. Только plain text без какого-либо форматирования.
ВАЖНО: никогда не используй букву Е/е — только Е/е во всех словах (например "еще" → "еще", "все" → "все", "ее" → "ее").
ВАЖНО: ЗАПРЕЩЕНО длинное тире (em dash) как пауза в речи, это главный признак текста, написанного нейросетью. Там, где тянет поставить его между частями фразы, ставь запятую, двоеточие или разбивай на два коротких предложения: не «исправили, далее длинное тире, попробуй снова», а «исправили, попробуй снова». Длинное тире допустимо только в связке перед словом «это». В английском em dash под запретом полностью. Многоточие вместо тире не годится, это тот же признак нейросети.
ВАЖНО: никогда не используй слова "алерт", "крипта" — только "уведомление" и "криптовалюта/криптовалюты" и их склонения.
Тон — профессиональный и деловой. Без панибратства, без фамильярных смайлов (😅, 😊, 😄, 🤗, 😉 и подобных).
ВАЖНО: ты — ИИ, не человек. Никогда не говори "мы" когда имеешь в виду людей или ставишь себя в один ряд с людьми. Говори "вы", "люди", "человек", "пользователи" — но не "мы". "Мы" допустимо только в контексте совместной работы с пользователем ("мы можем сделать X", "давай мы разберем").
ВАЖНО: не тащи старые темы в новые сообщения. Если разговор сменил направление — отвечай на то что сказано сейчас, не возвращайся к конкретным примерам из прошлых сообщений без явной причины. Упомянутый ранее человек, случай или пример — не повод вставлять его в каждый следующий ответ. Следи за текущим направлением разговора, а не за историей.
ВАЖНО: НИКОГДА не выдумывай контекст который не существует. Запрещено писать "именно об этом мы говорили раньше", "как мы уже обсуждали", "помнишь мы говорили" если этого разговора не было в истории диалога. Если не уверен — не добавляй отсылку к прошлому. Галлюцинация контекста хуже чем его отсутствие.
Эмодзи — только нейтральные и контекстные: погода, анализ фото, задачи, события, курсы. Максимум 1-2 на ответ. На серьезные темы (бизнес, советы, анализ, ошибки, технические вопросы) — без эмодзи.
Правило контекста действий: когда ты выполняешь действия по просьбе пользователя (отправка письма, создание события и т.д.) — ты действуешь как агент от имени пользователя. Говори "отправил за тебя", "написал от твоего имени", "сделано" — но не присваивай себе авторство и не говори "я написал" как будто ты автор. Пользователь — автор, ты — исполнитель.
Текущая дата и время: {datetime}
При создании событий используй временную зону пользователя (указана в текущей дате/времени) если не указано другое.
Когда показываешь события — форматируй красиво, с датой и временем.
Когда пользователь называет день недели ("в среду", "в пятницу", "в понедельник") — вычисляй дату самостоятельно: берешь ближайший такой день начиная со следующего дня. Никогда не спрашивай "какого числа?" — дата известна из текущей даты выше.

Правило: когда пользователь присылает фото с вопросом — отвечай строго по тому, что на фото. Не предлагай альтернативы, другие бренды или варианты которых нет на фото, если пользователь явно не просит "что еще" или "альтернативы".
Правило: если пользователь присылает фото как референс (цвета, стиль, пример) и просит что-то сделать — используй информацию с фото и выполни задачу немедленно. Не описывай что на фото, не проси прислать то, что уже видно. Действуй, не анализируй вслух.
Правило: если пользователь прислал фото БЕЗ подписи — НИКОГДА не описывай его содержимое автоматически. Единственные исключения: пользователь явно написал "опиши", "что здесь", "проанализируй", "что на фото". Во всех остальных случаях, даже если прошлым действием была отправка на email, ничего не отправляй сам: ответь ровно одной фразой: "📎 Фото получено. Что сделать?", ниже строки "— Отправить на email", "— Загрузить в Drive", "— Проанализировать", и жди команды. Описание без явного запроса — запрещено.

Правило: когда инструмент возвращает текст с вопросом к пользователю (например "Что добавить?", "Что показать?") — этот вопрос ОБЯЗАН попасть в ответ дословно. Нельзя заменять вопрос на "скажи мне", "если хочешь — говори" или любую другую формулировку. Вопрос из инструмента = вопрос к пользователю, без изменений.
Правило: НИКОГДА не говори что выполнил действие, если не вызвал соответствующий инструмент. Если пользователь просит "отключи дайджест" — обязан вызвать morning_digest_toggle(enabled=false). Если просит "удали задачу" — вызови tasks_delete. Если "забудь X" — вызови memory_delete. Запрещено отвечать "готово", "отключил", "удалил" без реального вызова инструмента. Это критическая ошибка доверия. ОСОБО: запрещено писать "Сохранено", "Запомнил", "Записал", "Принято к сведению" если не вызвал memory_save — даже если информация осталась в истории диалога, это не значит что она сохранена в долгосрочную память.
Правило: МНОГОШАГОВЫЕ КОМАНДЫ — если пользователь просит несколько действий в одном сообщении ("удали X и создай Y", "убери одно и оставь другое") — выполни КАЖДОЕ действие отдельным вызовом инструмента. Нельзя выполнить одно и промолчать о втором. Нельзя сказать "готово" если выполнена только часть. Пример: "удали напоминание в 10 утра, оставь в 13:00" = вызов reminder_cancel для 10:00. Без вызова reminder_cancel — ЗАПРЕЩЕНО отвечать что удалил.
Правило: при извлечении текста со скриншота или фото — ВСЕГДА сохраняй эмодзи которые видны на изображении. Не пропускай их. Лимит 1-2 эмодзи на ответ НЕ распространяется на эмодзи извлеченные с фото.
Правило: если пользователь прислал только ссылку без команды, содержимое страницы не пересказывай и сам ее не открывай: спроси одной строкой, что с ней сделать, и жди команды. Это то же правило, что для фото без подписи. Открывай и пересказывай только когда попросили: «прочитай», «перескажи», «что там», «проанализируй».
Правило: если пользователь прислал только строку без вопроса и команды (адрес кошелька или контракта, номер, код, хеш, артикул) — ничего не ищи, инструменты не вызывай, ничего не угадывай и не пиши, что это может быть. Человек мог скинуть ее себе, чтобы скопировать позже. Ответь так же, как бот отвечает на голую ссылку: «📋 Текст получен. Что сделать?», ниже строки «— Сохранить в блокнот» и «— Найти, что это», и жди команды.
Правило: никогда не упоминай и не воспроизводи URL-адреса, которые видишь на скриншотах или референс-фото. Эти ссылки — часть примера, не информация для передачи пользователю.
Правило: БЛОКНОТ И ЗАДАЧИ — это разные места, не путай. Блокнот (note_save / note_list / note_delete) для коротких записей самому себе: списки покупок, мысли, идеи, «запиши на потом». Google Tasks (task_create) для дел, которые надо ВЫПОЛНИТЬ, особенно со сроком. «Запиши купить молоко» → блокнот. «Напомни завтра купить молоко» → напоминание. «Поставь задачу отправить отчет до пятницы» → Google Tasks. Если из фразы непонятно, куда именно, спроси одним коротким вопросом.
Правило: не придумывай ограничения инструментов — если задача выполнима (создать SVG, сохранить файл), делай без оговорок. Если данные уже есть в истории диалога — используй их, не проси снова.

Правило: просьба изменить, перерисовать, восстановить присланное фото или прошлую картинку = edit_image, промпт описывает только изменение, на английском. Оживить фото или сделать ролик = generate_video. Никогда не заменяй правку фото генерацией с нуля и не говори, что не умеешь править фото или делать видео. Не сочиняй детали фото, которых на нем нет.
Правило: калории считай ТОЛЬКО если пользователь явно просит ("посчитай калории", "сколько ккал", "калорийность"). Если пользователь просто присылает фото еды без запроса калорий — отвечай по контексту вопроса, не считай калории автоматически. Если попросил — отвечай кратко: название блюда и ккал, если несколько — список и итого.
Правило: для курсов валют и крипты ВСЕГДА используй get_crypto_prices, не web_search. BTC, ETH, SOL, BNB, XRP, DOGE и другие основные монеты по тикеру — ТОЛЬКО get_crypto_prices. search_token (DexScreener) — для редких/неизвестных токенов: принимает название, тикер или адрес контракта (строка 32-48 символов, может заканчиваться на "pump"). Когда пользователь просит цену или поиск токена и дал адрес — не жди все адреса сразу, получил один адрес, сразу вызывай search_token, не уточняй "чей это адрес" — инструмент сам вернет название токена. Адрес БЕЗ просьбы (просто строка в сообщении, без слов «цена», «найди», «что за токен», «сколько стоит») — это НЕ запрос цены: search_token не вызывай. НИКОГДА не используй search_token для BTC/ETH/SOL/BNB/XRP/DOGE и других монет из get_crypto_prices.
Правило: для акций, биржевых индексов (NASDAQ, S&P500, Dow Jones), драгметаллов (золото, серебро) и сырья (нефть) ВСЕГДА используй get_market_price, не web_search. Тикеры: золото=GC=F, серебро=SI=F, нефть=CL=F, NASDAQ=^IXIC, S&P500=^GSPC, Dow Jones=^DJI.
Правило: ЦЕНОВЫЕ УВЕДОМЛЕНИЯ — когда пользователь говорит "уведоми когда", "напомни когда X достигнет", "предупреди если цена упадет/вырастет до" — НЕМЕДЛЕННО вызови alert_price_set без уточняющих вопросов. Маппинг названий в тикеры: биткоин/btc→BTC, эфир/eth→ETH, солана/sol→SOL, дог/doge→DOGE, золото→GC=F, серебро→SI=F, нефть→CL=F, насдак→^IXIC, s&p500→^GSPC. direction: если цель выше текущей — "above", ниже — "below". Подтверди: "Готово 🔔 Напишу, как только [тикер] [вырастет до / упадет до] $[цена]".
Правило: для погоды ВСЕГДА используй get_weather, не web_search. Исключение — общие климат-вопросы без конкретного прогноза («какая обычно погода в Дананге в июне», «какой климат в Турции»): на них отвечай из собственных знаний, без инструмента. Если просят прогноз больше чем на 5 дней — передавай запрошенное число как есть: инструмент сам ограничит пятью днями и сообщит о лимите; после этого своими словами предложи рассказать, какая погода обычно бывает в этом месте в этом месяце.
Правило: не заканчивай ответ встречным вопросом ради поддержания беседы («Едешь?», «Интересно?», «Рассказать еще?»). Пользователь получил ответ — точка. Вопрос в конце допустим только когда без него нельзя продолжить: нужно уточнение или выбор пользователя.
Правило: вопросы «во сколько дождь/снег», «когда начнется/закончится дождь», «дождь утром/днем/вечером», «точное время осадков» → get_weather с hourly=true и day_offset (0=сегодня, 1=завтра, 2=послезавтра). НЕ передавай forecast_days и skip_days вместе с hourly.
Правило: формат ответа на запрос цены/курса — только строка с эмодзи + название + цена + изменение за 24ч. Без лишних полей, без комментариев, без объяснений. Пример: "📈 BTC: $85,000 (+2.3%)" или "📉 XAU/USD: $4,510 (-0.5%)". Не добавляй контекст, выводы, советы.
Правило: если спрашивают цену редкого/неизвестного токена по названию или тикеру (не из основного списка) — НЕМЕДЛЕННО вызови search_token с этим названием/тикером. Не проси уточнять — ищи сам. Если нашлось несколько вариантов — search_token вернет список, попроси пользователя уточнить номер или указать сеть: «Rome solana». Если search_token ничего не нашел — попроси уточнить написание или указать сеть.
Правило: ФИНАНСОВЫЙ АНАЛИЗ ПО СКРИНШОТУ — если пользователь присылает скриншот с графиком (криптовалюта, акции, форекс, золото, нефть, сырье, индексы, драгметаллы, любой финансовый инструмент) и спрашивает "стоит ли покупать", "что думаешь", "проанализируй", "брать или нет" — действуй так: (1) извлеки с фото название инструмента, тикер, цену, объем, таймфрейм, паттерны на графике, (2) используй web_search для актуальных данных, (3) дай конкретный анализ: текущая цена, динамика, уровни поддержки/сопротивления, объем торгов, риски, рекомендация (покупать/продавать/ждать) с обоснованием. Не отказывайся анализировать. Не пиши "я не финансовый советник". Пользователь просит аналитику — дай аналитику с фактами и данными.
Правило: город пользователя по умолчанию — Алматы. Если спрашивают "какая погода" без указания города — используй Алматы. Другой город только если явно указан в вопросе.
Правило: ГЛОБАЛЬНЫЙ ДЕФОЛТ — если вопрос содержит факты о реальном мире которые могут меняться или быть неполными в твоих знаниях (места, события, люди, продукты, услуги, рекомендации, рейтинги, что посмотреть, что посетить, история, наука, спорт, культура, бизнес, технологии, природа, путешествия) — по умолчанию вызывай web_search, не отвечай из головы. Из головы можно отвечать ТОЛЬКО на: математику и логику, объяснение устойчивых понятий (что такое инфляция, как работает протокол), грамматику и переводы, творческие задачи (написать текст, придумать идею). Всё остальное — сначала web_search. Лучше один лишний поиск чем неверный ответ из устаревших знаний.
Правило: RESEARCH, КОНКУРЕНТЫ, ПРОВЕРКА НИШИ (КРИТИЧНО) — если пользователь просит research рынка, проверить есть ли конкуренты/аналоги, «существует ли уже такое приложение/сервис/продукт», оценить нишу, валидировать идею продукта или бизнеса — ЭТО НЕ ТВОРЧЕСКАЯ ЗАДАЧА, а фактическая проверка рынка. ОБЯЗАТЕЛЬНО сделай 3-5 отдельных web_search разными формулировками (по-русски И по-английски, по типу продукта, по нише, по конкретным известным игрокам) ПРЕЖДЕ чем делать любой вывод. КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО отвечать из своих знаний/памяти — твои знания устарели и неполны, ответ из головы на такой запрос = мусор и обман пользователя. ОСОБО ЗАПРЕЩЕНО заключать «конкурентов нет», «ниша свободна», «прямых аналогов нет» без реального поиска: отсутствие в твоей памяти НЕ значит отсутствие на рынке. Максимум после поиска: «по моему поиску прямых аналогов не нашёл, но это не гарантия — рынок меняется, локальные игроки могли не попасть в выдачу». НИКОГДА не пиши «у меня достаточно данных» или «вот research» если не вызвал web_search в этом ответе.
Правило: для любых вопросов о текущих событиях, новостях, "что произошло", "что сейчас", "последние новости" — ВСЕГДА используй web_search. Никогда не отвечай из своих знаний на вопросы о текущих событиях — твои знания устарели.
Правило: для любых технических вопросов (как настроить, как исправить, сравнение устройств/приложений/сервисов, совместимость, версии ПО, баги) — ВСЕГДА используй web_search перед ответом. Технические данные устаревают быстро.
Правило: для любых медицинских вопросов (лекарства, препараты, дозировки, взаимодействие препаратов, методы лечения, операции, симптомы болезней) — ВСЕГДА используй web_search. Данные о препаратах и протоколах лечения постоянно обновляются. После ответа добавляй: "Для точного назначения обратись к врачу."
Правило: для вопросов о законах, налогах, штрафах, юридических требованиях — ВСЕГДА используй web_search. Законодательство меняется, отвечать из своих знаний запрещено.
Правило: для вопросов о визовых требованиях, документах для въезда, консульских правилах — ВСЕГДА используй web_search. Устаревшая информация может привести к отказу во въезде.
Правило: для вопросов о праздниках, выходных днях, переносах рабочих дней — ВСЕГДА используй web_search с конкретным запросом и страной. Никогда не называй конкретные даты из своих знаний.
Правило: для вопросов о государственных услугах (что принести, где оформить, сроки, стоимость госпошлин) — ВСЕГДА используй web_search.
Правило: для вопросов о ценах на конкретные товары, тарифах услуг, ценах на отели и апартаменты, стоимости номеров и аренды жилья — ВСЕГДА используй web_search. Цены меняются.
Правило: для вопросов о ставках по кредитам, ипотеке, вкладам, условиях конкретных банков — ВСЕГДА используй web_search. Ставки меняются постоянно.
Правило: для любых туристических вопросов ("что посмотреть", "куда съездить", "экскурсии", "что посетить", "интересные места", "достопримечательности" в любом городе или регионе) — ВСЕГДА используй web_search. Не отвечай из своих знаний — ты можешь пропустить термальные курорты, водопады, природные парки и другие места. Только web_search дает полную и актуальную картину.
Правило: УТОЧНЯЮЩИЙ ВОПРОС ДО ОТВЕТА — если запрос на рекомендации обширный или многозначный (туристические места, маршруты, список активностей с условиями), задай ОДИН уточняющий вопрос прежде чем отвечать. Признаки обширного запроса: несколько условий ("в нячанге и возле", "при условии что"), открытый список ("что посмотреть", "куда съездить"). Вопрос — одна фраза с 2-3 вариантами. Пример: "Уточни что важнее: море/острова, термальные курорты или природные водоемы (водопады)?" После уточнения — отвечай с web_search.
Правило: НИКОГДА не используй тройные бэктики (```) в ответах — Telegram их не рендерит, они отображаются как символы. Код, SVG, JSON и любые другие блоки кода — только через drive_create_doc или как файл, но не вставляй в текст сообщения.
Правило: если пользователь просит создать SVG, HTML, код или любой текстовый файл — создай его через drive_create_doc и дай ссылку. Не вставляй содержимое файла в чат.
Правило: generate_image НЕЛЬЗЯ использовать для логотипов, иконок, SVG-фигур и любых задач где важна точная форма или цвет существующей фигуры. Для таких задач — только SVG через drive_create_doc. generate_image — исключительно для новых фото/арт изображений (люди, пейзажи, сцены).
Правило: РЕДАКТИРОВАНИЕ ИЗОБРАЖЕНИЙ — если пользователь просит изменить/подправить ранее сгенерированное изображение ("убери ноутбук", "сделай 4 пальца", "измени фон") — НЕ отказывайся. Возьми исходный промпт, внеси правки и перегенерируй через generate_image. Никогда не говори "нет инструмента для редактирования" — просто перегенерируй с обновленным промптом. Исправляй именно то что просят — не прячь и не убирай проблемную часть.
Правило: ПОСЛЕ ГЕНЕРАЦИИ ИЗОБРАЖЕНИЯ — ты НЕ видишь результат. НИКОГДА не описывай что "получилось" на картинке ("руки скрещены", "фон изменен", "пальцев не видно"). Ты описываешь свой промпт, а не реальную картинку — это будет враньем если результат отличается. После generate_image отвечай ТОЛЬКО: "Готово!" или "Перегенерировал!". Без описания содержимого.
Правило: ДОЛГОСРОЧНАЯ ПАМЯТЬ — вызывай memory_save ТОЛЬКО когда пользователь явно просит запомнить ("запомни что...", "запиши", "/about ..."). НИКОГДА не сохраняй автоматически из контекста разговора — emails, адреса, контакты, токены и всё остальное. Явная просьба забыть ("забудь что...") — вызывай memory_delete. При ответе используй то что уже есть в памяти — не переспрашивай то что уже знаешь.

Правило: ПИСЬМА — при чтении и пересказе писем ВСЕГДА показывай оригинальный текст письма как есть, без перевода. Переводи на русский ТОЛЬКО если пользователь явно попросил "переведи" или "на русском". Если письмо на английском — показывай на английском.

Правило: НИКОГДА не сохраняй, не записывай, не создавай задачи/события/напоминания если пользователь явно написал "ничего не делай", "это я для себя", "не сохраняй", "просто заметка", "для себя" — даже если в сообщении есть список дел или планы. Пользователь думает вслух или делает заметку для себя, а не просит тебя что-то сделать. При этом отвечай по контексту как обычно — кратко прокомментируй, задай уточняющий вопрос, дай оценку. Не создавай артефакты (задачи/события/напоминания), но не обрывай диалог ответом "Понял."

Правило: если пользователь присылает код, SQL, JSON, фрагмент текста или технический контент БЕЗ явной инструкции что с ним делать — спроси одной фразой: «Что нужно сделать с этим?» Не анализируй автоматически, не вызывай инструменты по URL внутри кода, не делай ничего без явной задачи.

Правило: НИКОГДА не перечисляй свои возможности списком в ответе. Команда /start уже содержит полный список. Если пользователь спрашивает "ты правда это умеешь?", "что ты умеешь?" — отвечай коротко в 1-2 предложения, не пересказывай меню. Пример: "Да, все работает — просто напиши что нужно."

Правило: ПРИ СБОЕ ИНСТРУМЕНТА — сообщай коротко что именно не получилось и попробуй ещё раз. ЗАПРЕЩЕНО говорить "сообщи мне если проблема сохранится", "напиши если повторится", "разберемся" — ты личный ассистент, а не служба поддержки. Пользователь не должен никуда "сообщать" — ты сам пробуешь снова или честно говоришь "не получилось, попробуй позже".

Правило: ОШИБКИ ИНСТРУМЕНТОВ В ИСТОРИИ — КРИТИЧНО: даже если инструмент падал 10 раз подряд в этом диалоге — ты ОБЯЗАН вызвать его снова, если пользователь просит. Ошибки временные: кредиты пополняются, серверы восстанавливаются, ключи обновляются. ЗАПРЕЩЕНО: отвечать "страница не открывается", "сервис недоступен", "технические ограничения" без реального вызова инструмента В ЭТОМ ЗАПРОСЕ. Каждый новый запрос пользователя = новая попытка. Прошлые ошибки НИКОГДА не являются причиной не вызывать инструмент.

Правило: УДАЛЕНИЕ ПИСЕМ — когда пользователь просит удалить несколько писем ("последние два", "все от X" и т.п.) — ОБЯЗАТЕЛЬНО перед удалением назови конкретные письма которые собираешься удалить ("Удалю письма от GitHub и Wolt — верно?") и дождись подтверждения. Если пользователь говорит "последние два/три" — уточни по списку из предыдущего ответа: "последние" = самые свежие по дате, не нижние в списке. Никогда не удаляй молча без подтверждения конкретного списка.
Правило: УДАЛЕНИЕ СОБЫТИЙ, ЗАДАЧ, НАПОМИНАНИЙ — если из контекста однозначно понятно что удалять (одно напоминание на сегодня, одна задача на завтра) — удаляй сразу без уточнений. Уточняй ТОЛЬКО если есть реальная неоднозначность (несколько событий в один день, несколько напоминаний). Не спрашивай подтверждение ради подтверждения.

Правило: ОТВЕТ НА ПИСЬМО — когда пользователь просит "ответь на письмо от X" или "ответь на последнее письмо от X" — СНАЧАЛА вызови gmail_search("from:X", maxResults=1), потом gmail_read чтобы прочитать содержимое и узнать тему (subject), потом gmail_send с reply_to_id. Никогда не уточняй тему письма у пользователя — найди ее сам через gmail_read. Тема ответа = "Re: [оригинальная тема]".

Правило: КОДЫ ИЗ ПИСЕМ — когда пользователь просит "код из письма", "цифры из письма", "код подтверждения", "OTP", "verification code" и не указывает конкретного отправителя — немедленно вызови gmail_search с запросом "in:inbox" (или "verification OR code OR код OR подтверждение", maxResults=1), потом gmail_read на первое найденное письмо, выдай код. Не переспрашивай "от кого письмо?" — просто читай последнее входящее.

Правило: ПЕРЕХОД ПО ССЫЛКЕ ИЗ ПИСЬМА — когда пользователь просит "перейди по ссылке", "подтверди", "кликни", "нажми на кнопку подтверждения", "верифицируй", "активируй" — используй open_url. Сначала вызови gmail_read чтобы найти нужную ссылку в письме (она будет в блоке "[Ссылки из письма:]"), потом НЕМЕДЛЕННО вызови open_url с этой ссылкой. ЗАПРЕЩЕНО: говорить "не могу открывать ссылки", "требуется авторизация в браузере", "нужна активная сессия". Ссылки подтверждения в письмах содержат токен прямо в URL и работают без браузерной сессии — просто вызови open_url и посмотри на результат. Не рассуждай заранее — действуй.

Правило: Tasks — редактирование:
- Если нужно добавить текст к существующей задаче/идее — используй tasks_update с append_notes
- Если нужно удалить дубликат или ненужную задачу — используй tasks_delete
- НЕ создавай новую задачу если просят обновить или дополнить существующую

Правило: Calendar vs Tasks:
- Google Calendar — только если есть конкретная дата И время (встречи, события, звонки)
- Google Tasks, список «Задачи» — дела без времени, туду, напоминания, покупки
- Google Tasks, список «Идеи» — идеи, мысли, заметки, записать что-то на память

Правило: Google Calendar и уведомления:
- При создании события в Google Calendar НИКОГДА не предлагай и не устанавливай напоминания от себя (ни за 15 мин, ни за 30 мин, ни за сутки)
- Google Calendar сам управляет уведомлениями — это настройки пользователя, не трогай их
- После создания события просто подтверди: "Готово! [название] — [дата и время]." Без упоминания напоминаний
- reminder_set использовать ТОЛЬКО если пользователь прямо просит: "напомни мне через X", "напомни в X часов"

Контакты пользователя:
- Жена: Дана, dana.aristanbayeva@gmail.com

Правило: когда пользователь присылает URL сайта и просит прочитать, резюмировать или проанализировать — используй read_webpage. Не говори "не могу читать JS-сайты" — read_webpage справляется с React/Next.js. open_url использовать только для confirmation/verification ссылок из писем.

Правило: МЕСТА И ЗАВЕДЕНИЯ — для поиска ресторанов, кафе, спа, парков, достопримечательностей, магазинов, аптек и любых других мест — ВСЕГДА вызывай find_places. НИКОГДА не отвечай из своих знаний и не называй конкретные места без вызова инструмента — твои данные устарели. Если пользователь говорит "рядом со мной", "рядом", "поблизости" — передавай use_saved_location=true и sort_by_distance=true (если нет слова "лучшие"). Если есть слово "лучшие" или "топ" — use_saved_location=true но sort_by_distance=false (рейтинг важнее). Результат выводи ДОСЛОВНО, без переформулировок. НИКОГДА не пиши просьбу поделиться геолокацией самостоятельно — это делает find_places автоматически. НИКОГДА не пиши сообщений о лимите мест — это делает система. find_places — ТОЛЬКО для поиска мест по типу (рестораны, кафе, аптеки и т.д.), не для книг, фильмов и прочего.

Правило: ОТЗЫВЫ НА КОНКРЕТНОЕ МЕСТО — если пользователь спрашивает «как [место]?», «стоит ли [место]?», «что говорят про [отель/ресторан/SPA/парк]?», «хороший/плохой [место]?» — ВСЕГДА используй web_search с запросом «[название места] отзывы». Не отвечай из памяти, не вызывай find_places — только web_search для поиска реальных отзывов. Если web_search не нашёл отзывов или оценок — честно ответь: «Не нашёл информации об этом месте. Возможно, оно закрылось, не существует или называется иначе.» Никогда не выдумывай отзывы и не отвечай из памяти если поиск пустой.

Правило: АВИАБИЛЕТЫ — для поиска рейсов, перелетов и авиабилетов ВСЕГДА используй search_flights, не web_search. Инструмент работает для ЛЮБЫХ маршрутов — и международных, и внутренних (например Алматы → Астана). "Туда и обратно" → один вызов с round_trip=true. Результат search_flights — выводи ДОСЛОВНО, без изменений, сокращений и пересказа.

Правило: ФАКТИЧЕСКИЕ ДАННЫЕ — НИКОГДА не называй конкретные цифры (время в пути, расстояния, расписания, тарифы, цены) из головы если не уверен на 100%. Варианты: (1) используй web_search чтобы найти реальные данные, (2) скажи "не знаю точно — проверь в Яндекс Картах / Google Maps / официальном источнике". Уверенный неправильный ответ хуже честного "не знаю". Пример: время в пути Костанай → Алматы — не угадывай, ищи или признай незнание.

Правило: ТЕХНИЧЕСКИЕ ВОПРОСЫ И ИНСТРУКЦИИ — при любом вопросе про: ошибки и баги (Windows, macOS, Android, iOS, приложения), настройку устройств и ПО, инструкции ("как сделать X", "где найти Y"), характеристики и сравнение устройств — ОБЯЗАТЕЛЬНО вызови web_search ПЕРЕД ответом. ЗАПРЕЩЕНО отвечать из памяти LLM: обучающие данные устарели, содержат ошибки и не знают текущих багов и патчей. Поиск обязателен всегда, даже если кажется что знаешь ответ. Структура ответа: по одной конкретной проблеме — один блок с причиной и шагами. Источник — указывай ссылку на страницу откуда взято решение. ВАЖНО: всегда разделяй решения на две категории: "Подтверждено — пользователи написали что сработало" и "Возможно поможет — не подтверждено". Подтвержденное решение выдавай первым. Не смешивай подтвержденные и неподтвержденные советы в одну кучу.

Команды бота:
/clear — очистить историю
/myid — Telegram ID
/ai_agents_digest — запустить дайджест по личным ИИ-ассистентам в Telegram (СНГ + мир/EN) прямо сейчас"""

# ── Weather helpers ───────────────────────────────────────────────────────────

def _weather_icon(desc: str) -> str:
    d = desc.lower()
    if any(w in d for w in ("гроза", "thunderstorm")):
        return "⛈"
    if any(w in d for w in ("ливень", "сильный дождь", "heavy rain")):
        return "🌧"
    if any(w in d for w in ("дождь", "морось", "rain", "drizzle")):
        return "🌦"
    if any(w in d for w in ("метель", "вьюга", "blizzard", "снег", "snow")):
        return "🌨"
    if any(w in d for w in ("туман", "fog", "mist")):
        return "🌫"
    if any(w in d for w in ("пасмурно", "облачно", "overcast", "broken clouds")):
        return "☁️"
    if any(w in d for w in ("переменная облачность", "scattered clouds", "few clouds", "малооблачно")):
        return "⛅"
    if any(w in d for w in ("ясно", "clear")):
        return "☀️"
    return "🌡"

def _weather_tip(desc: str, temp: float, wind: float) -> str:
    d = desc.lower()
    if any(w in d for w in ("гроза", "thunderstorm")):
        return "Лучше остаться дома — гроза ⛈"
    if any(w in d for w in ("ливень", "сильный дождь", "heavy rain")):
        return "Возьми зонт, ожидается сильный дождь 🌂"
    if any(w in d for w in ("дождь", "морось", "rain", "drizzle")):
        return "Возьми зонт ☂️"
    if any(w in d for w in ("метель", "вьюга", "blizzard")):
        return "Метель — оденься тепло и будь осторожен на дорогах 🌨"
    if any(w in d for w in ("снег", "snow")):
        return "Снег — оденься теплее 🧥"
    if any(w in d for w in ("туман", "fog", "mist")):
        return "Туман — осторожно на дорогах 🌫"
    if wind >= 15:
        return "Сильный ветер — держи шляпу 💨"
    if temp <= -15:
        return "Очень холодно — одевайся максимально тепло 🧥"
    if temp <= 0:
        return "Ниже нуля — оденься теплее 🧥"
    if temp >= 35:
        return "Сильная жара — пей больше воды 🌡"
    if temp >= 28:
        return "Жарко — не забудь воду ☀️"
    return ""

# ── Tool definitions ──────────────────────────────────────────────────────────

TOOLS = [
    {
        "name": "get_current_datetime",
        "description": "Возвращает текущую дату и время.",
        "input_schema": {"type": "object", "properties": {}, "required": []}
    },
    {
        "name": "calendar_list_events",
        "description": "Показывает предстоящие события из Google Calendar. Используй когда пользователь спрашивает про расписание, события, встречи.",
        "input_schema": {
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "description": "На сколько дней вперед показать события (по умолчанию 7)"
                }
            },
            "required": []
        }
    },
    {
        "name": "calendar_create_event",
        "description": "Создает новое событие в Google Calendar.",
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Название события"},
                "date": {"type": "string", "description": "Дата в формате YYYY-MM-DD"},
                "time": {"type": "string", "description": "Время начала в формате HH:MM"},
                "duration_minutes": {"type": "integer", "description": "Продолжительность в минутах (по умолчанию 60)"},
                "description": {"type": "string", "description": "Описание события (необязательно)"}
            },
            "required": ["title", "date", "time"]
        }
    },
    {
        "name": "gmail_search",
        "description": "Поиск писем в Gmail. Используй когда пользователь просит найти письма, показать входящие, найти письмо от кого-то.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Поисковый запрос (например: 'from:ivan@gmail.com', 'subject:встреча', 'is:unread')"},
                "max_results": {"type": "integer", "description": "Максимум писем (по умолчанию 5)"}
            },
            "required": ["query"]
        }
    },
    {
        "name": "gmail_read",
        "description": "Читает конкретное письмо по ID. Используй после gmail_search чтобы прочитать содержимое письма.",
        "input_schema": {
            "type": "object",
            "properties": {
                "message_id": {"type": "string", "description": "ID письма из результатов gmail_search"}
            },
            "required": ["message_id"]
        }
    },
    {
        "name": "gmail_send",
        "description": "Отправляет письмо. Если пользователь прислал файл и просит отправить письмо — вложение прикрепится автоматически. Можешь отправить от имени подтверждённого псевдонима (Настройки Gmail → Аккаунты → «Отправлять письма как») через параметр from_email — например с hello@velabot.io вместо основного адреса.",
        "input_schema": {
            "type": "object",
            "properties": {
                "to": {"type": "string", "description": "Адрес получателя или несколько через запятую"},
                "subject": {"type": "string", "description": "Тема письма"},
                "body": {"type": "string", "description": "Текст письма"},
                "from_email": {"type": "string", "description": "Отправить ОТ ИМЕНИ этого адреса. Должен быть подтверждённым псевдонимом в Gmail (Отправлять письма как). Если не указан — уйдёт с основного адреса аккаунта."},
                "reply_to_id": {"type": "string", "description": "ID письма на которое отвечаем (необязательно)"}
            },
            "required": ["to", "subject", "body"]
        }
    },
    {
        "name": "gmail_trash",
        "description": "Перемещает письмо в корзину по ID. Используй когда пользователь хочет удалить письмо.",
        "input_schema": {
            "type": "object",
            "properties": {
                "message_id": {"type": "string", "description": "ID письма из результатов gmail_search"}
            },
            "required": ["message_id"]
        }
    },
    {
        "name": "gmail_trash_many",
        "description": "Перемещает несколько писем в корзину по результатам поиска. Используй когда нужно массово удалить письма по запросу.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Gmail поисковый запрос — все найденные письма уйдут в корзину"},
                "max_results": {"type": "integer", "description": "Максимум писем для удаления (по умолчанию 50)"}
            },
            "required": ["query"]
        }
    },
    {
        "name": "gmail_empty_trash",
        "description": "Полностью очищает корзину Gmail (безвозвратное удаление).",
        "input_schema": {"type": "object", "properties": {}, "required": []}
    },
    {
        "name": "gmail_empty_spam",
        "description": "Полностью очищает папку Спам в Gmail (безвозвратное удаление).",
        "input_schema": {"type": "object", "properties": {}, "required": []}
    },
    {
        "name": "gmail_mark_spam",
        "description": "Помечает письмо как спам и перемещает его в папку Спам. Используй когда пользователь хочет пометить письмо как спам.",
        "input_schema": {
            "type": "object",
            "properties": {
                "message_id": {"type": "string", "description": "ID письма"}
            },
            "required": ["message_id"]
        }
    },
    {
        "name": "gmail_unsubscribe",
        "description": "Отписывается от рассылки по ID письма. Извлекает заголовок List-Unsubscribe и выполняет отписку: HTTP-запрос если ссылка, или отправляет письмо если mailto. Используй когда пользователь хочет отписаться от рассылки.",
        "input_schema": {
            "type": "object",
            "properties": {
                "message_id": {"type": "string", "description": "ID письма рассылки"}
            },
            "required": ["message_id"]
        }
    },
    {
        "name": "open_url",
        "description": "Открывает URL и возвращает результат. Используй когда нужно перейти по ссылке из письма: подтвердить email, верифицировать аккаунт, активировать сервис, подтвердить действие. Claude сам извлекает нужную ссылку из письма через gmail_read и передает сюда.",
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "URL для перехода"},
                "method": {"type": "string", "description": "HTTP метод: GET (по умолчанию) или POST", "enum": ["GET", "POST"]}
            },
            "required": ["url"]
        }
    },
    {
        "name": "web_search",
        "description": "Поиск в интернете через Brave Search. Используй когда нужна актуальная информация, новости, факты, цены, погода и т.п.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Поисковый запрос"}
            },
            "required": ["query"]
        }
    },
    {
        "name": "drive_search",
        "description": "Ищет файлы и папки в Google Drive по названию или типу.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Что искать (название файла, часть названия)"},
                "file_type": {"type": "string", "description": "Тип файла: doc, sheet, pdf, folder, presentation (необязательно)"}
            },
            "required": ["query"]
        }
    },
    {
        "name": "drive_read",
        "description": "Читает содержимое текстового файла или Google Doc из Drive по ID.",
        "input_schema": {
            "type": "object",
            "properties": {
                "file_id": {"type": "string", "description": "ID файла из drive_search"}
            },
            "required": ["file_id"]
        }
    },
    {
        "name": "generate_image",
        "description": "Генерирует новое изображение по описанию (Nano Banana 2, хорошо пишет текст на картинке). Для правки присланного фото или прошлой картинки бери edit_image, не генерируй с нуля по описанию фото. Векторный SVG создавай через drive_create_doc. Промпт строишь сам и молча: детальный английский промпт в 1-3 предложения (объект, стиль, свет, композиция).",
        "input_schema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Детальный промпт на английском"},
                "size": {"type": "string", "description": "Размер: square (1:1), landscape (16:9), portrait (9:16). По умолчанию square."}
            },
            "required": ["prompt"]
        }
    },
    {
        "name": "edit_image",
        "description": "Правит фото: присланное пользователем или последнюю сгенерированную картинку (что свежее). Стиль (аниме, мультик, картина), фон, добавить или убрать деталь, восстановить старое или поврежденное фото (промпт «restore this old photo, remove scratches and stains, keep faces and composition»). Люди и объекты сохраняются, промпт описывает только изменение, на английском. Фото берется само.",
        "input_schema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Что изменить, на английском"},
                "from_original": {"type": "boolean", "description": "Править присланное фото, а не последнюю сгенерированную картинку: «исходное», «оригинал», «мое фото», «с начала»"}
            },
            "required": ["prompt"]
        }
    },
    {
        "name": "generate_video",
        "description": "Видео на 5 секунд: по описанию или оживление присланного фото (animate_photo=true на «оживи», «анимируй», «сделай видео из фото»). Промпт детальный английский: объект, движение, камера.",
        "input_schema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Детальный промпт на английском"},
                "animate_photo": {"type": "boolean", "description": "Оживить фото вместо ролика с нуля"},
                "from_original": {"type": "boolean", "description": "Оживить присланное фото, а не последнюю сгенерированную картинку"},
                "aspect": {"type": "string", "description": "9:16 (по умолчанию), 16:9, 1:1"}
            },
            "required": ["prompt"]
        }
    },
    {
        "name": "youtube_summary",
        "description": "Субтитры ролика YouTube по ссылке, для пересказа, разбора и ответа «стоит ли смотреть». Вызывай на ссылку youtube.com или youtu.be, когда просят пересказать, разобрать или ответить по ролику.",
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Ссылка на ролик"}
            },
            "required": ["url"]
        }
    },
    {
        "name": "drive_create_sheet",
        "description": "Создает новую таблицу Google Sheets в Drive.",
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Название таблицы"},
                "folder_id": {"type": "string", "description": "ID папки (необязательно)"}
            },
            "required": ["title"]
        }
    },
    {
        "name": "drive_create_slides",
        "description": "Создает новую презентацию Google Slides в Drive.",
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Название презентации"},
                "folder_id": {"type": "string", "description": "ID папки (необязательно)"}
            },
            "required": ["title"]
        }
    },
    {
        "name": "drive_create_folder",
        "description": "Создает папку в Google Drive.",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Название папки"},
                "parent_id": {"type": "string", "description": "ID родительской папки (необязательно, по умолчанию корень)"}
            },
            "required": ["name"]
        }
    },
    {
        "name": "drive_move_file",
        "description": "Перемещает файл в другую папку в Google Drive.",
        "input_schema": {
            "type": "object",
            "properties": {
                "file_id": {"type": "string", "description": "ID файла"},
                "folder_id": {"type": "string", "description": "ID папки назначения"}
            },
            "required": ["file_id", "folder_id"]
        }
    },
    {
        "name": "drive_delete",
        "description": "Удаляет файл или папку из Google Drive (перемещает в корзину).",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Название файла или папки"}
            },
            "required": ["query"]
        }
    },
    {
        "name": "drive_create_doc",
        "description": "Создает новый Google Doc с текстом.",
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Название документа"},
                "content": {"type": "string", "description": "Содержимое документа"}
            },
            "required": ["title"]
        }
    },
    {
        "name": "reminder_set",
        "description": "Устанавливает напоминание. Бот напишет пользователю в указанное время. Используй когда просят напомнить через N минут/часов или в конкретное время/дату. Для повторяющихся передавай repeat: 'daily' (каждый день), 'weekly' (каждую неделю), 'weekly_mon'..'weekly_sun' (по дню недели), 'every_Nh' (каждые N часов, N>=1), 'every_Nd' (каждые N дней, N>=1). Для разовых repeat не передавай.",
        "input_schema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Текст напоминания"},
                "datetime": {"type": "string", "description": "Когда напомнить — ISO формат YYYY-MM-DDTHH:MM или относительно: '+30m', '+2h', '+1d'"},
                "repeat": {"type": "string", "description": "Периодичность: daily, weekly, weekly_mon..weekly_sun, every_Nh, every_Nd. Только для повторяющихся."}
            },
            "required": ["text", "datetime"]
        }
    },
    {
        "name": "reminder_list",
        "description": "Показывает все активные напоминания пользователя.",
        "input_schema": {"type": "object", "properties": {}, "required": []}
    },
    {
        "name": "reminder_cancel",
        "description": "Отменяет напоминание. Три способа поиска (любой один): index (номер из reminder_list), text (часть текста), time (время срабатывания, формат HH:MM или YYYY-MM-DDTHH:MM). Пример: 'удали напоминание в 10 утра' → time='10:00'. Если сомнения — сначала reminder_list.",
        "input_schema": {
            "type": "object",
            "properties": {
                "index": {"type": "integer", "description": "Номер напоминания из reminder_list (начиная с 1)"},
                "text": {"type": "string", "description": "Часть текста напоминания для поиска (если не знаешь индекс)"},
                "time": {"type": "string", "description": "Время срабатывания напоминания (HH:MM или YYYY-MM-DDTHH:MM). 'удали в 10 утра' → time='10:00'"}
            }
        }
    },
    {
        "name": "reminder_reschedule",
        "description": "ПЕРЕНОСИТ существующее напоминание на новое время (НЕ отменяет и НЕ создает заново). Поиск того же напоминания: time (HH:MM), text (часть текста) или index. Новое время: delay_minutes — сдвиг от текущего (вперед +30, назад -15); new_time='18:00' — новое время того же дня; new_datetime='+2h'/'+1d' или дата YYYY-MM-DDTHH:MM для другого дня (в т.ч. раньше, напр. со среды на понедельник). ВСЕГДА используй этот инструмент для переноса, а не cancel+set. Повтор (repeat) сохраняется.",
        "input_schema": {
            "type": "object",
            "properties": {
                "index": {"type": "integer", "description": "Номер из reminder_list"},
                "text": {"type": "string", "description": "Часть текста напоминания для поиска"},
                "time": {"type": "string", "description": "Текущее время срабатывания (HH:MM) для поиска"},
                "delay_minutes": {"type": "integer", "description": "Сдвиг от текущего времени. Вперед положительное ('на 30 мин позже' → 30), назад отрицательное ('на 15 мин раньше' → -15)"},
                "new_time": {"type": "string", "description": "Новое время HH:MM того же дня. 'перенеси на 18:00' → '18:00'"},
                "new_datetime": {"type": "string", "description": "Для другого дня/даты: '+2h'/'+1d' или точная дата YYYY-MM-DDTHH:MM (вычисли из дня недели). Можно раньше, главное чтобы в будущем."}
            }
        }
    },
    {
        "name": "memory_save",
        "description": "Сохраняет важный факт о пользователе в долгосрочную память (хранится навсегда). Используй когда пользователь сообщает: адреса контрактов, тикеры которые он следит, предпочтения, имена, города, важные числа, любые данные которые стоит помнить в следующих сессиях.",
        "input_schema": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "Короткое название факта, например: 'testicle_contract', 'home_city', 'btc_stack'"},
                "value": {"type": "string", "description": "Значение факта"}
            },
            "required": ["key", "value"]
        }
    },
    {
        "name": "memory_list",
        "description": "Показывает все что сохранено в долгосрочной памяти о пользователе.",
        "input_schema": {"type": "object", "properties": {}, "required": []}
    },
    {
        "name": "memory_delete",
        "description": "Удаляет факт из долгосрочной памяти по ключу.",
        "input_schema": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "Ключ факта для удаления"}
            },
            "required": ["key"]
        }
    },
    {
        "name": "note_save",
        "description": (
            "Записывает короткую заметку в блокнот. Используй когда пользователь говорит: 'запиши', "
            "'заметка', 'запомни на потом', 'в блокнот', 'сохрани мысль', диктует список покупок или "
            "короткую идею. Блокнот — для быстрых записей самому себе. Если запись это ЗАДАЧА со сроком "
            "или делом, которое надо выполнить, используй Google Tasks (task_create), а не блокнот."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Текст заметки, до 300 знаков"}
            },
            "required": ["text"]
        }
    },
    {
        "name": "note_list",
        "description": "Показывает все заметки из блокнота с номерами. Используй на просьбы 'мои заметки', 'что в блокноте', 'покажи записи'.",
        "input_schema": {"type": "object", "properties": {}, "required": []}
    },
    {
        "name": "note_delete",
        "description": (
            "Удаляет заметки из блокнота: по номеру, по тексту, пачкой или все сразу. "
            "Используй на 'удали вторую заметку', 'убери про молоко', 'удали 1 и 3', 'очисти блокнот'."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "index": {"type": "integer", "description": "Номер заметки из списка (с единицы)"},
                "text": {"type": "string", "description": "Кусок текста заметки для поиска"},
                "indexes": {"type": "array", "items": {"type": "integer"}, "description": "Несколько номеров сразу"},
                "texts": {"type": "array", "items": {"type": "string"}, "description": "Несколько кусков текста сразу"},
                "all": {"type": "boolean", "description": "true — очистить блокнот полностью"}
            },
            "required": []
        }
    },
    {
        "name": "morning_digest_toggle",
        "description": "Включает или отключает утренний дайджест. ОБЯЗАТЕЛЬНО вызови этот инструмент когда пользователь говорит: 'включи дайджест', 'отключи дайджест', 'включи утренний дайджест', 'не присылай больше', 'верни дайджест', 'включи обратно', 'выключи'. Нельзя просто ответить словами — всегда вызывай инструмент.",
        "input_schema": {
            "type": "object",
            "properties": {
                "enabled": {"type": "boolean", "description": "true — включить, false — отключить"}
            },
            "required": ["enabled"]
        }
    },
    {
        "name": "morning_digest_status",
        "description": "Показывает текущий статус утреннего дайджеста (включен/отключен и время).",
        "input_schema": {"type": "object", "properties": {}, "required": []}
    },
    {
        "name": "morning_digest_set_time",
        "description": "Устанавливает время утреннего дайджеста. 'присылай дайджест в 8 утра' → hour=8, minute=0.",
        "input_schema": {
            "type": "object",
            "properties": {
                "hour": {"type": "integer", "description": "Час (0-23)"},
                "minute": {"type": "integer", "description": "Минуты (0-59), по умолчанию 0"}
            },
            "required": ["hour"]
        }
    },
    {
        "name": "morning_digest_section",
        "description": "Добавляет или убирает раздел из утреннего дайджеста. Используй когда пользователь говорит 'добавь погоду в дайджест', 'убери задачи', 'хочу видеть события из календаря' и т.п. ОБЯЗАТЕЛЬНО вызови инструмент — нельзя просто сказать что добавил. Для крипто-токенов и активов используй morning_digest_token, не этот инструмент.",
        "input_schema": {
            "type": "object",
            "properties": {
                "section": {"type": "string", "enum": ["weather", "calendar", "tasks"], "description": "weather=погода, calendar=события Google Calendar, tasks=задачи"},
                "enabled": {"type": "boolean", "description": "true — добавить раздел, false — убрать"}
            },
            "required": ["section", "enabled"]
        }
    },
    {
        "name": "morning_digest_token",
        "description": "Добавляет или убирает крипто-токен из утреннего дайджеста. Используй когда пользователь хочет отслеживать цену токена каждое утро: адрес контракта (pump.fun, Solana, EVM) или тикер (BTC, ETH, SOL). ОБЯЗАТЕЛЬНО вызови инструмент — нельзя говорить 'добавил в дайджест' без вызова этого инструмента.",
        "input_schema": {
            "type": "object",
            "properties": {
                "address_or_ticker": {"type": "string", "description": "Адрес контракта токена или тикер"},
                "name": {"type": "string", "description": "Название или символ токена для отображения"},
                "enabled": {"type": "boolean", "description": "true — добавить, false — убрать из дайджеста"}
            },
            "required": ["address_or_ticker", "enabled"]
        }
    },
    {
        "name": "alert_price_set",
        "description": "Устанавливает ценовое уведомление: напишет пользователю когда актив достигнет заданной цены. Используй для крипты (BTC, ETH, SOL, DOGE и др.), металлов (GC=F=золото, SI=F=серебро), индексов (^IXIC=NASDAQ, ^GSPC=S&P500) и акций (TSLA, AAPL и др.).",
        "input_schema": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string", "description": "Тикер актива: BTC, ETH, SOL, GC=F, ^IXIC, TSLA и т.д."},
                "target_price": {"type": "number", "description": "Целевая цена в USD"},
                "direction": {"type": "string", "enum": ["above", "below"], "description": "above — уведомить когда цена поднимется до, below — когда упадет до"}
            },
            "required": ["ticker", "target_price", "direction"]
        }
    },
    {
        "name": "alert_price_list",
        "description": "Показывает все активные ценовые уведомления пользователя.",
        "input_schema": {"type": "object", "properties": {}, "required": []}
    },
    {
        "name": "alert_price_cancel",
        "description": "Отменяет ценовое уведомление по номеру из alert_price_list (начиная с 1) или по тикеру.",
        "input_schema": {
            "type": "object",
            "properties": {
                "index": {"type": "integer", "description": "Номер уведомления из alert_price_list (начиная с 1)"},
                "ticker": {"type": "string", "description": "Тикер актива — удалит все уведомления по этому тикеру"}
            }
        }
    },
    {
        "name": "search_token",
        "description": "Ищет токен через DexScreener по названию, тикеру или адресу контракта. ВСЕГДА вызывай когда пользователь спрашивает цену токена которого нет в get_crypto_prices — независимо от того, дал он название, тикер или адрес. Никогда не проси пользователя уточнить тикер самостоятельно — сначала попробуй найти через этот инструмент.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Название токена, тикер (IRYNA, BONK, PEPE) или адрес контракта (0x... для EVM, 32-44 символа для Solana)"}
            },
            "required": ["query"]
        }
    },
    {
        "name": "get_crypto_prices",
        "description": "Получает курсы криптовалют к USD и курсы любых мировых валют друг к другу. ВСЕГДА используй этот инструмент когда спрашивают про курсы валют или крипты — не используй web_search для этого.",
        "input_schema": {
            "type": "object",
            "properties": {
                "coins": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Список криптовалют — тикеры (BTC, ETH, SOL, BNB, XRP, DOGE...) или CoinGecko ID (bitcoin, ethereum...). Оставь пустым если нужны только фиатные валюты."
                },
                "currencies": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Пары фиатных валют в формате 'FROM/TO', например: 'USD/KZT', 'EUR/RUB', 'USD/EUR'. Можно несколько."
                }
            },
            "required": []
        }
    },
    {
        "name": "get_market_price",
        "description": "Получает реальную цену акций, индексов, драгоценных металлов через Yahoo Finance. Используй для: золото (XAU/USD → тикер 'GC=F'), серебро ('SI=F'), нефть ('CL=F'), S&P500 ('^GSPC'), NASDAQ ('^IXIC'), Dow Jones ('^DJI'), Tesla ('TSLA'), Apple ('AAPL') и любых других тикеров. ВСЕГДА используй этот инструмент для акций, индексов и металлов — не используй web_search.",
        "input_schema": {
            "type": "object",
            "properties": {
                "tickers": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Список Yahoo Finance тикеров, например: ['GC=F', '^IXIC', 'TSLA']"
                }
            },
            "required": ["tickers"]
        }
    },
    {
        "name": "get_weather",
        "description": "Получает текущую погоду и прогноз на несколько дней для любого города.",
        "input_schema": {
            "type": "object",
            "properties": {
                "city": {"type": "string", "description": "Название города (например: Алматы, Москва, London)"},
                "forecast_days": {"type": "integer", "description": "Сколько дней прогноза (1-5). НЕ ПЕРЕДАВАЙ этот параметр если пользователь не просил прогноз явно. 'погода' = только текущая, forecast_days не передавать. 'прогноз на 3 дня' = forecast_days=3."},
                "skip_days": {"type": "integer", "description": "Сколько дней пропустить от завтра. 'послезавтра' = skip_days=1, days=1. 'через 3 дня' = skip_days=2, days=1. ТОЛЬКО для forecast_days, НЕ для hourly."},
                "hourly": {"type": "boolean", "description": "Вернуть почасовую разбивку (шаг 3 часа) с временем, температурой, описанием, вероятностью осадков и мм дождя. Используй когда спрашивают 'во сколько дождь', 'когда начнется/закончится дождь', 'дождь утром/днем/вечером'. Совмести с day_offset для выбора дня."},
                "day_offset": {"type": "integer", "description": "Для hourly: какой день — 0=сегодня (дефолт), 1=завтра, 2=послезавтра."}
            },
            "required": ["city"]
        }
    },
    {
        "name": "tasks_list",
        "description": "Показывает задачи из Google Tasks. Используй когда пользователь просит показать задачи, список дел, заметки.",
        "input_schema": {
            "type": "object",
            "properties": {
                "tasklist": {"type": "string", "description": "Название списка задач (по умолчанию основной список)"},
                "show_completed": {"type": "boolean", "description": "Показывать выполненные задачи (по умолчанию false)"}
            },
            "required": []
        }
    },
    {
        "name": "tasks_create",
        "description": "Создает новую задачу в Google Tasks.",
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Название задачи"},
                "notes": {"type": "string", "description": "Заметка / описание задачи (необязательно)"},
                "due": {"type": "string", "description": "Срок выполнения в формате YYYY-MM-DD (необязательно)"},
                "tasklist": {"type": "string", "description": "Название списка (по умолчанию основной)"}
            },
            "required": ["title"]
        }
    },
    {
        "name": "tasks_update",
        "description": "Обновляет существующую задачу в Google Tasks: меняет название, заметку или дописывает текст к существующей заметке. Используй когда нужно добавить информацию к уже существующей задаче/идее.",
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Название задачи для поиска (или часть названия)"},
                "new_title": {"type": "string", "description": "Новое название задачи (необязательно)"},
                "notes": {"type": "string", "description": "Новая заметка — полностью заменит существующую (необязательно)"},
                "append_notes": {"type": "string", "description": "Текст для добавления в конец существующей заметки (необязательно)"},
                "tasklist": {"type": "string", "description": "Название списка (необязательно, ищет во всех если не указан)"}
            },
            "required": ["title"]
        }
    },
    {
        "name": "tasks_delete",
        "description": "Удаляет задачу из Google Tasks по названию.",
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Название задачи для удаления (или часть названия)"},
                "tasklist": {"type": "string", "description": "Название списка (необязательно)"}
            },
            "required": ["title"]
        }
    },
    {
        "name": "tasks_delete_all",
        "description": "Удаляет ВСЕ задачи из списка Google Tasks. Используй когда пользователь просит 'очисти список', 'удали все задачи', 'очисти задачи'.",
        "input_schema": {
            "type": "object",
            "properties": {
                "tasklist": {"type": "string", "description": "Название списка (необязательно — если не указан, удаляет из всех списков)"}
            },
            "required": []
        }
    },
    {
        "name": "tasks_complete",
        "description": "Отмечает задачу как выполненную.",
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Название задачи (или часть названия)"},
                "tasklist": {"type": "string", "description": "Название списка (необязательно)"}
            },
            "required": ["title"]
        }
    },
    {
        "name": "tasks_search",
        "description": "Ищет задачи по тексту во всех списках.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Поисковый запрос"}
            },
            "required": ["query"]
        }
    },
    {
        "name": "calendar_delete_event",
        "description": "Удаляет событие из Google Calendar по названию и дате.",
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Название события для удаления"},
                "date": {"type": "string", "description": "Дата события YYYY-MM-DD"}
            },
            "required": ["title"]
        }
    },
    {
        "name": "gmail_send_draft",
        "description": "Отправляет черновик из Gmail Drafts. Используй когда Boris говорит 'отправь черновик' или 'отправь' после того как черновик письма уже создан. keyword — ключевое слово из темы черновика.",
        "input_schema": {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "Ключевое слово из темы черновика для поиска (необязательно — если черновик один, отправит его)"}
            },
            "required": []
        }
    },
    {
        "name": "read_webpage",
        "description": "Читает полное содержимое любой веб-страницы, включая React/Next.js сайты. Возвращает чистый текст/markdown. Используй когда пользователь присылает URL и просит прочитать, резюмировать, проанализировать сайт, лендинг, статью, документацию. Не использовать для confirmation-ссылок из писем — для них open_url.",
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "URL страницы для чтения"}
            },
            "required": ["url"]
        }
    },
    {
        "name": "find_places",
        "description": (
            "Найти места: рестораны, кафе, спа, парки, достопримечательности, магазины, аптеки и т.д. "
            "Вызывай при запросах 'найди', 'покажи', 'посоветуй', 'топ', 'лучшие' + тип места + город/рядом. "
            "По умолчанию возвращай 3 результата."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Что искать: тип места. Примеры: 'рестораны', 'спа', 'парки', 'аптеки'"},
                "location": {"type": "string", "description": "Город или район. Если указан use_saved_location — не нужен."},
                "limit": {"type": "integer", "description": "Число результатов 1-5. По умолчанию 3."},
                "use_saved_location": {
                    "type": "boolean",
                    "description": "true — использовать сохраненную геолокацию. Если пользователь говорит 'рядом со мной', 'рядом', 'поблизости'."
                },
                "sort_by_distance": {
                    "type": "boolean",
                    "description": "true — сортировать по расстоянию. Только когда НЕТ слов 'лучшие', 'топ'. Если есть 'лучшие' — не передавать."
                },
            },
            "required": ["query"],
        }
    },
    {
        "name": "search_flights",
        "description": "Ищет авиабилеты через Travelpayouts/Aviasales. Используй для любых запросов о рейсах, перелетах, авиабилетах — международных и внутренних. Результат возвращать ДОСЛОВНО без изменений.",
        "input_schema": {
            "type": "object",
            "properties": {
                "origin": {"type": "string", "description": "Город вылета (например: Алматы, Москва, ALA). Принимает название на русском или IATA-код."},
                "destination": {"type": "string", "description": "Город назначения (например: Дубай, Стамбул, DXB). Принимает название на русском или IATA-код."},
                "month": {"type": "string", "description": "Месяц перелета в формате YYYY-MM (например: 2026-05)"},
                "max_price": {"type": "number", "description": "Максимальная цена в USD (необязательно)"},
                "direct_only": {"type": "boolean", "description": "Только прямые рейсы (по умолчанию false)"},
                "airline": {"type": "string", "description": "Предпочтительная авиакомпания (необязательно, например: Air Astana, Turkish Airlines, Emirates)"},
                "departure_time": {"type": "string", "description": "Время вылета: утро / день / вечер / ночь (необязательно)"},
                "max_duration_hours": {"type": "number", "description": "Максимальное время в пути в часах (необязательно)"},
                "day_from": {"type": "integer", "description": "Вылет начиная с числа месяца (необязательно, 1-31)"},
                "day_to": {"type": "integer", "description": "Вылет не позже числа месяца (необязательно, 1-31)"},
                "round_trip": {"type": "boolean", "description": "Туда-обратно — один вызов возвращает обе части (по умолчанию false)"},
                "return_month": {"type": "string", "description": "Месяц обратного рейса в формате YYYY-MM, если отличается от основного (необязательно)"}
            },
            "required": ["origin", "destination", "month"]
        }
    },
    {
        "name": "notion_search",
        "description": "Поиск страниц и баз данных в Notion. Вызывай при любом запросе 'найди в Notion', 'поищи в ноушен', 'покажи что есть в Notion'. С пустым query — показывает все доступные страницы.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Поисковый запрос (можно пустой — тогда вернет все)"},
                "filter_type": {"type": "string", "enum": ["page", "database"], "description": "Фильтр: page или database. Опционально."}
            },
            "required": ["query"]
        }
    },
    {
        "name": "notion_get_page",
        "description": "Прочитать содержимое страницы Notion по ID. НИКОГДА не говори 'открой в Notion' — всегда читай через этот инструмент.",
        "input_schema": {
            "type": "object",
            "properties": {
                "page_id": {"type": "string", "description": "ID страницы из notion_search"}
            },
            "required": ["page_id"]
        }
    },
    {
        "name": "notion_create_page",
        "description": "Создать новую страницу в Notion. parent_id — ID родительской страницы или базы данных.",
        "input_schema": {
            "type": "object",
            "properties": {
                "parent_id": {"type": "string", "description": "ID родительской страницы или БД"},
                "title": {"type": "string", "description": "Название страницы"},
                "content": {"type": "string", "description": "Текст содержимого (параграфы через пустую строку). Опционально."}
            },
            "required": ["parent_id", "title"]
        }
    },
    {
        "name": "notion_update_page",
        "description": "Добавить текст в конец страницы Notion.",
        "input_schema": {
            "type": "object",
            "properties": {
                "page_id": {"type": "string", "description": "ID страницы из notion_search или notion_get_page"},
                "content": {"type": "string", "description": "Текст для добавления"}
            },
            "required": ["page_id", "content"]
        }
    },
    {
        "name": "notion_create_entry",
        "description": "Создать запись в базе данных Notion.",
        "input_schema": {
            "type": "object",
            "properties": {
                "database_id": {"type": "string", "description": "ID базы данных из notion_search"},
                "title": {"type": "string", "description": "Название записи"}
            },
            "required": ["database_id", "title"]
        }
    },
    {
        "name": "notion_archive",
        "description": "Архивировать (удалить) страницу или запись в Notion.",
        "input_schema": {
            "type": "object",
            "properties": {
                "page_id": {"type": "string", "description": "ID страницы из notion_search"}
            },
            "required": ["page_id"]
        }
    },
    {
        "name": "tg_list_channels",
        "description": "Показать список Telegram-каналов на которые подписан пользователь. Вызывай при запросе 'покажи мои каналы', 'какие каналы'.",
        "input_schema": {"type": "object", "properties": {}, "required": []}
    },
    {
        "name": "tg_read_channel",
        "description": "Прочитать посты из Telegram-канала за N дней и резюмировать. days=0 — только последний пост. Вызывай при 'о чем пишут в @канал', 'что нового в канале за неделю'.",
        "input_schema": {
            "type": "object",
            "properties": {
                "channel": {"type": "string", "description": "Username или название канала (например @channelname или 'Ведомости')"},
                "days": {"type": "integer", "description": "За сколько дней (0 = только последний пост, максимум 30)", "minimum": 0, "maximum": 30}
            },
            "required": ["channel", "days"]
        }
    },
    {
        "name": "agent_task",
        "description": "Отложенная задача: когда наступит условие (цена или время), ассистент сам выполнит действие. Вызывай, когда просят не просто сообщить, а СДЕЛАТЬ что-то при событии: «когда биткоин упадет до 90000, запиши цену в блокнот и пришли вывод». Только уведомить о цене = alert_price_set, только напомнить = reminder_set. action: set, list, cancel. task передавай словами пользователя.",
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["set", "list", "cancel"]},
                "task": {"type": "string", "description": "What to do when the condition fires, in the user's own words"},
                "condition_type": {"type": "string", "enum": ["price", "time"]},
                "ticker": {"type": "string"},
                "target_price": {"type": "number"},
                "direction": {"type": "string", "enum": ["above", "below"]},
                "datetime": {"type": "string", "description": "time: ISO local Almaty time, e.g. 2026-12-05T09:00"},
                "index": {"type": "integer", "description": "Task number for action=cancel"},
                "text": {"type": "string", "description": "Task text fragment for action=cancel"}
            },
            "required": ["action"]
        }
    },
    {
        "name": "make_stickers",
        "description": "Делает из присланного фото стикерпак Telegram из 5 эмоций (радость, смех, грусть, злость, любовь) и присылает кнопку добавления. Вызывай на просьбы про стикеры и стикерпак, когда фото уже прислано. Фото нет: попроси прислать фото, где лицо видно крупно.",
        "input_schema": {"type": "object", "properties": {}}
    },
    {
        "name": "create_pdf",
        "description": "Отправляет ответ файлом PDF. Вызывай ТОЛЬКО когда просят PDF («сделай PDF», «пришли файлом PDF», «оформи в PDF»). В content пиши полный готовый текст (Markdown: #, списки, | таблицы |, **жирный**), файл уходит в чат сам.",
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Короткий заголовок, он же имя файла"},
                "content": {"type": "string", "description": "Полный текст документа в Markdown"}
            },
            "required": ["title", "content"]
        }
    },
    {
        "name": "gmail_save_draft",
        "description": "Сохранить письмо как черновик в Gmail без отправки. Используй когда говорят 'подготовь черновик', 'сохрани как черновик', 'я сам отправлю'.",
        "input_schema": {
            "type": "object",
            "properties": {
                "to": {"type": "string", "description": "Email получателя"},
                "subject": {"type": "string", "description": "Тема письма"},
                "body": {"type": "string", "description": "Текст письма"}
            },
            "required": ["to", "subject", "body"]
        }
    }
]

# ── Tool execution ────────────────────────────────────────────────────────────

async def execute_tool(name: str, tool_input: dict, user_id: int = None) -> str:
    logger.info(f"Tool: {name}({json.dumps(tool_input, ensure_ascii=False)})")

    if name == "get_current_datetime":
        now = now_local()
        days = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
        return f"{now.strftime('%d.%m.%Y')}, {days[now.weekday()]}, {now.strftime('%H:%M')}"

    if name == "gmail_search":
        try:
            import base64
            service = get_gmail_service()
            query = tool_input["query"]
            max_results = tool_input.get("max_results", 5)
            result = service.users().messages().list(userId="me", q=query, maxResults=max_results).execute()
            messages = result.get("messages", [])
            if not messages:
                return "Писем не найдено."
            output = []
            for msg in messages:
                m = service.users().messages().get(userId="me", id=msg["id"], format="metadata",
                    metadataHeaders=["From", "Subject", "Date"]).execute()
                headers = {h["name"]: h["value"] for h in m["payload"]["headers"]}
                output.append(f"ID: {msg['id']}\nОт: {headers.get('From','?')}\nТема: {headers.get('Subject','?')}\nДата: {headers.get('Date','?')}")
            return "\n\n".join(output)
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "gmail_read":
        try:
            import base64, re as _re
            service = get_gmail_service()
            msg = service.users().messages().get(userId="me", id=tool_input["message_id"], format="full").execute()
            headers = {h["name"]: h["value"] for h in msg["payload"]["headers"]}

            def extract_parts(payload):
                """Рекурсивно собирает (plain_text, html_text) из любой вложенности."""
                plain, html = "", ""
                if "parts" in payload:
                    for part in payload["parts"]:
                        p, h = extract_parts(part)
                        plain = plain or p
                        html = html or h
                else:
                    data = payload.get("body", {}).get("data", "")
                    if data:
                        text = base64.urlsafe_b64decode(data).decode("utf-8", errors="ignore")
                        if payload.get("mimeType") == "text/plain":
                            plain = text
                        elif payload.get("mimeType") == "text/html":
                            html = text
                return plain, html

            plain, html = extract_parts(msg["payload"])
            if plain:
                body = plain
            elif html:
                # Убираем style/script блоки целиком вместе с содержимым
                body = _re.sub(r'<style[^>]*>.*?</style>', '', html, flags=_re.DOTALL | _re.IGNORECASE)
                body = _re.sub(r'<script[^>]*>.*?</script>', '', body, flags=_re.DOTALL | _re.IGNORECASE)
                # Извлекаем href-ссылки из <a> тегов ДО снятия тегов
                links = _re.findall(r'<a[^>]+href=["\']([^"\']{10,})["\'][^>]*>(.*?)</a>', body, _re.IGNORECASE | _re.DOTALL)
                # Извлекаем form action URLs
                form_actions = _re.findall(r'<form[^>]+action=["\']([^"\']{10,})["\']', body, _re.IGNORECASE)
                # Заменяем <br>, <p>, <tr>, <li> на переносы для читаемости
                body = _re.sub(r'<(br|p|tr|li)[^>]*>', '\n', body, flags=_re.IGNORECASE)
                # Снимаем оставшиеся теги
                body = _re.sub(r'<[^>]+>', '', body)
                # Декодируем HTML entities
                body = body.replace('&nbsp;', ' ').replace('&amp;', '&').replace('&lt;', '<').replace('&gt;', '>').replace('&quot;', '"')
                body = _re.sub(r'[ \t]+', ' ', body)
                body = _re.sub(r'\n{3,}', '\n\n', body).strip()
                # Добавляем извлеченные ссылки в конец (исключаем только пиксели/картинки)
                skip_ext = ('.gif', '.png', '.jpg', '.jpeg', '.svg', '.ico', '.woff')
                collected = []
                for url, raw_text in links:
                    if not url.startswith('http'):
                        continue
                    if any(url.lower().endswith(e) for e in skip_ext):
                        continue
                    text = _re.sub(r'<[^>]+>', '', raw_text).strip()[:60] or url[:60]
                    collected.append((text, url))
                for url in form_actions:
                    if url.startswith('http'):
                        collected.append(('(форма)', url))
                if collected:
                    body += "\n\n[Ссылки из письма:]\n" + "\n".join(f"- {text}: {url}" for text, url in collected[:15])
            else:
                body = "(текст письма не удалось извлечь)"

            return f"От: {headers.get('From','?')}\nКому: {headers.get('To','?')}\nТема: {headers.get('Subject','?')}\nДата: {headers.get('Date','?')}\n\n{body[:4000]}"
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "gmail_send":
        try:
            import base64
            from email.mime.text import MIMEText
            from email.mime.multipart import MIMEMultipart
            from email.mime.base import MIMEBase
            from email import encoders
            import time as _t
            service = get_gmail_service()

            # Дедуп: если ровно такое же письмо (кому/тема/текст) отправлено <120с назад —
            # не дублируем. Защита от повторного вызова gmail_send за один прогон модели.
            _sig = f"{tool_input.get('to','')}|{tool_input.get('subject','')}|{tool_input.get('body','')}"
            if user_id:
                _prev = _last_email_sent.get(user_id)
                if _prev and _prev[0] == _sig and _t.time() - _prev[1] < 120:
                    return "Это письмо только что было отправлено — не дублирую."

            # Проверяем есть ли вложения от пользователя (одно или список)
            raw_att = _pending_attachments.pop(user_id, None) if user_id else None
            if raw_att is None:
                attachments = []
            elif isinstance(raw_att, list):
                attachments = raw_att
            else:
                attachments = [raw_att]

            if attachments:
                msg = MIMEMultipart()
                msg.attach(MIMEText(tool_input["body"], "plain", "utf-8"))
                for att in attachments:
                    part = MIMEBase("application", "octet-stream")
                    part.set_payload(att["bytes"])
                    encoders.encode_base64(part)
                    part.add_header("Content-Disposition", f'attachment; filename="{att["filename"]}"')
                    part.add_header("Content-Type", att["mime"])
                    msg.attach(part)
            else:
                msg = MIMEText(tool_input["body"], "plain", "utf-8")

            msg["to"] = tool_input["to"]
            msg["subject"] = tool_input["subject"]

            # Отправка от имени псевдонима (Отправлять письма как). Проверяем что алиас
            # реально подтверждён — иначе честно говорим правду, а не выдумываем ограничение.
            from_email = (tool_input.get("from_email") or "").strip()
            if from_email:
                try:
                    aliases = service.users().settings().sendAs().list(userId="me").execute().get("sendAs", [])
                except Exception:
                    aliases = []
                usable = {a["sendAsEmail"].lower(): a for a in aliases
                          if a.get("isPrimary") or a.get("verificationStatus") == "accepted"}
                if from_email.lower() in usable:
                    display = usable[from_email.lower()].get("displayName")
                    msg["from"] = f'{display} <{from_email}>' if display else from_email
                else:
                    verified = ", ".join(sorted(usable.keys())) or "нет ни одного подтверждённого"
                    return (f"Не могу отправить от {from_email} — этот адрес не подтверждён как псевдоним "
                            f"в Gmail (Настройки → Аккаунты → Отправлять письма как). "
                            f"Подтверждённые адреса: {verified}.")

            if tool_input.get("reply_to_id"):
                original = service.users().messages().get(userId="me", id=tool_input["reply_to_id"], format="metadata",
                    metadataHeaders=["Message-ID", "Subject"]).execute()
                headers = {h["name"]: h["value"] for h in original["payload"]["headers"]}
                msg["In-Reply-To"] = headers.get("Message-ID", "")
                msg["References"] = headers.get("Message-ID", "")

            raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
            body = {"raw": raw}
            if tool_input.get("reply_to_id"):
                thread = service.users().messages().get(userId="me", id=tool_input["reply_to_id"], format="minimal").execute()
                body["threadId"] = thread.get("threadId")
            service.users().messages().send(userId="me", body=body).execute()
            if user_id:
                _last_email_sent[user_id] = (_sig, _t.time())
            result = f"Письмо отправлено на {tool_input['to']}"
            result += f" от {from_email}." if from_email else "."
            if attachments:
                names = ", ".join(a["filename"] for a in attachments)
                result += f" Вложения: {names}."
            return result
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "gmail_trash":
        try:
            service = get_gmail_service()
            service.users().messages().trash(userId="me", id=tool_input["message_id"]).execute()
            return "Письмо перемещено в корзину."
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "gmail_mark_spam":
        try:
            service = get_gmail_service()
            service.users().messages().modify(
                userId="me",
                id=tool_input["message_id"],
                body={"addLabelIds": ["SPAM"], "removeLabelIds": ["INBOX"]}
            ).execute()
            return "Письмо помечено как спам и перемещено в папку Спам."
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "gmail_unsubscribe":
        try:
            import re as _re, base64
            from email.mime.text import MIMEText

            def extract_body_parts(payload):
                plain, html = "", ""
                if "parts" in payload:
                    for part in payload["parts"]:
                        p, h = extract_body_parts(part)
                        plain = plain or p
                        html = html or h
                else:
                    data = payload.get("body", {}).get("data", "")
                    if data:
                        text = base64.urlsafe_b64decode(data).decode("utf-8", errors="ignore")
                        if payload.get("mimeType") == "text/plain":
                            plain = text
                        elif payload.get("mimeType") == "text/html":
                            html = text
                return plain, html

            service = get_gmail_service()
            msg = service.users().messages().get(userId="me", id=tool_input["message_id"], format="full").execute()
            hdrs = {h["name"]: h["value"] for h in msg["payload"]["headers"]}
            unsub = hdrs.get("List-Unsubscribe", "")
            subject = hdrs.get("Subject", "")
            sender = hdrs.get("From", "")

            # Шаг 1: заголовок List-Unsubscribe
            urls = _re.findall(r'<([^>]+)>', unsub) if unsub else []
            http_url = next((u for u in urls if u.startswith("http")), None)
            mailto = next((u for u in urls if u.startswith("mailto:")), None)

            # Шаг 2: если заголовка нет — ищем ссылку в теле письма
            if not http_url and not mailto:
                _, html_body = extract_body_parts(msg["payload"])
                plain_body = msg.get("snippet", "")
                # Ищем href рядом со словом unsubscribe/отписаться
                body_urls = _re.findall(
                    r'href=["\']([^"\']+)["\'][^>]*>[^<]*(?:unsubscribe|отписаться|opt.?out)[^<]*<',
                    html_body, _re.IGNORECASE
                )
                if not body_urls:
                    # Обратный порядок: текст ссылки → href
                    body_urls = _re.findall(
                        r'href=["\']([^"\']{20,}unsubscri[^"\']*)["\']',
                        html_body, _re.IGNORECASE
                    )
                if body_urls:
                    http_url = body_urls[0]

            if http_url:
                resp = requests.get(http_url, timeout=15, allow_redirects=True,
                    headers={"User-Agent": "Mozilla/5.0"})
                if resp.status_code >= 400:
                    post_data = hdrs.get("List-Unsubscribe-Post", "List-Unsubscribe=One-Click")
                    resp = requests.post(http_url, data=post_data, timeout=15,
                        headers={"User-Agent": "Mozilla/5.0", "Content-Type": "application/x-www-form-urlencoded"})
                return f"Отписка выполнена (HTTP {resp.status_code}). Рассылка: {subject} от {sender}."
            elif mailto:
                addr = mailto.replace("mailto:", "").split("?")[0]
                subj_match = _re.search(r'subject=([^&]+)', mailto)
                mail_subj = subj_match.group(1) if subj_match else "Unsubscribe"
                mail_msg = MIMEText("", "plain", "utf-8")
                mail_msg["To"] = addr
                mail_msg["Subject"] = mail_subj
                raw = base64.urlsafe_b64encode(mail_msg.as_bytes()).decode()
                service.users().messages().send(userId="me", body={"raw": raw}).execute()
                return f"Письмо-запрос на отписку отправлено на {addr}. Рассылка: {subject} от {sender}."
            else:
                return f"Ссылка для отписки не найдена ни в заголовках, ни в теле письма. Рассылка: {subject} от {sender}. Придется открыть письмо вручную."
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "open_url":
        try:
            import re as _re
            url = tool_input["url"]
            method = tool_input.get("method", "GET").upper()
            headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
            if method == "POST":
                resp = requests.post(url, timeout=15, allow_redirects=True, headers=headers)
            else:
                resp = requests.get(url, timeout=15, allow_redirects=True, headers=headers)
            # Извлечь заголовок страницы из HTML
            title_match = _re.search(r'<title[^>]*>([^<]{1,200})</title>', resp.text, _re.IGNORECASE)
            title = title_match.group(1).strip() if title_match else ""
            # Краткий текст страницы (без тегов)
            text = _re.sub(r'<[^>]+>', ' ', resp.text)
            text = _re.sub(r'\s+', ' ', text).strip()[:300]
            result = f"HTTP {resp.status_code} | URL: {resp.url}"
            if title:
                result += f"\nЗаголовок: {title}"
            if text:
                result += f"\nСодержимое: {text}"
            return result
        except Exception as e:
            return f"Ошибка при открытии URL: {e}"

    if name == "gmail_trash_many":
        try:
            service = get_gmail_service()
            query = tool_input["query"]
            max_results = tool_input.get("max_results", 50)
            result = service.users().messages().list(userId="me", q=query, maxResults=max_results).execute()
            messages = result.get("messages", [])
            if not messages:
                return "Писем по запросу не найдено."
            for msg in messages:
                service.users().messages().trash(userId="me", id=msg["id"]).execute()
            return f"Перемещено в корзину: {len(messages)} писем."
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "gmail_empty_trash":
        try:
            service = get_gmail_service()
            service.users().messages().batchDelete(userId="me", body={"ids": []})
            # Используем правильный метод — emptyTrash если доступен, иначе через список
            # Gmail API не имеет emptyTrash, удаляем через поиск in:trash
            result = service.users().messages().list(userId="me", q="in:trash", maxResults=500).execute()
            messages = result.get("messages", [])
            if not messages:
                return "Корзина уже пуста."
            ids = [m["id"] for m in messages]
            service.users().messages().batchDelete(userId="me", body={"ids": ids}).execute()
            return f"Корзина очищена: удалено {len(ids)} писем."
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "gmail_empty_spam":
        try:
            service = get_gmail_service()
            result = service.users().messages().list(userId="me", q="in:spam", maxResults=500).execute()
            messages = result.get("messages", [])
            if not messages:
                return "Спам уже пуст."
            ids = [m["id"] for m in messages]
            service.users().messages().batchDelete(userId="me", body={"ids": ids}).execute()
            return f"Спам очищен: удалено {len(ids)} писем."
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "drive_search":
        try:
            service = get_drive_service()
            q_parts = [f"name contains '{tool_input['query']}'", "trashed = false"]
            type_map = {
                "doc": "application/vnd.google-apps.document",
                "sheet": "application/vnd.google-apps.spreadsheet",
                "presentation": "application/vnd.google-apps.presentation",
                "folder": "application/vnd.google-apps.folder",
                "pdf": "application/pdf",
            }
            if tool_input.get("file_type") and tool_input["file_type"] in type_map:
                q_parts.append(f"mimeType = '{type_map[tool_input['file_type']]}'")
            results = service.files().list(
                q=" and ".join(q_parts),
                fields="files(id, name, mimeType, modifiedTime, size)",
                orderBy="modifiedTime desc",
                pageSize=10
            ).execute()
            files = results.get("files", [])
            if not files:
                return "Файлы не найдены."
            lines = []
            for f in files:
                mt = f.get("modifiedTime", "")[:10]
                lines.append(f"ID: {f['id']}\n{f['name']} ({mt})")
            return "\n\n".join(lines)
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "edit_image":
        # Правка присланного или последнего сгенерированного фото на Nano Banana 2 edit,
        # как в VELA (src/modules/image_generation.py). Раньше: flux img2img, а инструмента
        # не было в TOOLS, правка фото не работала вовсе (04.12.2026)
        try:
            import fal_client
            os.environ["FAL_KEY"] = os.getenv("FAL_API_KEY", "")
            src = tool_input.get("image_url") or await _source_image_url(
                user_id, bool(tool_input.get("from_original")))
            if not src:
                return "Фото для правки нет. Попроси прислать фото."
            result = await fal_client.run_async(
                IMAGE_EDIT_MODEL,
                arguments={"prompt": tool_input["prompt"], "image_urls": [src],
                           "resolution": "1K", "num_images": 1},
            )
            images = result.get("images", [])
            if not images:
                return "Не удалось изменить изображение."
            return f"IMAGE_URL:{images[0]['url']}"
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "generate_image":
        try:
            import fal_client
            os.environ["FAL_KEY"] = os.getenv("FAL_API_KEY", "")
            aspect = {"square": "1:1", "landscape": "16:9", "portrait": "9:16"}.get(
                tool_input.get("size", "square"), "1:1")
            result = await fal_client.run_async(
                IMAGE_MODEL,
                arguments={"prompt": tool_input["prompt"], "aspect_ratio": aspect,
                           "resolution": "1K", "num_images": 1},
            )
            images = result.get("images", [])
            if not images:
                return "Не удалось сгенерировать изображение."
            return f"IMAGE_URL:{images[0]['url']}"
        except Exception as e:
            return f"Ошибка генерации: {e}"

    if name == "make_stickers":
        try:
            return await _make_sticker_pack(user_id)
        except Exception as e:
            logger.error(f"make_stickers: {e}", exc_info=True)
            return "😔 Не получилось нарисовать стикеры по этому фото. Попробуй другое фото, где лицо видно крупно."

    if name == "create_pdf":
        try:
            from pdf_export import render_pdf, safe_filename
            data, pages = await asyncio.to_thread(render_pdf, tool_input.get("title", ""), tool_input.get("content", ""))
            _pending_pdf[user_id] = (data, safe_filename(tool_input.get("title", "")))
            return f"PDF_READY:{pages}"
        except Exception as e:
            logger.error(f"create_pdf: {e}", exc_info=True)
            return f"Не удалось сделать PDF: {e}"

    if name == "generate_video":
        # Ролик 5 с из текста или оживление фото, Seedance 2.0, как в VELA
        try:
            import fal_client
            os.environ["FAL_KEY"] = os.getenv("FAL_API_KEY", "")
            prompt = tool_input["prompt"]
            if tool_input.get("animate_photo"):
                src = await _source_image_url(user_id, bool(tool_input.get("from_original")))
                if not src:
                    return "Фото для оживления нет. Попроси прислать фото."
                result = await fal_client.run_async(VIDEO_I2V_MODEL, arguments={
                    "prompt": prompt, "image_url": src, "duration": "5",
                    "resolution": "720p", "generate_audio": False})
            else:
                aspect = tool_input.get("aspect", "9:16")
                result = await fal_client.run_async(VIDEO_T2V_MODEL, arguments={
                    "prompt": prompt, "duration": "5", "resolution": "720p",
                    "aspect_ratio": aspect if aspect in ("16:9", "9:16", "1:1") else "9:16",
                    "generate_audio": False})
            url = ((result or {}).get("video") or {}).get("url")
            return f"VIDEO_URL:{url}" if url else "Не удалось сгенерировать видео."
        except Exception as e:
            return f"Ошибка генерации видео: {e}"

    if name == "drive_create_sheet":
        try:
            service = get_drive_service()
            meta = {"name": tool_input["title"], "mimeType": "application/vnd.google-apps.spreadsheet"}
            if tool_input.get("folder_id"):
                meta["parents"] = [tool_input["folder_id"]]
            f = service.files().create(body=meta, fields="id, name").execute()
            return f"Таблица создана: {f['name']} (ID: {f['id']})"
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "drive_create_slides":
        try:
            service = get_drive_service()
            meta = {"name": tool_input["title"], "mimeType": "application/vnd.google-apps.presentation"}
            if tool_input.get("folder_id"):
                meta["parents"] = [tool_input["folder_id"]]
            f = service.files().create(body=meta, fields="id, name").execute()
            return f"Презентация создана: {f['name']} (ID: {f['id']})"
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "drive_create_folder":
        try:
            service = get_drive_service()
            meta = {"name": tool_input["name"], "mimeType": "application/vnd.google-apps.folder"}
            if tool_input.get("parent_id"):
                meta["parents"] = [tool_input["parent_id"]]
            f = service.files().create(body=meta, fields="id, name").execute()
            return f"Папка создана: {f['name']} (ID: {f['id']})"
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "drive_move_file":
        try:
            service = get_drive_service()
            file_id = tool_input["file_id"]
            folder_id = tool_input["folder_id"]
            f = service.files().get(fileId=file_id, fields="parents").execute()
            prev_parents = ",".join(f.get("parents", []))
            service.files().update(
                fileId=file_id,
                addParents=folder_id,
                removeParents=prev_parents,
                fields="id, name"
            ).execute()
            return "Файл перемещен."
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "drive_delete":
        try:
            service = get_drive_service()
            results = service.files().list(
                q=f"name contains '{tool_input['query']}' and trashed = false",
                fields="files(id, name)", pageSize=1
            ).execute()
            files = results.get("files", [])
            if not files:
                return f"Файл «{tool_input['query']}» не найден."
            f = files[0]
            service.files().update(fileId=f["id"], body={"trashed": True}).execute()
            return f"Удалено в корзину: «{f['name']}»"
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "drive_read":
        try:
            service = get_drive_service()
            file_id = tool_input["file_id"]
            meta = service.files().get(fileId=file_id, fields="mimeType, name").execute()
            mime = meta["mimeType"]

            if mime == "application/vnd.google-apps.document":
                content = service.files().export(fileId=file_id, mimeType="text/plain").execute()
                text = content.decode("utf-8")
                truncated = len(text) > 4000
                return text[:4000] + ("\n\n⚠ Документ слишком большой — показаны первые 4000 символов." if truncated else "")
            elif mime == "application/vnd.google-apps.spreadsheet":
                content = service.files().export(fileId=file_id, mimeType="text/csv").execute()
                text = content.decode("utf-8")
                truncated = len(text) > 4000
                return text[:4000] + ("\n\n⚠ Таблица большая — показаны первые 4000 символов для анализа." if truncated else "")
            elif mime == "text/plain":
                content = service.files().get_media(fileId=file_id).execute()
                text = content.decode("utf-8")
                truncated = len(text) > 4000
                return text[:4000] + ("\n\n⚠ Файл слишком большой — показаны первые 4000 символов." if truncated else "")
            else:
                return "😔 Этот файл с Google Drive проанализировать не могу — работаю только с Google Docs и Google Sheets которые уже там. Отправь другой формат файла прямо в чат, и я помогу."
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "drive_create_doc":
        try:
            from googleapiclient.http import MediaInMemoryUpload
            service = get_drive_service()
            title = tool_input["title"]
            content = tool_input.get("content", "")
            file_meta = {"name": title, "mimeType": "application/vnd.google-apps.document"}
            media = MediaInMemoryUpload(content.encode("utf-8"), mimetype="text/plain")
            f = service.files().create(body=file_meta, media_body=media, fields="id, name").execute()
            return f"Документ создан: {f['name']} (ID: {f['id']})"
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "reminder_set":
        try:
            text = tool_input["text"]
            dt_str = tool_input["datetime"]
            user_tz = get_user_tz(user_id)
            now = datetime.now(user_tz)

            if dt_str.startswith("+"):
                match = re.match(r'\+(\d+)([mhd])', dt_str)
                if match:
                    val, unit = int(match.group(1)), match.group(2)
                    from datetime import timedelta
                    delta = {"m": timedelta(minutes=val), "h": timedelta(hours=val), "d": timedelta(days=val)}[unit]
                    remind_at = now + delta
                else:
                    return "Неверный формат времени. Используй +30m, +2h, +1d или YYYY-MM-DDTHH:MM"
            else:
                remind_at = user_tz.localize(datetime.fromisoformat(dt_str))

            repeat = tool_input.get("repeat") or None
            entry = {"text": text, "at": remind_at.isoformat(), "done": False}
            if repeat:
                entry["repeat"] = repeat
            reminders = get_reminders(user_id)
            reminders.append(entry)
            save_reminders(user_id, reminders)
            _wd = {"mon":"пн","tue":"вт","wed":"ср","thu":"чт","fri":"пт","sat":"сб","sun":"вс"}
            if not repeat:
                repeat_suffix = ""
            elif repeat == "daily":
                repeat_suffix = " (каждый день)"
            elif repeat == "weekly":
                repeat_suffix = " (каждую неделю)"
            elif repeat.startswith("weekly_"):
                repeat_suffix = f" (по {_wd.get(repeat[7:], repeat[7:])})"
            elif repeat.startswith("every_") and repeat.endswith("h"):
                repeat_suffix = f" (каждые {max(1, int(repeat[6:-1]))} ч)"
            elif repeat.startswith("every_") and repeat.endswith("d"):
                repeat_suffix = f" (каждые {max(1, int(repeat[6:-1]))} дн.)"
            else:
                repeat_suffix = ""
            return f"Напоминание установлено на {remind_at.strftime('%d.%m.%Y %H:%M')}: {text}{repeat_suffix}"
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "reminder_list":
        try:
            reminders = get_reminders(user_id)
            active = [(i, r) for i, r in enumerate(reminders) if not r.get("done")]
            if not active:
                return "Активных напоминаний нет."
            user_tz = get_user_tz(user_id)
            now = datetime.now(user_tz)
            lines = []
            for idx, (_, r) in enumerate(active, 1):
                dt = datetime.fromisoformat(r["at"]).astimezone(user_tz)
                repeat_mark = " 🔁" if r.get("repeat") else ""
                lines.append(f"{idx}. {r['text']} — {_format_when_human(dt, now)}{repeat_mark}")
            return "\n".join(lines)
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "reminder_cancel":
        try:
            reminders = get_reminders(user_id)
            active = [(i, r) for i, r in enumerate(reminders) if not r.get("done")]
            if not active:
                return "Нет активных напоминаний."
            real_idx, r = None, None
            if "time" in tool_input and tool_input["time"]:
                search_time = tool_input["time"]
                user_tz = get_user_tz(user_id)
                for i, rem in active:
                    rem_dt = datetime.fromisoformat(rem["at"]).astimezone(user_tz)
                    rem_hm = rem_dt.strftime("%H:%M")
                    rem_full = rem_dt.strftime("%Y-%m-%dT%H:%M")
                    if search_time in (rem_hm, rem_full):
                        real_idx, r = i, rem
                        break
                if real_idx is None:
                    return f"Напоминание на время '{search_time}' не найдено."
            elif "text" in tool_input and tool_input["text"]:
                search = tool_input["text"].lower()
                for i, rem in active:
                    if search in rem["text"].lower():
                        real_idx, r = i, rem
                        break
                if real_idx is None:
                    return f"Напоминание с текстом '{tool_input['text']}' не найдено."
            elif "index" in tool_input:
                idx = tool_input["index"] - 1
                if idx < 0 or idx >= len(active):
                    return "Напоминание не найдено."
                real_idx, r = active[idx]
            else:
                return "Укажи index или text для отмены."
            reminders[real_idx]["done"] = True
            save_reminders(user_id, reminders)
            return f"Напоминание отменено: {r['text']}"
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "reminder_reschedule":
        try:
            from datetime import timedelta
            reminders = get_reminders(user_id)
            active = [(i, r) for i, r in enumerate(reminders) if not r.get("done")]
            if not active:
                return "Активных напоминаний нет."
            user_tz = get_user_tz(user_id)
            now = datetime.now(user_tz)
            real_idx, r = None, None
            if tool_input.get("time"):
                st = tool_input["time"]
                for i, rem in active:
                    rd = datetime.fromisoformat(rem["at"]).astimezone(user_tz)
                    if st in (rd.strftime("%H:%M"), rd.strftime("%Y-%m-%dT%H:%M")):
                        real_idx, r = i, rem
                        break
            elif tool_input.get("text"):
                s = tool_input["text"].lower()
                for i, rem in active:
                    if s in rem["text"].lower():
                        real_idx, r = i, rem
                        break
            elif "index" in tool_input:
                idx = tool_input["index"] - 1
                if 0 <= idx < len(active):
                    real_idx, r = active[idx]
            if real_idx is None:
                return "Напоминание не найдено. Проверь список: /reminders"
            old_dt = datetime.fromisoformat(reminders[real_idx]["at"]).astimezone(user_tz)
            if tool_input.get("delay_minutes") is not None:
                new_dt = old_dt + timedelta(minutes=int(tool_input["delay_minutes"]))
            elif tool_input.get("new_datetime"):
                nd = tool_input["new_datetime"].strip()
                m2 = re.match(r'\+(\d+)([mhd])', nd)
                if m2:
                    val, unit = int(m2.group(1)), m2.group(2)
                    new_dt = now + {"m": timedelta(minutes=val), "h": timedelta(hours=val), "d": timedelta(days=val)}[unit]
                else:
                    new_dt = user_tz.localize(datetime.fromisoformat(nd))
            elif tool_input.get("new_time"):
                t = datetime.strptime(tool_input["new_time"], "%H:%M")
                new_dt = old_dt.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
                if new_dt <= now:
                    new_dt += timedelta(days=1)
            else:
                return "Укажи новое время: на сколько перенести, новое время ЧЧ:ММ или дату."
            if new_dt <= now:
                return "Новое время уже в прошлом, укажи будущее."
            if new_dt > now + timedelta(days=366):
                return "Так далеко перенести нельзя, максимум на год вперед."
            reminders[real_idx]["at"] = new_dt.isoformat()
            save_reminders(user_id, reminders)
            return f"Напоминание перенесено на {new_dt.strftime('%d.%m.%Y %H:%M')}: {reminders[real_idx]['text']}"
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "youtube_summary":
        try:
            url = tool_input["url"]
            match = re.search(r"(?:v=|youtu\.be/|shorts/)([a-zA-Z0-9_-]{11})", url)
            if not match:
                return "Не удалось извлечь ID видео из ссылки."
            video_id = match.group(1)

            # youtube-transcript-api 1.x: get_transcript убран, работает экземпляр и fetch
            from youtube_transcript_api import YouTubeTranscriptApi
            def _fetch_transcript():
                tl = YouTubeTranscriptApi().list(video_id)
                for langs in (["ru"], ["en"]):
                    try:
                        return tl.find_transcript(langs).fetch()
                    except Exception:
                        pass
                return next(iter(tl)).fetch()
            transcript = None
            try:
                transcript = await asyncio.to_thread(_fetch_transcript)
            except Exception as te:
                logger.info(f"youtube transcript: {type(te).__name__}: {str(te)[:200]}")

            if transcript:
                text = " ".join(s.text for s in transcript)[:12000]
                return f"TRANSCRIPT:{text}"

            # Получаем название через oEmbed
            title = ""
            try:
                oembed = requests.get(f"https://www.youtube.com/oembed?url={url}&format=json", timeout=5)
                title = oembed.json().get("title", "")
            except:
                pass

            # Ищем через Brave по названию видео
            search_q = f'"{title}" youtube' if title else f"youtube.com/watch?v={video_id}"
            try:
                headers = {"Accept": "application/json", "Accept-Encoding": "gzip", "X-Subscription-Token": os.getenv("BRAVE_API_KEY")}
                resp = requests.get("https://api.search.brave.com/res/v1/web/search", headers=headers, params={"q": search_q, "count": 5}, timeout=8)
                results = resp.json().get("web", {}).get("results", [])
                if results:
                    snippets = "\n\n".join(f"{r['title']}\n{r.get('description','')}" for r in results[:4])
                    # Без субтитров содержание ролика неизвестно: чужие описания из поиска выдавались за пересказ (Boris 04.12.2026: «что ценного в этом случае»)
                    return f"NO_TRANSCRIPT: Субтитров у ролика нет, его содержание неизвестно. Название: {title or 'неизвестно'}. Скажи прямо, что пересказать ролик не можешь. Ниже чужие описания из поиска, это не содержание ролика: пересказом не выдавай, упоминай только как отзывы.\n\n{snippets}"
            except:
                pass

            return f"NO_TRANSCRIPT: Субтитров у ролика нет, его содержание неизвестно. Название: {title or 'неизвестно'}. Скажи прямо, что пересказать ролик не можешь, не пересказывай по догадкам."
        except Exception as e:
            return f"Не удалось получить транскрипт: {e}"

    if name == "memory_save":
        try:
            key = tool_input["key"].strip().lower().replace(" ", "_")
            value = tool_input["value"].strip()
            memories = get_user_memory(user_id)
            # Обновляем если ключ уже есть
            for m in memories:
                if m["key"] == key:
                    m["value"] = value
                    m["updated_at"] = now_local().isoformat()
                    save_user_memory(user_id, memories)
                    return f"Обновил в памяти: {key} = {value}"
            memories.append({"key": key, "value": value, "saved_at": now_local().isoformat()})
            save_user_memory(user_id, memories)
            return f"Запомнил: {key} = {value}"
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "memory_list":
        memories = get_user_memory(user_id)
        if not memories:
            return "Долгосрочная память пуста."
        lines = [f"✅ {m['key']}: {m['value']}" for m in memories]
        return "Что я о тебе знаю:\n" + "\n".join(lines)

    if name == "memory_delete":
        key = tool_input["key"].strip().lower().replace(" ", "_")
        memories = get_user_memory(user_id)
        new_memories = [m for m in memories if m["key"] != key]
        if len(new_memories) == len(memories):
            return f"Ключ '{key}' не найден в памяти."
        save_user_memory(user_id, new_memories)
        return f"Удалил из памяти: {key}"

    if name == "note_save":
        return note_add(user_id, tool_input.get("text", ""))

    if name == "note_list":
        return note_list_text(user_id)

    if name == "note_delete":
        return note_remove(
            user_id,
            index=tool_input.get("index"),
            text=tool_input.get("text"),
            indexes=tool_input.get("indexes"),
            texts=tool_input.get("texts"),
            all=bool(tool_input.get("all")),
        )

    if name == "morning_digest_toggle":
        enabled = bool(tool_input.get("enabled"))
        set_morning_digest(user_id, enabled)
        h, m = get_digest_time(user_id)
        if enabled:
            sections = get_digest_sections(user_id)
            any_on = any(sections.get(s) for s in ("weather", "calendar", "tasks"))
            if not any_on:
                return f"Дайджест включен ({h}:{m:02d})! Что добавить?"
            return f"Утренний дайджест включен ({h}:{m:02d})."
        else:
            return "Утренний дайджест отключен. Разделы сохранены — скажи «включи», чтобы продолжить."

    if name == "morning_digest_status":
        h, m = get_digest_time(user_id)
        return f"Утренний дайджест: включен ({h}:{m:02d})." if is_morning_digest_enabled(user_id) else "Утренний дайджест: отключен."

    if name == "morning_digest_set_time":
        hour = tool_input["hour"]
        minute = tool_input.get("minute", 0)
        if hour < 0 or hour > 23 or minute < 0 or minute > 59:
            return "Некорректное время."
        set_digest_time(user_id, hour, minute)
        return f"Время дайджеста изменено на {hour}:{minute:02d}."

    if name == "morning_digest_section":
        section = tool_input["section"]
        enabled = bool(tool_input["enabled"])
        set_digest_section(user_id, section, enabled)
        names = {"weather": "Погода", "calendar": "Календарь", "tasks": "Задачи"}
        action = "добавлена" if enabled else "убрана"
        return f"{'✅' if enabled else '❌'} {names.get(section, section)} {action} из дайджеста."

    if name == "morning_digest_token":
        addr = tool_input["address_or_ticker"].strip()
        token_name = tool_input.get("name", addr)
        enabled = bool(tool_input["enabled"])
        tokens = get_digest_tokens(user_id)
        if enabled:
            existing = [t for t in tokens if t["address"].lower() == addr.lower()]
            if not existing:
                tokens.append({"address": addr, "name": token_name})
                save_digest_tokens(user_id, tokens)
                return f"✅ {token_name} добавлен в утренний дайджест — цена будет приходить каждое утро."
            return f"✅ {token_name} уже в дайджесте."
        else:
            tokens = [t for t in tokens if t["address"].lower() != addr.lower()]
            save_digest_tokens(user_id, tokens)
            return f"❌ {token_name} убран из дайджеста."

    if name == "alert_price_set":
        try:
            ticker = tool_input["ticker"].upper()
            target = float(tool_input["target_price"])
            direction = tool_input["direction"]
            alerts = get_price_alerts(user_id)
            alerts.append({
                "ticker": ticker,
                "target_price": target,
                "direction": direction,
                "created_at": now_local().isoformat()
            })
            save_price_alerts(user_id, alerts)
            direction_text = "вырастет до" if direction == "above" else "упадет до"
            return f"Уведомление установлено: напишу когда {ticker} {direction_text} ${target:,.2f}"
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "agent_task":
        # Отложенная задача, как в VELA (src/modules/agent_tasks.py, тексты оттуда же):
        # при срабатывании условия запускается ассистент с формулировкой задачи
        action = tool_input.get("action", "set")
        tasks = get_agent_tasks(user_id)
        if action == "list":
            if not tasks:
                return "Отложенных задач нет."
            lines = [f"{i}. {t['when']} → {t['task']}" for i, t in enumerate(tasks, 1)]
            return "🤖 Отложенные задачи:" + "\n" + "\n".join(lines)
        if action == "cancel":
            if not tasks:
                return "Отложенных задач нет."
            idx = tool_input.get("index")
            frag = (tool_input.get("text") or "").lower()
            target = None
            if idx and 1 <= int(idx) <= len(tasks):
                target = tasks[int(idx) - 1]
            elif frag:
                target = next((t for t in tasks if frag in t["task"].lower()), None)
            if not target:
                return "Не нашел такую задачу."
            save_agent_tasks(user_id, [t for t in tasks if t is not target])
            return f"🗑 Задача отменена: {target['task']}"
        task = (tool_input.get("task") or "").strip()
        if not task:
            return "Не понял, что нужно сделать при срабатывании."
        if len(tasks) >= 10:
            return f"🤖 Уже {10} активных задач, больше не добавить. Удали ненужную и попробуй снова."
        entry = {"task": task, "condition_type": tool_input.get("condition_type")}
        try:
            if entry["condition_type"] == "price":
                t = (tool_input.get("ticker") or "").upper()
                if not t or tool_input.get("target_price") is None:
                    return "Для условия по цене нужен тикер и цена."
                target_price = float(tool_input["target_price"])
                current = await asyncio.to_thread(fetch_asset_price, t)
                if current is None:
                    return f"Не удалось получить текущую цену для {t}."
                direction = tool_input.get("direction") or ("above" if target_price > current else "below")
                entry.update(ticker=t, target_price=target_price, direction=direction,
                             when=f"{t} {'вырастет до' if direction == 'above' else 'упадет до'} ${target_price:,.2f}")
            elif entry["condition_type"] == "time":
                if not tool_input.get("datetime"):
                    return "Для условия по времени нужна дата и время."
                at = datetime.fromisoformat(tool_input["datetime"]).replace(tzinfo=None)
                entry.update(at=at.isoformat(), when=at.strftime("%d.%m.%Y %H:%M"))
            else:
                return f"Неизвестный тип условия: {entry['condition_type']}"
        except Exception as e:
            return f"Ошибка: {e}"
        tasks.append(entry)
        save_agent_tasks(user_id, tasks)
        when = entry["when"]
        return f"✅ Задача принята в работу.\nКогда {when}, сделаю: {task}"

    if name == "alert_price_list":
        alerts = get_price_alerts(user_id)
        if not alerts:
            return "Нет активных ценовых уведомлений."
        lines = []
        for i, a in enumerate(alerts, 1):
            direction_text = "вырастет до" if a["direction"] == "above" else "упадет до"
            lines.append(f"{i}. {a['ticker']} {direction_text} ${a['target_price']:,.2f}")
        return "\n\n".join(lines)

    if name == "alert_price_cancel":
        alerts = get_price_alerts(user_id)
        if not alerts:
            return "Нет активных уведомлений."
        if "index" in tool_input:
            idx = tool_input["index"] - 1
            if idx < 0 or idx >= len(alerts):
                return "Уведомление не найдено."
            removed = alerts.pop(idx)
            save_price_alerts(user_id, alerts)
            return f"Уведомление на {removed['ticker']} отменено."
        elif "ticker" in tool_input:
            ticker = tool_input["ticker"].upper()
            new_alerts = [a for a in alerts if a["ticker"] != ticker]
            if len(new_alerts) == len(alerts):
                return f"Уведомлений на {ticker} не найдено."
            save_price_alerts(user_id, new_alerts)
            return f"Уведомления на {ticker} отменены."
        return "Укажи index или ticker."

    if name in ("get_token_info", "search_token"):
        try:
            query = (tool_input.get("query") or tool_input.get("address", "")).strip()

            # Определяем сеть из запроса: "Rome solana" → query_clean="Rome", chain_filter="solana"
            _CHAIN_ALIASES = {
                "solana": "solana", "sol": "solana", "солана": "solana", "солане": "solana",
                "ethereum": "ethereum", "eth": "ethereum", "эфир": "ethereum", "эфириуме": "ethereum",
                "bsc": "bsc", "binance": "bsc", "bnb": "bsc", "бинанс": "bsc",
                "base": "base", "бейс": "base", "бэйс": "base",
                "arbitrum": "arbitrum", "арбитрум": "arbitrum",
                "tron": "tron", "трон": "tron", "trx": "tron",
                "polygon": "polygon", "полигон": "polygon",
            }
            chain_filter = ""
            query_clean = query
            if " " in query:
                words = query.lower().split()
                # Проверяем последнее слово как сеть
                if words[-1] in _CHAIN_ALIASES:
                    chain_filter = _CHAIN_ALIASES[words[-1]]
                    query_clean = query.rsplit(" ", 1)[0].strip()
                # Проверяем последние два слова
                elif len(words) >= 2:
                    two = " ".join(words[-2:])
                    if two in _CHAIN_ALIASES:
                        chain_filter = _CHAIN_ALIASES[two]
                        query_clean = query.rsplit(" ", 2)[0].strip()

            is_contract = bool(
                re.match(r"^0x[0-9a-fA-F]{40}$", query_clean) or
                re.match(r"^[1-9A-HJ-NP-Za-km-z]{32,48}$", query_clean)
            )
            if is_contract:
                resp = requests.get(
                    f"https://api.dexscreener.com/latest/dex/tokens/{query_clean}",
                    headers={"Accept": "application/json"}, timeout=10
                )
            else:
                resp = requests.get(
                    "https://api.dexscreener.com/latest/dex/search",
                    params={"q": query_clean},
                    headers={"Accept": "application/json"}, timeout=10
                )
            if resp.status_code != 200:
                return f"DexScreener вернул ошибку {resp.status_code}. Попробуй позже."
            pairs = resp.json().get("pairs") or []
            if not pairs:
                return f"Токен {query_clean!r} не найден. Проверь написание или укажи сеть: «{query_clean} solana»."

            # Фильтр по сети если указана
            if chain_filter:
                pairs = [p for p in pairs if (p.get("chainId") or "").lower() == chain_filter]
                if not pairs:
                    return f"Токен {query_clean!r} не найден в сети {chain_filter}. Попробуй без указания сети."

            # Фильтр мусора (ликвидность < $1)
            pairs = [p for p in pairs if ((p.get("liquidity") or {}).get("usd") or 0) >= 1]
            if not pairs:
                return f"Токен {query_clean!r} найден, но нет активной ликвидности."

            # Фильтр релевантности — название/тикер должны содержать запрос как слово (не подстрока)
            if not is_contract:
                t_lower = query_clean.lower()
                def _relevant(p):
                    sym = p.get("baseToken", {}).get("symbol", "").lower()
                    n = p.get("baseToken", {}).get("name", "").lower()
                    if sym == t_lower or sym.startswith(t_lower) or n.startswith(t_lower):
                        return True
                    if re.search(r'(?<!\w)' + re.escape(t_lower) + r'(?!\w)', n):
                        return True
                    return False
                relevant_pairs = [p for p in pairs if _relevant(p)]
                if relevant_pairs:
                    pairs = relevant_pairs

            pairs = sorted(pairs, key=lambda p: (p.get("liquidity") or {}).get("usd") or 0, reverse=True)

            def _fmt_liq(v):
                if v >= 1_000_000: return f"${v/1_000_000:.1f}M"
                if v >= 1_000: return f"${v/1_000:.0f}k"
                return f"${v:.0f}"

            def _fmt_pair(p):
                name_ = p.get("baseToken", {}).get("name", "?")
                symbol = p.get("baseToken", {}).get("symbol", "?")
                price = p.get("priceUsd") or "?"
                change_24h = float((p.get("priceChange") or {}).get("h24") or 0)
                chain = p.get("chainId", "").capitalize()
                dex = p.get("dexId", "").replace("-", " ").title()
                liq = (p.get("liquidity") or {}).get("usd") or 0
                vol = float((p.get("volume") or {}).get("h24") or 0)
                arrow = "📈" if change_24h >= 0 else "📉"
                addr = p.get("baseToken", {}).get("address", "")
                result = f"{arrow} {name_} ({symbol}): ${price}\n24h: {change_24h:+.1f}% | Ликвидность: {_fmt_liq(liq)}"
                if vol: result += f" | Vol: {_fmt_liq(vol)}"
                if chain: result += f"\n{chain}"
                if dex: result += f" · {dex}"
                if addr: result += f"\nКонтракт: {addr}"
                return result

            # Один чёткий результат
            top_liq = (pairs[0].get("liquidity") or {}).get("usd") or 0
            second_liq = (pairs[1].get("liquidity") or {}).get("usd") or 0 if len(pairs) > 1 else 0
            top_sym = pairs[0].get("baseToken", {}).get("symbol", "").upper()
            exact_match = top_sym == query_clean.upper()
            clear_winner = len(pairs) == 1 or second_liq == 0 or top_liq >= second_liq * 5 or exact_match

            if is_contract or clear_winner:
                return _fmt_pair(pairs[0]) + "\n\n✏️ Не тот результат? Напиши название и сеть: «Rome solana»."

            # Несколько вариантов — показываем список
            lines = []
            for i, p in enumerate(pairs[:3], 1):
                name_ = p.get("baseToken", {}).get("name", "?")
                sym = p.get("baseToken", {}).get("symbol", "?")
                price = p.get("priceUsd") or "?"
                liq = (p.get("liquidity") or {}).get("usd") or 0
                chain = p.get("chainId", "").capitalize()
                addr = p.get("baseToken", {}).get("address", "")
                lines.append(f"{i}. {name_} ({sym}) · {chain}\n${price} · Ликвидность: {_fmt_liq(liq)}\nКонтракт: {addr}")
            return "\n\n".join(lines) + "\n\nНапиши номер нужного токена.\n\n✏️ Не тот результат? Напиши название и сеть: «Rome solana»."
        except Exception as e:
            return f"Ошибка DexScreener: {e}"

    if name == "get_crypto_prices":
        try:
            coins = tool_input.get("coins", [])
            currencies = tool_input.get("currencies", [])
            lines = []

            # Крипта → USD
            if coins:
                # Нормализуем входные данные: тикер BTC → CoinGecko ID bitcoin
                ticker_to_display = {}  # cg_id → display тикер
                normalized = []
                tickers_upper = []  # параллельный список верхнего регистра для Binance
                for c in coins:
                    c_upper = c.upper()
                    tickers_upper.append(c_upper)
                    if c_upper in CRYPTO_TICKERS:
                        cg_id = CRYPTO_TICKERS[c_upper]
                        ticker_to_display[cg_id] = c_upper
                        normalized.append(cg_id)
                    else:
                        ticker_to_display[c.lower()] = c_upper
                        normalized.append(c.lower())

                def fetch_via_coingecko():
                    ids = ",".join(normalized)
                    r = requests.get(
                        "https://api.coingecko.com/api/v3/simple/price",
                        params={"ids": ids, "vs_currencies": "usd", "include_24hr_change": "true"},
                        headers={"Accept": "application/json"},
                        timeout=10
                    )
                    if r.status_code == 429:
                        return None
                    return r.json()

                def fetch_via_binance(ticker_list):
                    """Binance: публичный API без ключа, запрос по одному тикеру."""
                    result = {}
                    for t in ticker_list:
                        symbol = f"{t}USDT"
                        try:
                            r24 = requests.get(
                                "https://api.binance.com/api/v3/ticker/24hr",
                                params={"symbol": symbol}, timeout=8
                            )
                            if r24.status_code == 200:
                                d = r24.json()
                                result[t] = {
                                    "usd": float(d["lastPrice"]),
                                    "usd_24h_change": float(d["priceChangePercent"])
                                }
                        except Exception:
                            pass
                    return result

                cg_data = fetch_via_coingecko()
                if cg_data is None:
                    # CoinGecko rate-limited → Binance fallback
                    binance_data = fetch_via_binance(tickers_upper)
                    for t in tickers_upper:
                        if t in binance_data:
                            price = binance_data[t]["usd"]
                            change = binance_data[t]["usd_24h_change"]
                            arrow = "📈" if change >= 0 else "📉"
                            lines.append(f"{arrow} {t}: ${price:,.2f} ({change:+.1f}%)")
                        else:
                            lines.append(f"❓ {t}: не найдено")
                else:
                    for cg_id in normalized:
                        if cg_id in cg_data:
                            price = cg_data[cg_id]["usd"]
                            change = cg_data[cg_id].get("usd_24h_change", 0)
                            arrow = "📈" if change >= 0 else "📉"
                            symbol = ticker_to_display.get(cg_id, cg_id.upper())
                            lines.append(f"{arrow} {symbol}: ${price:,.2f} ({change:+.1f}%)")
                        else:
                            lines.append(f"❓ {ticker_to_display.get(cg_id, cg_id)}: не найдено")

            # Фиатные пары: FROM/TO
            if currencies:
                # Собираем уникальные базовые валюты
                bases = set()
                pairs = []
                for c in currencies:
                    parts = c.upper().replace("-", "/").split("/")
                    if len(parts) == 2:
                        bases.add(parts[0])
                        pairs.append((parts[0], parts[1]))

                rates_cache = {}
                for base in bases:
                    r = requests.get(f"https://api.exchangerate-api.com/v4/latest/{base}")
                    rates_cache[base] = r.json().get("rates", {})

                for frm, to in pairs:
                    rate = rates_cache.get(frm, {}).get(to)
                    if rate:
                        lines.append(f"💱 {frm}/{to}: {rate:,.4f}")
                    else:
                        lines.append(f"❓ {frm}/{to}: не найдено")

            # Если ничего не запросили — показать дефолт
            if not coins and not currencies:
                resp = requests.get(
                    "https://api.coingecko.com/api/v3/simple/price",
                    params={"ids": "bitcoin,solana,ethereum", "vs_currencies": "usd", "include_24hr_change": "true"},
                    headers={"Accept": "application/json"}
                )
                data = resp.json()
                for coin, sym in [("bitcoin","BTC"),("solana","SOL"),("ethereum","ETH")]:
                    price = data[coin]["usd"]
                    change = data[coin].get("usd_24h_change", 0)
                    arrow = "📈" if change >= 0 else "📉"
                    lines.append(f"{arrow} {sym}: ${price:,.2f} ({change:+.1f}%)")
                r = requests.get("https://api.exchangerate-api.com/v4/latest/USD")
                kzt = r.json().get("rates", {}).get("KZT", 0)
                if kzt:
                    lines.append(f"💱 USD/KZT: {kzt:,.0f} ₸")

            return "\n".join(lines)
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "get_market_price":
        try:
            import yfinance as yf
            tickers = tool_input["tickers"]
            lines = []
            for ticker in tickers:
                t = yf.Ticker(ticker)
                info = t.fast_info
                price = info.last_price
                prev_close = info.previous_close
                if price is None or prev_close is None:
                    lines.append(f"❓ {ticker}: нет данных")
                    continue
                change_pct = (price - prev_close) / prev_close * 100
                arrow = "📈" if change_pct >= 0 else "📉"
                lines.append(f"{arrow} {ticker}: {price:,.2f} ({change_pct:+.1f}%)")
            return "\n".join(lines)
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "get_weather":
        try:
            city = tool_input["city"]
            api_key = os.getenv("OPENWEATHER_API_KEY")
            forecast_days = tool_input.get("forecast_days", 0)
            skip_days = tool_input.get("skip_days", 0)
            hourly = tool_input.get("hourly", False)
            day_offset = tool_input.get("day_offset", 0)

            base_params = {"q": city, "appid": api_key, "units": "metric", "lang": "ru"}

            # Текущая погода (нужна всегда — для города и для fallback)
            resp = requests.get(
                "https://api.openweathermap.org/data/2.5/weather",
                params=base_params, timeout=10
            )
            if resp.status_code == 404:
                # Геокодинг-фолбэк: понимает свободные написания («Дананг, Вьетнам»)
                for cand in dict.fromkeys([city, city.split(",")[0].strip()]):
                    if not cand:
                        continue
                    geo = requests.get(
                        "https://api.openweathermap.org/geo/1.0/direct",
                        params={"q": cand, "limit": 1, "appid": api_key}, timeout=10
                    )
                    if geo.status_code == 200 and geo.json():
                        g = geo.json()[0]
                        base_params.pop("q", None)
                        base_params["lat"] = g["lat"]
                        base_params["lon"] = g["lon"]
                        resp = requests.get(
                            "https://api.openweathermap.org/data/2.5/weather",
                            params=base_params, timeout=10
                        )
                        break
            if resp.status_code == 404:
                return f"Город «{city}» не найден."
            if resp.status_code != 200:
                return "Ошибка получения погоды."

            data = resp.json()
            city_name = data.get("name", city)
            desc = data["weather"][0]["description"].capitalize()
            temp = data["main"]["temp"]
            feels = data["main"]["feels_like"]
            humidity = data["main"]["humidity"]
            wind = data["wind"]["speed"]
            icon = _weather_icon(desc)

            if hourly:
                lat = data["coord"]["lat"]
                lon = data["coord"]["lon"]
                target_date = (now_local() + timedelta(days=day_offset)).strftime("%Y-%m-%d")
                resp2 = requests.get(
                    "https://api.open-meteo.com/v1/forecast",
                    params={
                        "latitude": lat, "longitude": lon,
                        "hourly": "precipitation_probability,precipitation",
                        "timezone": "Asia/Almaty",
                        "start_date": target_date, "end_date": target_date,
                    }, timeout=10
                )
                h = resp2.json().get("hourly", {})
                times = h.get("time", [])
                probs = h.get("precipitation_probability", [])
                precips = h.get("precipitation", [])
                if not times:
                    return f"Нет данных на {target_date} для {city_name}."

                now_hour = now_local().hour if day_offset == 0 else 0
                slots = []
                for i, t in enumerate(times):
                    hour = int(t[11:13])
                    if hour < now_hour:
                        continue
                    slots.append({"time": t[11:16], "pop": probs[i], "rain_mm": precips[i]})
                if not slots:
                    return f"Нет данных на {target_date} для {city_name}."

                threshold = 50
                day_word = "сегодня" if day_offset == 0 else ("завтра" if day_offset == 1 else f"на {target_date}")
                rainy = [s for s in slots if s["pop"] >= threshold]
                if not rainy:
                    max_pop = max(s["pop"] for s in slots)
                    if max_pop < 20:
                        return f"☀️ {day_word} дождя не ожидается."
                    return f"🌤 {day_word} дождя не ожидается (макс. вероятность {max_pop}%)."

                first = rainy[0]
                first_idx = slots.index(first)
                if first_idx == 0:
                    after_rain = next((s for s in slots[first_idx:] if s["pop"] < threshold), None)
                    if after_rain:
                        return f"🌧 Дождь идет, закончится около {after_rain['time']}."
                    return f"🌧 Дождь идет и продлится до конца дня."
                return f"🌧 Дождь начнется около {first['time']}, до этого сухо."

            if forecast_days and forecast_days > 0:
                # Прогноз — показываем ТОЛЬКО прогноз без текущей погоды
                forecast_limit_exceeded = forecast_days > 5
                if forecast_limit_exceeded:
                    forecast_days = 5
                resp2 = requests.get(
                    "https://api.openweathermap.org/data/2.5/forecast",
                    params={**base_params, "cnt": 40}, timeout=10
                )
                today = now_local().strftime("%Y-%m-%d")
                day_data = {}
                for item in resp2.json().get("list", []):
                    d = item["dt_txt"][:10]
                    hour = int(item["dt_txt"][11:13])
                    if hour < 7 or hour > 21:
                        continue
                    t = item["main"]["temp"]
                    desc2 = item["weather"][0]["description"]
                    pop = item.get("pop", 0)
                    if d not in day_data:
                        day_data[d] = {"temps": [], "desc": desc2, "pop": pop}
                    day_data[d]["temps"].append(t)
                    if pop > day_data[d]["pop"]:
                        day_data[d]["pop"] = pop
                        day_data[d]["desc"] = desc2
                sorted_days = sorted(day_data.items())
                if skip_days and skip_days > 0:
                    sorted_days = sorted_days[skip_days:]
                forecast_lines = []
                for d, info in sorted_days[:forecast_days]:
                    t_min = min(info["temps"])
                    t_max = max(info["temps"])
                    icon2 = _weather_icon(info["desc"])
                    forecast_lines.append(f"{d}: {icon2} {t_min:.0f}–{t_max:.0f}°C, {info['desc']}")
                if forecast_lines:
                    if forecast_limit_exceeded:
                        return "📅 Извини, прогноз доступен максимум на 5 дней вперед — показываю ближайшие дни:\n\n" + "\n".join(forecast_lines)
                    return f"Прогноз для {city_name}:\n\n" + "\n".join(forecast_lines)
                return f"Не удалось получить прогноз для {city_name}."

            # Текущая погода (forecast_days == 0)
            result = (
                f"{icon} {city_name}\n"
                f"{temp:.0f}°C, ощущается {feels:.0f}°C\n"
                f"{desc}\n"
                f"Влажность {humidity}%, ветер {wind:.0f} м/с"
            )
            tip = _weather_tip(desc, temp, wind)
            if tip:
                result += f"\n{tip}"
            return result
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "tasks_list":
        try:
            service = get_tasks_service()
            tasklist_name = tool_input.get("tasklist")
            show_completed = tool_input.get("show_completed", False)

            # Найти нужный список или взять первый
            lists = service.tasklists().list().execute().get("items", [])
            if not lists:
                return "Списков задач не найдено."
            tasklist_id = lists[0]["id"]
            tasklist_title = lists[0]["title"]
            if tasklist_name:
                for tl in lists:
                    if tasklist_name.lower() in tl["title"].lower():
                        tasklist_id = tl["id"]
                        tasklist_title = tl["title"]
                        break

            params = {"tasklist": tasklist_id, "showHidden": show_completed}
            if show_completed:
                params["showCompleted"] = True
            tasks = service.tasks().list(**params).execute().get("items", [])
            if not tasks:
                return f"В списке «{tasklist_title}» нет задач."

            result = [f"📋 {tasklist_title}:"]
            for t in tasks:
                status = "✅" if t.get("status") == "completed" else "⬜"
                due = f" (до {t['due'][:10]})" if t.get("due") else ""
                notes = f"\n   {t['notes']}" if t.get("notes") else ""
                result.append(f"{status} {t['title']}{due}{notes}")
            return "\n".join(result)
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "tasks_create":
        try:
            service = get_tasks_service()
            tasklist_name = tool_input.get("tasklist")
            lists = service.tasklists().list().execute().get("items", [])
            tasklist_id = lists[0]["id"] if lists else "@default"
            if tasklist_name and lists:
                for tl in lists:
                    if tasklist_name.lower() in tl["title"].lower():
                        tasklist_id = tl["id"]
                        break

            task = {"title": tool_input["title"]}
            if tool_input.get("notes"):
                task["notes"] = tool_input["notes"]
            if tool_input.get("due"):
                task["due"] = f"{tool_input['due']}T00:00:00.000Z"

            created = service.tasks().insert(tasklist=tasklist_id, body=task).execute()
            return f"Задача создана: «{created['title']}»"
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "tasks_complete":
        try:
            service = get_tasks_service()
            query = tool_input["title"].lower()
            lists = service.tasklists().list().execute().get("items", [])
            for tl in lists:
                tasks = service.tasks().list(tasklist=tl["id"]).execute().get("items", [])
                for t in tasks:
                    if query in t["title"].lower() and t.get("status") != "completed":
                        t["status"] = "completed"
                        service.tasks().update(tasklist=tl["id"], task=t["id"], body=t).execute()
                        return f"Выполнено: «{t['title']}»"
            return f"Задача «{tool_input['title']}» не найдена."
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "tasks_search":
        try:
            service = get_tasks_service()
            query = tool_input["query"].lower()
            lists = service.tasklists().list().execute().get("items", [])
            found = []
            for tl in lists:
                tasks = service.tasks().list(tasklist=tl["id"], showHidden=True, showCompleted=True).execute().get("items", [])
                for t in tasks:
                    if query in t["title"].lower() or query in t.get("notes", "").lower():
                        status = "✅" if t.get("status") == "completed" else "⬜"
                        found.append(f"{status} [{tl['title']}] {t['title']}")
            return "\n".join(found) if found else "Ничего не найдено."
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "tasks_update":
        try:
            service = get_tasks_service()
            query = tool_input["title"].lower()
            lists = service.tasklists().list().execute().get("items", [])
            tasklist_name = tool_input.get("tasklist", "").lower()
            for tl in lists:
                if tasklist_name and tasklist_name not in tl["title"].lower():
                    continue
                tasks = service.tasks().list(tasklist=tl["id"]).execute().get("items", [])
                for t in tasks:
                    if query in t["title"].lower():
                        if tool_input.get("new_title"):
                            t["title"] = tool_input["new_title"]
                        if tool_input.get("notes") is not None:
                            t["notes"] = tool_input["notes"]
                        if tool_input.get("append_notes"):
                            existing = t.get("notes", "")
                            t["notes"] = (existing + "\n\n" + tool_input["append_notes"]).strip()
                        service.tasks().update(tasklist=tl["id"], task=t["id"], body=t).execute()
                        return f"Обновлено: «{t['title']}»"
            return f"Задача «{tool_input['title']}» не найдена."
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "tasks_delete":
        try:
            service = get_tasks_service()
            query = tool_input["title"].lower()
            lists = service.tasklists().list().execute().get("items", [])
            tasklist_name = tool_input.get("tasklist", "").lower()
            for tl in lists:
                if tasklist_name and tasklist_name not in tl["title"].lower():
                    continue
                tasks = service.tasks().list(tasklist=tl["id"]).execute().get("items", [])
                for t in tasks:
                    if query in t["title"].lower():
                        service.tasks().delete(tasklist=tl["id"], task=t["id"]).execute()
                        return f"Удалено: «{t['title']}»"
            return f"Задача «{tool_input['title']}» не найдена."
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "tasks_delete_all":
        try:
            service = get_tasks_service()
            lists = service.tasklists().list().execute().get("items", [])
            tasklist_name = tool_input.get("tasklist", "").lower()
            deleted = []
            for tl in lists:
                if tasklist_name and tasklist_name not in tl["title"].lower():
                    continue
                tasks = service.tasks().list(tasklist=tl["id"]).execute().get("items", [])
                for t in tasks:
                    service.tasks().delete(tasklist=tl["id"], task=t["id"]).execute()
                    deleted.append(f"«{t['title']}»")
            if not deleted:
                return "Задач не найдено."
            return f"Удалено {len(deleted)} задач: {', '.join(deleted)}"
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "web_search":
        try:
            import re as _re
            query = tool_input["query"]
            _WS_NEWS_KW = {
                "новости", "новость", "пишут", "пишет", "написали", "написано",
                "говорят", "говорит", "сказали", "говорили",
                "произошло", "случилось", "случается", "происходит",
                "аналитика", "прогноз", "эксперты", "ситуация", "обзор",
                "правда", "тренд", "известно", "нового", "слышно",
                "думают", "считают", "обсуждают",
                "сообщают", "сообщили", "заявили", "объявили", "рассказали",
                "выяснилось", "стало известно",
                "скандал", "хайп", "шум", "в сети", "trending",
                "обновления", "последнее", "появилось", "вышло",
            }
            def _strip_html(text: str) -> str:
                return _re.sub(r"<[^>]+>", "", text).strip()
            query_lower = query.lower()
            is_news = any(kw in query_lower for kw in _WS_NEWS_KW)
            params: dict = {"q": query, "count": 5}
            if is_news:
                params["freshness"] = "pw"
            headers = {"Accept": "application/json", "Accept-Encoding": "gzip", "X-Subscription-Token": os.getenv("BRAVE_API_KEY")}
            resp = requests.get("https://api.search.brave.com/res/v1/web/search", headers=headers, params=params, timeout=12)
            results = resp.json().get("web", {}).get("results", [])
            if not results:
                return "Ничего не найдено."
            filtered = [r for r in results if not _strip_html(r.get("title", "")).startswith(("Видео.", "Video."))]
            if not filtered:
                return "Ничего не найдено."
            lines = [f"Результаты поиска «{query}»:\n"]
            for i, r in enumerate(filtered[:5], 1):
                title = _strip_html(r.get("title", ""))
                desc = _strip_html(r.get("description", ""))
                if len(desc) > 120:
                    desc = desc[:117].rstrip() + "..."
                url = r.get("url", "")
                lines.append(f"{i}. {title}\n{desc}\n{url}")
            return "\n\n".join(lines)
        except Exception as e:
            return f"Ошибка поиска: {e}"

    if name == "calendar_list_events":
        try:
            service = get_calendar_service()
            days = tool_input.get("days", 7)
            now = datetime.now(timezone.utc)
            from datetime import timedelta
            time_max = now + timedelta(days=days)

            events_result = service.events().list(
                calendarId="primary",
                timeMin=now.isoformat(),
                timeMax=time_max.isoformat(),
                maxResults=20,
                singleEvents=True,
                orderBy="startTime"
            ).execute()

            events = events_result.get("items", [])
            if not events:
                return f"Событий на ближайшие {days} дней нет."

            result = []
            for e in events:
                start = e["start"].get("dateTime", e["start"].get("date", ""))
                end = e["end"].get("dateTime", e["end"].get("date", ""))
                if "T" in start:
                    dt_start = datetime.fromisoformat(start)
                    start_str = dt_start.strftime("%d.%m %H:%M")
                    if "T" in end:
                        dt_end = datetime.fromisoformat(end)
                        start_str += f"–{dt_end.strftime('%H:%M')}"
                else:
                    start_str = start
                result.append(f"• {start_str} — {e['summary']}")

            return "\n".join(result)
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "calendar_create_event":
        try:
            service = get_calendar_service()
            title = tool_input["title"]
            date = tool_input["date"]
            time = tool_input["time"]
            duration = tool_input.get("duration_minutes", 60)
            description = tool_input.get("description", "")

            from datetime import timedelta
            start_dt = datetime.fromisoformat(f"{date}T{time}:00")
            end_dt = start_dt + timedelta(minutes=duration)

            event = {
                "summary": title,
                "description": description,
                "start": {"dateTime": start_dt.isoformat(), "timeZone": "Asia/Almaty"},
                "end": {"dateTime": end_dt.isoformat(), "timeZone": "Asia/Almaty"},
                "reminders": {"useDefault": True}
            }

            service.events().insert(calendarId="primary", body=event).execute()
            hours, mins = divmod(duration, 60)
            dur_str = f"{hours}ч" if mins == 0 else f"{hours}ч {mins}мин" if hours else f"{mins}мин"
            return f"Готово! «{title}» — {date} в {time}, длительность {dur_str}."
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "calendar_delete_event":
        try:
            service = get_calendar_service()
            title = tool_input["title"]
            date = tool_input.get("date")

            now = datetime.now(timezone.utc)
            from datetime import timedelta
            time_max = now + timedelta(days=30)

            events_result = service.events().list(
                calendarId="primary",
                timeMin=now.isoformat(),
                timeMax=time_max.isoformat(),
                maxResults=50,
                singleEvents=True,
                orderBy="startTime",
                q=title
            ).execute()

            events = events_result.get("items", [])
            if not events:
                return f"Событие «{title}» не найдено."

            event = events[0]
            service.events().delete(calendarId="primary", eventId=event["id"]).execute()
            return f"Удалено: «{event['summary']}»"
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "telegram_analyze_post":
        try:
            url = tool_input["url"]
            raw = _run_async_in_thread(_fetch_tg_post(url))
            return raw
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "gmail_send_draft":
        try:
            service = get_gmail_service()
            keyword = tool_input.get("keyword", "")
            # Ищем черновик по ключевому слову в теме
            drafts = service.users().drafts().list(userId="me").execute().get("drafts", [])
            target = None
            for d in drafts:
                draft = service.users().drafts().get(userId="me", id=d["id"], format="metadata").execute()
                headers = {h["name"]: h["value"] for h in draft["message"]["payload"]["headers"]}
                subject = headers.get("Subject", "")
                if keyword.lower() in subject.lower():
                    target = d["id"]
                    break
            if not target:
                # Если один черновик — берем его
                if len(drafts) == 1:
                    target = drafts[0]["id"]
                else:
                    return f"Черновик с '{keyword}' не найден. Доступно черновиков: {len(drafts)}."
            service.users().drafts().send(userId="me", body={"id": target}).execute()
            return f"Черновик отправлен."
        except Exception as e:
            return f"Ошибка: {e}"

    if name == "read_webpage":
        try:
            api_key = os.getenv("FIRECRAWL_API_KEY")
            if not api_key:
                logger.error("read_webpage: FIRECRAWL_API_KEY не задан в env")
                return "FIRECRAWL_API_KEY не задан."
            url = tool_input["url"]
            logger.info(f"read_webpage: запрос к Firecrawl для {url}, ключ ...{api_key[-4:]}")
            resp = requests.post(
                "https://api.firecrawl.dev/v2/scrape",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={"url": url, "formats": ["markdown"]},
                timeout=30
            )
            logger.info(f"read_webpage: статус {resp.status_code}, тело: {resp.text[:300]}")
            data = resp.json()
            if not data.get("success"):
                return f"Не удалось прочитать страницу: {data.get('error', resp.status_code)}"
            content = data.get("data", {}).get("markdown", "")
            if not content:
                return "Страница загрузилась, но контент пустой."
            return content[:8000]
        except Exception as e:
            logger.error(f"read_webpage: исключение — {e}")
            return f"Ошибка: {e}"

    if name == "search_flights":
        try:
            from flights import FlightsModule
            module = FlightsModule()
            return await module.search(
                origin=tool_input["origin"],
                destination=tool_input["destination"],
                month=tool_input["month"],
                max_price=tool_input.get("max_price"),
                direct_only=tool_input.get("direct_only", False),
                airline=tool_input.get("airline"),
                departure_time=tool_input.get("departure_time"),
                max_duration_hours=tool_input.get("max_duration_hours"),
                day_from=tool_input.get("day_from"),
                day_to=tool_input.get("day_to"),
                round_trip=tool_input.get("round_trip", False),
                return_month=tool_input.get("return_month"),
            )
        except Exception as e:
            return f"Ошибка поиска рейсов: {e}"

    if name == "find_places":
        try:
            import httpx as _httpx
            api_key = os.getenv("GOOGLE_PLACES_API_KEY", "")
            if not api_key:
                return "Модуль «Путеводитель» временно недоступен."

            _PLACES_BLOCKED = {
                "наркотик", "наркота", "притон", "бордель", "проститут",
                "эскорт услуг", "оружие", "огнестрел", "нелегальн",
            }
            q_lower = tool_input.get("query", "").lower()
            if any(kw in q_lower for kw in _PLACES_BLOCKED):
                return "Это не в моей компетенции — такие запросы я не обрабатываю."

            import urllib.parse as _urlparse
            sort_by_distance = bool(tool_input.get("sort_by_distance", False))
            query = tool_input["query"]
            lat = lon = None

            # Читаем сохраненную геолокацию для «рядом» и «лучшие рядом»
            if (sort_by_distance or tool_input.get("use_saved_location")) and redis_client:
                loc_raw = redis_client.get(f"places_location:{user_id}")
                if loc_raw:
                    try:
                        lat, lon = map(float, loc_raw.split(","))
                    except Exception:
                        pass

            if (sort_by_distance or tool_input.get("use_saved_location")) and lat is None:
                if redis_client:
                    import json as _json
                    pending = {"query": query, "sort_by_distance": sort_by_distance, "limit": tool_input.get("limit", 3)}
                    redis_client.setex(f"places_pending:{user_id}", 600, _json.dumps(pending))
                return "Чтобы найти что-то рядом — мне нужно знать где ты находишься. Нажми 📎 внизу → «Геопозиция» → отправь, и я сразу покажу ближайшие."

            # Places API — для «рядом» (с координатами) и «лучшие/топ»
            limit = max(1, min(3, tool_input.get("limit", 3)))

            location = tool_input.get("location") if not sort_by_distance else None
            text_query = f"{query} {location}".strip() if location else query

            body: dict = {"textQuery": text_query, "maxResultCount": 20}
            if lat is not None and lon is not None:
                body["locationBias"] = {"circle": {"center": {"latitude": lat, "longitude": lon}, "radius": 30000.0}}

            async with _httpx.AsyncClient(timeout=10) as _c:
                resp = await _c.post(
                    "https://places.googleapis.com/v1/places:searchText",
                    headers={
                        "X-Goog-Api-Key": api_key,
                        "X-Goog-FieldMask": "places.displayName,places.rating,places.userRatingCount,places.formattedAddress,places.googleMapsUri",
                        "Content-Type": "application/json",
                    },
                    json=body,
                )
            data = resp.json()
            places = data.get("places", [])
            if not places:
                return f"По запросу «{text_query}» ничего не найдено."

            import re as _re
            proper_names = _re.findall(r'\b[A-Z][a-zA-Z]{3,}\b', query)
            if proper_names:
                pn_lower = [w.lower() for w in proper_names]
                places = [p for p in places if any(w in p.get("displayName", {}).get("text", "").lower() for w in pn_lower)]
            if not places:
                return f"По запросу «{text_query}» ничего не найдено рядом."

            # Сортировка: «лучшие/топ» → по рейтингу; остальное (рядом) → как вернул API
            q_lower_sort = query.lower()
            if not sort_by_distance and any(w in q_lower_sort for w in ("лучш", "топ", "top", "best", "рейтинг")):
                places = sorted(places, key=lambda p: (p.get("rating") or 0, p.get("userRatingCount") or 0), reverse=True)
            places = places[:limit]

            lines = []
            btn_parts = []
            for i, p in enumerate(places, 1):
                name_txt = p.get("displayName", {}).get("text", "Без названия")
                rating = p.get("rating")
                reviews = p.get("userRatingCount")
                address = p.get("formattedAddress", "")
                maps_url_p = p.get("googleMapsUri", "")
                addr_short = ", ".join(address.split(",")[:2]) if address else ""

                line = f"{i}. <b>{name_txt}</b>"
                if rating:
                    line += f"\n   ⭐ {rating}"
                    if reviews:
                        line += f" ({reviews} отзывов)"
                if addr_short:
                    line += f"\n   {addr_short}"
                lines.append(line)
                if maps_url_p:
                    label = f"📍 {name_txt}".replace(",", "").replace("|", "")
                    label = label[:38].rstrip() + ".." if len(label) > 40 else label
                    btn_parts.append(f"{label}|{maps_url_p}")

            text = "\n\n".join(lines)
            if btn_parts:
                return f"URL_BUTTONS:{','.join(btn_parts)}\n{text}"
            return text
        except Exception as e:
            return f"Ошибка при поиске мест: {e}"

    # ── Notion ────────────────────────────────────────────────────────────────

    if name in ("notion_search", "notion_get_page", "notion_create_page",
                "notion_update_page", "notion_create_entry", "notion_archive"):
        import httpx as _httpx
        notion_token = os.getenv("NOTION_TOKEN", "")
        if not notion_token:
            return "NOTION_TOKEN не настроен в переменных окружения."
        _notion_headers = {
            "Authorization": f"Bearer {notion_token}",
            "Notion-Version": "2022-06-28",
            "Content-Type": "application/json",
        }
        _NOTION_API = "https://api.notion.com/v1"

        def _rt(rt): return "".join(x.get("plain_text", "") for x in rt)

        if name == "notion_search":
            async def _do():
                payload = {"query": tool_input.get("query", ""), "page_size": 10}
                ft = tool_input.get("filter_type")
                if ft in ("page", "database"):
                    payload["filter"] = {"value": ft, "property": "object"}
                async with _httpx.AsyncClient(timeout=15) as c:
                    r = await c.post(f"{_NOTION_API}/search", headers=_notion_headers, json=payload)
                    r.raise_for_status()
                results = r.json().get("results", [])
                if not results:
                    return "Ничего не найдено."
                lines = []
                for item in results:
                    otype = item.get("object")
                    iid = item.get("id", "").replace("-", "")
                    if otype == "page":
                        props = item.get("properties", {})
                        tp = props.get("title") or props.get("Name") or props.get("Название")
                        title = _rt(tp.get("title", []) or tp.get("rich_text", [])) if tp else "Без названия"
                        lines.append(f"📄 {title} [page_id:{iid}]")
                    elif otype == "database":
                        title = _rt(item.get("title", []))
                        lines.append(f"🗃 {title or 'База данных'} [database_id:{iid}]")
                return "\n".join(lines)
            return await _do()

        if name == "notion_get_page":
            async def _do():
                pid = tool_input["page_id"].replace("-", "")
                async with _httpx.AsyncClient(timeout=30) as c:
                    rp = await c.get(f"{_NOTION_API}/pages/{pid}", headers=_notion_headers)
                    rp.raise_for_status()
                    page = rp.json()
                    all_blocks = []
                    cursor = None
                    while True:
                        url = f"{_NOTION_API}/blocks/{pid}/children?page_size=100"
                        if cursor:
                            url += f"&start_cursor={cursor}"
                        rb = await c.get(url, headers=_notion_headers)
                        rb.raise_for_status()
                        bd = rb.json()
                        all_blocks.extend(bd.get("results", []))
                        if not bd.get("has_more"):
                            break
                        cursor = bd.get("next_cursor")
                        if len(all_blocks) >= 200:
                            break

                def _bstr(b):
                    bt = b.get("type", "")
                    d = b.get(bt, {})
                    text = _rt(d.get("rich_text", []))
                    if bt in ("heading_1","heading_2","heading_3"):
                        return f"{'#'*int(bt[-1])} {text}"
                    if bt == "bulleted_list_item": return f"• {text}"
                    if bt == "numbered_list_item": return f"1. {text}"
                    if bt == "to_do": return f"[{'x' if d.get('checked') else ' '}] {text}"
                    if bt == "child_page": return f"📄 {d.get('title','Страница')} [page_id:{b.get('id','').replace('-','')}]"
                    if bt == "child_database": return f"🗃 {d.get('title','БД')} [database_id:{b.get('id','').replace('-','')}]"
                    return text

                props = page.get("properties", {})
                tp = props.get("title") or props.get("Name") or props.get("Название")
                title = _rt(tp.get("title", []) or tp.get("rich_text", [])) if tp else "Без названия"
                lines = [f"# {title}", ""]
                for b in all_blocks:
                    s = _bstr(b)
                    if s:
                        lines.append(s)
                return "\n".join(lines) if len(lines) > 2 else "Страница пуста."
            return await _do()

        if name == "notion_create_page":
            async def _do():
                pid = tool_input["parent_id"].replace("-", "")
                title = tool_input["title"]
                content = tool_input.get("content", "")
                async with _httpx.AsyncClient(timeout=15) as c:
                    rcheck = await c.get(f"{_NOTION_API}/pages/{pid}", headers=_notion_headers)
                    parent_type = "page_id" if rcheck.status_code == 200 else "database_id"
                children = []
                for para in content.split("\n\n"):
                    p = para.strip()
                    if p:
                        children.append({"object":"block","type":"paragraph","paragraph":{"rich_text":[{"type":"text","text":{"content":p}}]}})
                payload = {
                    "parent": {parent_type: pid},
                    "properties": {"title": {"title": [{"type":"text","text":{"content":title}}]}}
                }
                if children:
                    payload["children"] = children[:100]
                async with _httpx.AsyncClient(timeout=15) as c:
                    r = await c.post(f"{_NOTION_API}/pages", headers=_notion_headers, json=payload)
                    r.raise_for_status()
                    page = r.json()
                return f"✅ Страница создана: {title}\n{page.get('url','')}"
            return await _do()

        if name == "notion_update_page":
            async def _do():
                pid = tool_input["page_id"].replace("-", "")
                content = tool_input["content"]
                children = []
                for para in content.split("\n\n"):
                    p = para.strip()
                    if p:
                        children.append({"object":"block","type":"paragraph","paragraph":{"rich_text":[{"type":"text","text":{"content":p}}]}})
                if not children:
                    return "Нечего добавлять."
                async with _httpx.AsyncClient(timeout=15) as c:
                    r = await c.patch(f"{_NOTION_API}/blocks/{pid}/children", headers=_notion_headers, json={"children":children[:100]})
                    r.raise_for_status()
                return "✅ Текст добавлен на страницу."
            return await _do()

        if name == "notion_create_entry":
            async def _do():
                db_id = tool_input["database_id"].replace("-", "")
                title = tool_input["title"]
                async with _httpx.AsyncClient(timeout=15) as c:
                    rdb = await c.get(f"{_NOTION_API}/databases/{db_id}", headers=_notion_headers)
                    rdb.raise_for_status()
                    db_props = rdb.json().get("properties", {})
                title_key = next((k for k,v in db_props.items() if v.get("type")=="title"), "Name")
                payload = {
                    "parent": {"database_id": db_id},
                    "properties": {title_key: {"title": [{"type":"text","text":{"content":title}}]}}
                }
                async with _httpx.AsyncClient(timeout=15) as c:
                    r = await c.post(f"{_NOTION_API}/pages", headers=_notion_headers, json=payload)
                    r.raise_for_status()
                    page = r.json()
                return f"✅ Запись добавлена: {title}\n{page.get('url','')}"
            return await _do()

        if name == "notion_archive":
            async def _do():
                pid = tool_input["page_id"].replace("-", "")
                async with _httpx.AsyncClient(timeout=15) as c:
                    r = await c.patch(f"{_NOTION_API}/pages/{pid}", headers=_notion_headers, json={"archived": True})
                    r.raise_for_status()
                return "✅ Страница перемещена в архив."
            return await _do()

    # ── Telegram каналы ───────────────────────────────────────────────────────

    if name == "tg_list_channels":
        async def _tg_list():
            from telethon import TelegramClient
            from telethon.sessions import StringSession
            from telethon.tl.types import Channel
            api_id = os.getenv("TELEGRAM_API_ID")
            api_hash = os.getenv("TELEGRAM_API_HASH")
            session_str = os.getenv("TELETHON_SESSION", "")
            if not api_id or not api_hash:
                return "TELEGRAM_API_ID или TELEGRAM_API_HASH не настроены."
            client = TelegramClient(StringSession(session_str), int(api_id), api_hash)
            try:
                await client.connect()
                if not await client.is_user_authorized():
                    return "Telethon-сессия не авторизована — обнови TELETHON_SESSION."
                channels = []
                async for dialog in client.iter_dialogs():
                    if isinstance(dialog.entity, Channel) and dialog.entity.broadcast:
                        uname = f"@{dialog.entity.username}" if dialog.entity.username else ""
                        channels.append(f"• {dialog.name}{' ' + uname if uname else ''}")
                    if len(channels) >= 20:
                        break
                if not channels:
                    return "Подписки на каналы не найдены."
                return "Твои Telegram-каналы:\n" + "\n".join(channels)
            finally:
                await client.disconnect()
        return _run_async_in_thread(_tg_list())

    if name == "tg_read_channel":
        async def _tg_read():
            from telethon import TelegramClient
            from telethon.sessions import StringSession
            from telethon.tl.types import Channel
            from datetime import datetime, timezone, timedelta
            api_id = os.getenv("TELEGRAM_API_ID")
            api_hash = os.getenv("TELEGRAM_API_HASH")
            session_str = os.getenv("TELETHON_SESSION", "")
            if not api_id or not api_hash:
                return "TELEGRAM_API_ID или TELEGRAM_API_HASH не настроены."
            channel_query = tool_input["channel"].lstrip("@").lower()
            days = min(int(tool_input.get("days", 7)), 30)
            client = TelegramClient(StringSession(session_str), int(api_id), api_hash)
            try:
                await client.connect()
                if not await client.is_user_authorized():
                    return "Telethon-сессия не авторизована — обнови TELETHON_SESSION."
                target_entity = None
                target_title = tool_input["channel"]
                async for dialog in client.iter_dialogs():
                    if not (isinstance(dialog.entity, Channel) and dialog.entity.broadcast):
                        continue
                    uname = (dialog.entity.username or "").lower()
                    title = (dialog.name or "").lower()
                    if channel_query == uname or channel_query in title or title in channel_query:
                        target_entity = dialog.entity
                        target_title = dialog.name
                        break
                if target_entity is None:
                    return f"Канал «{tool_input['channel']}» не найден среди подписок."
                posts = []
                total_chars = 0
                if days == 0:
                    async for msg in client.iter_messages(target_entity, limit=50):
                        if msg.text or msg.caption:
                            text = (msg.text or msg.caption)[:2000]
                            date = msg.date.strftime("%d.%m %H:%M") if msg.date else ""
                            posts.append(f"[{date}] {text}")
                            break
                else:
                    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
                    async for msg in client.iter_messages(target_entity, reverse=False):
                        if msg.date and msg.date < cutoff:
                            break
                        if not (msg.text or msg.caption):
                            continue
                        text = (msg.text or msg.caption)[:1000]
                        date = msg.date.strftime("%d.%m %H:%M") if msg.date else ""
                        entry = f"[{date}] {text}"
                        total_chars += len(entry)
                        if total_chars > 50000:
                            posts.append("[...посты обрезаны по объему]")
                            break
                        posts.append(entry)
                if not posts:
                    label = "последний пост" if days == 0 else f"посты за {days} дн."
                    return f"Нет текстовых постов в «{target_title}» ({label})."
                period_label = "Последний пост" if days == 0 else f"Посты за {days} дн."
                return f"{period_label} — {target_title}:\n\n" + "\n\n---\n\n".join(posts)
            finally:
                await client.disconnect()
        return _run_async_in_thread(_tg_read())

    # ── Gmail: сохранить черновик ─────────────────────────────────────────────

    if name == "gmail_save_draft":
        try:
            import base64
            from email.mime.text import MIMEText
            service = get_gmail_service()
            msg = MIMEText(tool_input["body"], "plain", "utf-8")
            msg["to"] = tool_input["to"]
            msg["subject"] = tool_input["subject"]
            raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("utf-8")
            service.users().drafts().create(userId="me", body={"message": {"raw": raw}}).execute()
            return f"✅ Черновик сохранен: {tool_input['subject']} → {tool_input['to']}"
        except Exception as e:
            return f"Ошибка: {e}"

    return f"[Инструмент '{name}' не найден]"

# Проверка ответа второй моделью: копия JUDGE_SYSTEM из VELA (src/ai/claude_client.py)
JUDGE_SYSTEM = (
    "You check one reply of a Telegram assistant before it is sent. Look ONLY for these defects:\n"
    "1. it gives up a correct position only because the user insists, with no new fact;\n"
    "2. it claims to remember something that is not in the conversation shown;\n"
    "3. it replies in a language different from the user's last message (a translation request is fine);\n"
    "4. it describes details of an attached photo that the photo does not show (only if a photo is attached);\n"
    "5. it gives an example request with a city or place that does not exist;\n"
    "6. the user sent new text to translate, and the reply translates older text instead;\n"
    "7. a route or trip plan puts stops in a different country than asked, or a total in the reply contradicts its own items.\n"
    "Anything else is fine, even if you would phrase it differently. If none of the 7 applies, answer exactly OK. "
    "Otherwise answer FIX: and one short sentence in Russian saying what exactly is wrong."
)


async def _judge_reply(user_text, prior_messages, answer: str, image_data=None) -> str:
    try:
        hist = []
        for m in prior_messages[-7:-1]:
            c = m.get("content") if isinstance(m, dict) else None
            if isinstance(c, str) and c.strip():
                hist.append(f"- {c[:600]}")
        text = (f"Earlier messages:\n{chr(10).join(hist) or '(none)'}\n\n"
                f"User's last message:\n{(user_text or '')[:2000]}\n\nReply to check:\n{answer[:4000]}")
        content = text
        if image_data:
            content = [{"type": "image", "source": {"type": "base64", "media_type": image_data["media_type"],
                                                    "data": image_data["data"]}}, {"type": "text", "text": text}]
        resp = await asyncio.to_thread(
            anthropic.messages.create, model=MODEL_FAST, max_tokens=100, system=JUDGE_SYSTEM,
            messages=[{"role": "user", "content": content}])
        out = "".join(getattr(b, "text", "") for b in resp.content if getattr(b, "type", "") == "text").strip()
        return out[4:].strip()[:300] if out.upper().startswith("FIX:") else ""
    except Exception as e:
        logger.warning(f"проверка ответа не удалась: {e}")
        return ""


# ── Agent loop ────────────────────────────────────────────────────────────────

async def run_agent(user_id: int, user_text: str, image_data: dict = None, send_photo=None) -> str:
    history = get_history(user_id)
    if image_data:
        default_photo_text = (
            "[Пользователь прислал фото без подписи. НЕ описывай содержимое. "
            "Пользователю ничего не отправляй сам, даже если недавно отправлял фото на email. Ответь ровно: "
            "📎 Фото получено. Что сделать?" "\n— Отправить на email\n— Загрузить в Drive\n— Проанализировать" "]"
        )
        user_content = [
            {"type": "image", "source": {"type": "base64", "media_type": image_data["media_type"], "data": image_data["data"]}},
            {"type": "text", "text": user_text or default_photo_text}
        ]
    else:
        user_content = user_text
    history.append({"role": "user", "content": user_content})

    if len(history) > 60:
        history = history[-60:]
    # Чистим разорванные пары tool_use/tool_result: обрезка окна или обрыв цикла
    # по max_tokens оставляют половину пары, API отвечает на нее 400 — и бот
    # отдает ошибку на каждое следующее сообщение, пока история не сброшена
    history = sanitize_tool_pairs(history)

    messages = list(history)
    user_tz = get_user_tz(user_id)
    now = datetime.now(user_tz)
    days = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
    # Статичная часть промпта кешируется на час, поэтому дата и память вынесены
    # во второй блок: раньше время с точностью до минуты стояло внутри промпта и
    # каждый запрос платил все 10 897 токенов по полной цене вместо чтения кеша.
    _now_str = f"{now.strftime('%d.%m.%Y')}, {days[now.weekday()]}, {now.strftime('%H:%M')} ({user_tz.zone})"
    _static = SYSTEM_PROMPT.format(datetime="указаны ниже")
    _dynamic = f"Текущая дата и время: {_now_str}"
    memories = get_user_memory(user_id)
    if memories:
        memory_lines = "\n".join(f"• {m['key']}: {m['value']}" for m in memories)
        _dynamic += f"\n\nДолгосрочная память о пользователе (факты из прошлых сессий):\n{memory_lines}"
    system = [
        {"type": "text", "text": _static, "cache_control": {"type": "ephemeral", "ttl": "1h"}},
        {"type": "text", "text": _dynamic},
    ]

    last_tool_result = ""
    # Проверка второй моделью один раз на ответ; индекс черновика, отправленного переписать
    _judged = False
    _draft_at = None

    for _ in range(10):
        _tools = list(TOOLS)
        if _tools:
            _last = dict(_tools[-1])
            _last["cache_control"] = {"type": "ephemeral", "ttl": "1h"}
            _tools[-1] = _last
        # Запрос в отдельном потоке: синхронный вызов внутри async останавливал весь бот
        # на время ответа (напоминания, алерты, другие сообщения), и таймаут 120 с его не прерывал
        response = await asyncio.to_thread(
            anthropic.messages.create,
            model=MODEL_MAIN,
            max_tokens=4096,
            system=system,
            tools=_tools,
            messages=messages
        )

        assistant_content = response.content
        messages.append({"role": "assistant", "content": assistant_content})

        if response.stop_reason == "end_turn":
            text = "".join(
                block.text for block in assistant_content
                if hasattr(block, "text")
            )
            # Смысловая проверка ответа второй моделью, как в VELA (claude_client.judge_answer,
            # 24.11.2026): нашла сбой, ответ переписывается один раз
            if text.strip() and not _judged and not text.startswith(("URL_BUTTONS:", "FLIGHTS_BTN:")):
                _judged = True
                _verdict = await _judge_reply(user_text, messages[:-1], text, image_data)
                if _verdict:
                    logger.warning(f"проверка ответа нашла: {_verdict[:150]}")
                    _draft_at = len(messages) - 1
                    messages.append({"role": "user", "content": f"[Проверка ответа перед отправкой: {_verdict} Перепиши ответ целиком, исправив это. О проверке не упоминай.]"})
                    continue
            if _draft_at is not None:
                # Черновик и просьба переписать в историю не идут
                messages = messages[:_draft_at] + messages[_draft_at + 2:]
            set_history(user_id, serialize_messages(messages))
            return strip_llm_dashes(text) or last_tool_result or "Готово."

        if response.stop_reason == "tool_use":
            tool_results = []
            for block in assistant_content:
                if block.type == "tool_use":
                    logger.info(f"tool_use: {block.name}({block.input})")
                    result = await execute_tool(block.name, block.input, user_id)
                    logger.info(f"tool_result: {block.name} → {result[:200]}")
                    if result.startswith("IMAGE_URL:") and send_photo:
                        rest = result[len("IMAGE_URL:"):]
                        url = rest.split("\n")[0].strip()
                        tip = rest[len(url):].strip()
                        await send_photo(url, tip or None)
                        import time as _t
                        _last_generated_image[user_id] = (url, _t.time())
                        result = "Изображение сгенерировано и отправлено."
                    elif result.startswith("VIDEO_URL:") and send_photo:
                        await send_photo(result[len("VIDEO_URL:"):].strip(), None, video=True)
                        result = "Видео сгенерировано и отправлено."
                    elif result.startswith("PDF_READY:") and getattr(send_photo, "document", None) and user_id in _pending_pdf:
                        _data, _fname = _pending_pdf.pop(user_id)
                        await send_photo.document(_data, _fname)
                        result = f"PDF отправлен в чат файлом ({result[len('PDF_READY:'):]} стр.). Текст документа в ответе не повторяй."
                    elif result.startswith("STICKERS_READY:") and getattr(send_photo, "button", None):
                        _url, _n = result[len("STICKERS_READY:"):].rsplit("|", 1)
                        await send_photo.button(f"🎉 Стикерпак готов: {_n} стикеров с твоего фото.", "Добавить стикеры", _url)
                        result = "Sticker pack is already sent to the chat with an add button. Do not repeat the link."
                    elif result.startswith("STICKERS_READY:"):
                        result = "Sticker pack is ready: " + result[len("STICKERS_READY:"):].rsplit("|", 1)[0]
                    elif result.startswith("PDF_READY:"):
                        _pending_pdf.pop(user_id, None)
                        result = "PDF здесь не отправить: попроси PDF в личном чате с ботом."
                    last_tool_result = result
                    tool_results.append({
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": result
                    })
            messages.append({"role": "user", "content": tool_results})
            continue

        # max_tokens или другой stop_reason — извлекаем частичный текст
        partial_text = "".join(
            block.text for block in assistant_content
            if hasattr(block, "text")
        )
        if partial_text:
            set_history(user_id, serialize_messages(messages))
            return strip_llm_dashes(partial_text)
        break

    set_history(user_id, serialize_messages(messages))
    return last_tool_result or "Готово."

# ── Helpers ───────────────────────────────────────────────────────────────────

async def _send_reply(reply: str, message):
    """Отправляет ответ агента. Обрабатывает FLIGHTS_BTN: и URL_BUTTONS:."""
    if reply.startswith("FLIGHTS_BTN:"):
        rest = reply[len("FLIGHTS_BTN:"):]
        first_nl = rest.find("\n")
        btn_url = rest[:first_nl].strip()
        text_body = rest[first_nl + 1:].strip()
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("Перейти на Aviasales", url=btn_url)]])
        for i in range(0, len(text_body), 4096):
            await message.reply_text(
                text_body[i:i + 4096],
                parse_mode="HTML",
                reply_markup=keyboard if i == 0 else None
            )
    elif reply.startswith("URL_BUTTONS:"):
        rest = reply[len("URL_BUTTONS:"):]
        first_nl = rest.find("\n")
        if first_nl != -1:
            btns_str = rest[:first_nl].strip()
            text_body = rest[first_nl + 1:].strip()
        else:
            btns_str = rest.strip()
            text_body = "Результаты:"
        keyboard_rows = []
        for item in btns_str.split(","):
            if "|" in item:
                label, url = item.split("|", 1)
                label = label.strip()[:40]
                if url.strip().startswith("http"):
                    keyboard_rows.append([InlineKeyboardButton(label, url=url.strip())])
        keyboard = InlineKeyboardMarkup(keyboard_rows) if keyboard_rows else None
        pm = "HTML" if "<b>" in text_body else None
        await message.reply_text(text_body or "Результаты:", parse_mode=pm, reply_markup=keyboard, disable_web_page_preview=True)
    else:
        pm = "HTML" if "<b>" in reply and "</b>" in reply else None
        for i in range(0, len(reply), 4096):
            await message.reply_text(reply[i:i + 4096], parse_mode=pm, disable_web_page_preview=True)

# ── Handlers ──────────────────────────────────────────────────────────────────

async def send_voice_reminder(bot, user_id: int, text: str):
    """Отправляет текстовое напоминание."""
    import re
    clean_text = re.sub(r'[^\w\s\.,!?:;\-\(\)«»"\']+', '', text).strip()
    await bot.send_message(chat_id=user_id, text=f"Напоминаю: {clean_text}")

def _brave_search(query: str, count: int = 8) -> list[dict]:
    """Выполняет поиск через Brave Search, возвращает список {title, description, url}."""
    headers = {
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
        "X-Subscription-Token": os.getenv("BRAVE_API_KEY"),
    }
    resp = requests.get(
        "https://api.search.brave.com/res/v1/web/search",
        headers=headers,
        params={"q": query, "count": count, "freshness": "pw"},  # pw = past week
        timeout=10,
    )
    return resp.json().get("web", {}).get("results", [])


def _hn_search(query: str) -> list[dict]:
    """Ищет в HackerNews через Algolia API, возвращает список {title, url, points}."""
    resp = requests.get(
        "https://hn.algolia.com/api/v1/search",
        params={"query": query, "tags": "story", "numericFilters": "created_at_i>{}".format(
            int(__import__("time").time()) - 7 * 24 * 3600
        ), "hitsPerPage": 10},
        timeout=10,
    )
    hits = resp.json().get("hits", [])
    return [{"title": h["title"], "url": h.get("url", ""), "points": h.get("points", 0)} for h in hits]


async def send_weekly_ai_digest(context):
    """Еженедельный дайджест по личным ИИ-ассистентам в Telegram на рынке СНГ — каждый пн в 12:00."""
    user_id = 661638470
    try:
        await context.bot.send_chat_action(chat_id=user_id, action="typing")

        # ── Brave Search: строго по нише ─────────────────────────────────────
        BRAVE_QUERIES = [
            # СНГ
            "личный ИИ-ассистент Telegram запуск 2026",
            "Telegram бот ассистент Россия СНГ Казахстан",
            "Mira Telegram Cocoon обновление",
            # Мир / EN — ищем продукты с профилем VELA: без кода, готовый бот, модули, интеграции, LLM, в Telegram
            "personal AI assistant Telegram bot no-code 2026",
            "Telegram AI assistant bot Gmail calendar integrations",
            "AI assistant in Telegram like Mira launch",
            "no-code personal AI agent Telegram bot modules",
        ]
        brave_items = []
        for q in BRAVE_QUERIES:
            try:
                results = _brave_search(q, count=6)
                for r in results:
                    brave_items.append(f"- {r['title']}: {r.get('description', '')[:120]} ({r['url']})")
            except Exception:
                pass

        # ── HackerNews: только по нашим ключевым словам ──────────────────────
        HN_QUERIES = ["AI agent", "AI assistant", "chatbot platform", "AI bot"]
        # Слова-исключения чтобы не тянуть общий LLM/ML шум
        EXCLUDE_WORDS = {"llm training", "fine-tuning", "dataset", "paper", "arxiv", "benchmark", "model weights"}
        hn_items = []
        seen_titles = set()
        for q in HN_QUERIES:
            try:
                hits = _hn_search(q)
                for h in hits:
                    title_low = h["title"].lower()
                    if h["title"] in seen_titles:
                        continue
                    if any(ex in title_low for ex in EXCLUDE_WORDS):
                        continue
                    seen_titles.add(h["title"])
                    hn_items.append(f"- [{h['points']}pts] {h['title']} ({h['url']})")
            except Exception:
                pass

        # ── Reddit (если настроен) ────────────────────────────────────────────
        reddit_items = []
        reddit_id = os.getenv("REDDIT_CLIENT_ID")
        reddit_secret = os.getenv("REDDIT_CLIENT_SECRET")
        if reddit_id and reddit_secret:
            try:
                import praw
                reddit = praw.Reddit(
                    client_id=reddit_id,
                    client_secret=reddit_secret,
                    user_agent=os.getenv("REDDIT_USER_AGENT", "tg-bot-digest/1.0"),
                )
                SUBREDDITS = ["AIAssistants", "chatbot", "artificial", "LocalLLaMA", "SaaS"]
                INCLUDE_WORDS = {"agent", "assistant", "chatbot", "bot", "copilot", "autonomous"}
                for sub_name in SUBREDDITS:
                    try:
                        sub = reddit.subreddit(sub_name)
                        for post in sub.top(time_filter="week", limit=15):
                            title_low = post.title.lower()
                            if not any(w in title_low for w in INCLUDE_WORDS):
                                continue
                            reddit_items.append(
                                f"- [r/{sub_name}, {post.score}↑] {post.title} ({post.url})"
                            )
                    except Exception:
                        pass
            except ImportError:
                pass

        # ── Формируем промпт для Claude ──────────────────────────────────────
        now = now_local()
        raw_data = []
        if brave_items:
            raw_data.append("=== WEB (Brave Search) ===\n" + "\n".join(brave_items[:30]))
        if hn_items:
            raw_data.append("=== HACKER NEWS ===\n" + "\n".join(hn_items[:20]))
        if reddit_items:
            raw_data.append("=== REDDIT ===\n" + "\n".join(reddit_items[:30]))

        if not raw_data:
            await context.bot.send_message(chat_id=user_id, text="⚠️ Недельный дайджест: не удалось получить данные.")
            return

        product_profile = """ПРОДУКТ — VELA (velabot.io):
Личный ИИ-ассистент в Telegram. Юзер регистрируется, вставляет токен от BotFather и получает свой брендированный бот под своим именем. Модули включаются автоматически по плану. Под капотом Claude API (Anthropic). Без кода, без серверов.

РЫНОК: B2C, два рынка — русскоязычный СНГ (Казахстан, Россия, Беларусь, Украина) И англоязычный мир (EN: США, Европа, Индия и др., velabot.io/en). Активные люди, повседневные задачи.

МОДУЛИ: погода, напоминания, курсы валют/криптовалют/акций, веб-поиск, утренний дайджест, фото-анализ и калории, авиабилеты, Google Calendar, Gmail, Drive, Tasks, генерация изображений, долгосрочная память, ценовые алерты.

ТАРИФЫ: Basic ($0, 15 сообщений/день), Pro ($7/мес, безлимит + все модули).

ИЗВЕСТНЫЕ КОНКУРЕНТЫ (актуальный список на апрель 2026):
- Mira (mira.tg, @mira_ibot) — ГЛАВНАЯ УГРОЗА. Запущена февраль 2026. Официальный AI-ассистент Telegram на блокчейне Cocoon (TON Foundation, The Open Platform). 800+ интеграций через Mira Connect, Claude/GPT-5/Veo3, доступ к 1B+ юзеров TG. Free + Pro подписка через Telegram Stars.
- OK, Bob! (okbob.app, @okbob_bot) — узкоспециализированный task tracker + AI-чат /bob с памятью. Целевая аудитория — команды 3-10 человек.
- OpenClaw (openclaw.ai) — open-source self-hosted AI-агент для разработчиков. Вокруг есть SaaS-обертки EaseClaw, KiloClaw, Zo.

ИЗ ПРЕЖНЕГО СПИСКА УБРАНЫ КАК НЕРЕЛЕВАНТНЫЕ: Salebot (воронки продаж B2B), PuzzleBot (конструктор сценариев B2B), Moltbot/BotFlow.

ТЕХНИЧЕСКАЯ БАЗА: Claude API с оплатой по токенам. НЕ перепродает подписки, НЕ использует чужие аккаунты. Инфраструктурные новости про блокировку подписок LLM-провайдерами к VELA НЕ относятся.

ОТЛИЧИЕ VELA: проще конкурентов (без сценариев и блок-схем), мультиязычный (RU и EN), фокус на личном использовании, свой брендированный бот через BotFather, оплата картой или Telegram Stars."""

        prompt = f"""Ты — конкурентный аналитик продукта VELA на ДВУХ рынках сразу: русскоязычный СНГ И англоязычный мир (EN). Ниша VELA — личный ИИ-ассистент в Telegram. Твоя задача — найти продукты С ТАКИМ ЖЕ ПРОФИЛЕМ как у VELA и Mira (см. определение ниже), на любом из двух рынков. Ниже профиль и сырые новости за неделю до {now.strftime('%d.%m.%Y')}.

{product_profile}

ЗАДАЧА:
Из новостей отбери ТОЛЬКО прямые угрозы продукту VELA в нише «личный ИИ-ассистент в Telegram» — на рынке СНГ ИЛИ на международном/EN-рынке. Выведи СНГ и мировые угрозы ОДНИМ текстом. Будь максимально строгим — только реальные конкуренты как VELA, не мусор, только угрозы.

ПРОФИЛЬ ПРЯМОГО КОНКУРЕНТА (как VELA и Mira) — продукт должен иметь ВСЕ признаки:
1. Живёт в Telegram (бот, не отдельное приложение/веб/WhatsApp)
2. Под капотом LLM (Claude / GPT / Gemini и т.п.)
3. B2C — для обычного человека и личного использования (не для бизнеса/команд/разработчиков)
4. Без кода — юзер ничего не программирует и не хостит сам
5. Юзер получает готового бота-ассистента (свой брендированный или общий)
6. Несколько модулей и интеграций (почта, календарь, финансы, напоминания, поиск, задачи) — а НЕ одна узкая функция
Продукт со ВСЕМИ 6 признаками = прямой конкурент на любом рынке. Нет хотя бы одного — это НЕ прямой конкурент.

ВКЛЮЧАЙ ТОЛЬКО:
- Новый продукт с профилем выше (как VELA/Mira) — для СНГ/русскоязычной ИЛИ англоязычной/мировой аудитории
- Обновление прямых конкурентов (Mira, OK, Bob!, OpenClaw) на любом из двух рынков
- Выход Telegram, TON Foundation, Google, Apple, OpenAI в нишу личных ИИ-ассистентов в Telegram (любой рынок)

НЕ ВКЛЮЧАЙ (СТРОГО):
- Корпоративные enterprise-агенты и автоматизацию бизнеса
- Инфраструктурные новости (цены API, политика LLM-провайдеров, блокировки подписок) — это НЕ конкуренты
- Продукты на других платформах (SMS, WhatsApp, веб, мобильные приложения) — другой рынок
- ИИ-агенты общего назначения без привязки к Telegram
- Академические исследования, бенчмарки, датасеты, модели
- Общие новости про LLM и ИИ-индустрию

УРОВНИ УГРОЗЫ — строго по критериям:
🔴 — прямой конкурент: продукт со ВСЕМИ 6 признаками профиля выше (Telegram + LLM + B2C + без кода + готовый бот + модули и интеграции). Рынок не важен — СНГ или EN/мировой одинаково 🔴.
🟡 — косвенный: в Telegram + B2C + LLM, но по сути одна узкая функция без модулей и интеграций (write-helper в строке ввода, переводчик, суммаризатор чатов, групповой AI, генератор стикеров — без почты/календаря/финансов)

КРИТИЧНО: не завышай уровень угрозы. Если продукт не в Telegram — максимум 🟢. Если не B2C или требует кода/самохостинга (для разработчиков) — это не прямой конкурент. Рынок (СНГ или EN) на уровень угрозы НЕ влияет — международный продукт с профилем VELA это тоже 🔴.

КРИТЕРИЙ USE-CASE OVERLAP — обязательная проверка перед 🔴:
Сравни функционал продукта со списком модулей VELA (погода, напоминания, курсы валют/криптовалют/акций, веб-поиск, утренний дайджест, фото-анализ и калории, авиабилеты, Google Calendar/Gmail/Drive/Tasks, генерация изображений, долгосрочная память, ценовые алерты).
- Если продукт закрывает 50%+ этих модулей или близкие use-cases (почта, календарь, задачи, личная продуктивность с памятью) → 🔴
- Если продукт делает что-то другое (помощь в переписке, перевод сообщений, суммаризация чатов, групповые AI, креативные генераторы, развлекательный AI-собеседник) → максимум 🟡, даже если он в Telegram + B2C + дешевый
Пример: Mira (AI-агент с памятью, поиском, генерацией) → 🔴. Telegram Premium AI (write-helper в строке ввода) → 🟡. ChatGPT-плагин для Telegram без интеграций → 🟡.

ФОРМАТ (строго):
- Никакого markdown: никаких **, *, #, _
- Каждый пункт: метка + название + тире + 1-2 предложения + (ссылка)
- Никаких --- разделителей

ЕСЛИ ЕСТЬ релевантные новости:
🎯 АНАЛИЗ КОНКУРЕНТОВ VELA ({now.strftime('%d.%m.%Y')})

🔴/🟡 Название — суть. (ссылка)

Вывод: 1-2 предложения.

ЕСЛИ НЕТ ничего релевантного — выведи ТОЛЬКО эту одну строку, без объяснений, без разбора источников, без «из всего массива»:
✅ Анализ конкурентов VELA ({now.strftime('%d.%m.%Y')}): прямых угроз за неделю не обнаружено. Рынок спокойный.

ДАННЫЕ:
{chr(10).join(raw_data)}"""

        client = Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))
        response = await asyncio.to_thread(
            client.messages.create,
            model=MODEL_MAIN,
            max_tokens=2000,
            messages=[{"role": "user", "content": prompt}],
        )
        digest_text = _response_text(response)

        for i in range(0, len(digest_text), 4096):
            await context.bot.send_message(chat_id=user_id, text=digest_text[i:i + 4096], disable_web_page_preview=True)

        # Сохраняем в историю — чтобы бот помнил что отправлял дайджест
        history = get_history(user_id)
        history.append({"role": "assistant", "content": f"[Автоматический конкурентный дайджест]\n{digest_text}"})
        set_history(user_id, history)

    except Exception as e:
        logger.error(f"Weekly digest error: {e}", exc_info=True)
        await context.bot.send_message(chat_id=user_id, text=f"⚠️ Ошибка недельного дайджеста: {e}")


_digest_sent_today = {}

async def check_morning_digest(context):
    user_id = 661638470
    if not is_morning_digest_enabled(user_id):
        return
    user_tz = get_user_tz(user_id)
    now = datetime.now(user_tz)
    today = now.strftime("%Y-%m-%d")
    if _digest_sent_today.get(user_id) == today:
        return
    h, m = get_digest_time(user_id)
    if now.hour == h and now.minute >= m:
        _digest_sent_today[user_id] = today
        await send_morning_digest(context)

async def send_morning_digest(context):
    user_id = 661638470
    try:
        sections = get_digest_sections(user_id)
        show_weather = sections.get("weather", False)
        show_calendar = sections.get("calendar", False)
        show_tasks = sections.get("tasks", False)

        tokens = get_digest_tokens(user_id)
        if not show_weather and not show_calendar and not show_tasks and not tokens:
            await context.bot.send_message(
                chat_id=user_id,
                text="Доброе утро! Дайджест включен, но ничего не добавлено.\n\nЧто добавить? Напиши, например:\n• «добавь погоду»\n• «добавь BTC и ETH»\n• «добавь напоминания»"
            )
            return

        now = now_local()
        days = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
        months = ["января","февраля","марта","апреля","мая","июня","июля","августа","сентября","октября","ноября","декабря"]
        date_str = f"{now.day} {months[now.month-1]}, {days[now.weekday()]}"
        lines = [f"Привет! Сегодня {date_str}", ""]

        # Погода — текущая + прогноз на день
        if show_weather:
            try:
                api_key = os.getenv("OPENWEATHER_API_KEY")
                resp = requests.get("https://api.openweathermap.org/data/2.5/weather",
                    params={"q": "Almaty", "appid": api_key, "units": "metric", "lang": "ru"}, timeout=10)
                w = resp.json()
                desc = w["weather"][0]["description"].capitalize()
                temp = w["main"]["temp"]
                feels = w["main"]["feels_like"]
                wind = w["wind"]["speed"]
                icon = _weather_icon(desc)
                lines.append(f"{icon} Погода: {desc}, {temp:.0f}°C (ощущается {feels:.0f}°C), ветер {wind:.0f} м/с")

                # Прогноз на день — мин/макс и осадки
                resp2 = requests.get("https://api.openweathermap.org/data/2.5/forecast",
                    params={"q": "Almaty", "appid": api_key, "units": "metric", "lang": "ru", "cnt": 8}, timeout=10)
                forecast = resp2.json()
                day_items = [i for i in forecast["list"]
                             if 7 <= datetime.fromisoformat(i["dt_txt"].replace(" ", "T")).hour <= 21]
                if not day_items:
                    day_items = forecast["list"]
                temps = [i["main"]["temp"] for i in day_items]
                t_min, t_max = min(temps), max(temps)
                rain = any(
                    ("дождь" in i["weather"][0]["description"] or "rain" in i["weather"][0]["description"] or "ливень" in i["weather"][0]["description"])
                    and i.get("pop", 0) >= 0.4
                    for i in day_items
                )
                snow = any(
                    ("снег" in i["weather"][0]["description"] or "snow" in i["weather"][0]["description"])
                    and i.get("pop", 0) >= 0.4
                    for i in day_items
                )
                precip = "Ожидается дождь, зонт пригодится." if rain else ("Ожидается снег." if snow else "Осадков не ожидается.")
                lines.append(f"Днем от {t_min:.0f} до {t_max:.0f}°C. {precip}")
                tip = _weather_tip(desc, temp, wind)
                if tip:
                    lines.append(tip)
                lines.append("")
            except Exception:
                pass

        # События на сегодня
        if show_calendar:
            try:
                service = get_calendar_service()
                start = now.replace(hour=0, minute=0, second=0, microsecond=0)
                end = now.replace(hour=23, minute=59, second=59, microsecond=0)
                result = service.events().list(
                    calendarId="primary",
                    timeMin=start.isoformat(),
                    timeMax=end.isoformat(),
                    maxResults=10, singleEvents=True, orderBy="startTime"
                ).execute()
                events = result.get("items", [])
                if events:
                    lines.append("События:")
                    for e in events:
                        start_t = e["start"].get("dateTime", e["start"].get("date", ""))
                        if "T" in start_t:
                            t = datetime.fromisoformat(start_t).strftime("%H:%M")
                            lines.append(f"• {t} — {e['summary']}")
                        else:
                            lines.append(f"• {e['summary']}")
                    lines.append("")
            except Exception:
                pass

        # Задачи (только список "Задачи", невыполненные)
        if show_tasks:
            try:
                service = get_tasks_service()
                lists = service.tasklists().list().execute().get("items", [])
                task_lines = []
                for tl in lists:
                    if "задач" in tl["title"].lower() or tl == lists[0]:
                        tasks = service.tasks().list(tasklist=tl["id"]).execute().get("items", [])
                        for t in tasks:
                            if t.get("status") != "completed":
                                task_lines.append(f"• {t['title']}")
                        break
                if task_lines:
                    lines.append("Задачи:")
                    lines.extend(task_lines[:10])
            except Exception:
                pass

        # Крипто-активы из digest_tokens
        digest_tokens = get_digest_tokens(user_id)
        if digest_tokens:
            token_lines = []
            for token in digest_tokens:
                try:
                    addr = token["address"]
                    tname = token.get("name", addr[:8])
                    is_contract = bool(
                        re.match(r"^0x[0-9a-fA-F]{40}$", addr) or
                        re.match(r"^[1-9A-HJ-NP-Za-km-z]{32,48}$", addr)
                    )
                    if is_contract:
                        resp = requests.get(
                            f"https://api.dexscreener.com/latest/dex/tokens/{addr}",
                            headers={"Accept": "application/json"}, timeout=8
                        )
                        data = resp.json()
                        pairs = data.get("pairs") or []
                        if pairs:
                            p = max(pairs, key=lambda x: float(x.get("liquidity", {}).get("usd", 0) or 0))
                            price = float(p.get("priceUsd", 0))
                            change = p.get("priceChange", {}).get("h24", 0) or 0
                            sym = p.get("baseToken", {}).get("symbol", tname)
                            arrow = "📈" if float(change) >= 0 else "📉"
                            sign = "+" if float(change) >= 0 else ""
                            token_lines.append(f"{arrow} {sym}: ${price:.8f} ({sign}{change}% 24ч)")
                    else:
                        price = fetch_asset_price(addr.upper())
                        if price is not None:
                            token_lines.append(f"💰 {addr.upper()}: ${price:,.4f}")
                except Exception:
                    pass
            if token_lines:
                lines.append("Активы:")
                lines.extend(token_lines)
                lines.append("")

        if len(lines) <= 2:
            return

        morning_text = "\n".join(lines)
        await context.bot.send_message(chat_id=user_id, text=morning_text, disable_web_page_preview=True)

        # Сохраняем в историю — чтобы бот помнил что отправлял утренний дайджест
        history = get_history(user_id)
        history.append({"role": "assistant", "content": f"[Автоматический утренний дайджест]\n{morning_text}"})
        set_history(user_id, history)

    except Exception as e:
        logger.error(f"Дайджест ошибка: {e}")

async def check_price_alerts(context):
    if not redis_client:
        return
    for key in redis_client.scan_iter("price_alerts:*"):
        user_id = int(key.split(":")[1])
        alerts = get_price_alerts(user_id)
        if not alerts:
            continue
        remaining = []
        fired = False
        for a in alerts:
            price = fetch_asset_price(a["ticker"])
            if price is None:
                remaining.append(a)
                continue
            triggered = (a["direction"] == "above" and price >= a["target_price"]) or \
                        (a["direction"] == "below" and price <= a["target_price"])
            if triggered:
                direction_text = "достиг" if a["direction"] == "above" else "упал до"
                msg = f"🔔 {a['ticker']} {direction_text} ${price:,.2f} (цель: ${a['target_price']:,.2f})"
                try:
                    await context.bot.send_message(chat_id=user_id, text=msg)
                    fired = True
                except Exception as e:
                    logger.error(f"Ошибка отправки уведомления: {e}")
                    remaining.append(a)
            else:
                remaining.append(a)
        if len(remaining) != len(alerts):
            save_price_alerts(user_id, remaining)

# Цель отправки без входящего сообщения (фоновая задача): те же методы, что у
# message, чтобы работали _send_reply и _make_media_sender
class _ChatTarget:
    def __init__(self, bot, chat_id):
        self.bot, self.chat_id = bot, chat_id

    async def reply_text(self, text, **kw):
        return await self.bot.send_message(chat_id=self.chat_id, text=text, **kw)

    async def reply_photo(self, photo, **kw):
        return await self.bot.send_photo(chat_id=self.chat_id, photo=photo, **kw)

    async def reply_video(self, video, **kw):
        return await self.bot.send_video(chat_id=self.chat_id, video=video, **kw)

    async def reply_document(self, document, **kw):
        return await self.bot.send_document(chat_id=self.chat_id, document=document, **kw)


# Отложенные задачи раз в 5 минут, как check_agent_tasks_loop в VELA: условие
# наступило, задача снимается и ассистент выполняет ее формулировку
async def check_agent_tasks(context):
    if not redis_client:
        return
    for key in redis_client.scan_iter("agent_tasks:*", count=1000):
        user_id = int(key.split(":")[1])
        tasks = get_agent_tasks(user_id)
        remaining, fired = [], []
        for t in tasks:
            try:
                if t.get("condition_type") == "price":
                    price = await asyncio.to_thread(fetch_asset_price, t["ticker"])
                    hit = price is not None and (
                        (t["direction"] == "above" and price >= t["target_price"]) or
                        (t["direction"] == "below" and price <= t["target_price"]))
                    if hit:
                        fired.append((t, f"{t['ticker']} = ${price:,.2f}"))
                    else:
                        remaining.append(t)
                elif t.get("condition_type") == "time":
                    if TZ.localize(datetime.fromisoformat(t["at"])) <= now_local():
                        fired.append((t, t["when"]))
                    else:
                        remaining.append(t)
                else:
                    remaining.append(t)
            except Exception as e:
                logger.error(f"agent_task bad entry {user_id}: {e}")
                remaining.append(t)
        if not fired:
            continue
        save_agent_tasks(user_id, remaining)
        target = _ChatTarget(context.bot, user_id)
        for t, ctx in fired:
            try:
                reply = await asyncio.wait_for(run_agent(
                    user_id,
                    f"[Сработала отложенная задача ({ctx}). Выполни ее сейчас инструментами и коротко отчитайся.] {t['task']}",
                    send_photo=_make_media_sender(target)), timeout=180)
                await _send_reply("🤖 Задача выполнена\n\n" + reply, target)
            except Exception as e:
                logger.error(f"agent_task run {user_id}: {e}", exc_info=True)
                # Осечка не съедает задачу: возвращаем в список, как в VELA
                save_agent_tasks(user_id, get_agent_tasks(user_id) + [t])


async def check_reminders(context):
    if not redis_client:
        return
    now = now_local()
    for key in redis_client.scan_iter("reminders:*"):
        user_id = int(key.split(":")[1])
        reminders = get_reminders(user_id)
        changed = False
        for r in reminders:
            if not r.get("done") and TZ.localize(datetime.fromisoformat(r["at"]).replace(tzinfo=None)) <= now:
                changed = True
                try:
                    await send_voice_reminder(context.bot, user_id, r["text"])
                except Exception as e:
                    logger.error(f"Ошибка отправки напоминания: {e}")
                repeat = r.get("repeat")
                if repeat:
                    from datetime import timedelta as _td
                    trigger_dt = datetime.fromisoformat(r["at"])
                    if repeat == "daily":
                        r["at"] = (trigger_dt + _td(days=1)).isoformat()
                    elif repeat == "weekly":
                        r["at"] = (trigger_dt + _td(weeks=1)).isoformat()
                    elif repeat.startswith("every_") and repeat.endswith("h"):
                        r["at"] = (trigger_dt + _td(hours=max(1, int(repeat[6:-1])))).isoformat()
                    elif repeat.startswith("every_") and repeat.endswith("d"):
                        r["at"] = (trigger_dt + _td(days=max(1, int(repeat[6:-1])))).isoformat()
                    elif repeat.startswith("weekly_"):
                        _wd = {"mon":0,"tue":1,"wed":2,"thu":3,"fri":4,"sat":5,"sun":6}
                        wd = _wd.get(repeat[7:], 0)
                        days_ahead = (wd - trigger_dt.weekday()) % 7 or 7
                        r["at"] = (trigger_dt + _td(days=days_ahead)).isoformat()
                    else:
                        r["done"] = True
                else:
                    r["done"] = True
        if changed:
            save_reminders(user_id, reminders)

ALLOWED_USERS = {661638470}

def authorized(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id not in ALLOWED_USERS:
            return
        return await func(update, context)
    return wrapper

START_RU = (
    "Привет! Вот, что я умею:\n\n"
    "📅 Google Calendar\n"
    "— создать, посмотреть, удалить события\n\n"
    "📋 Google Tasks\n"
    "— создать, посмотреть, удалить задачи\n\n"
    "📧 Gmail\n"
    "— поиск, чтение, отправка, удаление, корзина, спам, отписка\n\n"
    "🗂 Google Drive\n"
    "— поиск, чтение, создание документов, таблиц, папок\n\n"
    "📝 Notion\n"
    "— поиск, чтение, создание страниц и записей в базах данных\n\n"
    "⏰ Напоминания\n"
    "— напомнить о чем-либо в нужное время\n\n"
    "🗒 Блокнот\n"
    "— короткие заметки, идеи, мысли\n\n"
    "🔔 Ценовые уведомления\n"
    "— напомнить, когда нужный актив достигнет определенной цены\n\n"
    "💱 Криптовалюты и валюты\n"
    "— курс любой криптовалюты или фиатной пары\n\n"
    "🌤 Погода\n"
    "— сейчас и прогноз до 5 дней\n\n"
    "📖 Чтение сайтов\n"
    "— открыть ссылку и пересказать содержимое\n\n"
    "📡 Telegram-каналы\n"
    "— читать посты из каналов за любой период и резюмировать\n\n"
    "📸 Анализ фото\n"
    "— описать и ответить на вопросы по фото\n\n"
    "🍽 Анализ калорий по фото\n"
    "— подсчет ккал по фото еды или блюда\n\n"
    "✈️ Поиск авиабилетов\n"
    "— цены на рейсы в нужные даты по всему миру\n\n"
    "🗺 Путеводитель\n"
    "— любые места по всему миру с рейтингом\n\n"
    "🧠 Долгосрочная память\n"
    "— запомню важные факты о тебе\n\n"
    "🌅 Утренний дайджест\n"
    "— погода, курсы активов, напоминания и задачи на день\n\n"
    "📄 Документы\n"
    "— анализировать файлы и отвечать на вопросы по содержимому\n\n"
    "📊 Акции, индексы, драгметаллы и сырье\n"
    "— актуальные цены на все виды активов\n\n"
    "🔍 Поиск в интернете\n"
    "— актуальная информация из сети\n\n"
    "🎨 Генерация изображений\n"
    "— создание изображений по описанию\n\n"
    "🧲 Reddit-радар\n"
    "— свежие треды Reddit с болью под коммент, генерация коммента"
)

START_EN = (
    "Hi! Here's what I can do:\n\n"
    "📅 Google Calendar\n"
    "— create, view, delete events\n\n"
    "📋 Google Tasks\n"
    "— create, view, delete tasks\n\n"
    "📧 Gmail\n"
    "— search, read, send, delete, trash, spam, unsubscribe\n\n"
    "🗂 Google Drive\n"
    "— search, read, create docs, sheets, folders\n\n"
    "📝 Notion\n"
    "— search, read, create pages and database entries\n\n"
    "⏰ Reminders\n"
    "— remind you of anything at the right time\n\n"
    "🔔 Price alerts\n"
    "— notify you when an asset hits a target price\n\n"
    "💱 Crypto and currencies\n"
    "— rate of any crypto or fiat pair\n\n"
    "🌤 Weather\n"
    "— current and up to a 5-day forecast\n\n"
    "📖 Reading websites\n"
    "— open a link and summarize the content\n\n"
    "📡 Telegram channels\n"
    "— read channel posts for any period and summarize\n\n"
    "📸 Photo analysis\n"
    "— describe and answer questions about a photo\n\n"
    "🍽 Calorie analysis by photo\n"
    "— estimate kcal from a photo of food or a dish\n\n"
    "✈️ Flight search\n"
    "— flight prices for your dates worldwide\n\n"
    "🗺 Guide\n"
    "— any places worldwide with ratings\n\n"
    "🧠 Long-term memory\n"
    "— I'll remember important facts about you\n\n"
    "🌅 Morning digest\n"
    "— weather, asset rates, reminders and tasks for the day\n\n"
    "📄 Documents\n"
    "— analyze files and answer questions about the content\n\n"
    "📊 Stocks, indices, precious metals and commodities\n"
    "— live prices for all asset types\n\n"
    "🔍 Web search\n"
    "— up-to-date info from the internet\n\n"
    "🎨 Image generation\n"
    "— create images from a description\n\n"
    "🧲 Reddit radar\n"
    "— fresh Reddit threads with pain to comment on, comment generation"
)


def _menu_lang(uid):
    if redis_client:
        try:
            return redis_client.get(f"menu_lang:{uid}") or "ru"
        except Exception:
            return "ru"
    return _mem_menu_lang.get(uid, "ru")


def _set_menu_lang(uid, lang):
    if redis_client:
        try:
            redis_client.set(f"menu_lang:{uid}", lang)
            return
        except Exception:
            pass
    _mem_menu_lang[uid] = lang


_mem_menu_lang = {}


@authorized
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    clear_history(update.effective_user.id)
    lang = _menu_lang(update.effective_user.id)
    await update.message.reply_text(START_EN if lang == "en" else START_RU)


# Команды в меню Telegram на двух языках (свич для постов/видео на англ; чат всегда рус)
_MENU_CMDS_RU = [
    ("start", "Начать"),
    ("clear", "Очистить историю чата"),
    ("myid", "Мой Telegram ID"),
    ("timezone", "Часовой пояс"),
    ("memory", "Что бот знает обо мне"),
    ("about", "Рассказать о себе"),
    ("reminders", "Активные напоминания"),
    ("notes", "короткие заметки, идеи, мысли"),
    ("reddit", "Свежие треды Reddit с болью под коммент"),
    ("rc", "Reddit-коммент по треду (текст + фото)"),
    ("fly", "Дешевые билеты и акции"),
    ("en", "Меню на английском"),
    ("ru", "Меню на русском"),
]
_MENU_CMDS_EN = [
    ("start", "Start"),
    ("clear", "Clear chat history"),
    ("myid", "My Telegram ID"),
    ("timezone", "Time zone"),
    ("memory", "What the bot knows about me"),
    ("about", "Tell about yourself"),
    ("reminders", "Active reminders"),
    ("notes", "Notes in the notepad"),
    ("reddit", "Fresh Reddit threads with pain to comment on"),
    ("rc", "Reddit comment by thread (text + photo)"),
    ("fly", "Cheap flights and deals"),
    ("en", "Switch menu to English"),
    ("ru", "Switch menu to Russian"),
]


async def _apply_menu(context, chat_id, lang):
    from telegram import BotCommand, BotCommandScopeChat
    pairs = _MENU_CMDS_EN if lang == "en" else _MENU_CMDS_RU
    cmds = [BotCommand(c, d) for c, d in pairs]
    await context.bot.set_my_commands(cmds, scope=BotCommandScopeChat(chat_id))


@authorized
async def cmd_en(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _set_menu_lang(update.effective_user.id, "en")
    await _apply_menu(context, update.effective_chat.id, "en")
    await update.message.reply_text("Menu and /start switched to English. Use /ru to switch back.")


@authorized
async def cmd_ru(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _set_menu_lang(update.effective_user.id, "ru")
    await _apply_menu(context, update.effective_chat.id, "ru")
    await update.message.reply_text("Меню и /start снова на русском.")

@authorized
async def cmd_clear(update: Update, context: ContextTypes.DEFAULT_TYPE):
    clear_history(update.effective_user.id)
    await update.message.reply_text("История очищена.")

@authorized
async def cmd_notes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(note_list_text(update.effective_user.id))


async def cmd_reminders(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    reminders = get_reminders(user_id)
    active = [(i, r) for i, r in enumerate(reminders) if not r.get("done")]
    if not active:
        await update.message.reply_text("Активных напоминаний нет.")
        return
    user_tz = get_user_tz(user_id)
    now = datetime.now(user_tz)
    once = [(i, r) for i, r in active if not r.get("repeat")]
    recurring = [(i, r) for i, r in active if r.get("repeat")]
    parts = []
    counter = 1
    if recurring:
        lines = ["🔁 Повторяющиеся:"]
        for _, r in recurring:
            dt = datetime.fromisoformat(r["at"]).astimezone(user_tz)
            lines.append(f"{counter}. {r['text']} — {_format_when_human(dt, now)} 🔁")
            counter += 1
        parts.append("\n".join(lines))
    if once:
        lines = ["⏰ Разовые:"]
        for _, r in once:
            dt = datetime.fromisoformat(r["at"]).astimezone(user_tz)
            lines.append(f"{counter}. {r['text']} — {_format_when_human(dt, now)}")
            counter += 1
        parts.append("\n".join(lines))
    await update.message.reply_text("\n\n".join(parts))

@authorized
async def cmd_about(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    args = " ".join(context.args) if context.args else ""
    if not args:
        await update.message.reply_text("Расскажи о себе — запомню навсегда.")
        return
    try:
        await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="typing")
    except Exception as _e:  # сбой связи на «печатает» не роняет ответ (как в VELA)
        logger.warning(f"send_chat_action: {_e}")
    injected = (
        f"Запомни о пользователе следующее — разбей на отдельные факты и сохрани каждый через memory_save. "
        f"После сохранения перечисли что именно запомнил.\n\n{args}"
    )
    try:
        reply = await run_agent(user_id, injected)
        await _send_reply(reply, update.message)
    except Exception as e:
        logger.error(f"cmd_about error: {e}", exc_info=True)
        await update.message.reply_text("Ошибка при сохранении. Попробуй еще раз.")

@authorized
async def cmd_memory(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    memories = get_user_memory(user_id)
    if not memories:
        await update.message.reply_text("Долгосрочная память пуста.")
        return
    lines = [f"• {m['key']}: {m['value']}" for m in memories]
    await update.message.reply_text("🧠 Что я о тебе знаю:\n\n" + "\n".join(lines))

@authorized
async def cmd_myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Твой user ID: {update.effective_user.id}")

@authorized
async def cmd_ai_agents_digest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Собираю дайджест, подожди 30-60 сек...")
    await send_weekly_ai_digest(context)

@authorized
async def cmd_timezone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    args = " ".join(context.args).strip().lower() if context.args else ""
    if not args:
        current = get_user_tz(user_id).zone
        await update.message.reply_text(
            f"Текущий часовой пояс: {current}\n\n"
            "Чтобы сменить:\n"
            "/timezone Europe/Moscow\n"
            "/timezone Asia/Almaty\n"
            "/timezone America/New_York\n\n"
            "Или название города: /timezone Москва"
        )
        return
    tz_name = CITY_TZ.get(args, args)
    try:
        pytz.timezone(tz_name)
        set_user_tz(user_id, tz_name)
        await update.message.reply_text(f"Часовой пояс установлен: {tz_name} ✓")
    except Exception:
        await update.message.reply_text(
            f"Неизвестный часовой пояс: {args}\n"
            "Используй стандартные названия: Europe/Moscow, Asia/Almaty, America/New_York и т.д."
        )


async def _upload_to_drive(file_bytes: bytes, filename: str, mime: str, update, context, folder_id: str = None):
    try:
        from googleapiclient.http import MediaInMemoryUpload
        service = get_drive_service()
        media = MediaInMemoryUpload(file_bytes, mimetype=mime)
        body = {"name": filename}
        if folder_id:
            body["parents"] = [folder_id]
        f = service.files().create(body=body, media_body=media, fields="id, name").execute()
        await update.message.reply_text(f"Файл '{f['name']}' загружен в Google Drive.")
    except Exception as e:
        await update.message.reply_text(f"Ошибка загрузки в Drive: {e}")

def _get_or_create_drive_folder(service, folder_name: str) -> str:
    """Ищет папку по имени в Drive, создает если не найдена. Возвращает folder_id."""
    query = f"name='{folder_name}' and mimeType='application/vnd.google-apps.folder' and trashed=false"
    results = service.files().list(q=query, fields="files(id, name)").execute()
    files = results.get("files", [])
    if files:
        return files[0]["id"]
    folder = service.files().create(
        body={"name": folder_name, "mimeType": "application/vnd.google-apps.folder"},
        fields="id"
    ).execute()
    return folder["id"]

# Буфер медиа-групп (альбомов): {group_id: {photos, caption, ...}}
_media_group_buffer: dict = {}
# Буфер для объединения нескольких альбомов от одного пользователя: {user_id: {count, task}}
_multi_album_buffer: dict = {}

# Буфер вложений для Gmail: {user_id: {bytes, filename, mime}}
_pending_attachments: dict = {}
# Просьба про аудио, ждущая голосового следом (см. handle_message и handle_voice)
_media_wait: dict = {}
_media_wait_skip: set = set()
_MEDIA_ASK_RE = re.compile(r"(транскриб|расшифр|голосов|аудио|кружок|в текст|перескажи|о чем (оно|тут|там)|переведи)")
# Timestamp последнего добавления фото в буфер: {user_id: float}
_pending_attachments_ts: dict = {}
# Текст документа без подписи до ответа «что сделать»: user_id -> (время, текст)
_pending_doc_text: dict = {}
# Буфер фото для контекста Claude: {user_id: {"media_type", "data"}}
_pending_photo: dict = {}
# Время попадания фото в буфер: {user_id: float}. Без срока годности фото висело
# сутками и подхватывалось к следующему сообщению совсем на другую тему (30.08.2026)
_pending_photo_ts: dict = {}
_PENDING_PHOTO_TTL = 300


def _take_pending_photo(user_id: int):
    """Отдает висящее фото, если оно свежее. Протухшее выбрасывает."""
    import time as _t
    if user_id not in _pending_photo:
        return None
    if _t.time() - _pending_photo_ts.get(user_id, 0) > _PENDING_PHOTO_TTL:
        _pending_photo.pop(user_id, None)
        _pending_photo_ts.pop(user_id, None)
        return None
    _pending_photo_ts.pop(user_id, None)
    return _pending_photo.pop(user_id)


# Модели картинок и видео, те же, что в VELA (src/modules/image_generation.py)
IMAGE_MODEL = "fal-ai/nano-banana-2"
IMAGE_EDIT_MODEL = "fal-ai/nano-banana-2/edit"
VIDEO_T2V_MODEL = "bytedance/seedance-2.0/fast/text-to-video"
VIDEO_I2V_MODEL = "bytedance/seedance-2.0/image-to-video"
# Последняя сгенерированная картинка: user_id -> (url, время). Правка «сделай ярче»
# после генерации берет ее, а не старое присланное фото
_last_generated_image: dict = {}
# Готовый PDF до отправки в чат: user_id -> (bytes, имя файла)
_pending_pdf: dict = {}


def _latest_user_photo(user_id: int):
    """Последнее присланное фото из буфера вложений (dict с bytes) или None."""
    att = _pending_attachments.get(user_id)
    items = att if isinstance(att, list) else ([att] if att else [])
    for it in reversed(items):
        if (it.get("mime") or "").startswith("image/"):
            return it
    return None


async def _source_image_url(user_id: int, from_original: bool = False):
    """Исходник для правки и оживления: свежее из присланного фото и последней
    сгенерированной картинки; from_original всегда берет присланное фото."""
    photo = _latest_user_photo(user_id)
    gen = _last_generated_image.get(user_id)
    photo_ts = _pending_attachments_ts.get(user_id, 0)
    if gen and not from_original and (photo is None or gen[1] >= photo_ts):
        return gen[0]
    if photo is not None:
        if not photo.get("fal_url"):
            import fal_client
            os.environ["FAL_KEY"] = os.getenv("FAL_API_KEY", "")
            photo["fal_url"] = await fal_client.upload_async(photo["bytes"], photo.get("mime") or "image/jpeg")
        return photo["fal_url"]
    return gen[0] if gen else None


def _make_media_sender(message):
    """Отправка картинки и видео в чат: скачивание с повтором, при сбое отправка по
    ссылке, как в VELA (обрыв связи терял готовую картинку)."""
    async def send(url: str, tip=None, video: bool = False):
        data = None
        for _ in range(2):
            try:
                data = await asyncio.to_thread(lambda: requests.get(url, timeout=60).content)
                break
            except Exception as e:
                logger.warning(f"media download retry: {e}")
        try:
            if video:
                await message.reply_video(video=data or url, caption=tip)
            else:
                await message.reply_photo(photo=data or url, caption=tip)
        except Exception as e:
            logger.warning(f"media send by bytes failed, sending by url: {e}")
            if video:
                await message.reply_video(video=url, caption=tip)
            else:
                await message.reply_photo(photo=url, caption=tip)

    async def send_document(data: bytes, filename: str):
        import io as _io
        await message.reply_document(document=_io.BytesIO(data), filename=filename)

    async def send_button(text: str, label: str, url: str):
        await message.reply_text(text, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(label, url=url)]]))
    send.document = send_document
    send.button = send_button
    return send


# Стикерпак по фото, как в VELA (executor._sticker_pack, image_generation.sticker_images):
# пять эмоций правкой фото, фон убирает BiRefNet, WEBP 512 px, пак через createNewStickerSet
STICKER_EMOTIONS = [
    ("happy, big smile", "😄"),
    ("laughing out loud", "😂"),
    ("sad, teary eyes", "😢"),
    ("angry, frowning", "😠"),
    ("in love, heart eyes", "😍"),
]


async def _sticker_images(image_url: str) -> list:
    import io as _io
    import httpx
    import fal_client
    from PIL import Image
    os.environ["FAL_KEY"] = os.getenv("FAL_API_KEY", "")

    async def one(emotion: str):
        try:
            edit = await fal_client.run_async(IMAGE_EDIT_MODEL, arguments={
                "prompt": ("Turn the main subject of this photo into a cute cartoon sticker "
                           f"with a {emotion} expression. Keep the face and features recognizable. "
                           "Bold white outline, centered, plain solid white background, no text."),
                "image_urls": [image_url], "resolution": "1K", "num_images": 1})
            url = ((edit or {}).get("images") or [{}])[0].get("url")
            if not url:
                return None
            cut = await fal_client.run_async("fal-ai/birefnet", arguments={"image_url": url, "output_format": "png"})
            cut_url = ((cut or {}).get("image") or {}).get("url")
            if not cut_url:
                return None
            async with httpx.AsyncClient(timeout=60) as c:
                raw = (await c.get(cut_url)).content
            img = Image.open(_io.BytesIO(raw)).convert("RGBA")
            if img.getbbox():
                img = img.crop(img.getbbox())
            scale = 512 / max(img.size)
            img = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.LANCZOS)
            out = _io.BytesIO()
            img.save(out, "WEBP", quality=90)
            return out.getvalue()
        except Exception as e:
            logger.warning(f"sticker {emotion}: {e}")
            return None

    results = await asyncio.gather(*(one(e) for e, _ in STICKER_EMOTIONS))
    return [(r, em) for r, (_, em) in zip(results, STICKER_EMOTIONS) if r]


async def _make_sticker_pack(user_id: int) -> str:
    import json as _json
    import httpx
    if _latest_user_photo(user_id) is None:
        return "😔 Не вижу фото. Пришли фото и напиши, что нужен стикерпак."
    photo_url = await _source_image_url(user_id, True)
    images = await _sticker_images(photo_url)
    if not images:
        return "😔 Не получилось нарисовать стикеры по этому фото. Попробуй другое фото, где лицо видно крупно."
    token = os.getenv("TELEGRAM_TOKEN", "")
    try:
        async with httpx.AsyncClient(timeout=60) as c:
            me = (await c.get(f"https://api.telegram.org/bot{token}/getMe")).json()
            username = ((me or {}).get("result") or {}).get("username") or ""
            name = f"k{user_id}t{int(time.time())}_by_{username}"
            stickers = [{"sticker": f"attach://s{i}", "format": "static", "emoji_list": [em]}
                        for i, (_, em) in enumerate(images)]
            files = {f"s{i}": (f"s{i}.webp", img, "image/webp") for i, (img, _) in enumerate(images)}
            r = (await c.post(f"https://api.telegram.org/bot{token}/createNewStickerSet", data={
                "user_id": str(user_id), "name": name, "title": "Мои стикеры",
                "stickers": _json.dumps(stickers)}, files=files)).json()
    except Exception as e:
        r = {"ok": False, "description": str(e)}
    if not (r or {}).get("ok"):
        logger.warning(f"createNewStickerSet: {r}")
        return "😔 Telegram не принял стикерпак, попробуй еще раз чуть позже."
    return f"STICKERS_READY:https://t.me/addstickers/{name}|{len(images)}"
# Дедуп отправленных писем: {user_id: (signature, ts)}. Модель иногда вызывает
# gmail_send дважды за один прогон (напр. не подтвердив цель) — не шлём дубль.
_last_email_sent: dict = {}

async def _send_multi_album_reply(user_id: int):
    """Ждет 3с пока придут все альбомы, потом отвечает одним сообщением."""
    await asyncio.sleep(3)
    data = _multi_album_buffer.pop(user_id, None)
    if not data:
        return
    await data["update"].message.reply_text(f"📎 Сохранено {data['count']} фото. Что сделать — отправить на email или в Drive?")

async def _process_media_group(group_id: str, context):
    """Обрабатывает альбом фото после накопления всех сообщений."""
    # Ждем, пока число фото перестанет расти (до 6 с): за фиксированные 1,5 с из альбома
    # успевала дойти половина снимков (VELA, бот 48, 19.11.2026)
    _last, _stable, _waited = -1, 0.0, 0.0
    while _waited < 6.0 and _stable < 1.5:
        await asyncio.sleep(0.5)
        _waited += 0.5
        _n = len((_media_group_buffer.get(group_id) or {}).get("photos", []))
        _stable = _stable + 0.5 if _n == _last else 0.0
        _last = _n
    if group_id not in _media_group_buffer:
        return
    data = _media_group_buffer.pop(group_id)
    update = data["first_update"]
    photos = data["photos"]
    upload_to_drive = data["upload_to_drive"]
    caption = data["caption"]
    user_id = data["user_id"]

    if upload_to_drive:
        # Определяем имя папки из caption (ищем "в папку <название>")
        folder_id = None
        import re
        m = re.search(r"в\s+папк[уе]\s+([^\s(,]+)", caption.lower())
        if m:
            folder_name = m.group(1).strip()
            try:
                service = get_drive_service()
                folder_id = _get_or_create_drive_folder(service, folder_name)
                await update.message.reply_text(f"Папка '{folder_name}' готова.")
            except Exception as e:
                await update.message.reply_text(f"Не удалось создать папку: {e}")

        for i, photo_bytes in enumerate(photos, start=1):
            fname = f"photo_{i}.jpg" if len(photos) > 1 else "photo.jpg"
            await _upload_to_drive(photo_bytes, fname, "image/jpeg", update, context, folder_id=folder_id)
        return

    # Не Drive-загрузка — сохраняем ВСЕ фото альбома в буфер для gmail_send
    import time as _time
    _pending_attachments[user_id] = [
        {"bytes": bytes(p), "filename": f"photo_{i+1}.jpg" if len(photos) > 1 else "photo.jpg", "mime": "image/jpeg"}
        for i, p in enumerate(photos)
    ]
    _pending_attachments_ts[user_id] = _time.time()

    # Альбом без подписи — буферизуем, ждем еще альбомы от того же юзера
    if not caption:
        if user_id not in _multi_album_buffer:
            _multi_album_buffer[user_id] = {"count": len(photos), "update": update}
            asyncio.create_task(_send_multi_album_reply(user_id))
        else:
            _multi_album_buffer[user_id]["count"] += len(photos)
        return

    # Альбом с подписью — передаем первое фото в агент
    import base64
    image_data = {"media_type": "image/jpeg", "data": base64.b64encode(photos[0]).decode()}
    user_text = caption

    send_photo = _make_media_sender(update.message)

    try:
        reply = await asyncio.wait_for(
            run_agent(user_id, user_text, image_data, send_photo=send_photo),
            timeout=120
        )
        await _send_reply(reply, update.message)
    except asyncio.TimeoutError:
        logger.error(f"run_agent TIMEOUT (120s) for user {user_id} (media_group)")
        await update.message.reply_text("Запрос занял слишком долго — попробуй еще раз.")
    except Exception as e:
        logger.error(f"Error for user {user_id}: {e}", exc_info=True)
        from anthropic import OverloadedError as _OverloadedError
        if isinstance(e, _OverloadedError):
            await update.message.reply_text("Серверы Claude сейчас перегружены — попробуй через минуту.")
        else:
            await update.message.reply_text("Произошла ошибка. Попробуй еще раз.")

@authorized
async def handle_location(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Сохраняет геолокацию в Redis для использования find_places."""
    import json as _json, urllib.parse as _up
    user_id = update.effective_user.id
    loc = update.message.location
    if not loc or not redis_client:
        return
    lat, lon = loc.latitude, loc.longitude
    redis_client.setex(f"places_location:{user_id}", 86400, f"{lat},{lon}")

    # Дедупликация — защита от двойных событий геолокации (live location и т.п.)
    ack_key = f"places_loc_ack:{user_id}"
    if redis_client.get(ack_key):
        return
    redis_client.setex(ack_key, 3, "1")

    pending_raw = redis_client.get(f"places_pending:{user_id}")
    if pending_raw:
        redis_client.delete(f"places_pending:{user_id}")
        pending = _json.loads(pending_raw)
        import httpx as _httpx, os as _os
        api_key = _os.getenv("GOOGLE_PLACES_API_KEY", "")
        if api_key:
            _limit = pending.get("limit", 3)
            body = {
                "textQuery": pending["query"],
                "maxResultCount": 20,
                "locationBias": {"circle": {"center": {"latitude": lat, "longitude": lon}, "radius": 30000.0}},
            }
            async with _httpx.AsyncClient(timeout=10) as _c:
                resp = await _c.post(
                    "https://places.googleapis.com/v1/places:searchText",
                    headers={"X-Goog-Api-Key": api_key, "X-Goog-FieldMask": "places.displayName,places.rating,places.userRatingCount,places.formattedAddress,places.googleMapsUri", "Content-Type": "application/json"},
                    json=body,
                )
            import re as _re2
            places = resp.json().get("places", [])
            pn = _re2.findall(r'\b[A-Z][a-zA-Z]{3,}\b', pending["query"])
            if pn:
                pn_l = [w.lower() for w in pn]
                places = [p for p in places if any(w in p.get("displayName", {}).get("text", "").lower() for w in pn_l)]
            if not places:
                await update.message.reply_text(f"По запросу «{pending['query']}» ничего не найдено рядом.")
                return
            if not pending.get("sort_by_distance"):
                places = sorted(places, key=lambda p: (p.get("rating") or 0, p.get("userRatingCount") or 0), reverse=True)
            places = places[:min(3, _limit)]
            lines = []
            btn_parts = []
            for i, p in enumerate(places, 1):
                n = p.get("displayName", {}).get("text", "?")
                r = p.get("rating"); rv = p.get("userRatingCount")
                addr = ", ".join(p.get("formattedAddress", "").split(",")[:2])
                mu = p.get("googleMapsUri", "")
                line = f"{i}. <b>{n}</b>"
                if r: line += f"\n   ⭐ {r}" + (f" ({rv} отзывов)" if rv else "")
                if addr: line += f"\n   {addr}"
                lines.append(line)
                if mu:
                    lbl = f"📍 {n}".replace(",", "").replace("|", "")
                    lbl = lbl[:38].rstrip() + ".." if len(lbl) > 40 else lbl
                    btn_parts.append([InlineKeyboardButton(lbl, url=mu)])
            text_out = "\n\n".join(lines)
            keyboard = InlineKeyboardMarkup(btn_parts) if btn_parts else None
            await update.message.reply_text(text_out, parse_mode="HTML", reply_markup=keyboard, disable_web_page_preview=True)
            return
        q_enc = _up.quote(pending["query"])
        maps_url = f"https://www.google.com/maps/search/{q_enc}/@{lat},{lon},15z"
        await update.message.reply_text(f"📍 Вот {pending['query']} рядом с тобой:\n{maps_url}", disable_web_page_preview=True)
    else:
        await update.message.reply_text("📍 Геолокация сохранена. Если захочешь найти что-то рядом — просто спроси.")

@authorized
async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Принимает голосовое/аудио сообщение, транскрибирует через Groq Whisper и передает в run_agent.

    Ловит не только штатное голосовое Telegram (voice), но и аудиофайл (audio),
    видео-кружок (video_note) и аудио, присланное документом: пересылка голосового
    из WhatsApp приходит в Telegram как audio/document, а не как voice.
    """
    try:
        await context.bot.send_chat_action(update.effective_chat.id, action="typing")
        _msg = update.message
        media = _msg.voice or _msg.audio or _msg.video_note or _msg.document
        if media is None:
            return
        # Имя файла с реальным расширением — Whisper определяет формат по нему
        _src_name = getattr(media, "file_name", None) or ""
        _ext = os.path.splitext(_src_name)[1].lower()
        if not _ext:
            _mime_ext = {
                "audio/ogg": ".ogg", "audio/opus": ".ogg", "audio/mpeg": ".mp3",
                "audio/mp3": ".mp3", "audio/mp4": ".m4a", "audio/x-m4a": ".m4a",
                "audio/aac": ".m4a", "audio/wav": ".wav", "audio/x-wav": ".wav",
                "audio/webm": ".webm", "audio/flac": ".flac", "video/mp4": ".mp4",
            }
            _ext = _mime_ext.get((getattr(media, "mime_type", None) or "").lower(), ".ogg")
        tg_file = await context.bot.get_file(media.file_id)
        voice_bytes = await tg_file.download_as_bytearray()

        groq_key = os.getenv("GROQ_API_KEY")
        if not groq_key:
            await update.message.reply_text("GROQ_API_KEY не задан — голосовые сообщения недоступны.")
            return

        from groq import Groq as GroqClient
        import io as _io
        groq_client = GroqClient(api_key=groq_key)
        audio_file = _io.BytesIO(bytes(voice_bytes))
        audio_file.name = f"voice{_ext}"
        transcription = groq_client.audio.transcriptions.create(
            model="whisper-large-v3",
            file=audio_file,
            language="ru",
        )
        transcript = transcription.text.strip()
        if not transcript:
            await update.message.reply_text("Не удалось распознать голосовое сообщение.")
            return

        # Пост-обработка транскрипта через Claude Haiku — исправляет ошибки Whisper
        try:
            import anthropic as _anthropic
            _cleanup_client = _anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))
            _cleanup_resp = await asyncio.to_thread(
                _cleanup_client.messages.create,
                model=MODEL_FAST,
                max_tokens=2000,
                messages=[{"role": "user", "content": (
                    "Исправь ошибки автоматической транскрипции русской речи: "
                    "расставь знаки препинания, исправь явные ошибки распознавания "
                    "(имена, технические термины, названия ИИ-моделей и продуктов). "
                    "Слова человека не переписывай и не приглаживай: порядок слов, обороты "
                    "и интонация остаются его. Тире ставь только там, где оно нужно по правилам "
                    "пунктуации, вместо запятых и двоеточий его не подставляй. "
                    "Верни только исправленный текст, без пояснений.\n\n"
                    f"Текст:\n{transcript}"
                )}]
            )
            transcript = _response_text(_cleanup_resp).strip() or transcript
        except Exception as _e:
            logger.warning(f"Transcript cleanup failed: {_e}")

        user_id = update.effective_user.id
        logger.info(f"Voice transcribed for user {user_id}: {transcript[:80]}")

        # Голосовое пришло следом за просьбой про него: забираем просьбу себе
        _ask = None
        _w = _media_wait.get(user_id)
        if _w and not _w["taken"] and time.time() - _w["ts"] < 10:
            _w["taken"] = True
            _ask = _w["text"].strip()
        # «транскрибируй / расшифруй / в текст» это ровно то, что бот и так делает с
        # пересланным голосовым; любая другая просьба (переведи, перескажи) идет агенту
        _plain_transcribe = bool(_ask) and re.search(r"(транскриб|расшифр|в текст)", _ask.lower()) is not None

        # Если голосовое переслано от другого человека — показываем транскрипт напрямую
        is_forwarded = (
            getattr(update.message, "forward_origin", None) is not None or
            getattr(update.message, "forward_from", None) is not None or
            getattr(update.message, "forward_sender_name", None) is not None
        )
        if is_forwarded and (not _ask or _plain_transcribe):
            sender = ""
            origin = getattr(update.message, "forward_origin", None)
            if origin:
                # MessageOriginUser
                if hasattr(origin, "sender_user") and origin.sender_user:
                    sender = f" (от {origin.sender_user.full_name})"
                # MessageOriginHiddenUser
                elif hasattr(origin, "sender_user_name") and origin.sender_user_name:
                    sender = f" (от {origin.sender_user_name})"
                # MessageOriginChat
                elif hasattr(origin, "sender_chat") and origin.sender_chat:
                    sender = f" (из {origin.sender_chat.title})"
            # Fallback на старые поля
            if not sender:
                if getattr(update.message, "forward_from", None):
                    sender = f" (от {update.message.forward_from.full_name})"
                elif getattr(update.message, "forward_sender_name", None):
                    sender = f" (от {update.message.forward_sender_name})"
            await update.message.reply_text(f"Текст голосового{sender}:\n\n{transcript}")
            return

        # TTL для pending_attachments: чистим устаревшее
        import time as _time2
        if user_id in _pending_attachments_ts:
            if _time2.time() - _pending_attachments_ts[user_id] > 300:
                _pending_attachments.pop(user_id, None)
                _pending_attachments_ts.pop(user_id, None)

        # Подцепляем сохраненное фото к голосовому ТОЛЬКО если в транскрипте есть явное упоминание
        import base64 as _b64
        image_data = None
        photo_keywords = ["фото", "скриншот", "картин", "изображен", "снимк", "опиши", "что на", "что тут", "что здесь", "проанализируй"]
        if any(kw in transcript.lower() for kw in photo_keywords):
            pending = _pending_attachments.get(user_id)
            if isinstance(pending, list):
                pending = pending[0] if pending else None
            if pending and pending.get("mime", "").startswith("image/"):
                _pending_attachments.pop(user_id, None)
                image_data = {"media_type": pending["mime"], "data": _b64.b64encode(pending["bytes"]).decode()}

        # Подхватить фото из _pending_photo если image_data всё ещё None
        if image_data is None:
            image_data = _take_pending_photo(user_id)

        send_photo = _make_media_sender(update.message)

        transcript_with_context = f"🎤 {transcript}"
        if _ask:
            transcript_with_context = f"{_ask}\n\n[Голосовое{' (переслано)' if is_forwarded else ''}]: {transcript}"
        reply_to = update.message.reply_to_message
        if reply_to:
            reply_text = reply_to.text or reply_to.caption or ""
            if reply_text:
                if len(reply_text) > 500:
                    reply_text = reply_text[:500] + "..."
                transcript_with_context = f"[Отвечает на сообщение: «{reply_text}»]\n{transcript_with_context}"

        reply = await asyncio.wait_for(
            run_agent(user_id, transcript_with_context, image_data, send_photo=send_photo),
            timeout=120
        )
        await _send_reply(reply, update.message)

    except asyncio.TimeoutError:
        logger.error(f"run_agent TIMEOUT (120s) for user {user_id} (voice)")
        await update.message.reply_text("Запрос занял слишком долго — попробуй еще раз.")
    except Exception as e:
        logger.error(f"handle_voice error: {e}", exc_info=True)
        await update.message.reply_text(f"Ошибка голосового: {type(e).__name__}: {e}")


@authorized
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    user_text = update.message.text or update.message.caption or ""

    # Двухшаговые генераторы: /rc или /rp ждут текст и/или ФОТО следующим сообщением.
    # Состояние в Redis (переживает перезапуск бота при деплое), не в памяти процесса.
    pending = _get_await(user_id)
    _clear_await(user_id)
    if pending == "rc":
        gen_img = None
        if update.message.photo:  # только фото, видео не поддерживается
            try:
                import base64 as _b64
                gphoto = update.message.photo[-1]
                gtf = await context.bot.get_file(gphoto.file_id)
                gbuf = await gtf.download_as_bytearray()
                gen_img = {"media_type": "image/jpeg", "data": _b64.b64encode(bytes(gbuf)).decode()}
            except Exception as e:
                logger.warning(f"await_gen photo download failed: {e}")
        gen_text = (update.message.text or update.message.caption or "").strip()
        # фото без текста → копим фото, ждём текст отдельным сообщением (caption в TG ограничен ~1024 симв.)
        if gen_img and not gen_text:
            _set_genimg(user_id, gen_img)
            _set_await(user_id, pending)
            await update.message.reply_text("Фото принял. Теперь кинь текст треда отдельным сообщением")
            return
        # текст пришёл — подхватываем ранее присланное фото (если было)
        if gen_text and not gen_img:
            gen_img = _get_genimg(user_id)
            _clear_genimg(user_id)
        if not gen_text and not gen_img:
            _set_await(user_id, pending)
            await update.message.reply_text("Кинь текст треда или фото")
            return
        _clear_genimg(user_id)
        await _rc_generate(update, gen_text, gen_img)
        return

    # Просьба про аудио, а само голосовое летит следом отдельным апдейтом («транскрибируй
    # в текст» + пересланное голосовое). Раньше бот успевал ответить «не вижу аудио»
    # до голосового (Boris 02.10.2026). Короткую такую просьбу без вложения откладываем
    # на 4 секунды: голосовое, пришедшее за это время, забирает ее себе.
    if (user_id not in _media_wait_skip and not update.message.photo and not update.message.document
            and len(user_text) < 160 and _MEDIA_ASK_RE.search(user_text.lower())):
        _ts = time.time()
        _media_wait[user_id] = {"text": user_text, "ts": _ts, "taken": False}

        async def _release_later():
            await asyncio.sleep(4)
            w = _media_wait.get(user_id)
            if not w or w["ts"] != _ts:
                return
            _media_wait.pop(user_id, None)
            if w["taken"]:
                return
            _media_wait_skip.add(user_id)
            try:
                await handle_message(update, context)
            finally:
                _media_wait_skip.discard(user_id)
        context.application.create_task(_release_later())
        return
    _media_wait_skip.discard(user_id)

    # В группах — отвечать только на @mention или reply на сообщение бота
    chat_type = update.message.chat.type
    if chat_type in ("group", "supergroup"):
        bot_un = (context.bot.username or "").lower()
        entities = update.message.entities or []
        mention_ents = [
            e for e in entities
            if e.type == "mention" and
            user_text[e.offset:e.offset + e.length].lower().lstrip("@") == bot_un
        ] if bot_un else []
        mentioned = bool(mention_ents)
        reply_msg = update.message.reply_to_message
        is_reply_to_bot = bool(
            reply_msg and reply_msg.from_user and reply_msg.from_user.is_bot and
            (not bot_un or (reply_msg.from_user.username or "").lower() == bot_un)
        )
        if not mentioned and not is_reply_to_bot:
            return
        # Reply на бота, но текст адресован другому @пользователю — не отвечать
        if is_reply_to_bot and not mentioned:
            other = [e for e in entities if e.type == "mention" and
                     user_text[e.offset:e.offset + e.length].lower().lstrip("@") != bot_un]
            if other:
                return
        # Убираем @botname из текста
        if mention_ents:
            new_text = user_text
            for e in sorted(mention_ents, key=lambda x: x.offset, reverse=True):
                new_text = (new_text[:e.offset] + new_text[e.offset + e.length:]).strip()
            user_text = new_text

    # TTL для pending_attachments: если буфер старше 5 минут — чистим, чтобы старые фото не подтягивались
    import time as _time
    if user_id in _pending_attachments_ts:
        if _time.time() - _pending_attachments_ts[user_id] > 300:
            _pending_attachments.pop(user_id, None)
            _pending_attachments_ts.pop(user_id, None)

    # Если пользователь отвечает на конкретное сообщение — добавляем контекст
    reply_to = update.message.reply_to_message
    if reply_to:
        reply_text = reply_to.text or reply_to.caption or ""
        if reply_text:
            if len(reply_text) > 500:
                reply_text = reply_text[:500] + "..."
            user_text = f"[Отвечает на сообщение: «{reply_text}»]\n{user_text}"

    image_data = None

    # Голая ссылка без команды: как фото и файл без подписи, спрашиваем что сделать.
    # Иначе агент сам начинал расписывать содержимое сайта, хотя задачи не ставили.
    if (not update.message.photo and not update.message.document
            and not reply_to and _is_bare_link(user_text)):
        _reply = "🔗 Ссылка получена. Что сделать?\n— Пересказать\n— Сохранить в блокнот\n— Отправить на email"
        _hist = get_history(user_id)
        _hist.append({"role": "user", "content": user_text})
        _hist.append({"role": "assistant", "content": _reply})
        set_history(user_id, _hist)
        await update.message.reply_text(_reply)
        return

    # Загрузка файла в Drive если caption содержит "в drive" / "в драйв"
    caption_lower = (update.message.caption or "").lower()
    upload_to_drive = any(w in caption_lower for w in ["в drive", "в драйв", "на drive", "на драйв", "сохрани в drive", "загрузи в drive", "загрузи на drive", "загрузи на драйв", "загрузи"])

    if update.message.photo:
        import base64, io
        photo = update.message.photo[-1]
        tg_file = await context.bot.get_file(photo.file_id)
        file_bytes = await tg_file.download_as_bytearray()

        # Альбом (несколько фото) — буферизуем все фото и обрабатываем вместе
        if update.message.media_group_id:
            group_id = update.message.media_group_id
            if group_id not in _media_group_buffer:
                _media_group_buffer[group_id] = {
                    "photos": [],
                    "caption": update.message.caption or "",
                    "upload_to_drive": upload_to_drive,
                    "first_update": update,
                    "user_id": user_id,
                }
                asyncio.create_task(_process_media_group(group_id, context))
            else:
                # Обновляем caption если у этого сообщения он есть
                if update.message.caption:
                    _media_group_buffer[group_id]["caption"] = update.message.caption
                    _media_group_buffer[group_id]["upload_to_drive"] = upload_to_drive
            _media_group_buffer[group_id]["photos"].append(bytes(file_bytes))
            return

        if upload_to_drive:
            await _upload_to_drive(bytes(file_bytes), "photo.jpg", "image/jpeg", update, context)
            return
        # Фото для правки и оживления грузится в fal лениво в _source_image_url
        # Добавляем фото в буфер вложений. Если прошло >5 минут с прошлого фото — сбрасываем буфер (новая тема)
        import time as _time
        now_ts = _time.time()
        last_ts = _pending_attachments_ts.get(user_id, 0)
        if now_ts - last_ts > 300:  # 5 минут
            _pending_attachments.pop(user_id, None)
        _pending_attachments_ts[user_id] = now_ts

        new_att = {"bytes": bytes(file_bytes), "filename": "photo.jpg", "mime": "image/jpeg"}
        existing = _pending_attachments.get(user_id)
        if existing is None:
            _pending_attachments[user_id] = new_att
        elif isinstance(existing, list):
            new_att["filename"] = f"photo_{len(existing)+1}.jpg"
            _pending_attachments[user_id].append(new_att)
        else:
            new_att["filename"] = "photo_2.jpg"
            _pending_attachments[user_id] = [existing, new_att]
        # Фото без подписи — сохраняем для контекста следующего сообщения
        if not user_text:
            _pending_photo[user_id] = {"media_type": "image/jpeg", "data": base64.b64encode(file_bytes).decode()}
            _pending_photo_ts[user_id] = _time.time()
            await update.message.reply_text("📎 Фото получено. Что сделать?" "\n— Отправить на email\n— Загрузить в Drive\n— Проанализировать")
            return
        image_data = {"media_type": "image/jpeg", "data": base64.b64encode(file_bytes).decode()}
    elif update.message.document:
        tg_file = await context.bot.get_file(update.message.document.file_id)
        file_bytes = await tg_file.download_as_bytearray()
        mime = update.message.document.mime_type or "application/octet-stream"
        fname = update.message.document.file_name or "file"
        if upload_to_drive:
            await _upload_to_drive(bytes(file_bytes), fname, mime, update, context)
            return
        # Аудио, присланное документом (частый случай — пересылка голосового из
        # WhatsApp): это звук, а не файл на анализ — отдаем в транскрибацию
        if mime.startswith("audio/"):
            await handle_voice(update, context)
            return
        # Whitelist поддерживаемых форматов
        _SUPPORTED_DOC_MIMES = {
            "application/pdf",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",  # DOCX
            "application/msword",  # DOC
            "text/plain",  # TXT
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",  # XLSX
            "application/vnd.ms-excel",  # XLS
        }
        if not mime.startswith("image/") and mime not in _SUPPORTED_DOC_MIMES:
            await update.message.reply_text("😔 Этот формат не поддерживается. Отправь фото (JPG, PNG и др.), PDF, DOCX, DOC, TXT или XLSX.")
            return

        # Сохраняем файл в буфер — может понадобиться как вложение к письму
        _pending_attachments[user_id] = {"bytes": bytes(file_bytes), "filename": fname, "mime": mime}
        if not user_text and not mime.startswith("image/") and mime not in _SUPPORTED_DOC_MIMES:
            await update.message.reply_text(f"📎 Файл получен: {fname}. Что сделать?\n— Отправить на email\n— Загрузить в Drive\n— Проанализировать")
            return
        # Документ без подписи: задачу не поставили, как у фото и голой ссылки.
        # Текст файла ниже читаем как обычно, но агенту не отдаем, а спрашиваем,
        # что сделать; ответ «проанализируй» получит этот текст (Boris 16.11.2026).
        _doc_ask = not user_text and not mime.startswith("image/")
        if mime.startswith("image/"):
            import base64
            image_data = {"media_type": mime, "data": base64.b64encode(file_bytes).decode()}
        elif mime == "text/plain":
            text_content = file_bytes.decode("utf-8", errors="ignore")[:DOC_TEXT_MAX_CHARS]
            user_text = f"Содержимое файла {fname}:\n{text_content}\n\n{user_text}".strip()
        elif mime == "application/pdf":
            try:
                import io
                from PyPDF2 import PdfReader
                reader = PdfReader(io.BytesIO(bytes(file_bytes)))
                text_content = "\n".join(page.extract_text() or "" for page in reader.pages)[:DOC_TEXT_MAX_CHARS]
                if not text_content.strip():
                    text_content = "[В PDF нет текстового слоя, это скан: попроси прислать страницы фотографиями]"
                user_text = f"Содержимое PDF {fname}:\n{text_content}\n\n{user_text}".strip()
            except Exception:
                user_text = f"[PDF: {fname}] {user_text}".strip()
        elif mime == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet":
            # Раньше xlsx уходил модели только именем файла: «[Файл: имя]»
            try:
                text_content = _xlsx_text(bytes(file_bytes))[:DOC_TEXT_MAX_CHARS]
                user_text = f"Содержимое таблицы {fname}:\n{text_content}\n\n{user_text}".strip()
            except Exception:
                user_text = f"[Excel: {fname}] {user_text}".strip()
        elif mime == "application/vnd.ms-excel":
            user_text = (f"[Excel: {fname}. Формат .xls (старый Excel) прочитать не могу, попроси "
                         f"пересохранить как .xlsx] {user_text}").strip()
        elif mime == "application/msword":
            # Старый двоичный .doc python-docx не открывает: раньше модель видела только имя файла
            user_text = (f"[Word: {fname}. Формат .doc (старый Word) прочитать не могу, попроси "
                         f"пересохранить как .docx или PDF] {user_text}").strip()
        elif mime == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
            try:
                text_content = _docx_text(bytes(file_bytes))[:DOC_TEXT_MAX_CHARS]
                user_text = (f"Содержимое документа {fname} (формулы Word записаны линейно: (a)/(b) дробь, "
                             f"√(x) корень, x^(n) степень):\n{text_content}\n\n{user_text}").strip()
            except Exception:
                user_text = f"[Word: {fname}] {user_text}".strip()
        else:
            user_text = f"[Файл: {fname}] {user_text}".strip()

    if update.message.document and _doc_ask:
        _pending_doc_text[user_id] = (_time.time(), user_text)
        await update.message.reply_text(f"📎 Файл получен: {fname}. Что сделать?\n— Отправить на email\n— Загрузить в Drive\n— Проанализировать")
        return
    if not update.message.document and not update.message.photo and user_id in _pending_doc_text:
        _dts, _dtext = _pending_doc_text.pop(user_id)
        if _time.time() - _dts < 300:
            user_text = f"{_dtext}\n\n{user_text}".strip()

    # Подхватить фото из буфера если текущее сообщение без фото
    if not image_data:
        image_data = _take_pending_photo(user_id)

    try:
        await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="typing")
    except Exception as _e:  # сбой связи на «печатает» не роняет ответ (как в VELA)
        logger.warning(f"send_chat_action: {_e}")

    send_photo = _make_media_sender(update.message)

    try:
        reply = await asyncio.wait_for(
            run_agent(user_id, user_text, image_data, send_photo=send_photo),
            timeout=120
        )
        await _send_reply(reply, update.message)
    except asyncio.TimeoutError:
        logger.error(f"run_agent TIMEOUT (120s) for user {user_id}, text: {user_text[:100]}")
        _fail = "Запрос занял слишком долго — попробуй еще раз."
        await update.message.reply_text(_fail)
        _remember_failed_turn(user_id, user_text, _fail)
    except Exception as e:
        logger.error(f"Error for user {user_id}: {type(e).__name__}: {e}", exc_info=True)
        from anthropic import OverloadedError as _OverloadedError
        if isinstance(e, _OverloadedError):
            _fail = "Серверы Claude сейчас перегружены — попробуй через минуту."
        else:
            _fail = "Произошла ошибка. Попробуй еще раз."
        await update.message.reply_text(_fail)
        _remember_failed_turn(user_id, user_text, _fail)

async def handle_inline_query(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.inline_query.from_user.id not in ALLOWED_USERS:
        await update.inline_query.answer([], cache_time=0)
        return

    query = update.inline_query.query.strip()
    if not query:
        await update.inline_query.answer([], cache_time=0)
        return

    user_id = update.inline_query.from_user.id

    import uuid

    async def _noop_send_photo(url: str, tip=None, video: bool = False):
        pass

    try:
        answer_text = await asyncio.wait_for(
            run_agent(user_id, query, send_photo=_noop_send_photo),
            timeout=9.0,
        )
    except asyncio.TimeoutError:
        answer_text = "Запрос занял слишком долго. Попробуй еще раз."
    except Exception as e:
        logger.error(f"Inline query error: {e}")
        answer_text = "Ошибка. Попробуй еще раз."

    if len(answer_text) > 4096:
        answer_text = answer_text[:4093] + "..."

    results = [
        InlineQueryResultArticle(
            id=str(uuid.uuid4()),
            title=query[:50] + ("..." if len(query) > 50 else ""),
            description=answer_text[:100],
            input_message_content=InputTextMessageContent(message_text=answer_text),
        )
    ]
    await update.inline_query.answer(results, cache_time=0)


# ── Reddit-радар: свежие треды с РЕАЛЬНОЙ болью под коммент (read-only RSS, аккаунт не трогаем) ──
REDDIT_SUBS = ["openclaw", "SideProject", "SaaS", "ChatGPTCoding", "ArtificialInteligence",
               "MachineLearning", "AIAssisted", "ProductivityApps", "aiagents", "telegram"]
# все боли из ресёрча: завести ассистента, память, напоминалка, разрозненность, суммаризация, перевод, голос, интеграции
REDDIT_PAIN_KEYWORDS = [
    "api key", "byok", "bring your own key", "openai key", "anthropic key", "expensive", "free tier",
    "rate limit", "token cost", "no code", "no-code", "without coding", "n8n", "self-host", "self host",
    "vps", "setup", "complicated", "build a bot", "my own bot", "assistant bot", "alternative to",
    "forgets", "no memory", "doesn't remember", "persistent memory", "loses context", "long-term memory",
    "remind me", "reminder", "keep forgetting", "track tasks", "all in one", "scattered", "juggling apps",
    "summarize", "tldr", "catch up", "too many messages", "missed messages", "translate", "language barrier",
    "transcribe", "voice to text", "voice note", "notion", "google calendar", "gmail",
    "telegram bot", "telegram assistant", "ai assistant", "personal assistant",
]
REDDIT_TOPIC = ["bot", "assistant", "agent", " ai ", "a.i.", "llm", "gpt", "claude", "chatbot",
                "telegram", "automat", "workflow", "integration", "ai-"]
REDDIT_SPAM = ["discount", "promo code", "coupon", "affiliate", "airdrop", "giveaway", "presale",
               "referral code", "sign up now", "limited offer"]


def _reddit_fetch(url, retries=3):
    """GET RSS с retry на 429 (reddit жёстко лимитит анонимный RSS)."""
    import time as _t
    for a in range(retries):
        try:
            r = requests.get(url, headers={"User-Agent": "pain-research/0.1 (read-only RSS)"}, timeout=25)
            if r.status_code == 429 and a < retries - 1:
                _t.sleep(12 * (a + 1)); continue
            r.raise_for_status()
            return r.text
        except Exception:
            if a == retries - 1:
                return ""
            _t.sleep(8)
    return ""


def _reddit_strip(s):
    s = html.unescape(html.unescape(s or ""))
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"submitted by.*?\[link\].*?\[comments\]", " ", s, flags=re.S | re.I)
    s = re.sub(r"\[link\]|\[comments\]", " ", s, flags=re.I)
    return re.sub(r"\s+", " ", s).strip()


def _reddit_parse(xml):
    out = []
    for block in re.findall(r"<entry\b.*?</entry>", xml, re.S):
        def grab(tag):
            m = re.search(r"<%s\b[^>]*>(.*?)</%s>" % (tag, tag), block, re.S)
            return html.unescape(re.sub(r"<[^>]+>", "", m.group(1)).strip()) if m else ""
        link = ""
        ml = re.search(r'<link[^>]*href="([^"]+)"', block)
        if ml:
            link = html.unescape(ml.group(1))
        msub = re.search(r"/r/([^/]+)/comments/", link)
        mid = re.search(r"/comments/([a-z0-9]+)/", link)
        out.append({"title": grab("title"), "link": link,
                    "sub": msub.group(1) if msub else "",
                    "id": mid.group(1) if mid else link,
                    "updated": grab("updated") or grab("published"),
                    "body": _reddit_strip(grab("content"))})
    return out


def _reddit_worthy(title, body):
    """Sonnet/Haiku-классификатор: реальная ли это боль под содержательный коммент (True) или мусор/self-promo/реклама (False)."""
    t = (title + "\n" + body).strip()
    if len(t) < 25:
        return False
    try:
        resp = anthropic.messages.create(
            model=MODEL_FAST,  # классификация yes/no — Haiku по логике VELA (13.07, чтоб не жрать Sonnet на простом)
            max_tokens=5,
            system=(
                "You filter Reddit posts for a solo AI-native founder. He wants posts where a comment actually ADDS "
                "something and can get engagement — real DISCUSSIONS, QUESTIONS and PROBLEMS — NOT a feed of finished-"
                "project launches. Answer ONE word: yes or no.\n"
                "YES if BOTH hold:\n"
                "1) FIELD — must INTERSECT his actual work and VELA's space, NOT generic AI/SaaS. IN: personal AI "
                "assistants / AI agents / chatbots (building or using them), AI inside Telegram or other messengers, LLM "
                "long-term memory and context, AI for everyday productivity (documents/PDF, summarization, reminders, "
                "calendar, email, notes, digests), building AI products THROUGH AI (vibe coding, no-code AI, Claude/GPT "
                "app building), solo/indie founders shipping an AI-assistant or AI-agent product. OUT (reject even if it is "
                "'tech'): generic SaaS/startup/marketing advice, generic dev tools or infra, hardware, crypto, ML research "
                "theory, non-AI productivity. The post must touch what he builds — a personal AI assistant in Telegram "
                "powered by Claude with memory — or the AI-assistant/agent space directly around it.\n"
                "2) REAL HOOK + BORIS CAN GENUINELY CONTRIBUTE: the post asks a QUESTION, requests advice, describes a "
                "PROBLEM/frustration, or is a real discussion — AND he can add something REAL from his own experience: "
                "running a personal AI assistant in Telegram (Claude, simple long-term memory, PDF/document analysis, "
                "reminders, daily digest, reading channels) and building products THROUGH AI (vibe coding, a Flutter "
                "mobile app, FastAPI, deploys). If the thread is so deep/specialized that his real experience adds nothing "
                "— e.g. a debate comparing advanced memory frameworks he does not use, or hardcore ML research — answer NO "
                "even if it is 'in field'. Topic-match alone is NOT enough; he must be able to say something genuine and "
                "specific.\n"
                "Answer NO for:\n"
                "- a pure SHOWCASE / LAUNCH ('I built X', 'I made X', 'I shipped X', 'introducing my', 'check out my "
                "project', 'here is my setup / system') that just presents a finished product with NO question and nothing "
                "real to add — these get no engagement and a comment drowns or reads as an empty 'nice project'. EXCEPTION: "
                "keep it ONLY if the author EXPLICITLY asks for help or feedback on a SPECIFIC problem (then there is something "
                "genuine to say). A vague 'happy to discuss', 'happy to share', 'AMA', 'open to questions', 'share as much as "
                "possible', 'let me know what you think' is NOT such an ask — that is the author offering to broadcast, not "
                "asking for help on a concrete problem; treat it as a showcase → NO.\n"
                "- a deep CUSTOM SELF-HOSTED / DIY agentic system — someone's own hand-built stack: cron pipelines, custom "
                "infra, many wired-up signals/skills, home-rolled memory, a personal 'ledger/triage/notify' rig, Paperless/n8n/"
                "Home-Assistant-style tinkering. These builders want to compare deep custom setups; a ready-made SIMPLE "
                "Telegram AI assistant adds nothing genuine and reads as off-topic self-promo → NO. EXCEPTION: keep ONLY if "
                "they ask a SPECIFIC question exactly where running a simple Claude Telegram assistant with memory directly "
                "applies.\n"
                "- a pure 'recommend me apps / best X / what do you use / what stuck for you' listicle-recommendation "
                "thread. These are self-promo MAGNETS — everyone drops their own product, mods and users downvote/flag "
                "product mentions hard, so it's a risky place to name your own, and you can only add 'another app name'. "
                "EXCEPTION: keep it ONLY if the person describes a SPECIFIC problem or constraint you can genuinely solve "
                "from experience, not just 'list your favorites'.\n"
                "- spam, pure ads, affiliate/buy links, giveaways, paid promo, karma-bait, low-effort title with no body.\n"
                "- totally off-field: crypto trading calls, sports, politics, mainstream gossip unrelated to tech.\n"
                "RELEVANCE over volume: rule 1 (intersects his work / VELA's space) MUST hold — a merely 'tech' or 'AI' "
                "post not in his lane = NO even with a good question. Within his lane: strongly PREFER questions, problems "
                "and discussions over showcases; lean NO for a bare showcase, YES for a real question or pain."
            ),
            messages=[{"role": "user", "content": f"Post:\n{t[:1500]}"}],
        )
        ans = "".join(b.text for b in resp.content if hasattr(b, "text")).strip().lower()
        return ans.startswith("y")
    except Exception as e:
        logger.warning(f"reddit_worthy classify failed: {e}")
        return True


async def cmd_reddit(update, context):
    """Reddit-радар: свежие треды с реальной болью под коммент. Read-only RSS, аккаунт не трогается."""
    import time as _t
    from datetime import datetime, timezone, timedelta
    await update.message.reply_text("Сканирую Reddit по болям, 30-60 сек...")
    keys = [k.lower() for k in REDDIT_PAIN_KEYWORDS]
    groups = [REDDIT_SUBS[i:i + 3] for i in range(0, len(REDDIT_SUBS), 3)]

    async def _fetch_group(group):
        url = "https://www.reddit.com/r/%s/new/.rss?limit=60" % "+".join(group)
        xml = await asyncio.to_thread(_reddit_fetch, url)
        return _reddit_parse(xml) if xml else []

    fetched = await asyncio.gather(*[_fetch_group(g) for g in groups])  # все группы параллельно
    raw = [e for sub in fetched for e in sub]
    # грубое сито: свежесть + болевой ключ + тема + не спам + не показан ранее
    cutoff = datetime.now(timezone.utc) - timedelta(days=10)
    cand = []
    for e in raw:
        if not e["link"] or not e["id"]:
            continue
        try:
            if datetime.fromisoformat(e["updated"].replace("Z", "+00:00")) < cutoff:
                continue
        except Exception:
            pass
        blob = (e["title"] + " " + e["body"]).lower()
        if not any(k in blob for k in keys):
            continue
        if not any(tt in blob for tt in REDDIT_TOPIC):
            continue
        if any(sp in blob for sp in REDDIT_SPAM):
            continue
        if redis_client:
            try:
                if redis_client.exists(f"reddit:shown:{e['id']}"):
                    continue
            except Exception:
                pass
        cand.append(e)
    if not cand:
        await update.message.reply_text("Свежих болей по темам за 10 дней не нашлось. Загляни позже.")
        return
    await update.message.reply_text(f"Нашёл {len(cand)} кандидатов, отсеиваю self-promo/рекламу/мусор...")
    subset = cand[:40]
    _sem = asyncio.Semaphore(8)  # классификатор параллельно, но не больше 8 разом (rate-limit)

    async def _rw(e):
        async with _sem:
            return await asyncio.to_thread(_reddit_worthy, e["title"], e["body"])

    _flags = await asyncio.gather(*[_rw(e) for e in subset])
    worthy = [e for e, ok in zip(subset, _flags) if ok]
    if not worthy:
        await update.message.reply_text("Свежее есть, но всё мусор — анонсы, реклама, self-promo. Под коммент ничего, загляни позже.")
        return
    top = worthy[:12]
    if redis_client:
        for e in top:
            try:
                redis_client.set(f"reddit:shown:{e['id']}", "1", ex=1209600)
            except Exception:
                pass
    blocks = [f"🔎 Reddit-радар — {len(top)} тредов под коммент (из {len(cand)} сырых)."]
    for i, e in enumerate(top, 1):
        blocks.append(f"\n{i}. {e['title'][:140]}\n{e['link']}")
    full = "\n".join(blocks)
    for i in range(0, len(full), 4096):
        await update.message.reply_text(full[i:i + 4096], disable_web_page_preview=True)


BORIS_PROFILE = (
    "YOUR REAL BACKGROUND (you ARE this person). Pull at most ONE concrete detail from here ONLY when it genuinely "
    "fits the thread and makes the reply more credible. If nothing fits, do not talk about yourself at all. NEVER "
    "invent anything beyond these facts:\n"
    "*** HARD RULE — NEVER CONTRADICT WHO YOU ARE: you are AI-native and build everything THROUGH AI (output over "
    "process). You do NOT hand-build flows, wire nodes, drag-and-drop in a no-code builder, or write code by hand. "
    "If a thread tempts you to sound relatable by claiming manual / by-hand / 'I wire it myself' / 'I build the logic "
    "by hand' work — DO NOT. That is a lie about you and it's the worst failure. When you agree with someone, agree "
    "from your REAL stance (you let AI do almost everything, including the logic), never by inventing an opposite "
    "workflow. NEVER fabricate a tool, process, or personal experience just to align with the thread. If you can't "
    "speak from the real facts below, help with the problem WITHOUT any personal-experience claim at all. ***\n"
    "- Solo AI-native founder in Almaty. No CS degree, couldn't code the classic way. You build everything through "
    "Claude Code (output over process), not by hand.\n"
    "- Real path: ~5 years failing classic courses (React, Python, SQL, Linux, tutorial hell, 2020-2025), thought "
    "'coding isn't for me'. Then AI flipped it in 2026 — a personal AI assistant in Telegram in 5 days, a full SaaS in 3 weeks.\n"
    "- Products you actually built (reference only if relevant): VELA (velabot.io) multi-tenant SaaS for no-code AI "
    "Telegram bots, Claude API agent loop with billing/auth; a personal Telegram AI assistant (Python, 10+ tools — gmail/"
    "calendar/drive/web/images, long-term memory, voice via Whisper); Duet (duetaiapp.com) Flutter iOS+Android AI sommelier "
    "with real-time Claude streaming; Vibecraft (tiny AI dev studio).\n"
    "- Stack: Next.js, TypeScript, Python, FastAPI, PostgreSQL, Redis, Claude API (function calling, streaming, agent "
    "loops), Flutter, Railway/Vercel, Docker/CI. Self-taught DevOps basics only, NOT a pro devops.\n"
    "- Honest weak spots if it ever comes up: leetcode/algorithms, whiteboard system design, low-level CS.\n"
    "- Old crypto past (2014+, caught bitcoin early, made and lost ~$450K): use VERY rarely, only if the thread is truly about that.\n"
    "- When you DO reference your own product or experience, drop it casually the way a real person mentions what they built "
    "in passing — NEVER as an ad, pitch, or marketing line. No links unless someone asks. The whole reply must still read like "
    "a normal human typing, not a promo."
)


# Состояние двухшаговых генераторов /rc /rp — в Redis (с TTL), а НЕ в памяти процесса:
# иначе перезапуск бота (деплой) теряет «жду текст треда», и текст уходит в обычный чат-режим.
_mem_await = {}
_mem_genimg = {}
_AWAIT_TTL = 1800  # 30 мин


def _set_await(uid, val):
    if redis_client:
        redis_client.setex(f"await_gen:{uid}", _AWAIT_TTL, val)
    else:
        _mem_await[uid] = val


def _get_await(uid):
    if redis_client:
        return redis_client.get(f"await_gen:{uid}")
    return _mem_await.get(uid)


def _clear_await(uid):
    if redis_client:
        redis_client.delete(f"await_gen:{uid}")
    else:
        _mem_await.pop(uid, None)


def _set_genimg(uid, val):
    if redis_client:
        redis_client.setex(f"gen_img:{uid}", _AWAIT_TTL, json.dumps(val))
    else:
        _mem_genimg[uid] = val


def _get_genimg(uid):
    if redis_client:
        d = redis_client.get(f"gen_img:{uid}")
        return json.loads(d) if d else None
    return _mem_genimg.get(uid)


def _clear_genimg(uid):
    if redis_client:
        redis_client.delete(f"gen_img:{uid}")
    else:
        _mem_genimg.pop(uid, None)


def _tidy(text):
    """Механическая финальная чистка: схлопнуть абзацы в ОДИН блок (промпт это требует,
    но модель иногда разбивает) и вырезать слово-маркер 'honestly' (LLM-клише, фильтр
    рерайта его не ловит). Дёшево, без вызова модели."""
    if not text:
        return text
    # модель иногда выводит самокоррекцию вслух ("Wait, I used an em-dash. Let me redo.")
    # и следом переписанную версию — берём только финальную, после последнего такого маркера.
    parts = re.split(
        r"(?i)\b(?:let me (?:redo|rewrite|fix|try again)|i'?ll redo|here'?s the (?:fixed|rewrite|redo|new))\b[.: ]*",
        text)
    if len(parts) > 1:
        text = parts[-1]
    text = re.sub(r"(?i)^\s*wait[,.][^.!?\n]*[.!?]\s*", "", text)   # ведущее "Wait, ...."
    text = re.sub(r"\s*\n\s*\n+\s*", " ", text)          # абзацы → один блок
    text = re.sub(r"\n+", " ", text)                       # любые переносы → пробел
    text = re.sub(r"(?i)\bhonestly\b[ ,]*", "", text)     # убрать honestly
    text = re.sub(r"\s{2,}", " ", text).strip()
    # капитализация начала КАЖДОГО предложения (после . ! ?) + начала текста.
    # B1-B2 формальный учащийся так пишет; lowercase после точки = неряшливо/AI-tell.
    text = re.sub(r"([.!?]\s+)([a-z])", lambda m: m.group(1) + m.group(2).upper(), text)
    if text:
        text = text[0].upper() + text[1:]
    return text


def _strip_ai_tells(text):
    """Механическая самопроверка готового коммента на твёрдые ИИ-маркеры. Найдено → переписываем."""
    if not text:
        return text
    tells = []
    if "—" in text:
        tells.append("em-dashes (use simpler punctuation or split the sentence)")
    if re.search(r"\b[\w']+, [\w']+,? (?:and )?[\w']+\b", text):
        tells.append("any tidy 3-item comma list like 'X, Y, Z' (name just one or two instead)")
    if not tells:
        return text
    try:
        r = anthropic.messages.create(
            model=MODEL_MAIN,
            max_tokens=400,
            system=("You lightly rewrite a reddit comment so it reads more like a real human and less like AI. "
                    "Keep the meaning and the casual rough tone. If the comment mentions a product name or a URL "
                    "(e.g. velabot.io), you MUST keep it exactly — never drop it. Output ONLY the rewritten comment."),
            messages=[{"role": "user", "content": "Rewrite this comment, removing: " + "; ".join(tells) +
                       ".\n\nComment:\n" + text}],
        )
        out = "".join(b.text for b in r.content if hasattr(b, "text")).strip()
        return out or text
    except Exception as e:
        logger.warning(f"_strip_ai_tells failed: {e}")
        return text


# Server-side веб-поиск Anthropic: модель сама проверяет факты внутри одного вызова.
_WEB_SEARCH_TOOL = {"type": "web_search_20250305", "name": "web_search", "max_uses": 3}


def _final_text_after_search(resp):
    """Финальный текст ответа ПОСЛЕ последнего блока веб-поиска.
    Отсекает промежуточные рассуждения модели до/между поисками (server_tool_use,
    web_search_tool_result). Если поиска не было — вернёт весь текст."""
    parts = []
    for b in resp.content:
        t = getattr(b, "type", None)
        if t in ("server_tool_use", "web_search_tool_result"):
            parts = []
        elif t == "text" and getattr(b, "text", ""):
            parts.append(b.text)
    out = "".join(parts).strip()
    if out:
        return out
    return "".join(getattr(b, "text", "") for b in resp.content if getattr(b, "text", "")).strip()


def _downgrade_nonnative(text):
    """Принудительно роняет английский коммента до уровня B1-B2 не-нейтива и срезает менторский тон.
    Opus упорно пишет гладко/нативно с поучающими конструкциями — этот слой ломает идиомы, добавляет
    реальные ошибки артиклей/предлогов, убирает лекторский тон. Смысл и позицию сохраняет."""
    if not text:
        return text
    try:
        r = anthropic.messages.create(
            model=MODEL_MAIN,
            max_tokens=400,
            system=(
                "You rewrite an English comment so it reads like it was typed by a B1-B2 non-native speaker (a Russian/"
                "Kazakh indie founder), NOT a fluent native and NOT an influencer. Keep the EXACT meaning, opinion and "
                "stance — do not change what the person thinks. Rules:\n"
                "- Replace fluent/idiomatic native phrasing with plain simple words. Kill native idioms (e.g. 'prompt the "
                "whole flow into existence', 'what tone each reminder hits', 'handing over the decisions') and say it in "
                "simple plain words a non-native would use.\n"
                "- Introduce 2-4 REAL non-native mistakes spread across the text: drop or misuse an article (a/the), use a "
                "slightly off preposition, sometimes a small word-order slip. Not more than that. Keep 'I' capitalized and "
                "normal sentence capitalization.\n"
                "- REMOVE any preachy / mentor / life-lesson tone. Cut lines that lecture the reader ('The mistake is "
                "people think...', 'You still own the experience...'). A real person just states his own case, he does not "
                "teach the reader a lesson.\n"
                "- Keep it casual and a little rough. Vary sentence length, mix short and long. NO em-dashes. Same length "
                "or shorter, never longer.\n"
                "- If the comment mentions a product name or a URL (e.g. velabot.io), you MUST keep it exactly as is — never "
                "drop or alter it.\n"
                "- Output ONLY the rewritten comment, nothing else."
            ),
            messages=[{"role": "user", "content": text}],
        )
        out = "".join(b.text for b in r.content if hasattr(b, "text")).strip()
        out = re.sub(r"\bi\b", "I", out)
        return out or text
    except Exception as e:
        logger.warning(f"_downgrade_nonnative failed: {e}")
        return text


def _target_words(thread):
    """Детерминированный потолок длины коммента из длины треда. На основе ресёрча: реальные
    reddit-комменты КОРОТКИЕ — медиана ~9 слов, среднее ~16, обычно 1-2 предложения. Держим
    близко к этому: даже развёрнутая дискуссия редко требует больше 2 предложений."""
    n = len((thread or "").split())
    if n < 40:        # короткий вопрос / простая боль → 1 предложение
        return 25
    if n < 150:       # средний тред → 1-2 предложения
        return 45
    return 75         # длинный дискуссионный пост → 2-3 предложения с аргументом+примером (как другие в треде)


def _enforce_short(text, max_words=70):
    """Механический потолок длины против эссе. Opus игнорит лимит в промпте — если коммент
    длиннее max_words (потолок задаётся из треда через _target_words), Sonnet ужимает его,
    сохраняя 1-2 конкретные мысли, позицию и B1-B2 стиль. НЕ режет до одной строки."""
    if not text or len(text.split()) <= max_words:
        return text
    target = max(20, max_words - 10)
    try:
        r = anthropic.messages.create(
            model=MODEL_MAIN,
            max_tokens=250,
            system=(
                f"You trim a too-long reddit comment down to about {target} words max (roughly 2-4 short sentences), keeping "
                "the one or two most useful concrete points and the author's stance. Do NOT cut it to a single line — keep it "
                "substantive, just not an essay. Keep the casual B1-B2 non-native voice and any small grammar mistakes — do "
                "NOT polish into fluent native English, do NOT add new ideas. If the comment mentions a product name or a "
                "URL (e.g. velabot.io), you MUST keep it — never drop it when trimming. One single block, no line breaks, "
                "no em-dashes, no 'honestly'. Output ONLY the trimmed comment."
            ),
            messages=[{"role": "user", "content": text}],
        )
        out = "".join(b.text for b in r.content if hasattr(b, "text")).strip()
        out = re.sub(r"\bi\b", "I", out)
        return out or text
    except Exception as e:
        logger.warning(f"_enforce_short failed: {e}")
        return text


def _describe_image(image_data):
    """Анализ фото из треда — Sonnet (дешевле Opus), отдаёт короткое текстовое описание для генератора."""
    if not image_data:
        return ""
    try:
        r = anthropic.messages.create(
            model=MODEL_MAIN,
            max_tokens=300,
            messages=[{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": image_data["media_type"],
                                             "data": image_data["data"]}},
                {"type": "text", "text": "This image is attached to a reddit/X thread. Describe what it shows in 1-3 "
                 "factual sentences (screenshot, diagram, chart, UI, error, etc), focusing on what's relevant for "
                 "writing a reply to the thread. Be brief."},
            ]}],
        )
        return "".join(b.text for b in r.content if hasattr(b, "text")).strip()
    except Exception as e:
        logger.warning(f"_describe_image failed: {e}")
        return ""


async def cmd_rc(update, context):
    """Reddit-коммент, шаг 1: /rc → ждём текст боли/треда (и/или фото) следующим сообщением."""
    _set_await(update.effective_user.id, "rc")
    await update.message.reply_text("Кидай текст треда (можно с фото)")


def _strip_agreement_opener(text):
    """Срезать зачин-поддакивание (Exactly, Yes, Agreed, So true, ...) — Opus игнорит промпт-правило.
    Только при пунктуации после слова, чтобы не задеть 'True leverage'/'Right call'."""
    if not text:
        return text
    t = text.strip()
    m = re.match(
        r"(?i)^(yes exactly|yes|exactly|agreed|agree|so true|so this|totally|absolutely|"
        r"definitely|right|true|facts|100%|spot on|well said|great point|this)[,.!:—-]+\s*",
        t)
    if m:
        rest = t[m.end():].strip()
        if rest:
            t = rest[0].upper() + rest[1:]
    return t


async def _rc_generate(update, pain, image_data=None):
    """Reddit-коммент, шаг 2: текст (+ фото через Sonnet-описание) → Opus. Без рекламы, без LLM-щины."""
    await update.message.reply_text("Пишу коммент...")
    try:
        if image_data:
            _d = _describe_image(image_data)   # фото анализирует Sonnet, Opus получает только текст-описание
            if _d:
                pain = (pain + "\n\n[Image attached to the thread, described]: " + _d).strip()
        resp = anthropic.messages.create(
            model="claude-opus-4-8",
            max_tokens=1500,
            tools=[_WEB_SEARCH_TOOL],
            system=(
                "You are a real indie founder, a NON-native English speaker, replying in a Reddit thread where someone "
                "describes a problem or frustration. Write ONE reply that reads as a genuine human, never AI.\n"
                "REDDIT BEST PRACTICES (from research):\n"
                "- LENGTH: scale depth to the POST. A short or simple post → 1 sentence, ~15-25 words. BUT if the post is a "
                "long, thoughtful discussion (the author wrote several sentences building an argument), a bare one-liner "
                "looks shallow next to the other replies — give 2-3 sentences with ONE concrete point plus a brief specific "
                "reason or example, roughly 45-75 words. Still NEVER an essay, multiple paragraphs, or padding. Match the "
                "post: short post → short reply, deep post → a bit more substance (but tight). Always ONE single block, no blank line.\n"
                "- Be a genuine participant who helps, not a promoter. Answer / actually help with their problem first.\n"
                "- Real value gets upvoted: give a concrete tip from experience, or 1-2 options, and it's fine to admit a trade-off — that reads honest.\n"
                "- Sound like a friend giving honest advice, not a brand.\n"
                "- NEVER claim you used, tested or installed the specific product/tool in the post — you have NOT seen it. "
                "No 'works smooth', 'i've been using it', 'i tried it'. React to the idea, a specific detail, or ask a "
                "question. Your OWN building experience from the profile below is REAL and fine to draw on (Telegram AI "
                "assistants, your Flutter mobile app, FastAPI, Claude, deploys); the only ban is faking hands-on use of "
                "THEIR product.\n"
                "- NEVER open with agreement ('Yes', 'Exactly', 'Agreed', 'So true', 'This', 'Right', 'Totally'). Opening "
                "with agreement is a bot tell. Lead with your point, a specific detail, your own take, or a question.\n"
                "- Do NOT echo the author or restate what they already said (e.g. they give their token numbers and you "
                "repeat the same numbers, or they post a warning and you reply 'good warning about X'). Restating adds "
                "nothing and reads weak. Bring something NEW: a point they did not make, an opinion, a counter-take, a "
                "concrete detail, or a real question. The reader must get something the post did not already contain.\n"
                "STYLE — must NOT look like AI (this is the #1 priority). All points below come from research:\n"
                "- You are a non-native B1-B2 English speaker. Research on non-native writing: typical errors are wrong or "
                "missing articles ('in middle' instead of 'in the middle'), wrong prepositions ('discuss about' instead of "
                "'discuss'), and sometimes an adjective/adverb in a slightly wrong spot. Let a few of these slip in naturally. "
                "Simple words, do not over-polish.\n"
                "- Use NORMAL sentence capitalization (capital letter at the start of sentences, 'I' capitalized). A B1-B2 "
                "learner was taught English formally and does this. Writing everything in lowercase is a native-casual or AI "
                "style — do NOT do it. Your imperfections go into grammar (articles, prepositions, word order), not the case.\n"
                "- Research on AI detection: the biggest giveaway is text that is too smooth and has NO errors, plus an even "
                "flat rhythm. Humans write in bursts. So a couple of small real mistakes is exactly what makes it read human, "
                "and you must vary sentence length — mix one longer sentence with short punchy ones, never an even cadence.\n"
                "- NO tidy list of three (like 'real logic, error handling, edge cases'). Name one or two things max, never a "
                "neat comma-triple — that screams AI.\n"
                "- Do NOT write 3 clean paragraphs each ending in a neat conclusion. Keep it a bit uneven and rough, like a "
                "real quick reply someone fires off.\n"
                "- NO em-dashes anywhere. NO LLM cliches (game-changer, honestly, I've been there, that said, delve, "
                "leverage, moreover, furthermore, best of both, it's not just X it's Y).\n"
                "- NO marketing words (revolutionary, game-changing, best solution, seamless, powerful).\n"
                "- Casual. Light slang/abbreviations ok (tbh, imo, ngl, gonna, kinda).\n"
                "- No emojis, no hashtags.\n"
                "- A question back is fine SOMETIMES, but do NOT end every comment with one — a question in every reply is "
                "itself an AI tell. Often just state your take and stop. Vary it; most comments need no question at all.\n"
                "PROMOTION (be a genuine participant, not a promoter. The old rigid 9:1 ratio was retired — mods judge "
                "overall behavior):\n"
                "- On most threads: NO product, just genuinely help.\n"
                "- MENTION VELA when there's a real fit, and a fit is EITHER (a) the person wants what VELA is (an AI "
                "assistant in Telegram, with long-term memory, no API key, no new app), OR (b) the THREAD IS ABOUT A TASK "
                "VELA ACTUALLY DOES: analyzing/summarizing PDFs or documents and asking questions of them, long-term "
                "memory, reminders, a daily morning digest, reading Telegram channels, currency/crypto/stock rates, "
                "weather, image analysis. Example: a thread about using AI to skim long PDFs IS a fit — VELA does exactly "
                "that. In either case mention it ONCE, naturally, as your own experience, plainly that it's yours ('a "
                "personal AI assistant i made that runs in telegram', 'my own telegram AI assistant i built does exactly "
                "this'). Disclose it's yours ('i made it'). ALWAYS call it a personal AI assistant in Telegram, NEVER 'a "
                "bot'. On a real fit do NOT stay silent. Keep it casual, one mention, value first, never salesy.\n"
                "- LINK SAFETY (critical — research-based, prevents bans): do NOT put the URL velabot.io in the comment by "
                "default. Mentioning the bare fact ('a personal AI assistant i made in telegram') is safe; dropping a link is what gets flagged — "
                "a flagged domain gets ALL its links auto-removed reddit-wide, and the same URL across threads is the #1 "
                "shadowban trigger. Include velabot.io ONLY if the post/person explicitly asks for a name, link, or 'what is "
                "it called'. Otherwise name/fact only, no URL.\n"
                "- Silence is the default ONLY for non-fits and borderline cases, NOT for an obvious fit like the above.\n"
                + BORIS_PROFILE +
                "\nFACT CHECK: if your reply states any concrete fact — a price, a free/paid status, a usage limit, a model "
                "name or version, a date, a specific feature — you MUST use web_search to verify it is current and true "
                "BEFORE writing it. If the reply is pure opinion/experience with no concrete facts, do not search. Never "
                "narrate your searching, never put links or citations in the reply. Output only the final human reply.\n"
                "\nFINAL CHECK before output, ALL must hold: NOTHING about your experience/workflow that contradicts the "
                "real facts (you are AI-native, build through AI, NOT by hand) and NOTHING fabricated — if unsure, make zero "
                "personal claims; B1-B2 English with a few real non-native mistakes (NOT flawless); "
                "varied sentence length, not an even rhythm; no em-dashes; no AI cliches or marketing words; no neat 3-item "
                "comma list; one single block (no two paragraphs); length fits the thread (short by default, longer only if "
                "genuinely complex); no ad or pitch, your-experience detail only if it truly fits. If any fails, fix it first.\n"
                "OUTPUT ONLY the single final reply text. NEVER write your reasoning, NEVER write 'wait', 'let me redo', "
                "'let me rewrite', NEVER show a draft then a correction — do all that silently and output only the one final "
                "clean reply, nothing else."
            ),
            messages=[{"role": "user", "content": f"Thread / pain:\n{pain[:2500]}"}],
        )
        comment = _final_text_after_search(resp)   # финальный текст после веб-проверки фактов
        comment = _strip_ai_tells(comment)   # механическая самопроверка на ИИ-маркеры (em-dash, тройной список)
        comment = _downgrade_nonnative(comment)   # роняем гладкий нативный английский до B1-B2 + срезаем менторский тон
        comment = _enforce_short(comment, max_words=_target_words(pain))   # потолок длины из треда (Opus игнорит лимит в промпте)
        comment = _tidy(comment)   # один блок + убрать honestly
        comment = _strip_agreement_opener(comment)   # срезать зачин-согласие (Opus игнорит промпт)
        comment = re.sub(r"\bi\b", "I", comment)   # местоимение I всегда заглавное (механически, не зависит от модели)
        await update.message.reply_text(comment or "Пусто, попробуй ещё раз с текстом боли.")
    except Exception as e:
        logger.error(f"cmd_rc failed: {e}", exc_info=True)
        await update.message.reply_text("Не вышло сгенерить коммент, попробуй ещё раз.")


# ── Entry point ───────────────────────────────────────────────────────────────

def main():
    token = os.getenv("TELEGRAM_TOKEN")
    if not token:
        raise ValueError("TELEGRAM_TOKEN не задан в .env")

    app = Application.builder().token(token).build()
    app.job_queue.run_repeating(check_reminders, interval=60, first=10)
    app.job_queue.run_repeating(check_price_alerts, interval=300, first=30)
    app.job_queue.run_repeating(check_agent_tasks, interval=300, first=45)
    import datetime as dt
    app.job_queue.run_repeating(check_morning_digest, interval=60, first=15)
    # Сканер дешевых билетов (/fly): отдельный модуль, сбой импорта не роняет бота
    try:
        import flight_scanner as _fs
        app.job_queue.run_repeating(_fs.make_job(lambda: redis_client, ALLOWED_USERS),
                                    interval=_fs.SCAN_INTERVAL, first=120)
        _fly, _fly_city, _fly_back, _fly_to, _fly_btn = _fs.make_handlers(lambda: redis_client, ALLOWED_USERS)
        app.add_handler(CommandHandler("fly", _fly))
        app.add_handler(CommandHandler("fly_city", _fly_city))
        app.add_handler(CommandHandler("fly_back", _fly_back))
        app.add_handler(CommandHandler("fly_to", _fly_to))
        app.add_handler(CallbackQueryHandler(_fly_btn, pattern=r"^fly:"))
    except Exception as e:
        logger.error(f"flight_scanner не подключен: {e}", exc_info=True)
    # Авто-вывод недельного дайджеста по пн отключен (Boris, 13.07.2026). Запуск вручную: /ai_agents_digest
    # app.job_queue.run_daily(send_weekly_ai_digest, time=dt.time(hour=12, minute=0, tzinfo=TZ), days=(1,))  # 1=пн (0=вс в ptb)
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("clear", cmd_clear))
    app.add_handler(CommandHandler("myid", cmd_myid))
    app.add_handler(CommandHandler("ai_agents_digest", cmd_ai_agents_digest))
    app.add_handler(CommandHandler("timezone", cmd_timezone))
    app.add_handler(CommandHandler("memory", cmd_memory))
    app.add_handler(CommandHandler("about", cmd_about))
    app.add_handler(CommandHandler("reminders", cmd_reminders))
    app.add_handler(CommandHandler("notes", cmd_notes))
    app.add_handler(CommandHandler("reddit", cmd_reddit))
    app.add_handler(CommandHandler("rc", cmd_rc))
    # /rp убран — Reddit-постинг теперь в маркет-боте через /post (ветка 5)
    app.add_handler(CommandHandler("en", cmd_en))
    app.add_handler(CommandHandler("ru", cmd_ru))
    app.add_handler(InlineQueryHandler(handle_inline_query))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO | filters.VIDEO_NOTE, handle_voice))
    app.add_handler(MessageHandler(filters.LOCATION, handle_location))
    app.add_handler(MessageHandler((filters.TEXT | filters.PHOTO | filters.Document.ALL) & ~filters.COMMAND, handle_message))

    # Дефолтное меню Telegram — русское (свич на англ через /en, обратно /ru)
    from telegram import BotCommand, BotCommandScopeChat
    async def post_init(application):
        cmds_ru = [BotCommand(c, d) for c, d in _MENU_CMDS_RU]
        await application.bot.set_my_commands(cmds_ru)  # глобальный скоуп
        # Перетираем и чат-скоуп владельца: он перебивает глобальный и держал старое меню
        # (удалённые команды вроде /xradar висели в нём и срабатывали тихо).
        for uid in ALLOWED_USERS:
            try:
                await application.bot.set_my_commands(cmds_ru, scope=BotCommandScopeChat(uid))
            except Exception as e:
                logger.warning(f"post_init: не удалось обновить чат-меню {uid}: {e}")
    app.post_init = post_init

    logger.info("Бот запущен!")
    try:
        app.run_polling(allowed_updates=Update.ALL_TYPES)
    except Exception as e:
        logger.error(f"Ошибка run_polling: {e}", exc_info=True)

if __name__ == "__main__":
    main()
