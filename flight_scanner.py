"""Сканер дешевых билетов и акций (команда /fly).

Отдельный модуль: в bot.py только регистрация команд и фоновой задачи.
Любая ошибка сканера ловится здесь и пишется в лог, бот не падает.

Источники:
- Travelpayouts get_latest_prices (ключ TRAVELPAYOUTS_TOKEN): дешевые билеты из города
  и обратно домой. «Дешево» = цена не выше 80% медианы того же маршрута.
- Публичные ленты каналов t.me/s/<канал> (без входа): сводки чартеров с 🔥 и посты-акции
  (акция, распродажа, скидка, sale, промокод, «от N тенге») с упоминанием города.

Фильтр направлений (/fly_to Дананг, Фукуок): если задан, приходят только эти направления.
Дедуп: каждая находка (рейс API, строка чартера «маршрут+дата+цена», пост-акция) приходит
один раз за 14 дней; канал чартеров перепубликует те же цены новыми постами, поэтому ключ
строится по строке, а не по номеру поста.

Настройки в Redis: fly:cfg:<user_id> = {"on", "city", "back", "to"}; виденное fly:seen:<user_id>:<хеш>.
Сканер по умолчанию выключен (Boris 08.12.2026: «по умолчанию оставь выкл»).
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
MAX_PER_SCAN = 5          # потолок находок одного вида за проход, чтобы не спамить
MAX_TARGETS = 5           # потолок направлений в фильтре
POST_MAX_AGE_H = 48       # посты каналов старше двух суток не шлются
SEEN_TTL = 14 * 24 * 3600
SCAN_INTERVAL = 1800      # раз в 30 минут

DEAL_RE = re.compile(
    r"🔥|акци|распродаж|скидк|\bsale\b|промокод|ошибка тарифа|"
    r"от\s+\d[\d\s]*\s*(тенге|тг|₸)", re.I)
KAZAKH_LETTERS = set("әғқңөұүһі")
MONTHS = ["янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]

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


def _esc(t):
    return html.escape(t or "", quote=False)


def _money(v):
    return f"{int(round(v)):,}".replace(",", " ") + " ₸"


def _day(dd_mm):
    """'09.12' -> '9 дек'."""
    d, m = dd_mm.split(".")
    return f"{int(d)} {MONTHS[int(m) - 1]}"


# ── Настройки ────────────────────────────────────────────────────────────────

def get_cfg(rc, uid):
    cfg = {"on": False, "city": DEFAULT_CITY, "back": None, "to": []}
    if rc:
        raw = rc.get(f"fly:cfg:{uid}")
        if raw:
            try:
                cfg.update(json.loads(raw))
            except Exception:
                pass
    cfg["to"] = cfg.get("to") or []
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


def format_deal(d):
    """Находка цены: строка маршрута жирным, ниже цена и дата отдельными строками."""
    o, t = d["origin"], d["destination"]
    y, m, day = d["depart_date"][:10].split("-")
    link = f"https://www.aviasales.kz/search/{o}{day}{m}{t}1"
    changes = "прямой" if not d.get("number_of_changes") else f"пересадок: {d['number_of_changes']}"
    return (f"🔥 <b>{_esc(city_name(o))} → {_esc(city_name(t))}</b>\n"
            f"▫️ <b>{_money(d['value'])}</b>  вместо <s>{_money(d['median'])}</s>  (−{d['off']}%)\n"
            f"▫️ {int(day)} {MONTHS[int(m) - 1]} · {changes}\n"
            f"👉 <a href=\"{link}\">Купить на Aviasales</a>")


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


ROUTE_RE = re.compile(r"^\((.+->.+)\)$")
PRICE_RE = re.compile(r"(\d\d\.\d\d)(?:\s*-\s*(\d\d\.\d\d))?\s*[-=]\s*(\d[\d ]*\d)")


def _route_ok(name, cities, targets):
    """Маршрут касается своего города; при фильтре направлений — еще и одного из них."""
    if not any(_mentions(name, c) for c in cities):
        return False
    return not targets or any(_mentions(name, t) for t in targets)


def charter_routes(text, cities, targets=()):
    """Сводка чартера -> [(маршрут, [(даты, цена)])]: только рейсы своего города с 🔥."""
    routes, cur = [], None
    for line in text.splitlines():
        line = line.strip()
        m = ROUTE_RE.match(line)
        if m:
            name = " → ".join(x.strip() for x in m.group(1).split("->"))
            cur = (name, []) if _route_ok(name, cities, targets) else None
            if cur:
                routes.append(cur)
            continue
        if cur and "🔥" in line:
            pm = PRICE_RE.search(line)
            if pm:
                dates = _day(pm.group(1)) + (f" – {_day(pm.group(2))}" if pm.group(2) else "")
                cur[1].append((dates, int(pm.group(3).replace(" ", ""))))
    return [(n, ps) for n, ps in routes if ps]


def is_promo_post(text, cities, targets=()):
    """Пост-акция без сводки чартеров: признак скидки и упоминание города (и направления)."""
    if not text or "🔥" in text or not DEAL_RE.search(text):
        return False
    if sum(ch in KAZAKH_LETTERS for ch in text.lower()) > 5:
        return False  # казахский дубль русского поста
    if not any(_mentions(text, c) for c in cities):
        return False
    return not targets or any(_mentions(text, t) for t in targets)


def format_charter(name, prices, src_url, src_name):
    rows = "\n".join(f"▫️ {d} — <b>{_money(v)}</b>" for d, v in prices[:4])
    return f"🔥 <b>{_esc(name)}</b>\n{rows}\n👉 <a href=\"{src_url}\">{_esc(src_name)}</a>"


def format_promo(p):
    lines = [l.strip() for l in p["text"].splitlines() if l.strip()]
    title = lines[0] if lines else ""
    body = " ".join(lines[1:3])
    if len(body) > 180:
        body = body[:180].rsplit(" ", 1)[0] + "…"
    src = f"👉 <a href=\"{p['url']}\">@{_esc(p['id'].split('/')[0])}</a>"
    return f"📣 <b>{_esc(title)}</b>\n{_esc(body)}\n{src}" if body else f"📣 <b>{_esc(title)}</b>\n{src}"


# ── Проход сканера ───────────────────────────────────────────────────────────

def collect(cfg):
    """Все находки до дедупа: [{keys, section, html|charter}]. Ошибки источников не роняют проход."""
    city, back, targets = cfg.get("city") or DEFAULT_CITY, cfg.get("back"), cfg.get("to") or []
    out = []

    def add_deals(deals, section):
        for d in deals[:MAX_PER_SCAN]:
            # без цены в ключе: колебание на 100 ₸ по тому же рейсу не шлется повторно
            out.append({"keys": [f"tp:{d['origin']}{d['destination']}{d['depart_date'][:10]}"],
                        "section": section, "html": format_deal(d)})
    try:
        if targets:
            deals = []
            for t in targets:
                deals += find_cheap(city, t)
            deals.sort(key=lambda d: -d["off"])
            add_deals(deals, "out")
        else:
            add_deals(find_cheap(city), "out")
    except Exception as e:
        logger.warning(f"fly: цены недоступны: {e}")
    if back:
        try:
            add_deals(find_cheap(back, city), "back")
        except Exception as e:
            logger.warning(f"fly: цены обратно недоступны: {e}")

    cities = [city] + ([back] if back else [])
    cutoff = datetime.now(timezone.utc) - timedelta(hours=POST_MAX_AGE_H)
    for ch in CHANNELS:
        try:
            for p in fetch_channel(ch):
                if p["date"] and p["date"] < cutoff:
                    continue
                if "🔥" in p["text"]:
                    for name, prices in charter_routes(p["text"], cities, targets):
                        out.append({"section": "post", "charter": (name, prices, p["url"], f"@{ch}"),
                                    "keys": [f"ch:{name}:{d}:{v}" for d, v in prices]})
                elif is_promo_post(p["text"], cities, targets):
                    out.append({"keys": [f"tg:{p['id']}"], "section": "post", "html": format_promo(p)})
        except Exception as e:
            logger.warning(f"fly: канал {ch} недоступен: {e}")
    return out


def dedup(items, rc, uid):
    """Оставляет только новое. Для чартера — только новые строки маршрута (дата+цена);
    тот же рейс по той же цене из следующего поста канала второй раз не приходит."""
    fresh, charters = [], {}
    for it in items:
        if "charter" in it:
            name, prices, url, src = it["charter"]
            new = [(d, v) for (d, v), k in zip(prices, it["keys"]) if not _seen(rc, uid, k)]
            if new:
                # один маршрут из нескольких постов склеивается в один блок
                acc = charters.setdefault(name, {"prices": [], "url": url, "src": src})
                acc["prices"] += [x for x in new if x not in acc["prices"]]
        elif not _seen(rc, uid, it["keys"][0]):
            fresh.append(it)
    posts = [{"section": "post", "html": format_charter(n, a["prices"], a["url"], a["src"])}
             for n, a in charters.items()][:MAX_PER_SCAN]
    promos = [i for i in fresh if i["section"] == "post"][:MAX_PER_SCAN]
    return [i for i in fresh if i["section"] != "post"] + posts + promos


def build_digest(items, cfg):
    """Одна сводка: разделы с заголовками и разделителем, пустая строка между находками.
    Длинная сводка режется по находкам под лимит Telegram 4096."""
    city = cfg.get("city") or DEFAULT_CITY
    titles = {"out": f"✈️ <b>ДЕШЕВО ИЗ {_esc(city_name(city, 'ro')).upper()}</b>",
              "back": f"↩️ <b>ОБРАТНО В {_esc(city_name(city)).upper()}</b>",
              "post": "📣 <b>ГОРЯЩИЕ ЧАРТЕРЫ И АКЦИИ</b>"}
    line = "━━━━━━━━━━━━━━"
    blocks = []
    for sec in ("out", "back", "post"):
        sec_items = [i["html"] for i in items if i["section"] == sec]
        if sec_items:
            blocks.append([f"{titles[sec]}\n{line}"] + sec_items)
    messages, cur = [], ""
    for block in blocks:
        for n, piece in enumerate(block):
            sep = "" if not cur else ("\n\n\n" if n == 0 else "\n\n")
            if len(cur) + len(sep) + len(piece) > 3900:
                messages.append(cur)
                cur, sep = (block[0] + "\n\n" if n else ""), ""
            cur += sep + piece
    if cur:
        messages.append(cur)
    return messages


async def scan_user(bot, rc, uid, cfg):
    found = await asyncio.to_thread(collect, cfg)
    fresh = dedup(found, rc, uid)
    if not fresh:
        return 0
    for text in build_digest(fresh, cfg):
        try:
            await bot.send_message(chat_id=uid, text=text, parse_mode="HTML",
                                   disable_web_page_preview=True)
        except Exception as e:
            logger.error(f"fly: отправка не удалась: {e}")
    return len(fresh)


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
    back, targets = cfg.get("back"), cfg.get("to") or []
    to = ", ".join(city_name(t) for t in targets) if targets else "все"
    return ("✈️ <b>Дешевые билеты и акции</b>\n\n"
            f"Сканер: <b>{'🟢 включен' if cfg.get('on') else '🔴 выключен'}</b>\n"
            f"Город вылета: <b>{_esc(city_name(city))}</b>\n"
            f"Направления: <b>{_esc(to)}</b>\n"
            f"Обратный путь: <b>{_esc(city_name(back) + ' → ' + city_name(city)) if back else 'не задан'}</b>\n\n"
            "Только свои направления: /fly_to Дананг, Фукуок\n"
            "Сменить город: /fly_city Астана\n"
            "Обратный билет: /fly_back Стамбул")


def menu_kb(cfg):
    rows = [[InlineKeyboardButton("Выключить" if cfg.get("on") else "Включить",
                                  callback_data="fly:toggle")]]
    if cfg.get("to"):
        rows.append([InlineKeyboardButton("Все направления", callback_data="fly:noto")])
    if cfg.get("back"):
        rows.append([InlineKeyboardButton("Убрать обратный путь", callback_data="fly:noback")])
    return InlineKeyboardMarkup(rows)


def make_handlers(get_rc, allowed_users):
    async def _menu(update, context, note=""):
        cfg = get_cfg(get_rc(), update.effective_user.id)
        text = (_esc(note) + "\n\n" if note else "") + menu_text(cfg)
        await update.message.reply_text(text, reply_markup=menu_kb(cfg), parse_mode="HTML")

    async def cmd_fly(update, context):
        if update.effective_user.id not in allowed_users:
            return
        try:
            await _menu(update, context)
        except Exception as e:
            logger.error(f"fly: меню упало: {e}", exc_info=True)
            await update.message.reply_text("Сканер билетов сейчас недоступен, попробуй позже.")

    async def _resolve(arg):
        try:
            return await asyncio.to_thread(resolve_city, arg)
        except Exception as e:
            logger.error(f"fly: справочник городов: {e}")
            return None

    async def _set_city(update, context, field):
        if update.effective_user.id not in allowed_users:
            return
        rc, uid = get_rc(), update.effective_user.id
        arg = " ".join(context.args or []).strip()
        example = "Астана" if field == "city" else "Стамбул"
        if not arg:
            await update.message.reply_text(f"Напиши город после команды, например: /fly_{field} {example}")
            return
        code = await _resolve(arg)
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

    async def cmd_fly_to(update, context):
        if update.effective_user.id not in allowed_users:
            return
        rc, uid = get_rc(), update.effective_user.id
        arg = " ".join(context.args or []).strip()
        if not arg:
            await update.message.reply_text("Напиши направления через запятую, например: /fly_to Дананг, Фукуок")
            return
        codes, missed = [], []
        for part in [x.strip() for x in arg.split(",") if x.strip()][:MAX_TARGETS]:
            code = await _resolve(part)
            if not code:
                missed.append(part)
            elif code not in codes:
                codes.append(code)
        if not codes:
            await update.message.reply_text(f"Не нашел: {', '.join(missed)}. Напиши иначе или кодом аэропорта (DAD).")
            return
        cfg = get_cfg(rc, uid)
        cfg["to"] = codes
        save_cfg(rc, uid, cfg)
        note = f"Теперь только: {', '.join(city_name(c) for c in codes)}."
        if missed:
            note += f" Не нашел: {', '.join(missed)}."
        await _menu(update, context, note)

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
        elif q.data == "fly:noto":
            cfg["to"] = []
        save_cfg(rc, uid, cfg)
        await q.answer("Включен, ищу" if q.data == "fly:toggle" and cfg["on"] else "Готово")
        try:
            await q.edit_message_text(menu_text(cfg), reply_markup=menu_kb(cfg), parse_mode="HTML")
        except Exception:
            pass
        if q.data == "fly:toggle" and cfg["on"]:
            try:
                n = await scan_user(context.bot, rc, uid, cfg)
                if n == 0:
                    await context.bot.send_message(
                        chat_id=uid, text="Сейчас нового дешевого нет. Проверяю каждые 30 минут, найду — пришлю.")
            except Exception as e:
                logger.error(f"fly: первый проход упал: {e}", exc_info=True)

    return cmd_fly, cmd_fly_city, cmd_fly_back, cmd_fly_to, on_button
