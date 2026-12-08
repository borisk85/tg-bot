"""Сканер дешевых билетов и акций (команда /fly).

Отдельный модуль: в bot.py только регистрация команд и фоновой задачи.
Любая ошибка сканера ловится здесь и пишется в лог, бот не падает.

Источники:
- Travelpayouts get_latest_prices (ключ TRAVELPAYOUTS_TOKEN): дешевые билеты из города
  и обратно домой. «Дешево» = цена не выше 80% медианы того же маршрута.
- Публичные ленты каналов t.me/s/<канал> (без входа): посты с упоминанием города
  и признаком скидки (🔥, акция, распродажа, скидка, sale, промокод, «от N тенге»).

Настройки в Redis: fly:cfg:<user_id> = {"on", "city", "back"}; виденное fly:seen:<user_id>:<ключ>.
"""
import asyncio
import hashlib
import html
import json
import logging
import os
import re
import statistics
from datetime import datetime, timedelta, timezone

import requests
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

logger = logging.getLogger(__name__)

DEFAULT_CITY = "ALA"
CHANNELS = ["charterticketsme", "flyarystan_inform", "samokatus"]
DISCOUNT = 0.8            # билет не дороже 80% медианы маршрута = дешево (−20% и больше)
MIN_SAMPLES = 4           # меньше цен по маршруту — медиана ненадежна, маршрут пропускается
MAX_PER_SCAN = 5          # потолок уведомлений одного вида за проход, чтобы не спамить
POST_MAX_AGE_H = 48       # посты каналов старше двух суток не шлются
SEEN_TTL = 14 * 24 * 3600
SCAN_INTERVAL = 1800      # раз в 30 минут

DEAL_RE = re.compile(
    r"🔥|акци|распродаж|скидк|\bsale\b|промокод|ошибка тарифа|"
    r"от\s+\d[\d\s]*\s*(тенге|тг|₸)", re.I)
KAZAKH_LETTERS = set("әғқңөұүһі")

_cities = None  # справочник Travelpayouts: код -> запись


def _load_cities():
    global _cities
    if _cities is None:
        r = requests.get("https://api.travelpayouts.com/data/ru/cities.json", timeout=20)
        r.raise_for_status()
        _cities = {c["code"]: c for c in r.json() if c.get("code")}
    return _cities


def resolve_city(text):
    """Название города (рус/англ) или код IATA -> код. None, если не нашелся."""
    t = (text or "").strip()
    if not t:
        return None
    cities = _load_cities()
    if len(t) == 3 and t.isalpha() and t.upper() in cities:
        return t.upper()
    low = t.lower()
    best = None
    for code, c in cities.items():
        names = {(c.get("name") or "").lower(),
                 ((c.get("name_translations") or {}).get("en") or "").lower()}
        if low in names:
            if c.get("has_flightable_airport"):
                return code
            best = best or code
    if best:
        return best
    try:
        from flights import _get_iata
        return _get_iata(t)
    except Exception:
        return None


def city_name(code, case=None):
    c = _load_cities().get(code)
    if not c:
        return code
    if case:
        return (c.get("cases") or {}).get(case) or c.get("name") or code
    return c.get("name") or code


def _city_forms(code):
    """Формы названия для поиска в тексте поста: падежи, англ, основа (Алматыдан, Almaty)."""
    c = _load_cities().get(code) or {}
    forms = set()
    for v in [c.get("name"), (c.get("name_translations") or {}).get("en")] + \
             list((c.get("cases") or {}).values()):
        if v:
            v = v.lower().removeprefix("в ").removeprefix("во ")
            forms.add(v)
            if len(v) > 5:
                forms.add(v[:-1])
    if code == "ALA":
        forms.update({"алма-ат", "алмат"})
    return {f for f in forms if len(f) >= 4}


def _mentions(text, code):
    low = text.lower()
    return any(re.search(r"(?<![а-яёa-z])" + re.escape(f), low) for f in _city_forms(code))


# ── Настройки ────────────────────────────────────────────────────────────────

def get_cfg(rc, uid):
    cfg = {"on": False, "city": DEFAULT_CITY, "back": None}
    if rc:
        raw = rc.get(f"fly:cfg:{uid}")
        if raw:
            try:
                cfg.update(json.loads(raw))
            except Exception:
                pass
    return cfg


def save_cfg(rc, uid, cfg):
    if rc:
        rc.set(f"fly:cfg:{uid}", json.dumps(cfg, ensure_ascii=False))


def _seen(rc, uid, key):
    """True, если уже отправляли; иначе помечает отправленным."""
    if not rc:
        return False
    h = hashlib.md5(key.encode()).hexdigest()[:16]
    return not rc.set(f"fly:seen:{uid}:{h}", 1, nx=True, ex=SEEN_TTL)


# ── Источник 1: цены Travelpayouts ───────────────────────────────────────────

def _latest_prices(origin, destination=None):
    token = os.getenv("TRAVELPAYOUTS_TOKEN", "")
    if not token:
        return []
    params = {"origin": origin, "currency": "kzt", "period_type": "year", "one_way": "true",
              "sorting": "price", "limit": 1000, "token": token}
    if destination:
        params["destination"] = destination
    r = requests.get("https://api.travelpayouts.com/aviasales/v3/get_latest_prices",
                     params=params, timeout=25)
    r.raise_for_status()
    return r.json().get("data") or []


def find_cheap(origin, destination=None):
    """Дешевые билеты: не дороже DISCOUNT от медианы маршрута. Лучший на направление."""
    today = datetime.now(timezone.utc).date().isoformat()
    by_dest = {}
    for f in _latest_prices(origin, destination):
        if not f.get("value") or (f.get("depart_date") or "")[:10] < today:
            continue
        by_dest.setdefault(f["destination"], []).append(f)
    deals = []
    for dest, fl in by_dest.items():
        if len(fl) < MIN_SAMPLES:
            continue
        med = statistics.median(x["value"] for x in fl)
        best = min(fl, key=lambda x: x["value"])
        if best["value"] <= med * DISCOUNT:
            deals.append({**best, "median": med, "off": round(100 * (1 - best["value"] / med))})
    deals.sort(key=lambda d: -d["off"])
    return deals


def _money(v):
    return f"{int(round(v)):,}".replace(",", " ") + " ₸"


def format_deal(d):
    o, t = d["origin"], d["destination"]
    dt = d["depart_date"][:10]
    y, m, day = dt.split("-")
    link = f"https://www.aviasales.kz/search/{o}{day}{m}{t}1"
    changes = "прямой" if not d.get("number_of_changes") else f"пересадок: {d['number_of_changes']}"
    return (f"🔥 {city_name(o)} → {city_name(t)} {_money(d['value'])} "
            f"(обычно около {_money(d['median'])}, −{d['off']}%)\n"
            f"{day}.{m}.{y}, {changes}\n"
            f"Купить: {link}")


# ── Источник 2: каналы ───────────────────────────────────────────────────────

def fetch_channel(channel):
    """Посты публичной ленты: [{id, url, text, date}]."""
    r = requests.get(f"https://t.me/s/{channel}", timeout=20,
                     headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    posts = []
    for block in r.text.split('class="tgme_widget_message_wrap')[1:]:
        pid = re.search(r'data-post="([^"]+)"', block)
        body = re.search(r'tgme_widget_message_text[^>]*>(.*?)</div>', block, re.S)
        when = re.search(r'<time datetime="([^"]+)"', block)
        if not (pid and body):
            continue
        text = re.sub(r"<br\s*/?>", "\n", body.group(1))
        text = html.unescape(re.sub(r"<[^>]+>", "", text)).strip()
        date = None
        if when:
            try:
                date = datetime.fromisoformat(when.group(1))
            except ValueError:
                pass
        posts.append({"id": pid.group(1), "url": f"https://t.me/{pid.group(1)}",
                      "text": text, "date": date})
    return posts


def is_deal_post(text, cities):
    if not text or not DEAL_RE.search(text):
        return False
    if sum(ch in KAZAKH_LETTERS for ch in text.lower()) > 5:
        return False  # казахский дубль русского поста
    if "🔥" in text:
        # сводки чартеров: 🔥 стоит у конкретного рейса, город должен быть в том же блоке,
        # иначе пост «Астана -> Санья 🔥» уходил бы из-за строки про Алматы ниже без огонька
        return bool(_hot_blocks(text, cities))
    return any(_mentions(text, c) for c in cities)


def _hot_blocks(text, cities):
    return [b.strip() for b in re.split(r"\n\s*\n", text)
            if "🔥" in b and any(_mentions(b, c) for c in cities)]


def format_post(p, cities=()):
    hot = _hot_blocks(p["text"], cities) if "🔥" in p["text"] else []
    # в сводке чартеров показываются только рейсы своего города с 🔥, а не весь пост
    lines = [l for l in ("\n".join(hot) if hot else p["text"]).splitlines() if l.strip()]
    head = "\n".join(lines[:12] if hot else lines[:8])
    if len(head) > 700:
        head = head[:700] + "…"
    return f"📣 {head}\n\nИсточник: {p['url']}"


# ── Проход сканера ───────────────────────────────────────────────────────────

def collect(cfg):
    """Все находки для настроек: [(ключ_дедупа, текст)]. Ошибки источников не роняют проход."""
    city, back = cfg.get("city") or DEFAULT_CITY, cfg.get("back")
    out = []
    try:
        deals = find_cheap(city)[:MAX_PER_SCAN]
        if back:
            deals += find_cheap(back, city)[:MAX_PER_SCAN]
        for d in deals:
            # без цены в ключе: колебание на 100 ₸ по тому же рейсу не шлется повторно
            out.append((f"tp:{d['origin']}{d['destination']}{d['depart_date'][:10]}",
                        format_deal(d)))
    except Exception as e:
        logger.warning(f"fly: цены недоступны: {e}")
    cities = [city] + ([back] if back else [])
    cutoff = datetime.now(timezone.utc) - timedelta(hours=POST_MAX_AGE_H)
    sent_posts = 0
    for ch in CHANNELS:
        try:
            for p in fetch_channel(ch):
                if sent_posts >= MAX_PER_SCAN:
                    break
                if p["date"] and p["date"] < cutoff:
                    continue
                if is_deal_post(p["text"], cities):
                    out.append((f"tg:{p['id']}", format_post(p, cities)))
                    sent_posts += 1
        except Exception as e:
            logger.warning(f"fly: канал {ch} недоступен: {e}")
    return out


async def scan_user(bot, rc, uid, cfg):
    found = await asyncio.to_thread(collect, cfg)
    sent = 0
    for key, text in found:
        if _seen(rc, uid, key):
            continue
        try:
            await bot.send_message(chat_id=uid, text=text, disable_web_page_preview=True)
            sent += 1
        except Exception as e:
            logger.error(f"fly: отправка не удалась: {e}")
    return sent


def make_job(get_rc, allowed_users):
    async def job(context):
        rc = get_rc()
        for uid in allowed_users:
            try:
                cfg = get_cfg(rc, uid)
                if cfg.get("on"):
                    await scan_user(context.bot, rc, uid, cfg)
            except Exception as e:
                logger.error(f"fly: проход для {uid} упал: {e}", exc_info=True)
    return job


# ── Меню и команды ───────────────────────────────────────────────────────────

def menu_text(cfg):
    city = cfg.get("city") or DEFAULT_CITY
    back = cfg.get("back")
    return ("✈️ Дешевые билеты и акции\n"
            f"Сканер: {'включен' if cfg.get('on') else 'выключен'}\n"
            f"Город вылета: {city_name(city)}\n"
            f"Обратный путь: {city_name(back) + ' → ' + city_name(city) if back else 'не задан'}\n\n"
            "Сменить город: /fly_city Астана\n"
            "Обратный билет: /fly_back Стамбул")


def menu_kb(cfg):
    rows = [[InlineKeyboardButton("Выключить" if cfg.get("on") else "Включить",
                                  callback_data="fly:toggle")]]
    if cfg.get("back"):
        rows.append([InlineKeyboardButton("Убрать обратный путь", callback_data="fly:noback")])
    return InlineKeyboardMarkup(rows)


def make_handlers(get_rc, allowed_users):
    async def _menu(update, context, note=""):
        cfg = get_cfg(get_rc(), update.effective_user.id)
        text = (note + "\n\n" if note else "") + menu_text(cfg)
        await update.message.reply_text(text, reply_markup=menu_kb(cfg))

    async def cmd_fly(update, context):
        if update.effective_user.id not in allowed_users:
            return
        try:
            await _menu(update, context)
        except Exception as e:
            logger.error(f"fly: меню упало: {e}", exc_info=True)
            await update.message.reply_text("Сканер билетов сейчас недоступен, попробуй позже.")

    async def _set_city(update, context, field):
        if update.effective_user.id not in allowed_users:
            return
        rc, uid = get_rc(), update.effective_user.id
        arg = " ".join(context.args or []).strip()
        example = "Астана" if field == "city" else "Стамбул"
        if not arg:
            await update.message.reply_text(f"Напиши город после команды, например: /fly_{field} {example}")
            return
        try:
            code = await asyncio.to_thread(resolve_city, arg)
        except Exception as e:
            logger.error(f"fly: справочник городов: {e}")
            code = None
        if not code:
            await update.message.reply_text(f"Не нашел город «{arg}». Напиши иначе или кодом аэропорта (ALA).")
            return
        cfg = get_cfg(rc, uid)
        if field == "back" and code == (cfg.get("city") or DEFAULT_CITY):
            await update.message.reply_text("Это и есть город вылета. Обратный путь задается из того города, куда улетел.")
            return
        cfg[field] = code
        save_cfg(rc, uid, cfg)
        note = (f"Город вылета: {city_name(code)}." if field == "city"
                else f"Ищу и обратно: {city_name(code)} → {city_name(cfg.get('city') or DEFAULT_CITY)}.")
        await _menu(update, context, note)

    async def cmd_fly_city(update, context):
        await _set_city(update, context, "city")

    async def cmd_fly_back(update, context):
        await _set_city(update, context, "back")

    async def on_button(update, context):
        q = update.callback_query
        uid = q.from_user.id
        if uid not in allowed_users:
            await q.answer()
            return
        rc = get_rc()
        cfg = get_cfg(rc, uid)
        if q.data == "fly:toggle":
            cfg["on"] = not cfg.get("on")
        elif q.data == "fly:noback":
            cfg["back"] = None
        save_cfg(rc, uid, cfg)
        await q.answer("Включен, ищу" if q.data == "fly:toggle" and cfg["on"] else "Готово")
        try:
            await q.edit_message_text(menu_text(cfg), reply_markup=menu_kb(cfg))
        except Exception:
            pass
        if q.data == "fly:toggle" and cfg["on"]:
            try:
                n = await scan_user(context.bot, rc, uid, cfg)
                if n == 0:
                    await context.bot.send_message(
                        chat_id=uid, text="Сейчас дешевого нет. Проверяю каждые 30 минут, найду — пришлю.")
            except Exception as e:
                logger.error(f"fly: первый проход упал: {e}", exc_info=True)

    return cmd_fly, cmd_fly_city, cmd_fly_back, on_button
