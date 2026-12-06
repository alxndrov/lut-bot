"""Кнопки с сайта malimabi.com → сразу нужный экран в боте (Даня, 06.12.2026).

Сайт ничего о человеке не собирает: «Купить» ведёт в t.me/<бот>?start=site_…,
человек жмёт «Старт», ставит галочки согласия (handlers/start.py) и попадает
не в каталог, а прямо туда, где платят:

    site_buy_shot / _cut / _pack / _vip — экран оплаты этого тарифа курса;
    site_buy_lut                         — карточка лута с кнопками оплаты;
    site_free                            — бесплатный PDF «Настройки Blackmagic Camera».

Любая другая ссылка site_… — экран курса со всеми тарифами. Payload всё равно
сохраняется как источник (users.ref), так что видно, кто пришёл с сайта.
"""
import logging
import os

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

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


async def open_link(message: Message, user_id: int, payload: str | None) -> bool:
    """Ссылка с сайта (согласие уже есть). False — это не ссылка с сайта."""
    if not payload or not payload.startswith(PREFIX):
        return False
    logger.info(f"site: {payload} у {user_id}")
    await db.mark_site_opened(user_id, payload)
    if payload in COURSE_TARIFFS:
        await _course_tariff(message, user_id, COURSE_TARIFFS[payload])
    elif payload == LUT_LINK:
        await _lut(message, user_id)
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


async def _lut(message: Message, user_id: int) -> None:
    from keyboards.user import product_keyboard
    product = await db.get_product(LUT_PRODUCT_ID)
    admin = user_id in config.ADMIN_IDS
    if not product or not (product.get("active") or admin):
        from handlers.start import show_catalog
        await show_catalog(message, user_id=user_id)
        return
    if not admin:
        await db.record_product_view(user_id, product["id"])
    price = await db.get_effective_price(product)
    desc = (product.get("description") or "").strip()
    parts = ["файл с пресетом"]
    if product.get("instruction_file_id"):
        parts.append("подробную инструкцию в PDF")
    if product.get("video_url"):
        parts.append("ссылку на видео-урок")
    text = (f"<b>{product['name']}</b>\n\n"
            + (f"<i>{desc}</i>\n\n" if desc and desc != "-" else "")
            + f"💰 Цена: <b>{price} ₽</b>\n"
            + "📥 После оплаты вы получите: " + ", ".join(parts)
            + "\n\n" + seller_line(product.get("category", "digital")))
    kb = product_keyboard(product, user_id=user_id, effective_price=price, is_admin=admin)
    if product.get("photo_id"):
        await message.answer_photo(product["photo_id"], caption=text, parse_mode="HTML",
                                   reply_markup=kb)
    else:
        await message.answer(text, parse_mode="HTML", reply_markup=kb)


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


# ── /site в админ-боте ─────────────────────────────────────────────────────────

LINK_NAMES = {"site_buy_shot": "Shot on iPhone", "site_buy_cut": "Cut by MALIMABI",
              "site_buy_pack": "Пакет", "site_buy_vip": "VIP", "site_buy_lut": "Лут",
              "site_free": "PDF бесплатно"}


def site_report(rows: list[dict]) -> str:
    if not rows:
        return ("🌐 <b>Переходы с сайта</b>\n\nПока никого. Считаем тех, кто нажал «Купить» "
                "на malimabi.com и потом «Старт» в боте.")
    lines = ["🌐 <b>Переходы с сайта</b> (нажал «Купить» на сайте → «Старт» в боте)", ""]
    total = {"people": 0, "opened": 0, "paid": 0, "amount": 0}
    for r in rows:
        name = LINK_NAMES.get(r["link"], r["link"])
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
              f"<i>С {since[8:10]}.{since[5:7]}. «Дошли до оплаты» — согласились с документами "
              "и увидели экран, куда вела кнопка (у PDF — получили файл). «Оплатили» — курс "
              "(любой тариф) или лут после перехода. Сайт сам ничего не собирает: кто нажал "
              "«Купить» и не нажал «Старт», сюда не попадает.</i>"]
    return "\n".join(lines)


@admin_router.message(Command("site"))
async def cmd_site(message: Message):
    if message.from_user.id not in config.ADMIN_IDS:
        return
    rows = await db.site_funnel(lut_product_id=LUT_PRODUCT_ID)
    await message.answer(site_report(rows), parse_mode="HTML")
