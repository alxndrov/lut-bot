from aiogram import Router, F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery

import config
from keyboards.user import catalog_keyboard, product_keyboard
import database as db
from services.sellers import seller_line
from handlers.start import show_catalog
from handlers.brief_handler import start_order_flow

router = Router()


@router.callback_query(F.data == "catalog")
async def cb_catalog(callback: CallbackQuery, state: FSMContext):
    # Возврат в каталог отменяет незавершённое оформление заказа
    await state.clear()
    await show_catalog(callback, edit=True)
    await callback.answer()


SOLD_OUT = "😔 Всё разобрали — в наличии ничего не осталось."


async def product_card(product: dict, user_id: int, admin: bool):
    """Текст и кнопки карточки товара для клиента (каталог и ссылка на товар,
    handlers/site_links.py). (SOLD_OUT, None) — товар «из наличия» распродан."""
    product_id = product["id"]
    category = product.get("category", "digital")

    # Для таблицы заинтересованных: кто смотрел товар (курс пишется в course_views)
    if not admin:
        await db.record_product_view(user_id, product_id)

    # Товар «из наличия»: показываем, что осталось; распроданный — не продаём
    stock_line = ""
    variants = await db.get_product_variants(product_id) if db.is_stock_product(product) else []
    if db.is_stock_product(product):
        in_stock = [v for v in variants if v["stock"] > 0]
        if not in_stock and not admin:
            return SOLD_OUT, None
        if in_stock:
            stock_line = (f"📦 В наличии: <b>{sum(v['stock'] for v in in_stock)} шт</b>\n"
                          + "\n".join(f"• {v['name']}" + (f" — {v['stock']} шт" if v["stock"] > 1 else "")
                                      for v in in_stock) + "\n\n")
        else:
            stock_line = "📦 В наличии: <b>0 шт</b> — всё разобрали\n\n"

    purchase_count = await db.get_product_purchase_count(product_id)
    effective_price = await db.get_effective_price(product)

    if category == "waitlist":
        category_label = "📋 Список ожидания"
        file_status = "📋 Запишись — я сообщу тебе, как только появится"
    elif category == "physical":
        category_label = ""
        # Заказ оформляется прямо здесь — сразу объясняем, что будет дальше
        if db.is_stock_product(product):
            file_status = "🛒 Для оформления заказа выберите вариант ниже 👇"
        elif await db.get_product_questions(product_id):
            from handlers import product_widget
            if await product_widget.enabled_for(user_id):
                file_status = "🛒 Соберите свой вариант ниже 👇"
            else:
                file_status = (
                    "🛒 Для оформления заказа ответьте на несколько вопросов ниже — "
                    "это займёт минуту.\nОтвет можно писать текстом или прикреплять фото."
                )
        else:
            file_status = "🛒 Для оформления заказа опишите свой запрос в сообщении ниже 👇"
    elif category == "infobiz":
        category_label = ""
        has_file = bool(product.get("file_id"))
        has_instruction = bool(product.get("instruction_file_id"))
        has_video = bool(product.get("video_url"))
        if not has_file:
            file_status = "⚠️ Файл ещё не загружен"
        else:
            parts = ["материалы курса"]
            if has_instruction:
                parts.append("инструкцию")
            if has_video:
                parts.append("видео-урок")
            file_status = "📥 После оплаты вы получите: " + ", ".join(parts)
    else:
        category_label = "📦 Цифровой товар"
        has_file = bool(product.get("file_id"))
        has_instruction = bool(product.get("instruction_file_id"))
        has_video = bool(product.get("video_url"))
        if not has_file:
            file_status = "⚠️ Файл ещё не загружен"
        else:
            parts = ["файл с пресетом"]
            if has_instruction:
                parts.append("подробную инструкцию в PDF")
            if has_video:
                parts.append("ссылку на видео-урок")
            file_status = "📥 После оплаты вы получите: " + ", ".join(parts)

    label_line = f"{category_label}\n" if category_label else ""
    seller = "" if category == "waitlist" else "\n\n" + seller_line(category)

    # Счётчик для инфобиз (если включён)
    counter_line = ""
    if category == "infobiz" and product.get("counter_visible"):
        counter_line = f"🔥 Уже купили: <b>{purchase_count}</b>\n"

    # Описание можно не заполнять — тогда его блок не выводим вовсе
    desc = (product.get("description") or "").strip()
    desc_block = f"<i>{desc}</i>\n\n" if desc and desc != "-" else ""

    text = (
        f"<b>{product['name']}</b>\n\n"
        f"{desc_block}"
        f"{stock_line}"
        f"{counter_line}"
        f"💰 Цена: <b>{effective_price} ₽</b>\n"
        f"{label_line}"
        f"{file_status}"
    ).rstrip() + seller

    kb = product_keyboard(product, user_id=user_id,
                          effective_price=effective_price, is_admin=admin)
    return text, kb


async def send_product_card(message, state: FSMContext | None, product: dict,
                            user_id: int) -> bool:
    """Карточка новым сообщением (переход по ссылке на товар). False — распродан."""
    admin = user_id in config.ADMIN_IDS
    text, kb = await product_card(product, user_id, admin)
    if kb is None:
        await message.answer(text)
        return False
    if product.get("photo_id"):
        await message.answer_photo(photo=product["photo_id"], caption=text,
                                   parse_mode="HTML", reply_markup=kb)
    else:
        await message.answer(text, parse_mode="HTML", reply_markup=kb)
    if product.get("category") == "physical" and state is not None:
        await start_order_flow(message, state, product)
    return True


@router.callback_query(F.data.startswith("product:"))
async def cb_product(callback: CallbackQuery, state: FSMContext):
    product_id = int(callback.data.split(":")[1])
    product = await db.get_product(product_id)

    if not product:
        await callback.answer("Товар не найден.", show_alert=True)
        return

    admin = callback.from_user.id in config.ADMIN_IDS
    if not product.get("active") and not admin:
        await callback.answer("Товар недоступен.", show_alert=True)
        return

    category = product.get("category", "digital")

    # Курс: внутри одного товара три опции — свой экран
    if await db.get_course_options(product_id):
        from handlers.course import send_course
        await callback.answer()
        await send_course(callback.message, callback.from_user.id)
        return

    text, kb = await product_card(product, callback.from_user.id, admin)
    if kb is None:
        await callback.answer(text, show_alert=True)
        return

    if product.get("photo_id"):
        await callback.message.delete()
        await callback.message.answer_photo(
            photo=product["photo_id"],
            caption=text,
            parse_mode="HTML",
            reply_markup=kb,
        )
    elif callback.message.photo:
        # Текущее сообщение — фото (каталог с баннером), edit_text невозможен
        await callback.message.delete()
        await callback.message.answer(text, parse_mode="HTML", reply_markup=kb)
    else:
        await callback.message.edit_text(
            text,
            parse_mode="HTML",
            reply_markup=kb,
        )

    await callback.answer()

    # Физтовар: оформление стартует сразу за карточкой, без промежуточного шага
    if category == "physical":
        await start_order_flow(callback.message, state, product)
