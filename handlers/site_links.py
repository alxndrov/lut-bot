"""Кнопки с сайта malimabi.com → сразу нужный экран в боте (Даня, 06.12.2026).

На сайте человек ничего не вводит: «Купить» ведёт в t.me/<бот>?start=site_…,
человек жмёт «Старт», ставит галочки согласия (handlers/start.py) и попадает
не в каталог, а прямо туда, где платят:

    site_buy_shot / _cut / _pack / _vip — экран оплаты этого тарифа курса;
    site_buy_lut                         — карточка лута с кнопками оплаты;
    site_free                            — бесплатный PDF «Настройки Blackmagic Camera».

    site_p<id>                           — карточка товара <id> (ссылка с сайта);
    p<id>_ig / p<id>_tg                  — та же карточка из директа и Telegram.

Ссылки на любой товар выдаёт кнопка «🔗 Ссылка на товар» в его карточке в
админке (Миша, 11.12.2026) — больше не нужно просить их у Дани.

Любая другая ссылка site_… — экран курса со всеми тарифами. Payload всё равно
сохраняется как источник (users.ref), так что видно, кто пришёл с сайта.

Счётчик сайта: страница шлёт события на POST /site-event (зашёл, дошёл до цен,
дочитал, нажал кнопку бота) с номером визита — случайным, живёт до закрытия
вкладки, без cookie и IP. К ссылке на бота страница добавляет _v<номер>
(site_buy_pack_vab12cd34) — так визит связывается с тем, кто нажал «Старт» и
оплатил. /site в админ-боте — воронка по источникам и дням.
"""
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiohttp import web

import config
import database as db
from services import course as svc
from services.sellers import seller_line

logger = logging.getLogger(__name__)
admin_router = Router()   # админ-бот: /site — сколько пришло с сайта

PREFIX = "site_"
COURSE_TARIFFS = {"site_buy_shot": "shooting", "site_buy_cut": "editing",
                  "site_buy_pack": "bundle", "site_buy_vip": "vip"}
LUT_LINK = "site_buy_lut"
LUT_PRODUCT_ID = int(os.getenv("SITE_LUT_PRODUCT_ID", "6"))
FREE_LINK = "site_free"
FREE_FILE_KEY = "00_nastroyki_blackmagic"     # services/course_files.LESSON_FILES

# site_p6 — с сайта; p6_ig / p6_tg — из директа и канала (хвост — откуда)
PRODUCT_LINK = re.compile(r"^(?:site_)?p(\d{1,7})(?:_[a-z0-9]{1,16})?$")
LINK_PLACES = [("🌐 Для сайта", "site_p{}"), ("📸 Для Instagram (директ, автоворонки)", "p{}_ig"),
               ("✈️ Для Telegram (канал, рассылки)", "p{}_tg")]

_VISIT_TAIL = re.compile(r"^(site_[a-z0-9_]+?)_v([A-Za-z0-9]{8})$")


def is_link(payload: str | None) -> bool:
    """Ссылка, по которой считаем переходы: кнопки сайта и ссылки на товары."""
    return bool(payload) and (payload.startswith(PREFIX) or bool(PRODUCT_LINK.match(payload)))


def product_links(bot_username: str, product_id: int) -> list[tuple[str, str]]:
    return [(label, f"https://t.me/{bot_username}?start={tpl.format(product_id)}")
            for label, tpl in LINK_PLACES]


def split_visit(payload: str) -> tuple[str, str | None]:
    """site_buy_pack_vab12cd34 → ("site_buy_pack", "ab12cd34"); без хвоста — как есть."""
    m = _VISIT_TAIL.match(payload)
    return (m.group(1), m.group(2)) if m else (payload, None)


async def open_link(message: Message, user_id: int, payload: str | None,
                    state=None) -> bool:
    """Ссылка с сайта или на товар (согласие уже есть). False — не такая ссылка."""
    if not is_link(payload):
        return False
    logger.info(f"site: {payload} у {user_id}")
    await db.mark_site_opened(user_id, payload)
    product_link = PRODUCT_LINK.match(payload)
    if product_link:
        await _product(message, user_id, int(product_link.group(1)), state)
    elif payload in COURSE_TARIFFS:
        await _course_tariff(message, user_id, COURSE_TARIFFS[payload])
    elif payload == LUT_LINK:
        await _product(message, user_id, LUT_PRODUCT_ID, state)
    elif payload == FREE_LINK:
        await _free_pdf(message, user_id)
    else:
        await _course(message, user_id)
    return True


async def _course(message: Message, user_id: int) -> None:
    from handlers.course import send_course
    await send_course(message, user_id)


async def _course_tariff(message: Message, user_id: int, slug: str) -> None:
    product = await db.get_course_product()
    options = await db.get_course_options(product["id"]) if product else []
    option = next((o for o in options if o["slug"] == slug), None)
    if not option or not (product.get("active") or user_id in config.ADMIN_IDS):
        await _course(message, user_id)
        return
    owned = await db.get_user_course_sections(user_id)
    paid = await db.get_user_course_paid(user_id)
    has_call = bool(await db.get_user_course_call(user_id))
    bundle = svc.bundle_option(options)
    price = svc.price_for_user(option, paid, bundle)
    if not price or option["id"] not in {o["id"] for o in svc.available_options(options, owned, has_call)}:
        # уже куплено (или есть больше) — показываем, что у него есть и что можно докупить
        await message.answer("Этот тариф у тебя уже есть 🤍")
        await _course(message, user_id)
        return

    await db.record_course_view(user_id, "site")
    full = svc.price_for(option)
    old = f"<s>{svc.rub(option['price_full'])}</s> " if option["price_full"] > full else ""
    topup = " (доплата за то, что уже куплено)" if price < full else ""
    lines = [f"<b>{option['title']}</b>", "", f"{old}<b>{svc.rub(price)}</b>{topup}"]
    schedule = svc.price_schedule_text()
    if schedule:
        lines.append(schedule)
    reviews_left = max(0, config.BUNDLE_REVIEW_LIMIT - await db.count_bundle_reviews())
    if option.get("review_bonus") and reviews_left and not owned:
        lines += ["", f"🎁 Первым {config.BUNDLE_REVIEW_LIMIT} покупателям пакета "
                      f"{config.COURSE_REVIEWER} запишет видеоразбор твоего ролика. "
                      f"Свободно мест: <b>{reviews_left} из {config.BUNDLE_REVIEW_LIMIT}</b>."]
    lines += ["", seller_line("course")]
    if config.COURSE_OFFER_URL:
        lines.append(f'Оплачивая, ты принимаешь <a href="{config.COURSE_OFFER_URL}">оферту</a>.')

    from handlers.pay_router import payment_method_keyboard
    rows = payment_method_keyboard(f"c_{user_id}_{option['id']}", price, option["title"],
                                   "c").inline_keyboard
    rows += [[InlineKeyboardButton(text="📖 Все тарифы", callback_data="course:show")],
             [InlineKeyboardButton(text="🔄 Я оплатил", callback_data="course:check")]]
    await message.answer("\n".join(lines), parse_mode="HTML", disable_web_page_preview=True,
                         reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


async def _product(message: Message, user_id: int, product_id: int, state=None) -> None:
    """Карточка товара, как в каталоге; скрытый или удалённый — каталог."""
    product = await db.get_product(product_id)
    if not product or not (product.get("active") or user_id in config.ADMIN_IDS):
        from handlers.start import show_catalog
        await show_catalog(message, user_id=user_id)
        return
    if product.get("is_course"):
        await _course(message, user_id)
        return
    from handlers.catalog import send_product_card
    await send_product_card(message, state, product, user_id)


async def _free_pdf(message: Message, user_id: int) -> None:
    from services import course_files
    file = (await course_files.all_files()).get(FREE_FILE_KEY) or {}
    more = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🎬 Интенсив: съёмка и монтаж", callback_data="course:show")]])
    if not file.get("file_id"):
        logger.warning(f"site: PDF {FREE_FILE_KEY} не загружен — {user_id} остался без него")
        await message.answer("PDF скоро будет здесь — пришлём, как только загрузим 🤍",
                             reply_markup=more)
        return
    await message.answer_document(
        file["file_id"],
        caption="📄 <b>Настройки Blackmagic Camera</b>\n\nДержи PDF 🤍 "
                "Съёмка и монтаж целиком — в интенсиве 👇",
        parse_mode="HTML", reply_markup=more)


# ── Счётчик сайта: POST /site-event ───────────────────────────────────────────

EVENTS = {"view", "prices", "scroll", "click"}
_VID = re.compile(r"^[A-Za-z0-9]{8}$")
_DETAIL = re.compile(r"^[a-z0-9_]{1,24}$")
ORIGINS = {"https://malimabi.com", "https://www.malimabi.com"}
MAX_BODY = 2048
RATE_PER_MIN = 120                       # событий в минуту с одного адреса — дальше молча не пишем
_rate: dict[str, tuple[float, int]] = {}


def _cors(request: web.Request) -> dict:
    origin = request.headers.get("Origin", "")
    return {"Access-Control-Allow-Origin": origin if origin in ORIGINS else "https://malimabi.com",
            "Access-Control-Allow-Methods": "POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type", "Vary": "Origin"}


def _limited(ip: str) -> bool:
    now = time.monotonic()
    if len(_rate) > 5000:
        _rate.clear()
    start, n = _rate.get(ip, (now, 0))
    if now - start > 60:
        start, n = now, 0
    _rate[ip] = (start, n + 1)
    return n >= RATE_PER_MIN


def _text(v, n: int = 100) -> str | None:
    s = str(v).strip()[:n] if v is not None else ""
    return s or None


def _ref_host(ref) -> str | None:
    """Откуда пришли — только домен, без пути и параметров."""
    s = _text(ref, 300)
    if not s:
        return None
    host = (urlparse(s if "//" in s else "//" + s).hostname or "").lower()
    host = re.sub(r"^(www|m|l|lm)\.", "", host)
    return host[:80] or None


def parse_event(raw: bytes) -> dict | None:
    """Тело события → поля для site_events; None — мусор."""
    try:
        d = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(d, dict):
        return None
    vid, event = str(d.get("v") or ""), str(d.get("e") or "")
    if not _VID.match(vid) or event not in EVENTS:
        return None
    detail = _text(d.get("x"), 24)
    if detail and not _DETAIL.match(detail):
        detail = None
    utm = [(_text(p) if p else None) for p in str(d.get("utm") or "").split("|")[:4]]
    try:
        width = max(0, min(int(d.get("w") or 0), 10000)) or None
    except (TypeError, ValueError):
        width = None
    return {"vid": vid, "event": event, "detail": detail, "ref": _ref_host(d.get("ref")),
            "utm": utm, "width": width}


async def site_event(request: web.Request) -> web.Response:
    headers = _cors(request)
    if request.method == "OPTIONS":
        return web.Response(status=204, headers=headers)
    if (request.content_length or 0) > MAX_BODY:
        return web.Response(status=413, headers=headers)
    raw = await request.content.read(MAX_BODY + 1)
    origin = request.headers.get("Origin")
    ip = request.headers.get("X-Forwarded-For", request.remote or "").split(",")[0].strip()
    ev = parse_event(raw) if len(raw) <= MAX_BODY else None
    # Чужой сайт или поток событий — отвечаем как обычно, но не пишем
    if ev and (not origin or origin in ORIGINS) and not _limited(ip):
        await db.record_site_event(ev["vid"], ev["event"], ev["detail"], ev["ref"], ev["utm"], ev["width"])
    return web.Response(status=204, headers=headers)


def setup_web(app: web.Application) -> None:
    app.router.add_route("POST", "/site-event", site_event)
    app.router.add_route("OPTIONS", "/site-event", site_event)


# ── /site в админ-боте ─────────────────────────────────────────────────────────

LINK_NAMES = {"site_buy_shot": "Shot on iPhone", "site_buy_cut": "Cut by MALIMABI",
              "site_buy_pack": "Пакет", "site_buy_vip": "VIP", "site_buy_lut": "Лут",
              "site_free": "PDF бесплатно"}
MSK = timezone(timedelta(hours=3))
SOURCE_NAMES = {"instagram.com": "Instagram", "t.me": "Telegram", "telegram.org": "Telegram",
                "youtube.com": "YouTube", "youtu.be": "YouTube", "tiktok.com": "TikTok",
                "vk.com": "VK", "google.com": "Google", "yandex.ru": "Яндекс", "ya.ru": "Яндекс",
                "dzen.ru": "Дзен", "pinterest.com": "Pinterest", "threads.net": "Threads"}
# utm_source=instagram / ig / tg … — те же названия, что у доменов
UTM_NAMES = {d.split(".")[0]: n for d, n in SOURCE_NAMES.items()} | {
    "ig": "Instagram", "insta": "Instagram", "tg": "Telegram", "telegram": "Telegram",
    "yt": "YouTube", "ya": "Яндекс", "yandex": "Яндекс"}


def source_of(visit: dict) -> str:
    """utm_source, если есть; иначе сайт, с которого пришли; иначе «прямой заход»."""
    utm = (visit.get("utm_source") or "").strip().lower()
    if utm:
        return UTM_NAMES.get(utm) or SOURCE_NAMES.get(utm) or utm
    host = visit.get("ref") or ""
    if not host or host.endswith("malimabi.com"):
        return "прямой заход"
    for domain, name in SOURCE_NAMES.items():
        if host == domain or host.endswith("." + domain) or host.startswith(domain.split(".")[0] + "."):
            return name
    return host


def _msk_day(at: str) -> str:
    d = datetime.strptime(at[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).astimezone(MSK)
    return d.strftime("%d.%m")


def _row(c: dict) -> str:
    s = f"{c['view']} → {c['prices']} → {c['click']} → {c['start']} → {c['paid']}"
    return s + (f" · {svc.rub(c['amount'])}" if c["amount"] else "")


def _new() -> dict:
    return {"view": 0, "prices": 0, "click": 0, "start": 0, "paid": 0, "amount": 0, "deep": 0}


def site_stats(visits: list[dict], starts: dict[str, dict]) -> dict:
    total, by_src, by_day, buttons = _new(), {}, {}, {}
    for v in visits:
        st = starts.get(v["vid"])
        add = {"view": 1, "prices": int(bool(v["prices"])), "click": int(bool(v["click"])),
               "start": int(st is not None), "paid": int(bool(st and st["paid"])),
               "amount": (st or {}).get("amount") or 0, "deep": int(bool(v["deep"]))}
        for bucket in (total, by_src.setdefault(source_of(v), _new()),
                       by_day.setdefault(_msk_day(v["at"]), _new())):
            for k, n in add.items():
                bucket[k] += n
        for b in set(filter(None, (v.get("clicks") or "").split(","))):
            buttons[b] = buttons.get(b, 0) + 1
    return {"total": total, "by_src": by_src, "by_day": by_day, "buttons": buttons}


PLACE_NAMES = {"ig": "Instagram", "tg": "Telegram"}


async def link_names(links) -> dict[str, str]:
    """Подписи ссылок для отчёта: кнопки сайта и «<товар> · сайт / Instagram / …»."""
    names = dict(LINK_NAMES)
    for link in set(links):
        m = PRODUCT_LINK.match(link or "")
        if not m or link in names:
            continue
        product = await db.get_product(int(m.group(1)))
        tail = link.rsplit("_", 1)[1] if "_" in link and not link.startswith(PREFIX) else ""
        place = "сайт" if link.startswith(PREFIX) else PLACE_NAMES.get(tail, tail or "ссылка")
        names[link] = f"{product['name'] if product else 'товар ' + m.group(1)} · {place}"
    return names


def visits_report(stats: dict, days: int | None, names: dict | None = None) -> str:
    t = stats["total"]
    period = "сегодня" if days == 1 else f"за {days} дн." if days else "за всё время"
    if not t["view"]:
        return (f"🌐 <b>Сайт malimabi.com</b> {period}\n\nСчётчик пока не прислал ни одного визита "
                "(его включают на сайте).")
    pct = lambda n: f" ({round(100 * n / t['view'])}%)" if t["view"] else ""
    lines = [f"🌐 <b>Сайт malimabi.com</b> {period}", "",
             f"Зашли <b>{t['view']}</b> → до цен {t['prices']}{pct(t['prices'])} → "
             f"нажали «Купить» {t['click']}{pct(t['click'])} → «Старт» в боте {t['start']} → "
             f"оплатили <b>{t['paid']}</b>" + (f" · {svc.rub(t['amount'])}" if t["amount"] else ""),
             f"Дочитали страницу до конца: {t['deep']}{pct(t['deep'])}"]
    lines += ["", "<b>Откуда</b> (зашли → цены → «Купить» → «Старт» → оплатили):"]
    for src, c in sorted(stats["by_src"].items(), key=lambda kv: -kv[1]["view"])[:10]:
        lines.append(f"• {src}: {_row(c)}")
    lines += ["", "<b>По дням</b>:"]
    for day, c in sorted(stats["by_day"].items(), key=lambda kv: kv[0][3:] + kv[0][:2])[-14:]:
        lines.append(f"• {day}: {_row(c)}")
    if stats["buttons"]:
        names = {k.removeprefix(PREFIX): n for k, n in (names or LINK_NAMES).items()}
        lines += ["", "<b>Какие кнопки жали</b> (визитов): " + " · ".join(
            f"{names.get(b, b)} {n}" for b, n in sorted(stats["buttons"].items(), key=lambda kv: -kv[1]))]
    return "\n".join(lines)


def site_report(rows: list[dict], names: dict | None = None) -> str:
    if not rows:
        return ("🤖 <b>Переходы в бота по кнопкам</b>\n\nПока никого. Считаем тех, кто нажал "
                "«Купить» на malimabi.com или ссылку на товар и потом «Старт» в боте.")
    lines = ["🤖 <b>Переходы в бота по кнопкам</b> (кнопка на сайте или ссылка на товар → "
             "«Старт» в боте)", ""]
    names = names or LINK_NAMES
    total = {"people": 0, "opened": 0, "paid": 0, "amount": 0}
    for r in rows:
        name = names.get(r["link"], r["link"])
        again = f", нажатий {r['clicks']}" if r["clicks"] > r["people"] else ""
        paid = ("" if r["link"] == FREE_LINK and not r["paid"] else
                f" → оплатили <b>{r['paid']}</b>" + (f" ({svc.rub(r['amount'])})" if r["amount"] else ""))
        lines.append(f"• <b>{name}</b>: пришли {r['people']}{again} → дошли до оплаты "
                     f"{r['opened']}{paid}")
        for k in total:
            total[k] += r[k] or 0
    since = min(r["since"] for r in rows)[:10]
    lines += ["", f"Всего: {total['people']} → {total['opened']} → оплатили {total['paid']}"
                  + (f" на {svc.rub(total['amount'])}" if total["amount"] else ""),
              f"<i>С {since[8:10]}.{since[5:7]}, за всё время. «Дошли до оплаты» — согласились с "
              "документами и увидели экран, куда вела кнопка (у PDF — получили файл). «Оплатили» — "
              "курс (любой тариф) или товар по ссылке после перехода.</i>"]
    return "\n".join(lines)


PERIODS = [(1, "Сегодня"), (7, "7 дней"), (30, "30 дней"), (None, "Всё время")]


def _days(arg: str) -> int | None:
    arg = (arg or "").strip().lower()
    if arg in ("all", "всё", "все"):
        return None
    return int(arg) if arg.isdigit() and 0 < int(arg) <= 3650 else 7


async def stats_screen(days: int | None) -> tuple[str, InlineKeyboardMarkup]:
    """Статистика сайта и переходов в бота одним сообщением + кнопки периода.
    «Сегодня» — с полуночи по Москве, остальное — последние N суток."""
    now = datetime.now(timezone.utc)
    if days == 1:
        start = now.astimezone(MSK).replace(hour=0, minute=0, second=0, microsecond=0)
    elif days:
        start = now - timedelta(days=days)
    since = start.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S") if days else ""
    stats = site_stats(await db.site_visits(since), await db.site_visit_starts(LUT_PRODUCT_ID))
    funnel = await db.site_funnel(lut_product_id=LUT_PRODUCT_ID)
    names = await link_names([r["link"] for r in funnel]
                             + [PREFIX + b for b in stats["buttons"]])
    text = (visits_report(stats, days, names) + "\n\n"
            + site_report(funnel, names)
            + f"\n\n<i>Обновлено {now.astimezone(MSK):%d.%m в %H:%M} МСК</i>")
    key = "all" if days is None else str(days)
    rows = [[InlineKeyboardButton(text=("• " if d == days else "") + name,
                                  callback_data=f"site:{'all' if d is None else d}")
             for d, name in PERIODS],
            [InlineKeyboardButton(text="🔄 Обновить", callback_data=f"site:{key}")]]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@admin_router.message(Command("site", "stats"))
async def cmd_site(message: Message, command: CommandObject | None = None):
    """/site — за 7 дней, /site 30 — за 30, /site all — за всё время."""
    if message.from_user.id not in config.ADMIN_IDS:
        return
    text, kb = await stats_screen(_days(command.args if command else ""))
    await message.answer(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


@admin_router.callback_query(F.data.startswith("site:"))
async def cb_site(callback: CallbackQuery):
    if callback.from_user.id not in config.ADMIN_IDS:
        await callback.answer()
        return
    text, kb = await stats_screen(_days(callback.data.split(":", 1)[1]))
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb,
                                         disable_web_page_preview=True)
    except Exception as e:   # «message is not modified» — цифры не поменялись
        logger.info(f"site: экран статистики не обновлён: {e}")
    await callback.answer("Обновлено")
