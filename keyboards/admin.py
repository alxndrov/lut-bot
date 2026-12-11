from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

import config


def admin_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🛍 Каталог", callback_data="admin:menu_catalog")],
        [InlineKeyboardButton(text="🤝 Заказ для друга", callback_data="admin:friend")],
        [InlineKeyboardButton(text="🧾 Выставить счёт за курс", callback_data="admin:cinv")],
        [InlineKeyboardButton(text="📊 Аналитика", callback_data="admin:stats")],
        [InlineKeyboardButton(text="📣 Маркетинг", callback_data="admin:menu_marketing")],
    ])


def catalog_submenu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📦 Все товары", callback_data="admin:products")],
        [InlineKeyboardButton(text="↕️ Порядок в каталоге", callback_data="admin:order")],
        [InlineKeyboardButton(text="➕ Добавить товар", callback_data="admin:add_product")],
        [InlineKeyboardButton(text="🖼 Баннер каталога", callback_data="admin:upload_banner")],
        [InlineKeyboardButton(text="🛒 Незавершённые заказы", callback_data="admin:pending")],
        [InlineKeyboardButton(text="◀️ Назад", callback_data="admin:menu")],
    ])


def pending_orders_keyboard(orders: list[dict], course_lookers: int = 0) -> InlineKeyboardMarkup:
    """Список незавершённых заказов (опрос заполнен, оплаты нет)."""
    rows = []
    for o in orders[:30]:
        who = f"@{o['username']}" if o.get("username") else (o.get("first_name") or f"id:{o['user_id']}")
        ts = o.get("created_at") or ""            # "YYYY-MM-DD HH:MM:SS"
        day = f"{ts[8:10]}.{ts[5:7]} {ts[11:16]}" if len(ts) >= 16 else ts
        mark = "📨 " if o.get("nudged_at") else ""       # уже спрашивали
        rows.append([InlineKeyboardButton(
            text=f"{mark}{day} · {who} · {o.get('product_name') or '—'}",
            callback_data=f"admin:pending_view:{o['user_id']}:{o['product_id']}",
        )])
    if course_lookers:
        rows.append([InlineKeyboardButton(text=f"🎬 Смотрели курс, не купили — {course_lookers}",
                                          callback_data="admin:course_lookers")])
    rows.append([InlineKeyboardButton(text="🔁 Проверить пропущенные оплаты",
                                      callback_data="admin:missed")])
    rows.append([InlineKeyboardButton(text="🔄 Обновить", callback_data="admin:pending")])
    rows.append([InlineKeyboardButton(text="◀️ Назад", callback_data="admin:menu_catalog")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def missed_orders_keyboard(orders: list[dict]) -> InlineKeyboardMarkup:
    """Заказы, по которым оплата могла потеряться (бот был недоступен)."""
    rows = []
    for o in orders[:30]:
        who = f"@{o['username']}" if o.get("username") else (o.get("first_name") or f"id:{o['user_id']}")
        ts = o.get("created_at") or ""
        day = f"{ts[8:10]}.{ts[5:7]} {ts[11:16]}" if len(ts) >= 16 else ts
        amount = o.get("amount") or 0
        sum_str = f" · {amount} ₽" if amount else ""
        rows.append([InlineKeyboardButton(
            text=f"{day} · {who}{sum_str}",
            callback_data=f"admin:pending_view:{o['user_id']}:{o['product_id']}",
        )])
    rows.append([InlineKeyboardButton(text="🔄 Проверить снова", callback_data="admin:missed")])
    rows.append([InlineKeyboardButton(text="◀️ К списку", callback_data="admin:pending")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def pending_order_keyboard(user_id: int, product_id: int,
                           nudged_at: str | None = None) -> InlineKeyboardMarkup:
    ask = "💬 Спросить, почему не завершили"
    if nudged_at:
        ask += f" (уже: {nudged_at[8:10]}.{nudged_at[5:7]})"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=ask, callback_data=f"admin:nudge:{user_id}:{product_id}")],
        [InlineKeyboardButton(text="🔗 Сгенерировать новую ссылку для оплаты",
                              callback_data=f"admin:paylink:{user_id}:{product_id}")],
        [InlineKeyboardButton(text="✅ Оплата пришла — провести заказ",
                              callback_data=f"admin:force_paid:{user_id}:{product_id}")],
        [InlineKeyboardButton(text="🗑 Убрать из списка",
                              callback_data=f"admin:pending_del:{user_id}:{product_id}")],
        [InlineKeyboardButton(text="◀️ К списку", callback_data="admin:pending")],
    ])


def force_paid_confirm_keyboard(user_id: int, product_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Да, провести заказ",
                              callback_data=f"admin:force_paid_yes:{user_id}:{product_id}")],
        [InlineKeyboardButton(text="◀️ Отмена",
                              callback_data=f"admin:pending_view:{user_id}:{product_id}")],
    ])


def marketing_submenu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔀 Воронки", callback_data="admin:funnels")],
        [InlineKeyboardButton(text="◀️ Назад", callback_data="admin:menu")],
    ])




def funnels_keyboard(funnels: list[dict]) -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(
            text=f"{'✅' if f['active'] else '⏸'} {f['name']}",
            callback_data=f"admin:funnel:{f['id']}",
        )]
        for f in funnels
    ]
    buttons.append([InlineKeyboardButton(text="➕ Создать воронку", callback_data="admin:funnel_create")])
    buttons.append([InlineKeyboardButton(text="◀️ Назад", callback_data="admin:menu_marketing")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def funnel_keyboard(funnel: dict, steps: list[dict]) -> InlineKeyboardMarkup:
    buttons = []
    for s in steps:
        delay_label = _delay_label(s["delay_seconds"])
        buttons.append([InlineKeyboardButton(
            text=f"✏️ Шаг {s['step'] + 1} ({delay_label})",
            callback_data=f"admin:funnel_edit_step:{funnel['id']}:{s['step']}",
        )])
    buttons.append([InlineKeyboardButton(
        text="➕ Добавить шаг", callback_data=f"admin:funnel_add_step:{funnel['id']}"
    )])
    buttons.append([InlineKeyboardButton(
        text="🔗 Товар для проверки покупки", callback_data=f"admin:funnel_set_product:{funnel['id']}"
    )])
    buttons.append([InlineKeyboardButton(
        text="📋 Скопировать кнопку", callback_data=f"admin:funnel_copy_btn:{funnel['id']}"
    )])
    buttons.append([InlineKeyboardButton(
        text="📊 Аналитика источников", callback_data=f"admin:funnel_analytics:{funnel['id']}"
    )])
    buttons.append([InlineKeyboardButton(text="◀️ Назад", callback_data="admin:funnels")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def _bonus_button_label(product: dict) -> str:
    limit = product.get("bonus_limit")
    if limit:
        return f"🎁 Бонус-разбор: первые {limit} чел."
    return "🎁 Бонус-разбор для первых N покупателей"


def _delay_label(seconds: int) -> str:
    if seconds == 0:
        return "сразу"
    if seconds < 60:
        return f"{seconds} сек"
    if seconds < 3600:
        return f"{seconds // 60} мин"
    if seconds < 86400:
        return f"{seconds // 3600} ч"
    return f"{seconds // 86400} д"


def admin_products_keyboard(products: list[dict]) -> InlineKeyboardMarkup:
    buttons = []
    for p in products:
        status = "✅" if p["active"] else "❌"
        buttons.append([InlineKeyboardButton(
            text=f"{status} {p['name']} — {p['price']} ₽",
            callback_data=f"admin:product:{p['id']}"
        )])
    buttons.append([InlineKeyboardButton(text="◀️ Назад", callback_data="admin:menu_catalog")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def product_order_keyboard(products: list[dict]) -> InlineKeyboardMarkup:
    """Порядок товаров в каталоге: название и стрелки на каждой строке."""
    rows = []
    last = len(products) - 1
    for i, p in enumerate(products):
        name = ("" if p["active"] else "🙈 ") + p["name"]
        rows.append([
            InlineKeyboardButton(text=f"{i + 1}. {name[:28]}", callback_data="admin:noop"),
            InlineKeyboardButton(text="⬆️" if i > 0 else "·",
                                 callback_data=f"admin:order:{p['id']}:-1" if i > 0 else "admin:noop"),
            InlineKeyboardButton(text="⬇️" if i < last else "·",
                                 callback_data=f"admin:order:{p['id']}:1" if i < last else "admin:noop"),
        ])
    rows.append([InlineKeyboardButton(text="◀️ Назад", callback_data="admin:menu_catalog")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _section(title: str) -> InlineKeyboardButton:
    """Кнопка-заголовок раздела (ничего не делает при нажатии)."""
    return InlineKeyboardButton(text=title, callback_data="admin:noop")


def _back_to_product(pid: int) -> InlineKeyboardButton:
    return InlineKeyboardButton(text="◀️ Назад", callback_data=f"admin:product:{pid}")


def admin_product_keyboard(product: dict, purchase_count: int = 0) -> InlineKeyboardMarkup:
    """Главный экран карточки товара — только категории-подменю."""
    pid = product["id"]
    category = product.get("category", "digital")

    # Статусы для превью на кнопках. У физтовара нет цифрового файла —
    # он едет посылкой, а не отправляется документом — в превью не упоминаем
    photo_ok = "✅" if product.get("photo_id") else "—"
    media_preview = (f"{photo_ok} фото" if category == "physical" else
                     f"{'✅' if product.get('file_id') else '⚠️'} файл · {photo_ok} фото")
    if product["active"]:
        toggle_icon = "👁"
        toggle_text = "Виден в каталоге"
    else:
        toggle_icon = "🙈"
        toggle_text = "Скрыт от каталога"

    rp = "✅" if product.get("review_push_delay") else "—"
    # «Физический в наличии»: вместо опроса — список позиций с количеством
    in_stock = category == "physical" and bool(product.get("in_stock"))

    buttons = [
        [InlineKeyboardButton(text="✏️ Контент", callback_data=f"admin:psub:content:{pid}")],
        [InlineKeyboardButton(text=f"📎 Медиафайлы  {media_preview}",
                              callback_data=f"admin:psub:media:{pid}")],
        # У курса свои цены по датам и свои разборы (/course, /courseprice
        # в malimadmins) — старые настройки инфобиза к нему не применяются
        *([[InlineKeyboardButton(text="🎓 Курс", callback_data=f"admin:psub:infobiz:{pid}")]]
          if category == "infobiz" and not product.get("is_course") else []),
        *([[InlineKeyboardButton(text="📦 Наличие и количество", callback_data=f"admin:stock:{pid}")]]
          if in_stock else []),
        *([[InlineKeyboardButton(text="📋 Опрос", callback_data=f"admin:psub:survey:{pid}")]]
          if category == "physical" and not in_stock else []),
        *([[InlineKeyboardButton(text=_package_label(product),
                                 callback_data=f"admin:pkg:{pid}")]]
          if category == "physical" else []),
        *(_physical_settings_rows(product) if category == "physical" else []),
        [InlineKeyboardButton(text=f"💌 Маркетинг  {rp} пуш отзыва",
                              callback_data=f"admin:psub:marketing:{pid}")],
        [InlineKeyboardButton(text=f"{toggle_icon} {toggle_text}",
                              callback_data=f"admin:toggle:{pid}"),
         InlineKeyboardButton(text="🗑 Удалить", callback_data=f"admin:delete:{pid}")],
        # Ссылка сразу в карточку товара — для сайта, директа и рассылок (handlers/site_links.py).
        # «Дублировать» — новый LUT по образцу старого, меняешь только файл; курс не копируем
        [InlineKeyboardButton(text="🔗 Ссылка на товар", callback_data=f"admin:link:{pid}"),
         *([] if product.get("is_course") else
           [InlineKeyboardButton(text="📄 Дублировать", callback_data=f"admin:dup:{pid}")])],
        [InlineKeyboardButton(text="◀️ Назад к списку", callback_data="admin:products")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def _package_label(product: dict) -> str:
    """Подпись кнопки габаритов: свои значения или общие из .env."""
    if product.get("pkg_weight"):
        w = product["pkg_weight"]
        w_str = f"{w} г" if w < 1000 else f"{w / 1000:g} кг"
        dims = "×".join(str(product.get(k) or "?")
                        for k in ("pkg_length", "pkg_width", "pkg_height"))
        return f"📐 Габариты: {w_str}, {dims} см"
    return "📐 Габариты: по умолчанию"


def _physical_settings_rows(product: dict) -> list[list[InlineKeyboardButton]]:
    """Доставка и текст после оплаты — только физтовары."""
    pid = product["id"]
    delivery_on = bool(product.get("survey_delivery_text"))
    if config.CDEK_ENABLED:
        # Расчёт СДЭК подменяет текстовый блок — показываем, что работает на самом деле
        delivery_label = "🚚 Доставка: СДЭК до ПВЗ, расчёт автоматом"
    else:
        delivery_label = "🚚 Доставка: ✅ вкл" if delivery_on else "🚚 Доставка: не задана"

    paid_on = bool(product.get("post_payment_text"))
    paid_label = "💬 После оплаты: ✅ своё" if paid_on else "💬 После оплаты: по умолчанию"

    return [
        [InlineKeyboardButton(text=delivery_label, callback_data=f"admin:survey_delivery:{pid}")],
        [InlineKeyboardButton(text=paid_label, callback_data=f"admin:survey_paid:{pid}")],
    ]


def package_keyboard(product_id: int, has_own: bool) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text="📐 Задать габариты",
                                  callback_data=f"admin:pkg_start:{product_id}")]]
    if has_own:
        rows.append([InlineKeyboardButton(text="↩️ Сбросить к общим",
                                          callback_data=f"admin:pkg_reset:{product_id}")])
    rows.append([_back_to_product(product_id)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def product_submenu_content(product: dict) -> InlineKeyboardMarkup:
    pid = product["id"]
    name = product.get("name", "")
    name_label = f"✏️ {name[:20]}…" if len(name) > 20 else f"✏️ {name}"
    cat_icons = {"physical": "🚚", "waitlist": "📋", "infobiz": "🎓", "digital": "📦"}
    cat_names = {"physical": "Физический", "waitlist": "Ожидание",
                 "infobiz": "Курс", "digital": "Цифровой"}
    cat = product.get("category", "digital")
    cat_text = f"{cat_icons.get(cat, '📦')} {cat_names.get(cat, 'Цифровой')}"
    if cat == "physical" and product.get("in_stock"):
        cat_text = "📦 Физический в наличии"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=name_label, callback_data=f"admin:edit_name:{pid}"),
         InlineKeyboardButton(text="✏️ Описание", callback_data=f"admin:edit_desc:{pid}")],
        [InlineKeyboardButton(text=f"💰 Цена: {product['price']} ₽", callback_data=f"admin:edit_price:{pid}")],
        [InlineKeyboardButton(text=cat_text, callback_data=f"admin:set_category:{pid}")],
        [_back_to_product(pid)],
    ])


def product_submenu_media(product: dict) -> InlineKeyboardMarkup:
    pid = product["id"]
    cat = product.get("category", "digital")
    photo_label = "🖼 Фото ✅" if product.get("photo_id") else "🖼 Фото: нет"

    if cat == "physical":
        # Физтовар едет клиенту посылкой — цифровой файл ему не отправляется,
        # кнопка «Файл» тут ни на что не влияет
        rows = [[InlineKeyboardButton(text=photo_label, callback_data=f"admin:upload_photo:{pid}")]]
    else:
        file_label = f"📎 {product['file_name']}" if product.get("file_name") else "📎 Файл не загружен ⚠️"
        rows = [[
            InlineKeyboardButton(text=file_label, callback_data=f"admin:upload_file:{pid}"),
            InlineKeyboardButton(text=photo_label, callback_data=f"admin:upload_photo:{pid}"),
        ]]

    if cat in ("digital", "infobiz"):
        instr_label = f"📄 {product['instruction_file_name']}" if product.get("instruction_file_name") \
            else "📄 Инструкция не загружена"
        video = product.get("video_url")
        video_label = f"🎬 {video[:25]}…" if video and len(video) > 25 else f"🎬 {video}" if video \
            else "🎬 Видео не указано"
        rows.append([
            InlineKeyboardButton(text=instr_label, callback_data=f"admin:upload_instruction:{pid}"),
            InlineKeyboardButton(text=video_label, callback_data=f"admin:set_video:{pid}"),
        ])
    rows.append([_back_to_product(pid)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def product_submenu_infobiz(product: dict, purchase_count: int = 0) -> InlineKeyboardMarkup:
    pid = product["id"]
    trigger = product.get("price_trigger")
    after = product.get("price_after_trigger")
    trigger_label = f"🔢 Триггер: {trigger} шт." if trigger else "🔢 Триггер: не задан"
    after_label = f"💲 После: {after} ₽" if after else "💲 Цена после: —"
    counter_icon = "👁" if product.get("counter_visible") else "🙈"
    counter_label = f"{counter_icon} Счётчик ({purchase_count} продаж)"
    channel = product.get("channel_id")
    channel_label = f"📢 Канал: {channel}" if channel else "📢 Канал: не задан ⚠️"
    bonus_limit = product.get("bonus_limit")
    if bonus_limit:
        remaining = max(bonus_limit - purchase_count, 0)
        bonus_label = f"🎁 Разбор: первые {bonus_limit} ({remaining} осталось)"
    else:
        bonus_label = "🎁 Бонус-разбор: не задан"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=trigger_label, callback_data=f"admin:set_price_trigger:{pid}"),
         InlineKeyboardButton(text=after_label, callback_data=f"admin:set_price_after:{pid}")],
        [InlineKeyboardButton(text=counter_label, callback_data=f"admin:toggle_counter:{pid}")],
        [InlineKeyboardButton(text=channel_label, callback_data=f"admin:set_channel:{pid}")],
        [InlineKeyboardButton(text=bonus_label, callback_data=f"admin:set_bonus:{pid}"),
         InlineKeyboardButton(text="📋 Разборы", callback_data=f"admin:bonus_reviews:{pid}")],
        [_back_to_product(pid)],
    ])


def product_submenu_marketing(product: dict) -> InlineKeyboardMarkup:
    pid = product["id"]
    rp_delay = product.get("review_push_delay")
    if rp_delay:
        if rp_delay < 3600:
            rp_str = f"{rp_delay // 60} мин"
        elif rp_delay < 86400:
            rp_str = f"{rp_delay // 3600} ч"
        else:
            rp_str = f"{rp_delay // 86400} д"
        review_label = f"⭐ Пуш отзыва: через {rp_str} ✅"
    else:
        review_label = "⭐ Пуш отзыва: не настроен"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=review_label, callback_data=f"admin:set_review_push:{pid}")],
        [_back_to_product(pid)],
    ])


def product_submenu_survey(product: dict, questions: list[dict]) -> InlineKeyboardMarkup:
    """Экран настройки опроса: список вопросов с управлением + добавление."""
    pid = product["id"]
    rows = []
    total = len(questions)
    for i, q in enumerate(questions):
        qid = q["id"]
        short = q["text"] if len(q["text"]) <= 28 else q["text"][:27] + "…"
        pic = "📷 " if q.get("photo_id") else ""
        # заголовок-вопрос (клик просто обновляет экран) + строка управления
        rows.append([InlineKeyboardButton(
            text=f"{i + 1}. {pic}{short}", callback_data=f"admin:psub:survey:{pid}",
        )])
        controls = [
            InlineKeyboardButton(text="✏️", callback_data=f"admin:survey_edit:{qid}:{pid}"),
        ]
        if i > 0:
            controls.append(InlineKeyboardButton(text="⬆️", callback_data=f"admin:survey_up:{qid}:{pid}"))
        if i < total - 1:
            controls.append(InlineKeyboardButton(text="⬇️", callback_data=f"admin:survey_down:{qid}:{pid}"))
        controls.append(InlineKeyboardButton(text="🗑", callback_data=f"admin:survey_del:{qid}:{pid}"))
        rows.append(controls)
    rows.append([InlineKeyboardButton(text="➕ Добавить вопрос", callback_data=f"admin:survey_add:{pid}")])
    repeat_on = bool(product.get("survey_repeat_text"))
    repeat_label = "🔁 Доп. позиция: ✅ вкл" if repeat_on else "🔁 Доп. позиция: не задана"
    rows.append([InlineKeyboardButton(text=repeat_label, callback_data=f"admin:survey_repeat:{pid}")])
    rows.append([_back_to_product(pid)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def stock_keyboard(product_id: int, variants: list[dict]) -> InlineKeyboardMarkup:
    """Экран «Наличие»: позиции с количеством + добавление."""
    rows = [[InlineKeyboardButton(text=f"{v['name']} — {v['stock']} шт",
                                  callback_data=f"admin:stockv:{v['id']}")]
            for v in variants]
    rows.append([InlineKeyboardButton(text="➕ Добавить позицию",
                                      callback_data=f"admin:stock_add:{product_id}")])
    rows.append([_back_to_product(product_id)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def stock_variant_keyboard(variant: dict) -> InlineKeyboardMarkup:
    vid, pid = variant["id"], variant["product_id"]
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➖", callback_data=f"admin:stockv_dec:{vid}"),
         InlineKeyboardButton(text=f"{variant['stock']} шт", callback_data=f"admin:stockv_qty:{vid}"),
         InlineKeyboardButton(text="➕", callback_data=f"admin:stockv_inc:{vid}")],
        [InlineKeyboardButton(text="🔢 Ввести количество", callback_data=f"admin:stockv_qty:{vid}")],
        [InlineKeyboardButton(text="✏️ Название", callback_data=f"admin:stockv_name:{vid}"),
         InlineKeyboardButton(text="🗑 Удалить", callback_data=f"admin:stockv_del:{vid}")],
        [InlineKeyboardButton(text="◀️ К наличию", callback_data=f"admin:stock:{pid}")],
    ])


def category_keyboard(product_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📦 Цифровой", callback_data=f"admin:category:digital:{product_id}")],
        [InlineKeyboardButton(text="🚚 Физический", callback_data=f"admin:category:physical:{product_id}")],
        [InlineKeyboardButton(text="📦 Физический в наличии", callback_data=f"admin:category:stock:{product_id}")],
        [InlineKeyboardButton(text="📋 Список ожидания", callback_data=f"admin:category:waitlist:{product_id}")],
        [InlineKeyboardButton(text="🎓 Курс", callback_data=f"admin:category:infobiz:{product_id}")],
        [InlineKeyboardButton(text="◀️ Назад", callback_data=f"admin:product:{product_id}")],
    ])


def stats_back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="◀️ Назад", callback_data="admin:stats")],
    ])


def stats_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="🎤 Аналитика заказов", callback_data="admin:order_analytics")],
        [InlineKeyboardButton(text="🚚 Отправка заказов", callback_data="admin:shipping")],
        [InlineKeyboardButton(text="📅 Заработок по месяцам", callback_data="admin:stats_monthly")],
    ]
    rows += [
        [InlineKeyboardButton(text="📥 Выгрузить в файл", callback_data="admin:stats_export")],
        [InlineKeyboardButton(text="◀️ Назад", callback_data="admin:menu")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def order_analytics_products_keyboard(products: list[dict]) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=p["name"], callback_data=f"admin:oa:{p['id']}")]
            for p in products]
    rows.append([InlineKeyboardButton(text="◀️ Назад", callback_data="admin:stats")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def shipping_keyboard(mode: str = "unshipped") -> InlineKeyboardMarkup:
    """Экран отправок: переключение между списками."""
    other = ("📦 Показать отправленные", "admin:shipping:shipped") if mode == "unshipped" \
        else ("⏳ Показать неотправленные", "admin:shipping:unshipped")
    rows = [
        [InlineKeyboardButton(text=other[0], callback_data=other[1])],
        [InlineKeyboardButton(text="🔄 Обновить", callback_data=f"admin:shipping:{mode}")],
    ]
    rows.append([InlineKeyboardButton(text="◀️ Назад", callback_data="admin:stats")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def order_analytics_back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="◀️ К товарам", callback_data="admin:order_analytics")],
    ])


def admin_back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="◀️ В меню", callback_data="admin:menu")],
    ])


def product_back_keyboard(product_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="◀️ Назад к товару", callback_data=f"admin:product:{product_id}")],
    ])


def catalog_menu_back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="◀️ Назад", callback_data="admin:menu_catalog")],
    ])


def funnel_back_keyboard(funnel_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="◀️ Назад к воронке", callback_data=f"admin:funnel:{funnel_id}")],
    ])


def confirm_delete_keyboard(product_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Да, удалить", callback_data=f"admin:confirm_delete:{product_id}"),
            InlineKeyboardButton(text="❌ Отмена", callback_data=f"admin:product:{product_id}"),
        ]
    ])
