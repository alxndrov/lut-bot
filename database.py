import json
import re
import aiosqlite
from typing import Optional

DB_PATH = "bot.db"

# Две суммы по доставке для отчётов: сколько реально ушло в СДЭК по новым
# заказам и сколько «принято за доставку» по старым, где счёт не сохранялся.
# Вторые пересчитываются формулой — см. services.payout.delivery_out.
_DELIVERY_COST_SQL = """
                      COALESCE(SUM(delivery_cost), 0) AS delivery_cost,
                      COALESCE(SUM(CASE WHEN COALESCE(delivery_cost, 0) = 0
                                        THEN delivery_amount ELSE 0 END), 0)
                          AS delivery_legacy"""


def question_photos(q: dict) -> list:
    """Список file_id фотографий вопроса (поддержка нескольких фото / альбома)."""
    pj = q.get("photos_json")
    if pj:
        try:
            v = json.loads(pj)
            if isinstance(v, list):
                return [x for x in v if x]
        except Exception:
            pass
    return [q["photo_id"]] if q.get("photo_id") else []


async def init_db(existing_cdek_contract: str | None = None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                description TEXT NOT NULL,
                price INTEGER NOT NULL,
                file_id TEXT,
                file_name TEXT,
                photo_id TEXT,
                active INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS purchases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                product_id INTEGER NOT NULL,
                telegram_payment_id TEXT,
                amount INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Migration: add category column if not exists
        try:
            await db.execute("ALTER TABLE products ADD COLUMN category TEXT DEFAULT 'digital'")
        except Exception:
            pass  # Column already exists
        # Migration: add instruction, video and payment link fields
        for col in [
            "ALTER TABLE products ADD COLUMN instruction_file_id TEXT",
            "ALTER TABLE products ADD COLUMN instruction_file_name TEXT",
            "ALTER TABLE products ADD COLUMN instruction_type TEXT DEFAULT 'document'",
            "ALTER TABLE products ADD COLUMN video_url TEXT",
            # Инфобиз: счётчик, динамическая цена, закрытый канал
            "ALTER TABLE products ADD COLUMN counter_visible INTEGER DEFAULT 0",
            "ALTER TABLE products ADD COLUMN price_trigger INTEGER DEFAULT NULL",
            "ALTER TABLE products ADD COLUMN price_after_trigger INTEGER DEFAULT NULL",
            "ALTER TABLE products ADD COLUMN channel_id TEXT DEFAULT NULL",
            "ALTER TABLE products ADD COLUMN channel_invite_link TEXT DEFAULT NULL",
            # Инфобиз: бонус для первых N покупателей (персональный разбор)
            "ALTER TABLE products ADD COLUMN bonus_limit INTEGER DEFAULT NULL",
            "ALTER TABLE products ADD COLUMN bonus_file_id TEXT DEFAULT NULL",   # не используется
            "ALTER TABLE products ADD COLUMN bonus_file_name TEXT DEFAULT NULL", # не используется
            "ALTER TABLE products ADD COLUMN bonus_text TEXT DEFAULT NULL",
            # Пуш с просьбой оставить отзыв
            "ALTER TABLE products ADD COLUMN review_push_text TEXT DEFAULT NULL",
            "ALTER TABLE products ADD COLUMN review_push_delay INTEGER DEFAULT NULL",
        ]:
            try:
                await db.execute(col)
            except Exception:
                pass
        # Settings table
        await db.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        # Waitlist entries table
        await db.execute("""
            CREATE TABLE IF NOT EXISTS waitlist_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                first_name TEXT,
                product_id INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Pending deliveries — временное хранилище адреса до завершения оплаты
        await db.execute("""
            CREATE TABLE IF NOT EXISTS pending_deliveries (
                user_id INTEGER NOT NULL,
                product_id INTEGER NOT NULL,
                delivery_str TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, product_id)
            )
        """)
        # Пользователи — для отслеживания запусков и аудитории
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id    INTEGER PRIMARY KEY,
                username   TEXT,
                first_name TEXT,
                launch_count INTEGER DEFAULT 1,
                first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_seen  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Migration: source/ref tracking
        try:
            await db.execute("ALTER TABLE users ADD COLUMN ref TEXT DEFAULT NULL")
        except Exception:
            pass
        # Воронки лид-магнита
        await db.execute("""
            CREATE TABLE IF NOT EXISTS funnels (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                product_id INTEGER,
                active INTEGER DEFAULT 1
            )
        """)
        # Migration: добавляем slug — ASCII-safe ID для deep links
        try:
            await db.execute("ALTER TABLE funnels ADD COLUMN slug TEXT DEFAULT NULL")
        except Exception:
            pass
        # Проставляем slug существующим воронкам у которых его нет
        import secrets
        async with db.execute("SELECT id FROM funnels WHERE slug IS NULL") as cur:
            rows = await cur.fetchall()
        for (fid,) in rows:
            slug = "f" + secrets.token_hex(4)   # например f3a9c1d2 — 9 символов, всегда ASCII
            await db.execute("UPDATE funnels SET slug = ? WHERE id = ?", (slug, fid))
        await db.execute("""
            CREATE TABLE IF NOT EXISTS funnel_steps (
                funnel_id TEXT NOT NULL,
                step INTEGER NOT NULL,
                delay_seconds INTEGER NOT NULL,
                text TEXT NOT NULL,
                PRIMARY KEY (funnel_id, step)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS funnel_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                funnel_id TEXT NOT NULL,
                step INTEGER NOT NULL,
                send_at TIMESTAMP NOT NULL,
                sent INTEGER DEFAULT 0,
                cancelled INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Migration: source tracking in funnel_queue
        try:
            await db.execute("ALTER TABLE funnel_queue ADD COLUMN source TEXT DEFAULT NULL")
        except Exception:
            pass
        # Доступы к закрытым каналам (инфобиз)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS channel_access (
                user_id   INTEGER NOT NULL,
                channel_id TEXT NOT NULL,
                granted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, channel_id)
            )
        """)
        # История расчётов
        await db.execute("""
            CREATE TABLE IF NOT EXISTS settlements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                gross REAL NOT NULL,
                fee REAL NOT NULL,
                net REAL NOT NULL,
                count INTEGER NOT NULL,
                settled_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Очередь пушей с просьбой оставить отзыв
        await db.execute("""
            CREATE TABLE IF NOT EXISTS review_push_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                product_id INTEGER NOT NULL,
                send_at TIMESTAMP NOT NULL,
                sent INTEGER DEFAULT 0
            )
        """)
        # Бонусные разборы — первые N покупателей инфобиза
        await db.execute("""
            CREATE TABLE IF NOT EXISTS bonus_reviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                first_name TEXT,
                product_id INTEGER NOT NULL,
                video_link TEXT,
                won_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                link_sent_at TIMESTAMP,
                UNIQUE(user_id, product_id)
            )
        """)
        # Вопросы опроса (пошаговый ТЗ) для физических товаров
        await db.execute("""
            CREATE TABLE IF NOT EXISTS product_questions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                position INTEGER NOT NULL,
                text TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Migration: опциональное фото к вопросу
        try:
            await db.execute("ALTER TABLE product_questions ADD COLUMN photo_id TEXT DEFAULT NULL")
        except Exception:
            pass
        # Migration: несколько фото к вопросу (альбом) — JSON-список file_id
        try:
            await db.execute("ALTER TABLE product_questions ADD COLUMN photos_json TEXT DEFAULT NULL")
        except Exception:
            pass
        # Migration: текст вопроса «добавить ещё позицию» (перезапуск опроса)
        try:
            await db.execute("ALTER TABLE products ADD COLUMN survey_repeat_text TEXT DEFAULT NULL")
        except Exception:
            pass
        # Migration: текст финального блока про доставку (спрашивается один раз в конце)
        try:
            await db.execute("ALTER TABLE products ADD COLUMN survey_delivery_text TEXT DEFAULT NULL")
        except Exception:
            pass
        # Migration: ответы опроса хранятся до оплаты — уведомление о заказе шлём после неё
        try:
            await db.execute("ALTER TABLE pending_deliveries ADD COLUMN survey_json TEXT DEFAULT NULL")
        except Exception:
            pass
        # Migration: сумма к оплате — нужна, чтобы провести заказ вручную,
        # если вебхук об оплате не дошёл (перезапуск бота, сбой сети)
        try:
            await db.execute("ALTER TABLE pending_deliveries ADD COLUMN amount INTEGER DEFAULT 0")
        except Exception:
            pass
        # Migration: габариты и вес посылки на каждый товар (NULL — берём
        # значения по умолчанию из .env)
        for col in ("pkg_weight INTEGER DEFAULT NULL",
                    "pkg_length INTEGER DEFAULT NULL",
                    "pkg_width INTEGER DEFAULT NULL",
                    "pkg_height INTEGER DEFAULT NULL"):
            try:
                await db.execute(f"ALTER TABLE products ADD COLUMN {col}")
            except Exception:
                pass
        # Migration: доставка внутри суммы заказа. Это транзитные деньги —
        # они уходят СДЭК, поэтому в выручку и в дележ их включать нельзя.
        try:
            await db.execute("ALTER TABLE purchases ADD COLUMN delivery_amount INTEGER DEFAULT 0")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE pending_deliveries ADD COLUMN delivery_amount INTEGER DEFAULT 0")
        except Exception:
            pass
        # Migration: сколько из доставки реально уходит в СДЭК (тариф +
        # страховка + НДС). У заказов до августа 2026 колонка пустая —
        # отчёты для них выводят транзит по старой формуле
        for table in ("purchases", "pending_deliveries"):
            try:
                await db.execute(
                    f"ALTER TABLE {table} ADD COLUMN delivery_cost REAL DEFAULT 0")
            except Exception:
                pass
        # Migration: оценка доставки при оформлении — когда СДЭК начислит
        # фактическую сумму, она встаёт в delivery_cost (db.apply_actual_delivery)
        try:
            await db.execute("ALTER TABLE purchases ADD COLUMN delivery_cost_est REAL DEFAULT NULL")
        except Exception:
            pass
        # Migration: получатель для накладной СДЭК — ФИО и телефон
        for col in ("recipient_name TEXT DEFAULT NULL",
                    "recipient_phone TEXT DEFAULT NULL",
                    "pvz_code TEXT DEFAULT NULL",
                    # Когда спросили клиента, почему не оплатил (см.
                    # handlers/pending_nudge.py) — чтобы не спросить дважды
                    "nudged_at TIMESTAMP DEFAULT NULL"):
            try:
                await db.execute(f"ALTER TABLE pending_deliveries ADD COLUMN {col}")
            except Exception:
                pass
        # Расходы: пластик, упаковка и прочее. Вычитаются из чистой прибыли
        # до дележа — материалы оплачиваются из общего котла
        await db.execute("""
            CREATE TABLE IF NOT EXISTS expenses (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                spent_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                category   TEXT NOT NULL,
                amount     REAL NOT NULL,
                comment    TEXT,
                user_id    INTEGER,
                user_name  TEXT
            )
        """)
        async with db.execute("PRAGMA table_info(expenses)") as cur:
            expense_columns = {r[1] for r in await cur.fetchall()}
        if "paid_by" not in expense_columns:
            await db.execute("ALTER TABLE expenses ADD COLUMN paid_by TEXT")
        # Недоплаченное при расчёте (не хватило свободных денег) переносится
        # в следующий период — храним его в самой записи расчёта
        async with db.execute("PRAGMA table_info(settlements)") as cur:
            settlement_columns = {r[1] for r in await cur.fetchall()}
        for column in ("carry_owner", "carry_partner"):
            if column not in settlement_columns:
                await db.execute(f"ALTER TABLE settlements ADD COLUMN {column} REAL NOT NULL DEFAULT 0")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS expense_categories (
                name     TEXT PRIMARY KEY,
                position INTEGER DEFAULT 0
            )
        """)
        # На что расход (решение Дани 28.10.2026): физтовары делятся 60/40,
        # цифра 80/20, общее 50/50 (services/payout.py). У статьи — тип по
        # умолчанию, у самого расхода — выбранный при вводе
        for table in ("expense_categories", "expenses"):
            try:
                await db.execute(f"ALTER TABLE {table} ADD COLUMN purpose TEXT NOT NULL "
                                 "DEFAULT 'physical'")
                if table == "expense_categories":
                    await db.execute("UPDATE expense_categories SET purpose = 'general' "
                                     "WHERE name IN ('Развитие', 'Корпоратив')")
                else:
                    await db.execute("UPDATE expenses SET purpose = 'general' "
                                     "WHERE category IN ('Развитие', 'Корпоратив')")
            except Exception:
                pass
        await db.execute("INSERT OR IGNORE INTO expense_categories (name, position, purpose) "
                         "VALUES ('Сервисы курса', 99, 'digital')")
        for pos, name in enumerate(("Пластик", "Упаковка", "Поп-фильтр")):
            await db.execute(
                "INSERT OR IGNORE INTO expense_categories (name, position) VALUES (?, ?)",
                (name, pos),
            )
        # Расходники под физические товары (см. handlers/consumables.py) —
        # свои у каждого админа: коробка (общая на микрофоны+кейсы) и
        # поп-фильтр (только на микрофоны). Раньше остаток был общим на
        # ключ — пересоздаём под учёт по человеку (расход по новой логике
        # ещё не успел пойти, терять нечего).
        cur = await db.execute("PRAGMA table_info(consumables)")
        cols = [r[1] for r in await cur.fetchall()]
        if cols and "user_id" not in cols:
            await db.execute("DROP TABLE consumables")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS consumables (
                user_id INTEGER NOT NULL,
                key     TEXT NOT NULL,
                name    TEXT NOT NULL,
                qty     INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, key)
            )
        """)
        # Строки заранее не заводим: расходники есть у того, кто печатает и
        # отправляет, а это не обязательно все админы. Строка появляется,
        # когда человек первый раз пополняет запас или списывает расход.
        # Отзывы клиентов. Раньше отзыв только пересылался админам и нигде
        # не оседал — посмотреть их все было негде, а сообщение в чате
        # легко теряется. Текст храним у себя, вложение — ссылкой на
        # file_id основного бота (у админского бота свои id, см. relay_media).
        await db.execute("""
            CREATE TABLE IF NOT EXISTS reviews (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id    INTEGER NOT NULL,
                username   TEXT,
                first_name TEXT,
                order_id   INTEGER,
                product_id INTEGER,
                text       TEXT,
                media_kind TEXT,
                file_id    TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Отзыв в магазине (кнопка «Отзывы покупателей» в каталоге): админ
        # публикует отзыв, текст можно поправить — показывается обезличенно
        for col in ("published INTEGER DEFAULT 0", "public_text TEXT", "published_at TIMESTAMP"):
            try:
                await db.execute(f"ALTER TABLE reviews ADD COLUMN {col}")
            except Exception:
                pass
        # Возвраты денег покупателю (кнопка «Провести возврат» в карточке).
        # Сам возврат проводится в кабинете Prodamus — API для него нет;
        # строка появляется, когда админ подтвердил, что заявка оформлена.
        # Один возврат на заказ. created_at — дата возврата: им уменьшается
        # прибыль того периода, когда вернули, а не периода заказа.
        # return_delivery NULL — обратная доставка ещё не известна;
        # stock_returned NULL — ещё не решили, вернулись ли расходники.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS refunds (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id        INTEGER NOT NULL UNIQUE,
                amount          REAL NOT NULL,
                paid            REAL NOT NULL,
                full            INTEGER NOT NULL DEFAULT 1,
                reason          TEXT,
                return_delivery REAL,
                stock_returned  INTEGER,
                client_notified INTEGER NOT NULL DEFAULT 0,
                -- чек в «Мой налог» аннулирован/исправлен; пока NULL —
                -- бот раз в день напоминает (см. handlers.refunds)
                receipt_cancelled_at TIMESTAMP,
                receipt_reminded_at  TIMESTAMP,
                created_by_id   INTEGER,
                created_by_name TEXT,
                created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Как вернули деньги: prodamus — заявкой в кабинете Prodamus,
        # transfer — переводом клиенту со счёта проекта
        try:
            await db.execute("ALTER TABLE refunds ADD COLUMN method TEXT DEFAULT 'prodamus'")
        except Exception:
            pass
        # Порядок товаров в каталоге (меньше — выше). NULL у старых товаров
        # заполняется их id, чтобы исходный порядок не поменялся.
        try:
            await db.execute("ALTER TABLE products ADD COLUMN sort_order INTEGER DEFAULT NULL")
        except Exception:
            pass
        await db.execute("UPDATE products SET sort_order = id WHERE sort_order IS NULL")
        # Курс (категория infobiz, в интерфейсе — «Курс»): один товар, внутри
        # опции — съёмка, монтаж, пакет. sections — какие разделы открывает
        # опция (через запятую); price — цена предпродажи, price_full — после
        # config.COURSE_FULL_PRICE_FROM. Цена выбирается по дате, без расписаний.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS course_options (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                slug       TEXT NOT NULL UNIQUE,
                title      TEXT NOT NULL,
                sections   TEXT NOT NULL,
                price      INTEGER NOT NULL,
                price_full INTEGER NOT NULL,
                position   INTEGER NOT NULL DEFAULT 0,
                review_bonus INTEGER NOT NULL DEFAULT 0
            )
        """)
        # Доступ к разделу курса. Одна строка на человека и раздел — повторный
        # вебхук и докупка второго раздела ничего не задваивают и не перетирают.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS course_access (
                user_id     INTEGER NOT NULL,
                section     TEXT NOT NULL,
                purchase_id INTEGER,
                granted_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                revoked_at  TIMESTAMP,
                PRIMARY KEY (user_id, section)
            )
        """)
        # Просмотры уроков: запуск ролика урока
        # (мини-приложение: плеер Bunny → /api/course/view). По ним считается возврат за
        # непросмотренные уроки (оферта, п. 7.10.2)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS course_lesson_views (
                user_id  INTEGER NOT NULL,
                section  TEXT NOT NULL,
                lesson   INTEGER NOT NULL,
                first_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                licenses INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY (user_id, section, lesson)
            )
        """)
        # Сообщения покупателям об открытии уроков (handlers/course_open.py):
        # по строке на человека и волну, чтобы при перезапуске не прислать дважды
        await db.execute("""
            CREATE TABLE IF NOT EXISTS course_open_notices (
                user_id INTEGER NOT NULL,
                wave    TEXT NOT NULL,
                ok      INTEGER NOT NULL DEFAULT 1,
                sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, wave)
            )
        """)
        # Взаиморасчёт как в Splitwise (services/settle.py): деньги проекта
        # лежат и у Дани (Альфа: Prodamus, ЮKassa), и у Миши (PayAnyWay,
        # lava.top, переводы ему). source у выплаты — чьими деньгами
        # заплачена, payer у налога — кто его заплатил, переводы между нами —
        # partner_transfers
        await db.execute("""
            CREATE TABLE IF NOT EXISTS partner_transfers (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                paid_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                from_who   TEXT NOT NULL,      -- danya | misha
                to_who     TEXT NOT NULL,
                amount     REAL NOT NULL,
                comment    TEXT,
                user_id    INTEGER,
                user_name  TEXT
            )
        """)
        # Строки финансового листа без движения денег по счёту проекта
        # (взаимозачёты) — раньше заводилась вручную при сверке с банком
        await db.execute("CREATE TABLE IF NOT EXISTS cashflow_noncash"
                         "(code TEXT PRIMARY KEY, reason TEXT NOT NULL)")
        # Продажи вне бота (/sale): оплата переводом, например от юрлица.
        # Покупка в purchases с кодом b2b-<id>, без комиссии; доступ к курсу —
        # подарочной ссылкой (course_gifts), чек — бот или вручную
        await db.execute("""
            CREATE TABLE IF NOT EXISTS manual_sales (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                purchase_id  INTEGER,
                option_id    INTEGER,
                amount       REAL NOT NULL,
                buyer_kind   TEXT NOT NULL,          -- person | legal
                buyer_inn    TEXT,
                buyer_name   TEXT,
                wallet       TEXT NOT NULL,          -- misha | danya — кому пришли деньги
                receipt      TEXT NOT NULL,          -- bot | self
                receipt_uuid TEXT,
                receipt_url  TEXT,
                gift_token   TEXT,
                payout_id    INTEGER,
                created_by   INTEGER,
                created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                product_id   INTEGER
            )
        """)
        try:
            await db.execute("ALTER TABLE manual_sales ADD COLUMN product_id INTEGER")
        except Exception:
            pass
        # Курс в подарок: покупатель отдаёт доступ по ссылке t.me/<бот>?start=gift_<token>
        # (handlers/course_gift.py). Доступ покупателя придержан, получатель
        # открывает ссылку — и разделы этой покупки открываются ему.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS course_gifts (
                token       TEXT PRIMARY KEY,
                purchase_id INTEGER NOT NULL,
                buyer_id    INTEGER NOT NULL,
                sections    TEXT NOT NULL,
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                claimed_by  INTEGER,
                claimed_at  TIMESTAMP,
                recipient   TEXT
            )
        """)
        # recipient — username получателя (без @, в нижнем регистре): подарок
        # с ником открывается только ему; NULL — открытый, кто первым откроет
        try:
            await db.execute("ALTER TABLE course_gifts ADD COLUMN recipient TEXT")
        except Exception:
            pass
        # Бесплатный заказ для блогера (handlers/blogger_order.py): админ
        # в malimadmins даёт /blogger @ник, бот выдаёт ссылку
        # t.me/<бот>?start=blog_<token>. Один заказ из одного товара;
        # username — ник без @ в нижнем регистре, user_id — кто открыл.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS blogger_invites (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                token        TEXT UNIQUE NOT NULL,
                username     TEXT NOT NULL,
                created_by   INTEGER,
                created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                user_id      INTEGER,
                opened_at    TIMESTAMP,
                used_at      TIMESTAMP,
                order_code   TEXT,
                cancelled_at TIMESTAMP
            )
        """)
        try:
            await db.execute("ALTER TABLE pending_deliveries ADD COLUMN blogger TEXT DEFAULT NULL")
        except Exception:
            pass
        # Личная скидка на курс: ссылка t.me/<бот>?start=offer_<token>
        # (handlers/course_offer.py) открывает вариант курса по цене price
        # только человеку user_id и только до valid_until (YYYY-MM-DD по Москве,
        # день включается). Создаёт scripts/make_course_offer.py.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS course_offers (
                token       TEXT PRIMARY KEY,
                option_id   INTEGER NOT NULL,
                price       INTEGER NOT NULL,
                user_id     INTEGER NOT NULL,
                valid_until TEXT NOT NULL,
                note        TEXT,
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        try:   # отменённое /offer_cancel предложение не действует
            await db.execute("ALTER TABLE course_offers ADD COLUMN cancelled_at TIMESTAMP")
        except Exception:
            pass
        # События по личным скидкам (открыл, перешёл к оплате, купил) — для
        # колонки «Заметки» (L) таблицы «База»; synced = 1 — уже записано туда
        await db.execute("""
            CREATE TABLE IF NOT EXISTS course_offer_events (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                token      TEXT NOT NULL,
                user_id    INTEGER NOT NULL,
                kind       TEXT NOT NULL,
                detail     TEXT NOT NULL DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                synced     INTEGER NOT NULL DEFAULT 0,
                UNIQUE (token, kind)
            )
        """)
        # Очередь на личный разбор — первые N покупателей пакета. Место
        # выдаётся одним INSERT … SELECT MAX+1, уникальность position не даст
        # двум одновременным оплатам получить одно и то же место.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS bundle_review_queue (
                position    INTEGER PRIMARY KEY,
                user_id     INTEGER NOT NULL UNIQUE,
                purchase_id INTEGER NOT NULL UNIQUE,
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        try:
            await db.execute("ALTER TABLE purchases ADD COLUMN course_option_id INTEGER DEFAULT NULL")
        except Exception:
            pass
        # Тестовая оплата из админки: доступ без денег и без покупки. test=1
        # такие строки снимает «Сбросить тест»; настоящая оплата их перекрывает.
        try:
            await db.execute("ALTER TABLE course_access ADD COLUMN test INTEGER NOT NULL DEFAULT 0")
        except Exception:
            pass
        # Цена опции с COURSE_MID_PRICE_FROM до COURSE_FULL_PRICE_FROM.
        # NULL — середина между price и price_full
        try:
            await db.execute("ALTER TABLE course_options ADD COLUMN price_mid INTEGER DEFAULT NULL")
        except Exception:
            pass
        # VIP: опция даёт ещё личный созвон с автором (call_bonus=1)
        try:
            await db.execute("ALTER TABLE course_options ADD COLUMN call_bonus INTEGER NOT NULL DEFAULT 0")
        except Exception:
            pass
        # Кто открывал карточку товара (не курса) — для таблицы заинтересованных
        # (services/leads_sheet.py). Строка на человека и товар.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS product_views (
                user_id    INTEGER NOT NULL,
                product_id INTEGER NOT NULL,
                first_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                views      INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY (user_id, product_id)
            )
        """)
        # Кто открывал курс (экран в боте или приложение) — для «смотрели, но не купили».
        # Строка на человека: первый и последний раз, сколько раз, откуда.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS course_views (
                user_id  INTEGER PRIMARY KEY,
                first_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                views    INTEGER NOT NULL DEFAULT 1,
                source   TEXT
            )
        """)
        # Квест «Собери свой ролик» (вкладка «Практика»): воронка демки —
        # открыл демку → собрал хук → поделился (handlers/quest.py). Прогресс
        # самих миссий — в Telegram CloudStorage у ученика, здесь его нет.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS quest_events (
                user_id  INTEGER NOT NULL,
                kind     TEXT NOT NULL,
                first_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                times    INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY (user_id, kind)
            )
        """)
        # Переходы с сайта malimabi.com: кнопка «Купить» → t.me/<бот>?start=site_…
        # (handlers/site_links.py). Сайт сам ничего не считает — считаем здесь:
        # нажал «Старт» (first_at), дошёл до экрана оплаты после согласия (opened_at).
        await db.execute("""
            CREATE TABLE IF NOT EXISTS site_clicks (
                user_id   INTEGER NOT NULL,
                link      TEXT NOT NULL,
                first_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                times     INTEGER NOT NULL DEFAULT 1,
                opened_at TIMESTAMP,
                PRIMARY KEY (user_id, link)
            )
        """)
        # Счётчик самого сайта (POST /site-event, handlers/site_links.py): визит —
        # случайный номер вкладки (vid), ни cookie, ни IP, ни имён. ref — только домен.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS site_events (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                vid          TEXT NOT NULL,
                event        TEXT NOT NULL,
                detail       TEXT,
                at           TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                ref          TEXT,
                utm_source   TEXT,
                utm_medium   TEXT,
                utm_campaign TEXT,
                utm_content  TEXT,
                width        INTEGER
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_site_events_vid ON site_events(vid)")
        # Визит с сайта → кто нажал «Старт» в боте (хвост _v<vid> в ссылке)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS site_visit_users (
                vid     TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                link    TEXT NOT NULL,
                at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Заказы по курсу — то, что мы должны клиенту исполнить: разбор ролика
        # (kind=review) и созвон VIP (kind=call). Номер для людей — «К-{id}».
        # status: review — open → done; call — open → scheduled → done | missed;
        # любой — cancelled. due_at — до какого числа сделать (YYYY-MM-DD, МСК).
        await db.execute("""
            CREATE TABLE IF NOT EXISTS course_orders (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                kind             TEXT NOT NULL,
                user_id          INTEGER NOT NULL,
                test             INTEGER NOT NULL DEFAULT 0,
                status           TEXT NOT NULL DEFAULT 'open',
                created_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                due_at           TEXT NOT NULL,
                link             TEXT,
                question         TEXT,
                scheduled_at     TEXT,
                done_at          TIMESTAMP,
                done_by          TEXT,
                result           TEXT,
                reminded_day_at  TIMESTAMP,
                reminded_hour_at TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS course_order_messages (
                order_id   INTEGER NOT NULL,
                chat_id    INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                PRIMARY KEY (chat_id, message_id)
            )
        """)
        # Разовые напоминания клиентам по курсу (прислать ролик, запросить созвон)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS course_nudges (
                user_id INTEGER NOT NULL,
                kind    TEXT NOT NULL,
                sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, kind)
            )
        """)
        # Право на созвон VIP: одно на покупку, использовать до expires_at
        # (2 месяца с оплаты). requested_at — человек попросил договориться,
        # done_at — созвон проведён (отмечают админы).
        await db.execute("""
            CREATE TABLE IF NOT EXISTS course_calls (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id      INTEGER NOT NULL,
                purchase_id  INTEGER,
                test         INTEGER NOT NULL DEFAULT 0,
                created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                expires_at   TEXT NOT NULL,
                requested_at TIMESTAMP,
                done_at      TIMESTAMP
            )
        """)
        # Опрос покупателей курса (handlers/course_survey.py)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS course_survey (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     INTEGER NOT NULL,
                grp         INTEGER NOT NULL,
                test        INTEGER NOT NULL DEFAULT 0,
                stage       TEXT NOT NULL DEFAULT 'await',
                reason      TEXT,
                rating      INTEGER,
                answer      TEXT,
                publish     INTEGER,
                sent_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                answered_at TIMESTAMP,
                done_at     TIMESTAMP,
                answer_q    TEXT,
                rating_in_text INTEGER NOT NULL DEFAULT 0
            )
        """)
        for col in ("answer_q TEXT", "rating_in_text INTEGER NOT NULL DEFAULT 0"):
            try:
                await db.execute(f"ALTER TABLE course_survey ADD COLUMN {col}")
            except Exception:
                pass   # колонка уже есть
        # Одна карточка опроса на человека у каждого админа — обновляется по ходу ответов
        await db.execute("""
            CREATE TABLE IF NOT EXISTS course_survey_cards (
                survey_id  INTEGER NOT NULL,
                chat_id    INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                PRIMARY KEY (survey_id, chat_id)
            )
        """)
        # Заявки на личный разбор из вкладки «Разбор» мини-приложения
        await db.execute("""
            CREATE TABLE IF NOT EXISTS course_review_requests (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id    INTEGER NOT NULL,
                link       TEXT NOT NULL,
                question   TEXT,
                test       INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Переходы по нашим ссылкам на оплату (/pay/…) — строка на заказ
        # (order_num). provider — куда отправили; paid_at — когда пришла
        # оплата; backup_sent_at — когда предложили запасную ссылку ЮKassa
        await db.execute("""
            CREATE TABLE IF NOT EXISTS pay_clicks (
                order_num       TEXT PRIMARY KEY,
                user_id         INTEGER NOT NULL,
                amount          INTEGER NOT NULL,
                name            TEXT NOT NULL,
                provider        TEXT NOT NULL,
                clicks          INTEGER NOT NULL DEFAULT 1,
                clicked_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                paid_at         TIMESTAMP,
                paid_payment_id TEXT,
                backup_sent_at  TIMESTAMP
            )
        """)
        # manual — заказ ведёт админ в личке (ссылку отправил сам): бот
        # клиенту не напоминает (record_pay_click)
        try:
            await db.execute("ALTER TABLE pay_clicks ADD COLUMN manual INTEGER DEFAULT 0")
        except Exception:
            pass
        # reminder_sent_at — когда через час после перехода напомнили об оплате
        # (handlers/pay_router._send_reminders), один раз на заказ
        try:
            await db.execute("ALTER TABLE pay_clicks ADD COLUMN reminder_sent_at TIMESTAMP")
        except Exception:
            pass
        # Платежи ЮKassa, созданные ботом: по ним опрашиваем статус и по
        # ним же узнаём магазин (kind) для уведомления
        await db.execute("""
            CREATE TABLE IF NOT EXISTS npd_receipts (
                payment_id   TEXT PRIMARY KEY,
                user_id      INTEGER,
                name         TEXT NOT NULL,
                amount       REAL NOT NULL,
                paid_at      TEXT,
                status       TEXT NOT NULL DEFAULT 'pending',
                receipt_uuid TEXT,
                attempts     INTEGER NOT NULL DEFAULT 0,
                error        TEXT,
                created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                issued_at    TIMESTAMP,
                cancelled_at TIMESTAMP
            )
        """)
        # Чеки «Мой налог» за оплаты ЮKassa (services/npd_receipts.py).
        # status: pending → issued → cancelled; failed — не вышло, повторяем.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS yk_payments (
                id               TEXT PRIMARY KEY,
                order_num        TEXT NOT NULL,
                kind             TEXT NOT NULL,
                amount           INTEGER NOT NULL,
                confirmation_url TEXT,
                status           TEXT NOT NULL DEFAULT 'pending',
                income           REAL,
                created_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                checked_at       TIMESTAMP,
                done_at          TIMESTAMP
            )
        """)
        # Оплаты PayAnyWay, созданные ботом: номер оплаты → заказ и сумма.
        # Уведомление сверяем с этой строкой (сумму в форме можно подменить)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS paw_payments (
                id           TEXT PRIMARY KEY,
                order_num    TEXT NOT NULL,
                kind         TEXT NOT NULL,
                amount       INTEGER NOT NULL,
                name         TEXT,
                url          TEXT,
                status       TEXT NOT NULL DEFAULT 'pending',
                operation_id TEXT,
                created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                done_at      TIMESTAMP
            )
        """)
        # Оплаты lava.top (зарубежные карты, цифра): счёт → заказ, суммы в
        # рублях (наша цена) и долларах, курс ЦБ на момент счёта
        await db.execute("""
            CREATE TABLE IF NOT EXISTS lava_payments (
                id         TEXT PRIMARY KEY,
                order_num  TEXT NOT NULL,
                kind       TEXT NOT NULL,
                amount_rub INTEGER NOT NULL,
                amount_usd INTEGER NOT NULL,
                rate       REAL,
                email      TEXT,
                name       TEXT,
                url        TEXT,
                status     TEXT NOT NULL DEFAULT 'pending',
                paid_rub   INTEGER,
                fee_usd    REAL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                done_at    TIMESTAMP
            )
        """)
        # Вывод: с баланса PayAnyWay или lava.top (оба сами не переводят)
        try:
            await db.execute("ALTER TABLE paw_withdrawals ADD COLUMN provider TEXT DEFAULT 'payanyway'")
        except Exception:
            pass
        # Чек — в «Мой налог» Дани (danya) или Миши (misha, оплаты lava.top)
        try:
            await db.execute("ALTER TABLE npd_receipts ADD COLUMN account TEXT DEFAULT 'danya'")
        except Exception:
            pass
        # Email покупателя — нужен только lava.top; подставляем в его же оплаты
        try:
            await db.execute("ALTER TABLE users ADD COLUMN email TEXT")
        except Exception:
            pass
        # Вывод денег с баланса PayAnyWay (он не переводит сам — выводят
        # вручную): в таблице строка pawout-N, «Лежит на балансе PayAnyWay»
        await db.execute("""
            CREATE TABLE IF NOT EXISTS paw_withdrawals (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                paid_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                amount    REAL NOT NULL,
                comment   TEXT,
                user_id   INTEGER,
                user_name TEXT,
                provider  TEXT DEFAULT 'payanyway',
                fee       REAL NOT NULL DEFAULT 0
            )
        """)
        # amount — сколько списано с баланса, fee — сколько из этого взял сервис
        # (PayAnyWay берёт комиссию при выводе, а не с оплаты)
        try:
            await db.execute("ALTER TABLE paw_withdrawals ADD COLUMN fee REAL NOT NULL DEFAULT 0")
        except Exception:
            pass
        # /help: вопрос клиента улетает всем админам, ответ — Reply на него в
        # админском боте. Строка на каждую отправленную копию (у каждого
        # админа свой message_id той же копии) — так реплай любого из них
        # находит нужного клиента. Переживает рестарт бота — вопрос могут
        # прочитать не сразу.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS support_messages (
                chat_id    INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                user_id    INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (chat_id, message_id)
            )
        """)
        # Виджеты «Заказы в работе» (Bot API 10.4, handlers/order_widget.py):
        # какие заказы в каком сообщении — чтобы перерисовать состояние,
        # когда заказ меняется кнопкой в виджете или в обычной карточке
        # «Мой заказ» у клиента (handlers/client_order_widget.py): одно живое
        # сообщение на заказ и этап, который в нём показан
        await db.execute("""
            CREATE TABLE IF NOT EXISTS client_order_widgets (
                order_id   INTEGER PRIMARY KEY,
                chat_id    INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                stage      INTEGER NOT NULL,
                sent_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS order_widgets (
                chat_id    INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                order_ids  TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (chat_id, message_id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS admin_command_messages (
                command    TEXT NOT NULL,
                chat_id    INTEGER NOT NULL,
                user_id    INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (command, chat_id, user_id, message_id)
            )
        """)
        # Оплаченные счета СДЭК. СДЭК работает постоплатой: сначала возит,
        # потом выставляет счёт — его и записываем. Стоимость самих
        # накладных сюда НЕ пишется, она считается из заказов.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS cdek_adjustments (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                adj_date   TIMESTAMP NOT NULL,
                amount     REAL NOT NULL,
                comment    TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Поправки к начисленному СДЭК по акту сверки: то, чего бот не видит
        # в накладных (отправки из кабинета вручную, накладные без данных в API)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS cdek_payments (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                paid_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                amount    REAL NOT NULL,
                comment   TEXT,
                user_id   INTEGER,
                user_name TEXT
            )
        """)
        # Фактически заплаченный НПД (налог самозанятого) — в отличие от
        # accrued-оценки в «Взаиморасчёте», это реальные платежи в «Мой
        # налог», нужны для кассового остатка (см. handlers/finance.py).
        await db.execute("""
            CREATE TABLE IF NOT EXISTS npd_payments (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                paid_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                amount    REAL NOT NULL,
                comment   TEXT,
                user_id   INTEGER,
                user_name TEXT
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS npd_assessments (
                month TEXT PRIMARY KEY,
                amount REAL NOT NULL CHECK(amount >= 0),
                updated_by INTEGER,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        async with db.execute("PRAGMA table_info(npd_payments)") as cur:
            npd_columns = {row[1] for row in await cur.fetchall()}
        if "tax_month" not in npd_columns:
            await db.execute("ALTER TABLE npd_payments ADD COLUMN tax_month TEXT")
        # Старые отметки хранили налоговый месяц в дате платежа.
        await db.execute("""UPDATE npd_payments
            SET tax_month = strftime('%Y-%m', datetime(paid_at, '+3 hours'))
            WHERE tax_month IS NULL""")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS finance_reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scheduled_at TEXT NOT NULL UNIQUE,
                data_json TEXT NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS finance_report_deliveries (
                report_id INTEGER NOT NULL,
                admin_id INTEGER NOT NULL,
                PRIMARY KEY(report_id, admin_id)
            )
        """)
        await db.execute("""CREATE TABLE IF NOT EXISTS finance_report_schedule (
            id INTEGER PRIMARY KEY CHECK(id=1), next_at TEXT NOT NULL
        )""")
        # Еженедельная сводка по незавершённым заказам (services/pending_report.py):
        # когда отправили последнюю — чтобы после перезапуска не прислать дважды
        await db.execute("""CREATE TABLE IF NOT EXISTS pending_report_schedule (
            id INTEGER PRIMARY KEY CHECK(id=1), last_at TEXT NOT NULL
        )""")
        # Фактические выплаты Мише/Дане с общего счёта — без этого «Кассовый
        # остаток» не знает, что часть уже посчитанной прибыли реально
        # забрали, и посчитает остаток завышенным.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS payouts (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                paid_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                recipient TEXT NOT NULL,
                amount    REAL NOT NULL,
                comment   TEXT,
                user_id   INTEGER,
                user_name TEXT
            )
        """)
        # Таблица первой версии счёта — она была под предоплату, а СДЭК
        # так не работает. Пустую убираем, чтобы не путалась; если в ней
        # что-то есть, оставляем как есть и разбираемся руками.
        try:
            async with db.execute("SELECT COUNT(*) FROM cdek_account") as cur:
                if (await cur.fetchone())[0] == 0:
                    await db.execute("DROP TABLE cdek_account")
        except Exception:
            pass
        # Взаиморасчёт: чьими деньгами выплата и кто заплатил налог (services/settle.py)
        for sql in ("ALTER TABLE payouts ADD COLUMN source TEXT NOT NULL DEFAULT 'danya'",
                    "ALTER TABLE npd_payments ADD COLUMN payer TEXT NOT NULL DEFAULT 'danya'"):
            try:
                await db.execute(sql)
            except Exception:
                pass
        # Отметки печати по каждому исполнителю: в разделённом заказе каждый
        # отмечает свою часть, и заказ считается распечатанным, когда отметились все
        await db.execute("""
            CREATE TABLE IF NOT EXISTS order_prints (
                order_id   INTEGER NOT NULL,
                user_id    INTEGER NOT NULL,
                user_name  TEXT,
                printed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (order_id, user_id)
            )
        """)
        # Migration: какие именно позиции отмечены (",1,3,"). Пусто в старых
        # строках — значит отмечена вся своя часть заказа
        try:
            await db.execute("ALTER TABLE order_prints ADD COLUMN positions TEXT DEFAULT NULL")
        except Exception:
            pass
        # Migration: согласие на обработку персональных данных. Пока не принято,
        # каталог не показываем; deep-link payload держим до принятия.
        for col in ("policy_accepted_at TIMESTAMP DEFAULT NULL",
                    "pending_payload TEXT DEFAULT NULL"):
            try:
                await db.execute(f"ALTER TABLE users ADD COLUMN {col}")
            except Exception:
                pass
        # Заказы (физтовары) — для кнопки «Взял заказ» и подписи исполнителя.
        # Таблица создаётся ДО миграций ниже: они добавляют ей колонки, а на
        # чистой базе добавлять было бы нечему — ALTER молча проглатывался бы
        # except'ом, и заказы остались бы без половины полей.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                product_id INTEGER,
                prodamus_order_id TEXT,
                summary TEXT,
                assignee_id INTEGER DEFAULT NULL,
                assignee_name TEXT DEFAULT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Копии уведомления о заказе в чатах админов (чтобы синхронно проставлять исполнителя)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS order_messages (
                order_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL
            )
        """)
        # Migration: структурированные ответы заказа (для гибкой аналитики по цвету/текстуре/…)
        try:
            await db.execute("ALTER TABLE orders ADD COLUMN rounds_json TEXT DEFAULT NULL")
        except Exception:
            pass
        # Migration: отметка об отправке заказа
        for col in ("shipped_at TEXT DEFAULT NULL",
                    "shipped_by_id INTEGER DEFAULT NULL",
                    "shipped_by_name TEXT DEFAULT NULL"):
            try:
                await db.execute(f"ALTER TABLE orders ADD COLUMN {col}")
            except Exception:
                pass
        # Migration: когда клиенту сообщили, что посылка приехала в ПВЗ
        try:
            await db.execute("ALTER TABLE orders ADD COLUMN arrived_notified_at TIMESTAMP DEFAULT NULL")
        except Exception:
            pass
        # Migration: чем закончилась доставка по данным СДЭК — вручена
        # (DELIVERED) или нет (NOT_DELIVERED, посылка уходит обратно)
        # keep_until — до какого времени посылка бесплатно ждёт в пункте выдачи
        # cdek_actual_cost — сколько СДЭК реально начислил за накладную
        # (delivery_detail.total_sum: тариф, страховка, НДС по договору, хранение);
        # NULL — ещё не знаем, тогда в учёте наша оценка при оформлении
        for col in ("delivered_at TIMESTAMP DEFAULT NULL", "cdek_final TEXT DEFAULT NULL",
                    "keep_until TIMESTAMP DEFAULT NULL", "cdek_actual_cost REAL DEFAULT NULL",
                    # cdek_return_cost — обратная накладная, если посылку не забрали
                    "cdek_return_cost REAL DEFAULT NULL",
                    # keep_reminded_for — срок хранения, о котором уже напомнили
                    # за 2 дня (продлит СДЭК срок — напомним о новом)
                    "keep_reminded_for TEXT DEFAULT NULL",
                    # covered_delivery_cost_est — наша оценка доставки повтора до того,
                    # как её заменила фактическая сумма СДЭК
                    "covered_delivery_cost_est REAL DEFAULT NULL"):
            try:
                await db.execute(f"ALTER TABLE orders ADD COLUMN {col}")
            except Exception:
                pass
        # Migration: кто печатает заказ. В заказе с разными позициями печатать
        # могут оба — тогда он должен быть виден у обоих, а не только
        # у одного исполнителя. Формат: ",id,id,"
        try:
            await db.execute("ALTER TABLE orders ADD COLUMN printer_ids TEXT DEFAULT NULL")
        except Exception:
            pass
        # Migration: кто печатает КАЖДУЮ позицию — JSON-список ников по порядку.
        # Нужен, чтобы позицию можно было передать отдельно, а не весь заказ.
        try:
            await db.execute("ALTER TABLE orders ADD COLUMN routing_json TEXT DEFAULT NULL")
        except Exception:
            pass
        # Migration: этап «распечатал» между «взял в работу» и «отправил»
        for col in ("printed_at TIMESTAMP DEFAULT NULL",
                    "printed_by_id INTEGER DEFAULT NULL",
                    "printed_by_name TEXT DEFAULT NULL"):
            try:
                await db.execute(f"ALTER TABLE orders ADD COLUMN {col}")
            except Exception:
                pass
        # Migration: количество позиций в покупке — для отчёта «по товарам».
        # Раньше «6 шт.» означало 6 покупок, хотя в одной могло быть 2 микрофона.
        try:
            await db.execute("ALTER TABLE purchases ADD COLUMN quantity INTEGER DEFAULT 1")
        except Exception:
            pass
        else:
            # Разовый пересчёт прошлых покупок: количество позиций лежит
            # в заказе, в rounds_json — по одному кругу ответов на позицию
            async with db.execute(
                "SELECT prodamus_order_id, rounds_json FROM orders "
                "WHERE rounds_json IS NOT NULL AND prodamus_order_id IS NOT NULL"
            ) as cur:
                rows = await cur.fetchall()
            for payment_id, rounds_json in rows:
                try:
                    qty = max(1, len([r for r in json.loads(rounds_json) if r]))
                except Exception:
                    continue
                if qty > 1:
                    await db.execute(
                        "UPDATE purchases SET quantity = ? WHERE telegram_payment_id = ?",
                        (qty, payment_id),
                    )
        # Migration: получатель прямо в заказе. В pending_deliveries эти поля
        # тоже есть, но та строка удаляется сразу после оплаты — значит,
        # для отчётов и выгрузки данные надо копировать в orders.
        for col in ("recipient_name TEXT DEFAULT NULL",
                    "recipient_phone TEXT DEFAULT NULL",
                    "pvz_code TEXT DEFAULT NULL"):
            try:
                await db.execute(f"ALTER TABLE orders ADD COLUMN {col}")
            except Exception:
                pass
        # Migration: собственный номер заказа магазина (malimabi-store-001)
        try:
            await db.execute("ALTER TABLE orders ADD COLUMN order_code TEXT DEFAULT NULL")
        except Exception:
            pass
        # Migration: номер заказа в СДЭК (uuid + трек-номер) и telegram-файл
        # наклейки ШК — чтобы повторное нажатие кнопки не гоняло СДЭК заново
        for col in ("cdek_uuid TEXT DEFAULT NULL", "cdek_number TEXT DEFAULT NULL",
                    "cdek_barcode_file_id TEXT DEFAULT NULL"):
            try:
                await db.execute(f"ALTER TABLE orders ADD COLUMN {col}")
            except Exception:
                pass
        # Однократная привязка старых заказов, включая попытки без UUID:
        # СДЭК мог принять запрос до таймаута, повтор ищет его на том же договоре.
        async with db.execute("PRAGMA table_info(orders)") as cur:
            order_columns = {row[1] for row in await cur.fetchall()}
        if "cdek_contract" not in order_columns:
            await db.execute("ALTER TABLE orders ADD COLUMN cdek_contract TEXT")
            if existing_cdek_contract:
                await db.execute("UPDATE orders SET cdek_contract = ?",
                                 (existing_cdek_contract,))
        # Строка о чеке «Мой налог» в карточке заказа (оплаты ЮKassa) и
        # уведомления о продаже курса/цифры, которые потом дописываем
        # строкой о чеке (services/npd_receipts.update_sale_messages)
        try:
            await db.execute("ALTER TABLE orders ADD COLUMN receipt_line TEXT DEFAULT NULL")
        except Exception:
            pass
        await db.execute("""
            CREATE TABLE IF NOT EXISTS sale_messages (
                payment_id TEXT NOT NULL,
                chat_id    INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                text       TEXT NOT NULL,
                PRIMARY KEY (payment_id, chat_id)
            )
        """)
        # Все уведомления о продаже (любой способ оплаты): на них ответом
        # приходят карточки заказов курса — созвон VIP, разбор (course_orders)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS sale_notices (
                payment_id TEXT NOT NULL,
                chat_id    INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                PRIMARY KEY (payment_id, chat_id)
            )
        """)
        # Продажи до появления sale_notices: номера сообщений были только у ЮKassa
        await db.execute("""INSERT OR IGNORE INTO sale_notices (payment_id, chat_id, message_id)
                            SELECT payment_id, chat_id, message_id FROM sale_messages""")
        # Заказ для друга (оформляет админ, см. handlers/friend_order.py):
        # friend_by — кто оформил, pickup — самовывоз без накладной СДЭК
        for table in ("pending_deliveries", "orders"):
            for col in ("pickup INTEGER DEFAULT 0", "friend_by TEXT DEFAULT NULL"):
                try:
                    await db.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
                except Exception:
                    pass
        # Повторный заказ по решению администратора: клиент ничего не
        # оплачивает и товар не возвращает, а новую доставку оплачиваем мы.
        # Отдельные поля не смешивают такой заказ с покупками/выручкой.
        for col in ("repeat_of_order_id INTEGER DEFAULT NULL",
                    "repeat_created_by_id INTEGER DEFAULT NULL",
                    "repeat_created_by_name TEXT DEFAULT NULL",
                    "covered_delivery_cost REAL DEFAULT 0"):
            try:
                await db.execute(f"ALTER TABLE orders ADD COLUMN {col}")
            except Exception:
                pass
        # У одного экземпляра заказа может быть только один прямой повтор:
        # это защищает от двойного нажатия. Если повтор тоже оказался плохим,
        # повторяют уже его — получается понятная цепочка.
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_repeat_of "
            "ON orders(repeat_of_order_id) WHERE repeat_of_order_id IS NOT NULL"
        )
        # Migration: вопрос-«распределитель» (по ответу определяется, кто печатает)
        try:
            await db.execute("ALTER TABLE product_questions ADD COLUMN is_router INTEGER DEFAULT 0")
        except Exception:
            pass
        # Migration: распределение по цвету — «Имя: номера» (кто печатает какой цвет)
        try:
            await db.execute("ALTER TABLE products ADD COLUMN order_routing_text TEXT DEFAULT NULL")
        except Exception:
            pass
        # Migration: сообщение клиенту после оплаты (можно редактировать; {order} = номер)
        try:
            await db.execute("ALTER TABLE products ADD COLUMN post_payment_text TEXT DEFAULT NULL")
        except Exception:
            pass
        # Migration: заказ, для которого поставлен пуш отзыва. У физтоваров
        # отсчёт идёт не от оплаты, а от отметки «отправлено» — без order_id
        # нечем было бы отличить повторную постановку (переотправка после
        # отмены) от первой и пуш ушёл бы клиенту дважды.
        try:
            await db.execute("ALTER TABLE review_push_queue ADD COLUMN order_id INTEGER DEFAULT NULL")
        except Exception:
            pass
        # Migration: разные товары в одном заказе («добавить другой товар» в
        # опросе) — JSON-список product_id по каждому раунду, параллельный
        # rounds_json/survey_json. Пусто — считаем, что все раунды одного
        # товара (orders.product_id / pending_deliveries.product_id).
        for table in ("pending_deliveries", "orders"):
            try:
                await db.execute(f"ALTER TABLE {table} ADD COLUMN round_products_json TEXT DEFAULT NULL")
            except Exception:
                pass
        # Варианты товара в наличии (готовые экземпляры: цвет, модель).
        # Если у товара есть варианты, клиент первым шагом опроса выбирает
        # один из тех, что ещё остались; остаток списывается после оплаты.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS product_variants (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                position INTEGER NOT NULL DEFAULT 0,
                name TEXT NOT NULL,
                stock INTEGER NOT NULL DEFAULT 0
            )
        """)
        # Вид товара «Физический в наличии»: для финансов это обычный
        # физтовар (category='physical'), но вместо опроса клиент выбирает
        # позицию из наличия
        try:
            await db.execute("ALTER TABLE products ADD COLUMN in_stock INTEGER DEFAULT 0")
        except Exception:
            pass
        await db.commit()


# --- Products ---

async def get_all_products(active_only=True) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        condition = "WHERE active = 1" if active_only else ""
        async with db.execute(
            f"SELECT * FROM products {condition} ORDER BY COALESCE(sort_order, id), id"
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]


async def get_catalog_products(include_hidden: bool = False) -> list[dict]:
    """Товары каталога. Клиенту не показываем скрытые и распроданные
    товары «из наличия» (у которых все варианты разобраны)."""
    products = await get_all_products(active_only=not include_hidden)
    # У курса цена зависит от опции и даты — в каталоге «от …»
    from services.course import price_for
    for p in products:
        options = await get_course_options(p["id"]) if p.get("category") == "infobiz" else []
        if options:
            p["price_label"] = "от " + f"{min(price_for(o) for o in options):,}".replace(",", " ")
    if include_hidden:
        return products
    return [p for p in products
            if not is_stock_product(p)
            or await get_product_variants(p["id"], in_stock_only=True)]


async def get_product(product_id: int) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        # is_course — у товара есть опции курса: цены, разборы и описание
        # курса живут в course_options, а не в полях инфобиза
        async with db.execute(
            """SELECT p.*, EXISTS(SELECT 1 FROM course_options o WHERE o.product_id = p.id)
                      AS is_course
               FROM products p WHERE p.id = ?""", (product_id,)) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None


async def add_product(name: str, description: str, price: int) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        # Новый товар — в конец каталога
        cursor = await db.execute(
            """INSERT INTO products (name, description, price, active, sort_order)
               VALUES (?, ?, ?, 0, (SELECT COALESCE(MAX(sort_order), 0) + 1 FROM products))""",
            (name, description, price),
        )
        await db.commit()
        return cursor.lastrowid


async def duplicate_product(product_id: int) -> Optional[int]:
    """Копия товара со всеми настройками: описание, цена, файл, фото,
    инструкция, видео, тексты, вопросы опроса. Копия скрыта и стоит в конце
    каталога, к названию дописано «(копия)». Продажи, отзывы и остатки
    не копируются: у вариантов «в наличии» остаток 0."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("PRAGMA table_info(products)") as cur:
            cols = [r[1] for r in await cur.fetchall()
                    if r[1] not in ("id", "name", "active", "sort_order", "created_at")]
        col_sql = ", ".join(f'"{c}"' for c in cols)
        cursor = await db.execute(
            f"""INSERT INTO products (name, active, sort_order, {col_sql})
                SELECT name || ' (копия)', 0,
                       (SELECT COALESCE(MAX(sort_order), 0) + 1 FROM products), {col_sql}
                  FROM products WHERE id = ?""", (product_id,))
        if not cursor.rowcount:
            return None
        new_id = cursor.lastrowid

        async with db.execute("PRAGMA table_info(product_questions)") as cur:
            qcols = [r[1] for r in await cur.fetchall()
                     if r[1] not in ("id", "product_id", "created_at")]
        q_sql = ", ".join(f'"{c}"' for c in qcols)
        await db.execute(
            f"""INSERT INTO product_questions (product_id, {q_sql})
                SELECT ?, {q_sql} FROM product_questions
                 WHERE product_id = ? ORDER BY position, id""", (new_id, product_id))
        await db.execute(
            """INSERT INTO product_variants (product_id, position, name, stock)
               SELECT ?, position, name, 0 FROM product_variants
                WHERE product_id = ? ORDER BY position, id""", (new_id, product_id))
        await db.commit()
        return new_id


async def set_product_file(product_id: int, file_id: str, file_name: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE products SET file_id = ?, file_name = ? WHERE id = ?",
            (file_id, file_name, product_id),
        )
        await db.commit()


async def set_product_photo(product_id: int, photo_id: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE products SET photo_id = ? WHERE id = ?",
            (photo_id, product_id),
        )
        await db.commit()


async def update_product_active(product_id: int, active: bool):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE products SET active = ? WHERE id = ?",
            (1 if active else 0, product_id),
        )
        await db.commit()


async def update_product_name(product_id: int, name: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE products SET name = ? WHERE id = ?", (name, product_id))
        await db.commit()


async def update_product_description(product_id: int, description: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE products SET description = ? WHERE id = ?", (description, product_id))
        await db.commit()


async def update_product_price(product_id: int, price: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE products SET price = ? WHERE id = ?", (price, product_id))
        await db.commit()


async def move_product(product_id: int, direction: int) -> bool:
    """Меняет товар местами с соседом в каталоге. direction: -1 вверх, +1 вниз."""
    products = await get_all_products(active_only=False)
    ids = [p["id"] for p in products]
    if product_id not in ids:
        return False
    i = ids.index(product_id)
    j = i + direction
    if not 0 <= j < len(ids):
        return False
    ids[i], ids[j] = ids[j], ids[i]
    async with aiosqlite.connect(DB_PATH) as db:
        # Перенумеровываем всех подряд — так не бывает одинаковых номеров
        for n, pid in enumerate(ids, 1):
            await db.execute("UPDATE products SET sort_order = ? WHERE id = ?", (n, pid))
        await db.commit()
    return True


async def delete_product(product_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM products WHERE id = ?", (product_id,))
        await db.execute("DELETE FROM product_questions WHERE product_id = ?", (product_id,))
        await db.execute("DELETE FROM product_variants WHERE product_id = ?", (product_id,))
        await db.commit()


# --- Варианты товара в наличии ---

async def get_stock_product_ids() -> set[int]:
    """id товаров «Физический в наличии» — их не печатают, а собирают."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT id FROM products WHERE category = 'physical' AND in_stock = 1"
        ) as cur:
            return {r[0] for r in await cur.fetchall()}


def is_stock_product(product: dict | None) -> bool:
    """Товар вида «Физический в наличии»."""
    return bool(product and product.get("category") == "physical" and product.get("in_stock"))


async def get_product_variants(product_id: int, in_stock_only: bool = False) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cond = " AND stock > 0" if in_stock_only else ""
        async with db.execute(
            f"SELECT * FROM product_variants WHERE product_id = ?{cond} ORDER BY position, id",
            (product_id,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_product_variant(variant_id: int) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM product_variants WHERE id = ?", (variant_id,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def add_product_variant(product_id: int, name: str, stock: int = 1) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT COALESCE(MAX(position), 0) + 1 FROM product_variants WHERE product_id = ?",
            (product_id,),
        ) as cur:
            pos = int((await cur.fetchone())[0])
        cursor = await db.execute(
            "INSERT INTO product_variants (product_id, position, name, stock) VALUES (?, ?, ?, ?)",
            (product_id, pos, name, stock),
        )
        await db.commit()
        return cursor.lastrowid


async def set_variant_stock(variant_id: int, stock: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE product_variants SET stock = ? WHERE id = ?",
                         (max(0, stock), variant_id))
        await db.commit()


async def rename_product_variant(variant_id: int, name: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE product_variants SET name = ? WHERE id = ?", (name, variant_id))
        await db.commit()


async def delete_product_variant(variant_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM product_variants WHERE id = ?", (variant_id,))
        await db.commit()


async def take_variant_stock(variant_id: int) -> bool:
    """Списывает один экземпляр. False — его уже не было (продан дважды)."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "UPDATE product_variants SET stock = stock - 1 WHERE id = ? AND stock > 0",
            (variant_id,),
        )
        await db.commit()
        return cur.rowcount > 0


# --- Вопросы опроса (пошаговый ТЗ физического товара) ---

async def get_product_questions(product_id: int) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM product_questions WHERE product_id = ? ORDER BY position, id",
            (product_id,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def add_product_question(product_id: int, text: str,
                               photo_ids: list | None = None) -> int:
    photo_ids = photo_ids or []
    photos_json = json.dumps(photo_ids, ensure_ascii=False) if photo_ids else None
    photo_id = photo_ids[0] if photo_ids else None
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT COALESCE(MAX(position), 0) + 1 FROM product_questions WHERE product_id = ?",
            (product_id,),
        ) as cur:
            pos = int((await cur.fetchone())[0])
        cursor = await db.execute(
            "INSERT INTO product_questions (product_id, position, text, photo_id, photos_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (product_id, pos, text, photo_id, photos_json),
        )
        await db.commit()
        return cursor.lastrowid


async def get_product_question(question_id: int) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM product_questions WHERE id = ?", (question_id,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def update_product_question(question_id: int, text: str,
                                  photo_ids: list | None = None, change_photos: bool = False):
    """Обновляет текст вопроса. Если change_photos=True — также меняет фото
    (пустой список очистит фото)."""
    async with aiosqlite.connect(DB_PATH) as db:
        if change_photos:
            photo_ids = photo_ids or []
            photos_json = json.dumps(photo_ids, ensure_ascii=False) if photo_ids else None
            photo_id = photo_ids[0] if photo_ids else None
            await db.execute(
                "UPDATE product_questions SET text = ?, photo_id = ?, photos_json = ? WHERE id = ?",
                (text, photo_id, photos_json, question_id),
            )
        else:
            await db.execute(
                "UPDATE product_questions SET text = ? WHERE id = ?", (text, question_id)
            )
        await db.commit()


async def delete_product_question(question_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM product_questions WHERE id = ?", (question_id,))
        await db.commit()


async def set_post_payment_text(product_id: int, text: str | None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE products SET post_payment_text = ? WHERE id = ?", (text, product_id)
        )
        await db.commit()


async def move_product_question(question_id: int, direction: int):
    """Меняет местами вопрос с соседом. direction = -1 (вверх) или +1 (вниз)."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT product_id, position FROM product_questions WHERE id = ?", (question_id,)
        ) as cur:
            row = await cur.fetchone()
        if not row:
            return
        product_id, pos = row["product_id"], row["position"]
        if direction < 0:
            order = "position < ? ORDER BY position DESC"
        else:
            order = "position > ? ORDER BY position ASC"
        async with db.execute(
            f"SELECT id, position FROM product_questions WHERE product_id = ? AND {order} LIMIT 1",
            (product_id, pos),
        ) as cur:
            neighbor = await cur.fetchone()
        if not neighbor:
            return
        await db.execute("UPDATE product_questions SET position = ? WHERE id = ?",
                         (neighbor["position"], question_id))
        await db.execute("UPDATE product_questions SET position = ? WHERE id = ?",
                         (pos, neighbor["id"]))
        await db.commit()


async def set_product_instruction(product_id: int, file_id: str, file_name: str, file_type: str = "document"):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE products SET instruction_file_id = ?, instruction_file_name = ?, instruction_type = ? WHERE id = ?",
            (file_id, file_name, file_type, product_id),
        )
        await db.commit()


async def set_product_video_url(product_id: int, url: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE products SET video_url = ? WHERE id = ?", (url, product_id))
        await db.commit()



async def set_survey_repeat_text(product_id: int, text: str | None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE products SET survey_repeat_text = ? WHERE id = ?", (text, product_id)
        )
        await db.commit()


async def set_survey_delivery_text(product_id: int, text: str | None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE products SET survey_delivery_text = ? WHERE id = ?", (text, product_id)
        )
        await db.commit()


async def set_product_package(product_id: int, weight: int | None, length: int | None,
                              width: int | None, height: int | None):
    """Габариты посылки для товара. None — использовать значения из .env."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """UPDATE products
               SET pkg_weight = ?, pkg_length = ?, pkg_width = ?, pkg_height = ?
               WHERE id = ?""",
            (weight, length, width, height, product_id),
        )
        await db.commit()


def product_package(product: dict | None) -> dict:
    """Габариты товара с откатом к общим значениям из .env."""
    import config
    product = product or {}
    return {
        "weight": product.get("pkg_weight") or config.CDEK_PACKAGE_WEIGHT,
        "length": product.get("pkg_length") or config.CDEK_PACKAGE_LENGTH,
        "width": product.get("pkg_width") or config.CDEK_PACKAGE_WIDTH,
        "height": product.get("pkg_height") or config.CDEK_PACKAGE_HEIGHT,
    }


def combine_packages(packages: list[dict]) -> dict:
    """Несколько коробок склеиваются по узкой стороне в одно грузовое место.

    Вес суммируется, узкие стороны (мин. грань каждой коробки) складываются
    вдоль склейки и дают ШИРИНУ, а две другие грани берутся по максимуму
    среди коробок: большая — длина, средняя — высота.
    """
    weight = sum(p["weight"] for p in packages)
    sorted_dims = [sorted((p["length"], p["width"], p["height"])) for p in packages]
    narrow = sum(d[0] for d in sorted_dims)
    mid = max(d[1] for d in sorted_dims)
    wide = max(d[2] for d in sorted_dims)
    return {"weight": weight, "length": wide, "width": narrow, "height": mid}


async def get_consumables(user_id: int | None = None) -> list[dict]:
    """Остатки расходников. Без user_id — по всем админам сразу."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        if user_id is None:
            cur = await db.execute("SELECT * FROM consumables ORDER BY user_id, key")
        else:
            cur = await db.execute(
                "SELECT * FROM consumables WHERE user_id = ? ORDER BY key", (user_id,))
        return [dict(r) for r in await cur.fetchall()]


async def adjust_consumable(user_id: int, key: str, delta: int) -> int | None:
    """Меняет остаток расходника этого админа на delta (может быть отрицательным).

    Не уходит ниже нуля — недостачу показывает сравнение с очередью
    отправки (handlers/consumables.py), а не отрицательный остаток.
    Строки может не быть: у человека ещё не было этого расходника —
    тогда заводим её. Возвращает новый остаток или None, если ключ чужой.
    """
    names = {"box": "Коробка", "pop_filter": "Поп-фильтр"}
    if key not in names:
        return None
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT qty FROM consumables WHERE user_id = ? AND key = ?", (user_id, key))
        row = await cur.fetchone()
        new_qty = max(0, (row[0] if row else 0) + delta)
        await db.execute(
            "INSERT INTO consumables (user_id, key, name, qty) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(user_id, key) DO UPDATE SET qty = excluded.qty",
            (user_id, key, names[key], new_qty))
        await db.commit()
        return new_qty


async def set_consumable_qty(user_id: int, key: str, qty: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE consumables SET qty = ? WHERE user_id = ? AND key = ?",
            (max(0, int(qty)), user_id, key))
        await db.commit()


async def add_review(user_id: int, username: str | None, first_name: str | None,
                     order_id: int | None, product_id: int | None,
                     text: str | None, media_kind: str | None = None,
                     file_id: str | None = None, created_at: str | None = None) -> int:
    """Сохраняет отзыв. created_at задаём только при переносе старых записей."""
    async with aiosqlite.connect(DB_PATH) as db:
        if created_at:
            cur = await db.execute(
                "INSERT INTO reviews (user_id, username, first_name, order_id, "
                "product_id, text, media_kind, file_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (user_id, username, first_name, order_id, product_id, text,
                 media_kind, file_id, created_at))
        else:
            cur = await db.execute(
                "INSERT INTO reviews (user_id, username, first_name, order_id, "
                "product_id, text, media_kind, file_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (user_id, username, first_name, order_id, product_id, text,
                 media_kind, file_id))
        await db.commit()
        return cur.lastrowid


async def get_reviews(limit: int = 10, offset: int = 0) -> list[dict]:
    """Отзывы, свежие сверху, с номером заказа и названием товара."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT r.*, o.order_code, p.name AS product_name
               FROM reviews r
               LEFT JOIN orders o ON o.id = r.order_id
               LEFT JOIN products p ON p.id = r.product_id
               ORDER BY r.created_at DESC, r.id DESC LIMIT ? OFFSET ?""",
            (limit, offset),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_review(review_id: int) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT r.*, p.name AS product_name FROM reviews r
               LEFT JOIN products p ON p.id = r.product_id WHERE r.id = ?""",
            (review_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def set_review_published(review_id: int, published: bool):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE reviews SET published = ?, published_at = CASE WHEN ? THEN "
            "COALESCE(published_at, CURRENT_TIMESTAMP) ELSE NULL END WHERE id = ?",
            (int(published), int(published), review_id))
        await db.commit()


async def set_review_public_text(review_id: int, text: str | None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE reviews SET public_text = ? WHERE id = ?", (text, review_id))
        await db.commit()


async def get_published_reviews(limit: int = 5, offset: int = 0) -> list[dict]:
    """Опубликованные отзывы для покупателей — свежие сверху, без имён."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT r.id, COALESCE(NULLIF(TRIM(r.public_text), ''), r.text) AS body,
                      r.created_at, p.name AS product_name
               FROM reviews r LEFT JOIN products p ON p.id = r.product_id
               WHERE r.published = 1
               ORDER BY r.created_at DESC, r.id DESC LIMIT ? OFFSET ?""",
            (limit, offset)) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def count_published_reviews() -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT COUNT(*) FROM reviews WHERE published = 1")
        return (await cur.fetchone())[0]


async def count_reviews() -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT COUNT(*) FROM reviews")
        return (await cur.fetchone())[0]


async def add_support_message(chat_id: int, message_id: int, user_id: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR REPLACE INTO support_messages (chat_id, message_id, user_id) "
            "VALUES (?, ?, ?)",
            (chat_id, message_id, user_id),
        )
        await db.commit()


async def get_support_user(chat_id: int, message_id: int) -> int | None:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT user_id FROM support_messages WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        )
        row = await cur.fetchone()
        return row[0] if row else None


async def replace_admin_command_messages(command: str, chat_id: int, user_id: int,
                                         message_ids: list[int]) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "DELETE FROM admin_command_messages WHERE command = ? AND chat_id = ? AND user_id = ?",
            (command, chat_id, user_id),
        )
        await db.executemany(
            "INSERT OR IGNORE INTO admin_command_messages(command, chat_id, user_id, message_id) "
            "VALUES (?, ?, ?, ?)",
            [(command, chat_id, user_id, int(mid)) for mid in message_ids],
        )
        await db.commit()


async def add_admin_command_message(command: str, chat_id: int, user_id: int,
                                    message_id: int) -> None:
    """Дописывает сообщение к текущей пачке команды — уберётся вместе с ней."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR IGNORE INTO admin_command_messages(command, chat_id, user_id, message_id) "
            "VALUES (?, ?, ?, ?)",
            (command, chat_id, user_id, int(message_id)),
        )
        await db.commit()


async def add_order_widget(chat_id: int, message_id: int, order_ids: list[int]) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR REPLACE INTO order_widgets(chat_id, message_id, order_ids) VALUES (?, ?, ?)",
            (chat_id, message_id, "," + ",".join(map(str, order_ids)) + ","),
        )
        await db.commit()


def _widget_row(r) -> dict:
    return {"chat_id": r[0], "message_id": r[1],
            "order_ids": [int(x) for x in r[2].strip(",").split(",") if x]}


async def get_order_widget(chat_id: int, message_id: int) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT chat_id, message_id, order_ids FROM order_widgets "
            "WHERE chat_id = ? AND message_id = ?", (chat_id, message_id),
        ) as cur:
            r = await cur.fetchone()
    return _widget_row(r) if r else None


async def get_order_widgets_with(order_id: int) -> list[dict]:
    """Виджеты за последние две недели, где есть этот заказ."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT chat_id, message_id, order_ids FROM order_widgets "
            "WHERE order_ids LIKE ? AND created_at >= datetime('now', '-14 days')",
            (f"%,{order_id},%",),
        ) as cur:
            return [_widget_row(r) for r in await cur.fetchall()]


async def delete_order_widget(chat_id: int, message_id: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM order_widgets WHERE chat_id = ? AND message_id = ?",
                         (chat_id, message_id))
        await db.commit()


async def get_admin_command_messages(command: str, chat_id: int, user_id: int) -> list[int]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """SELECT message_id FROM admin_command_messages
               WHERE command = ? AND chat_id = ? AND user_id = ?
               ORDER BY message_id""",
            (command, chat_id, user_id),
        ) as cur:
            return [int(r[0]) for r in await cur.fetchall()]


async def clear_admin_command_messages(command: str, chat_id: int, user_id: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "DELETE FROM admin_command_messages WHERE command = ? AND chat_id = ? AND user_id = ?",
            (command, chat_id, user_id),
        )
        await db.commit()


async def recent_support_contact(user_id: int, days: int = 14) -> str | None:
    """Когда клиент последний раз общался с поддержкой (время последнего
    сообщения переписки).

    Нужно, чтобы следующее сообщение клиента считалось продолжением
    разговора, а не пропадало: после ответа админа человек отвечает прямо
    в боте, и заново вводить /help он не станет.
    """
    from datetime import datetime, timezone, timedelta
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT MAX(created_at) FROM support_messages "
            "WHERE user_id = ? AND created_at >= ?",
            (user_id, since),
        )
        row = await cur.fetchone()
        return row[0] if row and row[0] else None


def unpack_round_products(raw: str | None, rounds: list, fallback_product_id: int) -> list[int]:
    """Товар каждого раунда: parallel-массив к rounds из round_products_json.

    Пусто/битый JSON/не совпадает длиной с rounds — считаем все раунды
    товаром fallback_product_id (так лежат заказы до этой миграции и
    обычные заказы одного товара, где колонку вообще не пишем).
    """
    n = len(rounds)
    if raw:
        try:
            ids = json.loads(raw)
            if isinstance(ids, list) and len(ids) == n:
                return [int(x) for x in ids]
        except Exception:
            pass
    return [fallback_product_id] * n


async def update_product_category(product_id: int, category: str):
    """category='stock' — «Физический в наличии»: physical + флаг in_stock."""
    in_stock = 1 if category == "stock" else 0
    if category == "stock":
        category = "physical"
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE products SET category = ?, in_stock = ? WHERE id = ?",
                         (category, in_stock, product_id))
        await db.commit()


async def get_product_purchase_count(product_id: int) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT COUNT(*) FROM purchases WHERE product_id = ?", (product_id,)
        ) as cur:
            row = await cur.fetchone()
            return int(row[0] or 0)


async def get_effective_price(product: dict) -> int:
    """Для инфобиз-товаров возвращает актуальную цену с учётом триггера."""
    if product.get("category") != "infobiz":
        return product["price"]
    trigger = product.get("price_trigger")
    after = product.get("price_after_trigger")
    if not trigger or not after:
        return product["price"]
    count = await get_product_purchase_count(product["id"])
    return after if count >= trigger else product["price"]


async def set_infobiz_counter_visible(product_id: int, visible: bool):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE products SET counter_visible = ? WHERE id = ?",
            (1 if visible else 0, product_id),
        )
        await db.commit()


async def set_infobiz_price_trigger(product_id: int, trigger: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE products SET price_trigger = ? WHERE id = ?", (trigger, product_id)
        )
        await db.commit()


async def set_infobiz_price_after_trigger(product_id: int, price: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE products SET price_after_trigger = ? WHERE id = ?", (price, product_id)
        )
        await db.commit()


async def set_product_channel_id(product_id: int, channel_id: str,
                                  invite_link: str | None = None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE products SET channel_id = ?, channel_invite_link = ? WHERE id = ?",
            (channel_id or None, invite_link, product_id),
        )
        await db.commit()


async def set_infobiz_bonus(product_id: int, limit: int | None, text: str | None = None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE products SET bonus_limit = ?, bonus_text = ? WHERE id = ?",
            (limit, text, product_id),
        )
        await db.commit()


# --- Пуш отзыва ---

async def set_review_push(product_id: int, delay: int | None, text: str | None):
    """Сохраняет настройки пуша отзыва для товара. delay=None — отключить."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE products SET review_push_delay = ?, review_push_text = ? WHERE id = ?",
            (delay, text, product_id),
        )
        await db.commit()


async def enqueue_review_push(user_id: int, product_id: int, delay_seconds: int,
                              order_id: int | None = None):
    """Ставит в очередь отправку пуша через delay_seconds секунд.

    order_id — для физтоваров: отсчёт у них идёт от отметки «отправлено»,
    а не от оплаты (см. cb_order_shipped), и заказ могли отметить
    отправленным, откатить и отметить снова. Если пуш для этого заказа И
    этого товара уже стоит в очереди, второй раз не ставим — иначе клиент
    получит два одинаковых сообщения. Дедуп по паре (order_id, product_id),
    а не по одному order_id — в заказе может быть несколько разных товаров,
    каждому свой пуш.
    """
    from datetime import datetime, timezone, timedelta
    send_at = (datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    async with aiosqlite.connect(DB_PATH) as db:
        if order_id is not None:
            async with db.execute(
                "SELECT 1 FROM review_push_queue WHERE order_id = ? AND product_id = ?",
                (order_id, product_id),
            ) as cur:
                if await cur.fetchone():
                    return
        await db.execute(
            """INSERT INTO review_push_queue (user_id, product_id, send_at, order_id)
               VALUES (?, ?, ?, ?)""",
            (user_id, product_id, send_at, order_id),
        )
        await db.commit()


async def get_due_review_pushes() -> list[dict]:
    """Возвращает записи из очереди, которые уже пора отправить."""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT rq.id, rq.user_id, rq.product_id,
                      p.review_push_text, p.name AS product_name
               FROM review_push_queue rq
               JOIN products p ON p.id = rq.product_id
               WHERE rq.sent = 0 AND rq.send_at <= ?""",
            (now,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def recent_review_push(user_id: int, days: int = 21) -> dict | None:
    """Недавно отправленный этому клиенту пуш с просьбой об отзыве.

    Нужен, чтобы понять, что присланный текст — это ответ на просьбу, а
    не случайное сообщение: пуш зовёт написать отзыв, и без этого ответ
    просто пропадал (ни один хендлер его не ловил).
    """
    from datetime import datetime, timezone, timedelta
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT rq.id, rq.product_id, rq.order_id, rq.send_at, p.name AS product_name
               FROM review_push_queue rq
               JOIN products p ON p.id = rq.product_id
               WHERE rq.user_id = ? AND rq.sent = 1 AND rq.send_at >= ?
               ORDER BY rq.send_at DESC LIMIT 1""",
            (user_id, since),
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def pending_review_push(user_id: int) -> dict | None:
    """Просьба об отзыве, которая этому клиенту ещё только предстоит.

    Человек может написать отзыв сам, не дожидаясь пуша, — и тогда это
    всё равно отзыв, а не случайное сообщение.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT rq.id, rq.product_id, rq.order_id, rq.send_at, p.name AS product_name
               FROM review_push_queue rq
               JOIN products p ON p.id = rq.product_id
               WHERE rq.user_id = ? AND rq.sent = 0
               ORDER BY rq.send_at LIMIT 1""",
            (user_id,),
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def drop_review_push(push_id: int) -> None:
    """Отменяет неотправленную просьбу об отзыве — отзыв уже написан."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM review_push_queue WHERE id = ? AND sent = 0", (push_id,))
        await db.commit()


async def review_push_after_delivery(order: dict, product_ids: list[int],
                                     delivered_at: str | None, days: int = 2,
                                     cancel: bool = False):
    """Просьба об отзыве — через days дней после получения посылки.

    Пуш, поставленный при отправке как страховка, переносим; уже ушедший
    не трогаем; если пуша не было — ставим. cancel — посылку не вручили:
    неотправленные пуши заказа снимаем."""
    from datetime import datetime, timezone, timedelta
    async with aiosqlite.connect(DB_PATH) as db:
        if cancel:
            await db.execute("DELETE FROM review_push_queue WHERE order_id = ? AND sent = 0",
                             (order["id"],))
            await db.commit()
            return
        try:
            base = datetime.strptime(delivered_at or "", "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=timezone.utc)
        except ValueError:
            base = datetime.now(timezone.utc)
        send_at = max(base + timedelta(days=days), datetime.now(timezone.utc))
        stamp = send_at.strftime("%Y-%m-%d %H:%M:%S")
        for pid in dict.fromkeys(product_ids):
            async with db.execute(
                "SELECT id, sent FROM review_push_queue WHERE order_id = ? AND product_id = ?",
                (order["id"], pid),
            ) as cur:
                row = await cur.fetchone()
            if row and row[1]:
                continue
            if row:
                await db.execute("UPDATE review_push_queue SET send_at = ? WHERE id = ?",
                                 (stamp, row[0]))
            else:
                await db.execute(
                    "INSERT INTO review_push_queue (user_id, product_id, send_at, order_id) "
                    "VALUES (?, ?, ?, ?)", (order["user_id"], pid, stamp, order["id"]))
        await db.commit()


async def mark_review_push_sent(push_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE review_push_queue SET sent = 1 WHERE id = ?", (push_id,))
        await db.commit()


# --- Бонусные разборы ---

async def add_bonus_winner(user_id: int, username: str | None,
                            first_name: str, product_id: int):
    """Записывает победителя бонуса (первые N покупателей)."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO bonus_reviews (user_id, username, first_name, product_id)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(user_id, product_id) DO NOTHING""",
            (user_id, username, first_name, product_id),
        )
        await db.commit()


async def is_bonus_winner(user_id: int, product_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT 1 FROM bonus_reviews WHERE user_id = ? AND product_id = ?",
            (user_id, product_id),
        ) as cur:
            return (await cur.fetchone()) is not None


async def get_bonus_winners_for_any_product(user_id: int) -> list[dict]:
    """Возвращает все бонусы пользователя (по всем продуктам)."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT br.*, p.name AS product_name
               FROM bonus_reviews br
               JOIN products p ON p.id = br.product_id
               WHERE br.user_id = ?""",
            (user_id,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def save_bonus_video_link(user_id: int, product_id: int, link: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """UPDATE bonus_reviews
               SET video_link = ?, link_sent_at = CURRENT_TIMESTAMP
               WHERE user_id = ? AND product_id = ?""",
            (link, user_id, product_id),
        )
        await db.commit()


async def get_bonus_reviews_for_product(product_id: int) -> list[dict]:
    """Все победители бонуса по товару — для админки."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT * FROM bonus_reviews
               WHERE product_id = ?
               ORDER BY won_at""",
            (product_id,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


# --- Воронки ---

async def get_all_funnels() -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM funnels ORDER BY id") as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_funnel(funnel_id: str) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM funnels WHERE id = ?", (funnel_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def get_funnel_by_slug(slug: str) -> Optional[dict]:
    """Ищет воронку по ASCII-slug (используется в deep links)."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM funnels WHERE slug = ?", (slug,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def create_funnel(funnel_id: str, name: str, product_id: Optional[int] = None):
    import secrets
    slug = "f" + secrets.token_hex(4)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR IGNORE INTO funnels (id, name, product_id, slug) VALUES (?, ?, ?, ?)",
            (funnel_id, name, product_id, slug),
        )
        await db.commit()
    return slug


async def update_funnel_product(funnel_id: str, product_id: Optional[int]):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE funnels SET product_id = ? WHERE id = ?", (product_id, funnel_id)
        )
        await db.commit()


async def get_funnel_steps(funnel_id: str) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM funnel_steps WHERE funnel_id = ? ORDER BY step",
            (funnel_id,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def upsert_funnel_step(funnel_id: str, step: int, delay_seconds: int, text: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO funnel_steps (funnel_id, step, delay_seconds, text)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(funnel_id, step) DO UPDATE SET
                   delay_seconds = excluded.delay_seconds,
                   text = excluded.text""",
            (funnel_id, step, delay_seconds, text),
        )
        await db.commit()


async def delete_funnel_step(funnel_id: str, step: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "DELETE FROM funnel_steps WHERE funnel_id = ? AND step = ?",
            (funnel_id, step),
        )
        await db.commit()


async def enqueue_funnel(user_id: int, funnel_id: str, source: Optional[str] = None):
    """Ставит все шаги воронки в очередь для пользователя (если ещё не в очереди)."""
    # Проверяем — не запущена ли уже эта воронка для юзера
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """SELECT COUNT(*) FROM funnel_queue
               WHERE user_id = ? AND funnel_id = ? AND cancelled = 0""",
            (user_id, funnel_id),
        ) as cur:
            if (await cur.fetchone())[0] > 0:
                return  # Уже в воронке

        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM funnel_steps WHERE funnel_id = ? ORDER BY step",
            (funnel_id,),
        ) as cur:
            steps = [dict(r) for r in await cur.fetchall()]

        for s in steps:
            await db.execute(
                """INSERT INTO funnel_queue (user_id, funnel_id, step, send_at, source)
                   VALUES (?, ?, ?, datetime('now', ? || ' seconds'), ?)""",
                (user_id, funnel_id, s["step"], str(s["delay_seconds"]), source),
            )
        await db.commit()


async def cancel_funnel_for_user(user_id: int, product_id: int):
    """Отменяет все pending-шаги воронок, привязанных к этому продукту."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """UPDATE funnel_queue SET cancelled = 1
               WHERE user_id = ? AND sent = 0 AND cancelled = 0
                 AND funnel_id IN (SELECT id FROM funnels WHERE product_id = ?)""",
            (user_id, product_id),
        )
        await db.commit()


async def get_due_funnel_messages() -> list[dict]:
    """Возвращает сообщения, которые пора отправить."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT fq.id, fq.user_id, fq.funnel_id, fq.step,
                      fs.text
               FROM funnel_queue fq
               JOIN funnel_steps fs ON fs.funnel_id = fq.funnel_id AND fs.step = fq.step
               WHERE fq.sent = 0 AND fq.cancelled = 0
                 AND fq.send_at <= datetime('now')
               ORDER BY fq.send_at""",
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def mark_funnel_message_sent(queue_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE funnel_queue SET sent = 1 WHERE id = ?", (queue_id,)
        )
        await db.commit()


async def get_funnel_stats(funnel_id: str) -> dict:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT COUNT(DISTINCT user_id) FROM funnel_queue WHERE funnel_id = ?",
            (funnel_id,),
        ) as cur:
            total = (await cur.fetchone())[0]
        async with db.execute(
            "SELECT COUNT(DISTINCT user_id) FROM funnel_queue WHERE funnel_id = ? AND cancelled = 1",
            (funnel_id,),
        ) as cur:
            converted = (await cur.fetchone())[0]
        async with db.execute(
            """SELECT COUNT(DISTINCT user_id) FROM funnel_queue
               WHERE funnel_id = ? AND sent = 0 AND cancelled = 0""",
            (funnel_id,),
        ) as cur:
            active = (await cur.fetchone())[0]
    return {"total": total, "converted": converted, "active": active}


async def get_funnel_analytics(funnel_id: str) -> dict:
    """
    Полная аналитика по воронке:
    - total_enrolled: уникальных пользователей вошло в воронку
    - converted: купили (cancelled=1 означает, что воронка остановлена из-за покупки)
    - active: ещё в воронке (pending шаги есть, не cancelled)
    - dropped: получили все шаги, но не купили
    - conversion_rate: %
    - by_source: [{source, enrolled, converted, conversion_rate}] — по источникам
    """
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row

        # Уникальные пользователи в воронке
        async with db.execute(
            "SELECT COUNT(DISTINCT user_id) FROM funnel_queue WHERE funnel_id = ?",
            (funnel_id,),
        ) as cur:
            total_enrolled = (await cur.fetchone())[0]

        # Купили (отменена воронка из-за покупки)
        async with db.execute(
            """SELECT COUNT(DISTINCT user_id) FROM funnel_queue
               WHERE funnel_id = ? AND cancelled = 1""",
            (funnel_id,),
        ) as cur:
            converted = (await cur.fetchone())[0]

        # Активных (есть хоть один pending несentый шаг)
        async with db.execute(
            """SELECT COUNT(DISTINCT user_id) FROM funnel_queue
               WHERE funnel_id = ? AND sent = 0 AND cancelled = 0""",
            (funnel_id,),
        ) as cur:
            active = (await cur.fetchone())[0]

        # Аналитика по источникам
        async with db.execute(
            """SELECT
                 COALESCE(source, '(прямой)') AS source,
                 COUNT(DISTINCT user_id) AS enrolled,
                 COUNT(DISTINCT CASE WHEN cancelled = 1 THEN user_id END) AS converted
               FROM funnel_queue
               WHERE funnel_id = ?
               GROUP BY COALESCE(source, '(прямой)')
               ORDER BY enrolled DESC""",
            (funnel_id,),
        ) as cur:
            rows = [dict(r) for r in await cur.fetchall()]

        by_source = []
        for r in rows:
            rate = round(r["converted"] / r["enrolled"] * 100, 1) if r["enrolled"] else 0
            by_source.append({
                "source": r["source"],
                "enrolled": r["enrolled"],
                "converted": r["converted"],
                "conversion_rate": rate,
            })

    dropped = total_enrolled - converted - active
    conversion_rate = round(converted / total_enrolled * 100, 1) if total_enrolled else 0

    return {
        "total_enrolled": total_enrolled,
        "converted": converted,
        "active": active,
        "dropped": max(dropped, 0),
        "conversion_rate": conversion_rate,
        "by_source": by_source,
    }


async def grant_channel_access(user_id: int, channel_id: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO channel_access (user_id, channel_id)
               VALUES (?, ?)
               ON CONFLICT(user_id, channel_id) DO NOTHING""",
            (user_id, channel_id),
        )
        await db.commit()


async def check_channel_access(user_id: int, channel_id: str) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT 1 FROM channel_access WHERE user_id = ? AND channel_id = ?",
            (user_id, channel_id),
        ) as cur:
            return (await cur.fetchone()) is not None


# --- Purchases ---

async def add_purchase(user_id: int, username: Optional[str], product_id: int,
                       telegram_payment_id: str, amount: int,
                       delivery_amount: int = 0, quantity: int = 1,
                       delivery_cost: float = 0.0,
                       course_option_id: int | None = None) -> int:
    """Добавляет покупку и возвращает порядковый номер покупки этого товара (1-based).

    amount — вся сумма платежа, delivery_amount — сколько внутри неё доставка,
    delivery_cost — сколько из доставки уйдёт в СДЭК по счёту,
    quantity — сколько единиц товара в этой покупке.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO purchases
                   (user_id, username, product_id, telegram_payment_id, amount,
                    delivery_amount, quantity, delivery_cost, course_option_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (user_id, username, product_id, telegram_payment_id, amount,
             delivery_amount, max(1, quantity), delivery_cost, course_option_id),
        )
        await db.commit()
        async with db.execute(
            "SELECT COUNT(*) FROM purchases WHERE product_id = ?", (product_id,)
        ) as cur:
            return int((await cur.fetchone())[0])


async def add_waitlist_entry(user_id: int, username: Optional[str], first_name: str, product_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO waitlist_entries (user_id, username, first_name, product_id)
               VALUES (?, ?, ?, ?)""",
            (user_id, username, first_name, product_id),
        )
        await db.commit()


async def get_waitlist_entry(user_id: int, product_id: int) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM waitlist_entries WHERE user_id = ? AND product_id = ?",
            (user_id, product_id),
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None


async def get_purchases_between(since: "datetime", until: "datetime") -> list[dict]:
    """Покупки за период (UTC) с названием товара — для сверки чеков."""
    fmt = "%Y-%m-%d %H:%M:%S"
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT p.*, pr.name AS pname FROM purchases p
               LEFT JOIN products pr ON pr.id = p.product_id
               WHERE p.created_at >= ? AND p.created_at < ? ORDER BY p.created_at""",
            (since.strftime(fmt), until.strftime(fmt))
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_setting(key: str) -> Optional[str]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT value FROM settings WHERE key = ?", (key,)) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else None


async def set_setting(key: str, value: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        await db.commit()


ORDER_CODE_PREFIX = "malimabi-store"


async def peek_order_code() -> str:
    """Какой номер получит следующий заказ. Счётчик не трогает — для тестов."""
    value = await get_setting("order_counter")
    try:
        number = int(value) + 1
    except (TypeError, ValueError):
        number = 1
    return f"{ORDER_CODE_PREFIX}-{number:03d}"


async def next_order_code() -> str:
    """Следующий номер заказа магазина: malimabi-store-001, -002, ...

    Счётчик отдельный от id заказов и начинается с 001. Увеличивается
    в одной транзакции, чтобы два одновременных заказа не получили один номер.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        async with db.execute(
            "SELECT value FROM settings WHERE key = 'order_counter'"
        ) as cur:
            row = await cur.fetchone()
        try:
            number = int(row[0]) + 1 if row else 1
        except (TypeError, ValueError):
            number = 1
        await db.execute(
            "INSERT INTO settings (key, value) VALUES ('order_counter', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(number),),
        )
        await db.commit()
    return f"{ORDER_CODE_PREFIX}-{number:03d}"


async def get_purchase(user_id: int, product_id: int) -> Optional[dict]:
    """Возвращает последнюю покупку пользователя по конкретному товару, или None."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT * FROM purchases WHERE user_id = ? AND product_id = ?
               ORDER BY created_at DESC LIMIT 1""",
            (user_id, product_id),
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None


async def get_purchase_by_payment_id(telegram_payment_id: str) -> Optional[dict]:
    """Возвращает покупку по номеру платежа Prodamus (order_id), или None.
    Используется для защиты от повторной обработки одного и того же вебхука."""
    if not telegram_payment_id:
        return None
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM purchases WHERE telegram_payment_id = ? LIMIT 1",
            (telegram_payment_id,),
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None


async def get_user_purchases(user_id: int) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT pu.amount, pu.created_at, pr.name as product_name, pr.category
               FROM purchases pu
               LEFT JOIN products pr ON pu.product_id = pr.id
               WHERE pu.user_id = ?
               ORDER BY pu.created_at DESC""",
            (user_id,),
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]


async def save_pending_delivery(user_id: int, product_id: int, delivery_str: str,
                                survey_json: str | None = None, amount: int = 0,
                                recipient_name: str | None = None,
                                recipient_phone: str | None = None,
                                pvz_code: str | None = None,
                                delivery_amount: int = 0,
                                delivery_cost: float = 0.0,
                                round_products_json: str | None = None,
                                pickup: bool = False, friend_by: str | None = None,
                                blogger: str | None = None):
    """Сохраняет детали будущего заказа (адрес + ответы опроса + сумму) до оплаты.

    ФИО, телефон и код ПВЗ нужны, чтобы после оплаты завести заказ в СДЭК.
    delivery_amount — сколько взяли с клиента, delivery_cost — сколько из
    этого уйдёт в СДЭК по счёту (тариф + страховка + НДС).
    round_products_json — товар каждого раунда, если в заказе смешаны
    разные товары (см. handlers/brief_handler.py:_other_physical_products).
    """
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO pending_deliveries
                   (user_id, product_id, delivery_str, survey_json, amount,
                    recipient_name, recipient_phone, pvz_code, delivery_amount,
                    delivery_cost, round_products_json, pickup, friend_by, blogger)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(user_id, product_id) DO UPDATE SET
                   delivery_str = excluded.delivery_str,
                   survey_json = excluded.survey_json,
                   amount = excluded.amount,
                   recipient_name = excluded.recipient_name,
                   recipient_phone = excluded.recipient_phone,
                   pvz_code = excluded.pvz_code,
                   delivery_amount = excluded.delivery_amount,
                   delivery_cost = excluded.delivery_cost,
                   round_products_json = excluded.round_products_json,
                   pickup = excluded.pickup,
                   friend_by = excluded.friend_by,
                   blogger = excluded.blogger,
                   created_at = CURRENT_TIMESTAMP,
                   nudged_at = NULL""",
            (user_id, product_id, delivery_str, survey_json, amount,
             recipient_name, recipient_phone, pvz_code, delivery_amount,
             delivery_cost, round_products_json, int(bool(pickup)), friend_by, blogger),
        )
        await db.commit()


async def get_orders_tracking() -> list[dict]:
    """Заказы, по которым СДЭК ещё не сказал последнего слова: посылка
    не вручена и не ушла обратно. Приехавшие в пункт выдачи тоже опрашиваем —
    ждём, когда их заберут (этап «Получен» в виджете «Мой заказ»).

    Берём только свежие: через два месяца посылка либо получена, либо
    уехала обратно — дальше опрашивать СДЭК бессмысленно.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT * FROM orders
               WHERE cdek_uuid IS NOT NULL
                 AND cdek_final IS NULL
                 AND created_at >= datetime('now', '-60 days')
               ORDER BY created_at"""
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def set_order_final(order_id: int, code: str, when: str | None = None):
    """Доставка закончилась: code — DELIVERED или NOT_DELIVERED, when — время
    из статуса СДЭК (UTC, «YYYY-MM-DD HH:MM:SS»), иначе — сейчас."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """UPDATE orders SET cdek_final = ?,
                      delivered_at = COALESCE(?, CURRENT_TIMESTAMP),
                      arrived_notified_at = COALESCE(arrived_notified_at, CURRENT_TIMESTAMP)
               WHERE id = ?""",
            (code, when, order_id),
        )
        await db.commit()


async def set_order_cdek_cost(order_id: int, cost: float):
    """Фактическая сумма СДЭК за накладную — из его API, рубль в рубль."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE orders SET cdek_actual_cost = ? WHERE id = ?",
                         (round(float(cost), 2), order_id))
        await db.commit()
    await apply_actual_delivery(order_id)


async def apply_actual_delivery(order_id: int) -> bool:
    """Фактическую сумму СДЭК (накладная + обратная по невыкупу) — в доставку
    заказа, по которой считаются прибыль, доли и лист «cashflow»: в строку
    purchases с доставкой, у повтора — в covered_delivery_cost. Оценка при
    оформлении остаётся в *_est. Цена доставки для клиента не меняется.
    Обратная доставка, уже записанная в возврат денег, второй раз не идёт."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT o.*, EXISTS (SELECT 1 FROM refunds r WHERE r.order_id = o.id
                                    AND COALESCE(r.return_delivery, 0) > 0) AS refund_back
               FROM orders o WHERE o.id = ?""", (order_id,)) as cur:
            o = await cur.fetchone()
        if not o or o["cdek_actual_cost"] is None:
            return False
        cost = round(float(o["cdek_actual_cost"])
                     + (0.0 if o["refund_back"] else float(o["cdek_return_cost"] or 0)), 2)
        async with db.execute(
            """SELECT id FROM purchases WHERE telegram_payment_id = ?
                 AND (COALESCE(delivery_amount, 0) > 0 OR COALESCE(delivery_cost, 0) > 0)
               ORDER BY id LIMIT 1""", (o["prodamus_order_id"],)) as cur:
            row = await cur.fetchone()
        if row:
            await db.execute(
                "UPDATE purchases SET delivery_cost_est = COALESCE(delivery_cost_est, delivery_cost), "
                "delivery_cost = ? WHERE id = ?", (cost, row["id"]))
        elif float(o["covered_delivery_cost"] or 0) > 0:
            await db.execute(
                "UPDATE orders SET covered_delivery_cost_est = COALESCE(covered_delivery_cost_est, "
                "covered_delivery_cost), covered_delivery_cost = ? WHERE id = ?", (cost, order_id))
        else:
            return False
        await db.commit()
        return True


async def set_order_cdek_return_cost(order_id: int, cost: float):
    """Обратная накладная по невыкупу — СДЭК выставляет её в том же счёте."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE orders SET cdek_return_cost = ? WHERE id = ?",
                         (round(float(cost), 2), order_id))
        await db.commit()
    await apply_actual_delivery(order_id)


async def add_cdek_adjustment(adj_date: str, amount: float, comment: str) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT INTO cdek_adjustments (adj_date, amount, comment) VALUES (?, ?, ?)",
            (adj_date, round(float(amount), 2), comment))
        await db.commit()
        return cur.lastrowid


async def get_orders_cdek_cost_check(days: int | None = 60) -> list[dict]:
    """Накладные, сумму которых сверяем со СДЭК: доплата за хранение и
    прочие услуги появляются к вручению и позже. days=None — все."""
    sql = "SELECT * FROM orders WHERE cdek_uuid IS NOT NULL"
    params: tuple = ()
    if days is not None:
        sql += " AND COALESCE(shipped_at, created_at) >= datetime('now', ?)"
        params = (f"-{int(days)} days",)
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(sql + " ORDER BY id", params) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def set_order_keep_reminded(order_id: int, keep: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE orders SET keep_reminded_for = ? WHERE id = ?", (keep, order_id))
        await db.commit()


async def set_order_keep_until(order_id: int, stamp: str | None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE orders SET keep_until = ? WHERE id = ?", (stamp, order_id))
        await db.commit()


async def get_client_widget(order_id: int) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM client_order_widgets WHERE order_id = ?",
                              (order_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def set_client_widget(order_id: int, chat_id: int, message_id: int, stage: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO client_order_widgets (order_id, chat_id, message_id, stage)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(order_id) DO UPDATE SET chat_id = excluded.chat_id,
                   message_id = excluded.message_id, stage = excluded.stage,
                   sent_at = CURRENT_TIMESTAMP""",
            (order_id, chat_id, message_id, stage))
        await db.commit()


async def set_order_arrived(order_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE orders SET arrived_notified_at = CURRENT_TIMESTAMP WHERE id = ?",
            (order_id,),
        )
        await db.commit()


async def bind_order_cdek_contract(order_id: int, contract: str) -> dict:
    """Фиксирует договор ДО запроса СДЭК; повтор не меняет уже выбранный."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute(
            "UPDATE orders SET cdek_contract = COALESCE(cdek_contract, ?) WHERE id = ?",
            (contract, order_id),
        )
        async with db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)) as cur:
            row = await cur.fetchone()
        if row is None:
            raise ValueError(f"Order {order_id} does not exist")
        await db.commit()
        return dict(row)


async def set_order_cdek(order_id: int, cdek_uuid: str, cdek_number: str | None = None):
    """Привязывает к заказу идентификаторы накладной СДЭК."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE orders SET cdek_uuid = ?, cdek_number = ? WHERE id = ?",
            (cdek_uuid, cdek_number, order_id),
        )
        await db.commit()


async def set_order_barcode_file(order_id: int, file_id: str):
    """Запоминает присланную наклейку ШК — повторно шлём её же, без СДЭК."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE orders SET cdek_barcode_file_id = ? WHERE id = ?",
            (file_id, order_id),
        )
        await db.commit()


async def create_order(user_id: int, product_id: int, prodamus_order_id: str,
                       summary: str, rounds_json: str | None = None,
                       order_code: str | None = None,
                       recipient_name: str | None = None,
                       recipient_phone: str | None = None,
                       pvz_code: str | None = None,
                       round_products_json: str | None = None,
                       pickup: bool = False, friend_by: str | None = None) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """INSERT INTO orders
                   (user_id, product_id, prodamus_order_id, summary, rounds_json,
                    order_code, recipient_name, recipient_phone, pvz_code,
                    round_products_json, pickup, friend_by)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (user_id, product_id, prodamus_order_id, summary, rounds_json,
             order_code, recipient_name, recipient_phone, pvz_code,
             round_products_json, int(bool(pickup)), friend_by),
        )
        await db.commit()
        return cur.lastrowid


async def create_replacement_order(source_order_id: int, order_code: str,
                                   actor_id: int, actor_name: str,
                                   summary: str, delivery_cost: float) -> tuple[int, bool]:
    """Создаёт бесплатный повтор заказа атомарно.

    Возвращает (id, created). Повторное нажатие на ту же карточку возвращает
    уже созданный прямой повтор, а не плодит новые заказы и накладные.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        async with db.execute(
            "SELECT id FROM orders WHERE repeat_of_order_id = ? LIMIT 1",
            (source_order_id,),
        ) as cur:
            existing = await cur.fetchone()
        if existing:
            await db.rollback()
            return int(existing["id"]), False

        async with db.execute(
            "SELECT * FROM orders WHERE id = ?", (source_order_id,)
        ) as cur:
            source = await cur.fetchone()
        if not source:
            await db.rollback()
            raise ValueError("source order not found")

        synthetic_payment_id = f"repeat:{order_code}"
        try:
            cur = await db.execute(
                """INSERT INTO orders
                       (user_id, product_id, prodamus_order_id, summary, rounds_json,
                        order_code, recipient_name, recipient_phone, pvz_code,
                        round_products_json, routing_json, printer_ids,
                        assignee_id, assignee_name,
                        repeat_of_order_id, repeat_created_by_id,
                        repeat_created_by_name, covered_delivery_cost,
                        pickup, friend_by)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (source["user_id"], source["product_id"], synthetic_payment_id,
                 summary, source["rounds_json"], order_code,
                 source["recipient_name"], source["recipient_phone"],
                 source["pvz_code"], source["round_products_json"],
                 source["routing_json"], source["printer_ids"],
                 source["assignee_id"], source["assignee_name"], source_order_id,
                 actor_id, actor_name, max(0.0, float(delivery_cost or 0)),
                 source["pickup"] or 0, source["friend_by"]),
            )
            await db.commit()
            return int(cur.lastrowid), True
        except aiosqlite.IntegrityError:
            await db.rollback()
            async with db.execute(
                "SELECT id FROM orders WHERE repeat_of_order_id = ? LIMIT 1",
                (source_order_id,),
            ) as cur:
                existing = await cur.fetchone()
            if existing:
                return int(existing["id"]), False
            raise


async def get_order_delivery_cost(order_id: int) -> float:
    """Стоимость новой доставки для повтора.

    Для обычного заказа берём точный расчёт СДЭК из покупки. Для старого
    заказа без точного расчёта — принятую с клиента сумму доставки; для
    повтора повтора — уже сохранённую покрываемую стоимость.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT o.covered_delivery_cost,
                      COALESCE(SUM(pu.delivery_cost), 0) AS exact_cost,
                      COALESCE(SUM(CASE WHEN COALESCE(pu.delivery_cost, 0) = 0
                                        THEN pu.delivery_amount ELSE 0 END), 0) AS legacy
               FROM orders o
               LEFT JOIN purchases pu ON pu.telegram_payment_id = o.prodamus_order_id
               WHERE o.id = ? GROUP BY o.id""",
            (order_id,),
        ) as cur:
            row = await cur.fetchone()
    if not row:
        return 0.0
    if row["covered_delivery_cost"] or row["exact_cost"]:
        return float(row["covered_delivery_cost"] or row["exact_cost"])
    from config import PRODAMUS_FEE_PERCENT
    return float(row["legacy"] or 0) * (1 - PRODAMUS_FEE_PERCENT / 100)


async def get_orders_for_product(product_id: int) -> list[dict]:
    """Все заказы товара (для аналитики): rounds_json + исполнитель."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT rounds_json, assignee_name, created_at, shipped_at, shipped_by_name "
            "FROM orders WHERE product_id = ?",
            (product_id,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def add_order_message(order_id: int, chat_id: int, message_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO order_messages (order_id, chat_id, message_id) VALUES (?, ?, ?)",
            (order_id, chat_id, message_id),
        )
        await db.commit()


# Возврат приклеиваем к заказу прямо в выборке: карточку перерисовывают из
# десятка мест, и каждое должно видеть, что деньги уже вернули
_REFUND_COLS = """r.amount AS refund_amount, r.full AS refund_full,
                  r.reason AS refund_reason, r.created_at AS refunded_at,
                  r.return_delivery AS refund_return_delivery,
                  r.stock_returned AS refund_stock_returned,
                  r.receipt_cancelled_at AS refund_receipt_cancelled_at"""


async def get_order(order_id: int) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            f"""SELECT o.*, {_REFUND_COLS}
                FROM orders o LEFT JOIN refunds r ON r.order_id = o.id
                WHERE o.id = ?""", (order_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def order_paid_amount(order: dict) -> float:
    """Сколько клиент заплатил за заказ — все позиции платежа, с доставкой."""
    if not order.get("prodamus_order_id"):
        return 0.0
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM purchases WHERE telegram_payment_id = ?",
            (order["prodamus_order_id"],),
        ) as cur:
            return float((await cur.fetchone())[0])


async def add_refund(order_id: int, amount: float, paid: float, full: bool,
                     reason: str, return_delivery: float | None,
                     stock_returned: bool | None, by_id: int, by_name: str,
                     method: str = "prodamus") -> int | None:
    """Записывает возврат. None — по заказу возврат уже есть (двойной клик)."""
    async with aiosqlite.connect(DB_PATH) as db:
        try:
            cur = await db.execute(
                """INSERT INTO refunds (order_id, amount, paid, full, reason,
                       return_delivery, stock_returned, created_by_id, created_by_name,
                       method)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (order_id, round(amount, 2), round(paid, 2), int(full), reason,
                 None if return_delivery is None else round(return_delivery, 2),
                 None if stock_returned is None else int(stock_returned),
                 by_id, by_name, method),
            )
        except aiosqlite.IntegrityError:
            return None
        await db.commit()
        return cur.lastrowid


async def set_refund_field(order_id: int, field: str, value) -> bool:
    """Дозаполняет возврат: обратную доставку, расходники, уведомление клиента.

    Пишем только если поле ещё пустое — второй клик ничего не перетрёт.
    """
    assert field in ("return_delivery", "stock_returned", "client_notified")
    empty = "client_notified = 0" if field == "client_notified" else f"{field} IS NULL"
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            f"UPDATE refunds SET {field} = ? WHERE order_id = ? AND {empty}",
            (value, order_id))
        await db.commit()
        return cur.rowcount > 0


async def mark_receipt_cancelled(order_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "UPDATE refunds SET receipt_cancelled_at = CURRENT_TIMESTAMP "
            "WHERE order_id = ? AND receipt_cancelled_at IS NULL", (order_id,))
        await db.commit()
        return cur.rowcount > 0


async def mark_receipt_reminded(refund_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE refunds SET receipt_reminded_at = CURRENT_TIMESTAMP "
                         "WHERE id = ?", (refund_id,))
        await db.commit()


async def get_refunds() -> list[dict]:
    """Все возвраты с данными заказа — для листа «Возвраты» и операций."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT r.*, o.order_code, o.prodamus_order_id, o.user_id, o.shipped_at,
                      o.recipient_name, o.created_at AS order_created_at,
                      u.username
               FROM refunds r
               JOIN orders o ON o.id = r.order_id
               LEFT JOIN users u ON u.user_id = o.user_id
               ORDER BY r.created_at"""
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_direct_replacement(order_id: int) -> Optional[dict]:
    """Прямой повтор этого экземпляра заказа, если уже создан."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM orders WHERE repeat_of_order_id = ? LIMIT 1",
            (order_id,),
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


def pack_printer_ids(ids) -> str:
    """[1,2] -> ',1,2,' — так LIKE '%,1,%' находит id целиком, без ложных совпадений."""
    uniq = sorted({int(i) for i in ids if i})
    return "," + ",".join(str(i) for i in uniq) + "," if uniq else ""


def printer_ids(order: dict) -> set[int]:
    """Кто печатает этот заказ. Пусто — значит только исполнитель."""
    raw = (order or {}).get("printer_ids") or ""
    return {int(x) for x in raw.split(",") if x.strip().isdigit()}


async def set_order_printers(order_id: int, ids) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE orders SET printer_ids = ? WHERE id = ?",
                         (pack_printer_ids(ids), order_id))
        await db.commit()


def parse_routing_line(summary: str) -> list:
    """Достаёт разметку позиций из текста заказа (для заказов до routing_json)."""
    for ln in (summary or "").split("\n"):
        if not ln.startswith("🖨 <b>Печат"):
            continue
        body = ln.split("</b>", 1)[-1].strip()
        if "Поз." not in body:
            return [None if body == "не определён" else body]
        whos = []
        for part in body.split(" · "):
            who = part.split("—", 1)[1].strip() if "—" in part else ""
            whos.append(None if who in ("", "не определён") else who)
        return whos
    return []


def order_routing(order: dict) -> list:
    """Ники печатающих по позициям заказа: ['@a', '@b']. Пусто — не размечен."""
    raw = (order or {}).get("routing_json")
    if not raw:
        return []
    try:
        whos = json.loads(raw)
    except Exception:
        return []
    return list(whos) if isinstance(whos, list) else []


async def set_order_routing(order_id: int, whos) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE orders SET routing_json = ? WHERE id = ?",
            (json.dumps(list(whos), ensure_ascii=False), order_id),
        )
        await db.commit()


POLICY_RECONSENT_SETTING = "policy_reconsent_from"   # UTC; согласие раньше — устарело


async def policy_status(user_id: int) -> str:
    """'ok' — согласие действующее, 'none' — не давал, 'old' — давал прежнему
    оператору (до смены политики, см. POLICY_RECONSENT_SETTING)."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT policy_accepted_at FROM users WHERE user_id = ?", (user_id,)
        ) as cur:
            row = await cur.fetchone()
        accepted = row[0] if row else None
        if not accepted:
            return "none"
        async with db.execute("SELECT value FROM settings WHERE key = ?",
                              (POLICY_RECONSENT_SETTING,)) as cur:
            cutoff = await cur.fetchone()
    if cutoff and cutoff[0] and str(accepted) < cutoff[0]:
        return "old"
    return "ok"


async def is_policy_accepted(user_id: int) -> bool:
    return await policy_status(user_id) == "ok"


async def accept_policy(user_id: int) -> Optional[str]:
    """Фиксирует согласие и возвращает отложенный deep-link payload."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT pending_payload FROM users WHERE user_id = ?", (user_id,)
        ) as cur:
            row = await cur.fetchone()
        payload = row[0] if row else None
        # После /forget строки пользователя нет — заводим заново
        await db.execute("INSERT OR IGNORE INTO users (user_id, launch_count, first_seen, last_seen) "
                         "VALUES (?, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)", (user_id,))
        await db.execute(
            "UPDATE users SET policy_accepted_at = CURRENT_TIMESTAMP, "
            "pending_payload = NULL WHERE user_id = ?",
            (user_id,),
        )
        await db.commit()
    return payload


async def set_pending_payload(user_id: int, payload: Optional[str]):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET pending_payload = ? WHERE user_id = ?",
                         (payload, user_id))
        await db.commit()


async def get_admin_by_id(user_id: int) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT user_id, username, first_name FROM users WHERE user_id = ?",
            (user_id,),
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def get_admin_by_username(name: str, admin_ids: list[int]) -> Optional[dict]:
    """Ищет администратора по нику из настройки «кто печатает».

    Ник там пишется руками, поэтому кроме точного совпадения допускаем
    опечатку в виде лишней/недостающей буквы на конце (@baryshovv →
    @baryshovvv). Неоднозначные совпадения отбрасываем.
    """
    clean = (name or "").strip().lstrip("@").lower()
    if not clean or not admin_ids:
        return None
    placeholders = ",".join("?" * len(admin_ids))
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            f"SELECT user_id, username FROM users WHERE user_id IN ({placeholders})",
            admin_ids,
        ) as cur:
            rows = [dict(r) for r in await cur.fetchall()]

    for r in rows:
        if (r.get("username") or "").lower() == clean:
            return r
    near = [r for r in rows
            if (r.get("username") or "").lower().startswith(clean)
            or clean.startswith((r.get("username") or "").lower())]
    return near[0] if len(near) == 1 else None


async def last_order_of_user(user_id: int) -> Optional[dict]:
    """Последний заказ клиента — к нему почти всегда и вопрос в поддержку."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT o.*, pr.name AS product_name
               FROM orders o LEFT JOIN products pr ON pr.id = o.product_id
               WHERE o.user_id = ? ORDER BY o.created_at DESC LIMIT 1""",
            (user_id,),
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def order_card_in_chat(order_id: int, chat_id: int) -> Optional[int]:
    """Где лежит карточка этого заказа в чате админа — чтобы ответить на неё."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            # У таблицы нет своего id — берём последнюю по rowid запись
            "SELECT message_id FROM order_messages WHERE order_id = ? AND chat_id = ? "
            "ORDER BY rowid DESC LIMIT 1", (order_id, chat_id),
        ) as cur:
            row = await cur.fetchone()
            if row:
                return row[0]
        # С 11.11.2026 новый заказ приходит виджетом (handlers/order_widget.py) —
        # карточкой тогда считается он
        async with db.execute(
            "SELECT message_id FROM order_widgets WHERE order_ids = ? AND chat_id = ? "
            "ORDER BY created_at DESC, message_id DESC LIMIT 1", (f",{order_id},", chat_id),
        ) as cur:
            row = await cur.fetchone()
            return row[0] if row else None


async def get_order_messages(order_id: int) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT chat_id, message_id FROM order_messages WHERE order_id = ?", (order_id,)
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def set_order_assignee(order_id: int, assignee_id: int, assignee_name: str) -> bool:
    """Атомарно назначает исполнителя. True — если заказ был свободен и мы его заняли."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "UPDATE orders SET assignee_id = ?, assignee_name = ? WHERE id = ? AND assignee_id IS NULL",
            (assignee_id, assignee_name, order_id),
        )
        await db.commit()
        return cur.rowcount > 0


async def force_set_order_assignee(order_id: int, assignee_id: int, assignee_name: str):
    """Переназначает исполнителя (в т.ч. если заказ уже занят)."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE orders SET assignee_id = ?, assignee_name = ? WHERE id = ?",
            (assignee_id, assignee_name, order_id),
        )
        await db.commit()


async def add_order_print(order_id: int, user_id: int, user_name: str) -> bool:
    """Отмечает свою часть заказа распечатанной. False — если уже отмечал."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT OR IGNORE INTO order_prints (order_id, user_id, user_name) "
            "VALUES (?, ?, ?)",
            (order_id, user_id, user_name),
        )
        await db.commit()
        return cur.rowcount > 0


def print_positions(row: dict) -> set:
    """Номера позиций в отметке. Пусто — отметка на всю свою часть заказа."""
    raw = (row or {}).get("positions") or ""
    return {int(x) for x in raw.split(",") if x.strip().isdigit()}


async def set_order_print_positions(order_id: int, user_id: int, user_name: str,
                                    positions) -> None:
    """Переписывает отметку печати этого человека. Пусто — отметки нет."""
    positions = sorted({int(p) for p in positions if p})
    async with aiosqlite.connect(DB_PATH) as db:
        if not positions:
            await db.execute(
                "DELETE FROM order_prints WHERE order_id = ? AND user_id = ?",
                (order_id, user_id),
            )
        else:
            packed = "," + ",".join(str(p) for p in positions) + ","
            await db.execute(
                "INSERT INTO order_prints (order_id, user_id, user_name, positions) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(order_id, user_id) DO UPDATE SET "
                "  positions = excluded.positions, user_name = excluded.user_name, "
                "  printed_at = CURRENT_TIMESTAMP",
                (order_id, user_id, user_name, packed),
            )
        await db.commit()


async def remove_order_print(order_id: int, user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "DELETE FROM order_prints WHERE order_id = ? AND user_id = ?",
            (order_id, user_id),
        )
        await db.commit()


async def get_order_prints(order_id: int) -> list[dict]:
    """Кто уже отметил свою часть: [{user_id, user_name, printed_at}]."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM order_prints WHERE order_id = ? ORDER BY printed_at",
            (order_id,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def order_print_credits(order: dict, prints: list[dict],
                              admin_ids: list[int]) -> dict[int, int]:
    """{user_id: сколько позиций ЭТОГО заказа он напечатал}.

    Кто печатал позицию: отметка о печати (order_prints), иначе разметка
    «кто печатает» (routing), иначе тот, за кем заказ числится. Общий
    строительный блок: используется и в services.payout._print_credits
    (сумма по периоду — для «Взаиморасчёта»), и здесь же в боте — для
    колонки «Позиций напечатал {имя}» в финансовом листе Google Таблицы
    (см. get_orders_for_finance_export), чтобы смешанные заказы (несколько
    позиций, напечатанных разными людьми) считались точно по позициям,
    а не «весь заказ — тому, кто в нём вообще упомянут»."""
    whos = order_routing(order) or parse_routing_line(order.get("summary") or "")
    total = len(whos) or int(order.get("quantity") or 1)
    by_position: dict[int, int] = {}
    for p in prints:
        positions = print_positions(p) or set(range(1, total + 1))
        for pos in positions:
            by_position.setdefault(pos, p["user_id"])

    names: dict[str, int | None] = {}

    async def resolve(name: str | None) -> int | None:
        if not name:
            return None
        if name not in names:
            admin = await get_admin_by_username(name, admin_ids)
            names[name] = admin["user_id"] if admin else None
        return names[name]

    credits: dict[int, int] = {}
    for pos in range(1, total + 1):
        uid = by_position.get(pos)
        if uid is None and pos <= len(whos):
            uid = await resolve(whos[pos - 1])
        if uid is None:
            uid = order.get("printed_by_id") or order.get("assignee_id")
        if uid:
            credits[uid] = credits.get(uid, 0) + 1
    return credits


async def set_order_printed(order_id: int, user_id: int, user_name: str) -> bool:
    """Отмечает заказ распечатанным. False — если уже был отмечен."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """UPDATE orders
               SET printed_at = CURRENT_TIMESTAMP, printed_by_id = ?, printed_by_name = ?
               WHERE id = ? AND printed_at IS NULL""",
            (user_id, user_name, order_id),
        )
        await db.commit()
        return cur.rowcount > 0


async def clear_order_printed(order_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE orders SET printed_at = NULL, printed_by_id = NULL, "
            "printed_by_name = NULL WHERE id = ?",
            (order_id,),
        )
        await db.commit()


async def set_order_shipped(order_id: int, user_id: int | None, user_name: str,
                            at: str | None = None) -> bool:
    """Отмечает заказ отправленным. True — если отметка проставлена сейчас.
    at — когда (UTC, «YYYY-MM-DD HH:MM:SS»): при автоотметке по СДЭК —
    время приёма посылки, а не опроса."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """UPDATE orders SET shipped_at = COALESCE(?, CURRENT_TIMESTAMP),
                                 shipped_by_id = ?, shipped_by_name = ?
               WHERE id = ? AND shipped_at IS NULL""",
            (at, user_id, user_name, order_id),
        )
        await db.commit()
        return cur.rowcount > 0


async def clear_order_shipped(order_id: int):
    """Снимает отметку об отправке.

    Заодно снимает ещё не отправленный пуш отзыва, поставленный по этой
    отметке — иначе при повторной отправке заказа пуш не переставится
    (order_id уже занят) и уйдёт по старому, ошибочному времени.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """UPDATE orders SET shipped_at = NULL, shipped_by_id = NULL,
                                 shipped_by_name = NULL WHERE id = ?""",
            (order_id,),
        )
        await db.execute(
            "DELETE FROM review_push_queue WHERE order_id = ? AND sent = 0",
            (order_id,),
        )
        await db.commit()


def period_bounds(dt_from: str, dt_to: str) -> tuple[str, str]:
    """Голую дату ('2026-08-05', без времени) дотягиваем до полных суток
    ПО МОСКВЕ — бизнес считает день/месяц по Москве (см. GOOGLE_SHEET
    финансовый лист, где «Дата заказа» тоже московская), а created_at и
    все остальные timestamp'ы в базе — UTC (SQLite CURRENT_TIMESTAMP).
    Поэтому границу переводим в UTC (-3 часа), иначе заказ из первых
    трёх часов суток по Москве (ещё вчерашний вечер по UTC) улетал бы не
    в тот месяц при сравнении с created_at.

    Если время уже указано явно (не голая дата, длина не 10) — это уже
    готовая UTC-граница момента (например, дата прошлого взаиморасчёта),
    её не трогаем."""
    from datetime import datetime, timedelta
    if len(dt_from) == 10:
        dt_from = (datetime.strptime(dt_from, "%Y-%m-%d")
                  - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
    if len(dt_to) == 10:
        dt_to = (datetime.strptime(dt_to, "%Y-%m-%d") + timedelta(hours=23, minutes=59, seconds=59)
                - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
    return dt_from, dt_to


def _yk_fee_rate_sql() -> str:
    """Доля комиссии в платеже ЮKassa: фактическая (сумма − пришло после
    комиссии и НДС), а если ЮKassa её не вернула — запасной процент."""
    import config
    # PayAnyWay (paw-) — процентом из настроек: суммы после комиссии он не присылает
    return (f"""(CASE WHEN pu.telegram_payment_id LIKE 'b2b-%' THEN 0
                     -- PayAnyWay удерживает комиссию при выводе (4,5%, не меньше 40 ₽ за
                     -- вывод); в прибыль она начисляется процентом с каждой продажи
                     WHEN pu.telegram_payment_id LIKE 'paw-%'
                     THEN {float(config.PAYANYWAY_FEE_PERCENT) / 100}
                     WHEN pu.telegram_payment_id LIKE 'lava-%'
                     THEN {float(config.LAVA_FEE_PERCENT) / 100}
                     WHEN y.income IS NOT NULL AND y.amount > 0
                     THEN (y.amount - y.income) * 1.0 / y.amount
                     ELSE {float(config.YOOKASSA_FEE_PERCENT) / 100} END)""")


_YK_JOIN = "LEFT JOIN yk_payments y ON pu.telegram_payment_id = 'yk-' || y.id"


async def get_yk_fees(dt_from: str, dt_to: str) -> dict:
    """Оплаты ЮKassa за период и их фактическая комиссия — она у ЮKassa своя
    (3,5% + НДС), а не процент Prodamus. {gross, fee, digital, digital_fee}:
    gross/fee — все покупки, digital* — только цифровые (лут, курс)."""
    dt_from, dt_to = period_bounds(dt_from, dt_to)
    rate = _yk_fee_rate_sql()
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            f"""SELECT COALESCE(SUM(pu.amount), 0),
                       COALESCE(SUM(pu.amount * {rate}), 0),
                       COALESCE(SUM(CASE WHEN COALESCE(pr.category, '') != 'physical'
                                         THEN pu.amount - COALESCE(pu.delivery_amount, 0)
                                         ELSE 0 END), 0),
                       COALESCE(SUM(CASE WHEN COALESCE(pr.category, '') != 'physical'
                                         THEN (pu.amount - COALESCE(pu.delivery_amount, 0)) * {rate}
                                         ELSE 0 END), 0)
                FROM purchases pu
                {_YK_JOIN}
                LEFT JOIN products pr ON pr.id = pu.product_id
                WHERE (pu.telegram_payment_id LIKE 'yk-%' OR pu.telegram_payment_id LIKE 'paw-%' OR pu.telegram_payment_id LIKE 'lava-%' OR pu.telegram_payment_id LIKE 'b2b-%')
                  AND datetime(pu.created_at) BETWEEN datetime(?) AND datetime(?)""",
            (dt_from, dt_to),
        ) as cur:
            gross, fee, digital, digital_fee = await cur.fetchone()
    return {"gross": float(gross), "fee": float(fee),
            "digital": float(digital), "digital_fee": float(digital_fee)}


async def get_payment_providers() -> dict:
    """{код строки финансового листа: 'ЮKassa' | 'PayAnyWay'} — остальные Prodamus."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """SELECT COALESCE(o.order_code, o.prodamus_order_id, pu.telegram_payment_id),
                      CASE WHEN pu.telegram_payment_id LIKE 'paw-%' THEN 'PayAnyWay'
                           WHEN pu.telegram_payment_id LIKE 'lava-%' THEN 'lava.top'
                           WHEN pu.telegram_payment_id LIKE 'b2b-%' THEN 'Перевод' ELSE 'ЮKassa' END
               FROM purchases pu
               LEFT JOIN orders o ON o.prodamus_order_id = pu.telegram_payment_id
               WHERE pu.telegram_payment_id LIKE 'yk-%' OR pu.telegram_payment_id LIKE 'paw-%'
                  OR pu.telegram_payment_id LIKE 'lava-%' OR pu.telegram_payment_id LIKE 'b2b-%'"""
        ) as cur:
            return {str(code): name for code, name in await cur.fetchall()}


async def get_yk_fee_by_code() -> dict:
    """{код строки финансового листа: фактическая комиссия ЮKassa}. Код у
    цифры — id платежа, у физтовара — номер заказа (как в листе)."""
    rate = _yk_fee_rate_sql()
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            f"""SELECT COALESCE(o.order_code, o.prodamus_order_id, pu.telegram_payment_id),
                       SUM(pu.amount * {rate})
                FROM purchases pu
                {_YK_JOIN}
                LEFT JOIN orders o ON o.prodamus_order_id = pu.telegram_payment_id
                WHERE (pu.telegram_payment_id LIKE 'yk-%' OR pu.telegram_payment_id LIKE 'paw-%' OR pu.telegram_payment_id LIKE 'lava-%' OR pu.telegram_payment_id LIKE 'b2b-%')
                GROUP BY 1"""
        ) as cur:
            return {str(code): float(fee) for code, fee in await cur.fetchall()}


async def get_period_revenue(dt_from: str, dt_to: str) -> dict:
    """Выручка за период по линейкам: физтовары, цифра и доставка отдельно.

    Границы — момент времени ('ГГГГ-ММ-ДД ЧЧ:ММ:СС'), включительно с обеих
    сторон: взаиморасчёт может быть зафиксирован посреди дня.

    Доставка идёт транзитом в СДЭК, поэтому в стоимость товара не входит
    и в проценты партнёру не попадает.
    """
    dt_from, dt_to = period_bounds(dt_from, dt_to)
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT COUNT(*) AS count,
                      COALESCE(SUM(pu.delivery_amount), 0) AS delivery,
                      COALESCE(SUM(pu.delivery_cost), 0) AS delivery_cost,
                      COALESCE(SUM(CASE WHEN COALESCE(pu.delivery_cost, 0) = 0
                                        THEN pu.delivery_amount ELSE 0 END), 0)
                          AS delivery_legacy,
                      COALESCE(SUM(CASE WHEN pr.category = 'physical'
                                        THEN pu.amount - COALESCE(pu.delivery_amount, 0)
                                        ELSE 0 END), 0) AS physical,
                      COALESCE(SUM(CASE WHEN pr.category = 'physical' OR pr.category IS NULL
                                        THEN 0
                                        ELSE pu.amount - COALESCE(pu.delivery_amount, 0)
                                   END), 0) AS digital,
                      COALESCE(SUM(CASE WHEN pr.category IS NULL
                                        THEN pu.amount - COALESCE(pu.delivery_amount, 0)
                                        ELSE 0 END), 0) AS unknown
               FROM purchases pu
               LEFT JOIN products pr ON pr.id = pu.product_id
               WHERE datetime(pu.created_at) BETWEEN datetime(?) AND datetime(?)""",
            (dt_from, dt_to),
        ) as cur:
            row = dict(await cur.fetchone())
        # Бесплатные повторы не являются покупками, но их доставку всё равно
        # оплачивает бизнес и она уменьшает чистую прибыль периода.
        async with db.execute(
            """SELECT COALESCE(SUM(covered_delivery_cost), 0)
               FROM orders
               WHERE repeat_of_order_id IS NOT NULL
                 AND datetime(created_at) BETWEEN datetime(?) AND datetime(?)""",
            (dt_from, dt_to),
        ) as cur:
            row["delivery_cost"] += float((await cur.fetchone())[0] or 0)
        # Возвраты — по дате возврата: уменьшают прибыль периода, когда
        # деньги вернули. Обратная доставка, как и прямая, уходит в счёт СДЭК.
        async with db.execute(
            """SELECT COALESCE(SUM(amount), 0), COALESCE(SUM(return_delivery), 0)
               FROM refunds
               WHERE datetime(created_at) BETWEEN datetime(?) AND datetime(?)""",
            (dt_from, dt_to),
        ) as cur:
            refunds, back = await cur.fetchone()
        row["refunds"] = float(refunds or 0)
        row["delivery_cost"] += float(back or 0)
    # Товар без категории считаем цифрой: физику мы всегда помечаем сами
    row["digital"] += row.pop("unknown")
    return row


async def get_revenue_by_month(limit: int = 6) -> list[dict]:
    """Принято по месяцам: [{'month': 'ГГГГ-ММ', 'gross', 'count'}], свежие сверху.

    НПД считается со всей принятой суммы (см. config.NPD_PERCENT) — отсюда
    берётся начисление налога по месяцам, см. get_npd_payments_by_month.

    created_at хранится в UTC (SQLite CURRENT_TIMESTAMP), а чек в «Мой
    налог» пробивается по МСК — без поправки покупки с 00:00 до 02:59 МСК
    (21:00-23:59 UTC предыдущих суток) попадали бы в предыдущий месяц,
    хотя по факту относятся уже к новому.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT strftime('%Y-%m', datetime(created_at, '+3 hours')) AS month,
                      COALESCE(SUM(amount), 0) AS gross, COUNT(*) AS count
               FROM purchases GROUP BY month ORDER BY month DESC LIMIT ?""",
            (int(limit),),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_purchases_in_range(dt_from: str, dt_to: str) -> list[dict]:
    """Отдельные покупки (id, created_at, amount) за произвольный период —
    для точного расчёта, сколько из «Принято» Prodamus ещё не перевёл на
    счёт (см. handlers/finance.py, правило их поддержки — 2-й рабочий день)."""
    dt_from, dt_to = period_bounds(dt_from, dt_to)
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, created_at, amount, telegram_payment_id FROM purchases "
            "WHERE datetime(created_at) BETWEEN datetime(?) AND datetime(?)",
            (dt_from, dt_to),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_purchases_by_month(month: str) -> list[dict]:
    """Отдельные покупки за месяц ('ГГГГ-ММ', по МСК) — сверить с «Мой налог».
    who — чей это чек (danya | misha, как holder_sql), tax — НПД с него
    (6% от юрлица/ИП, иначе NPD_PERCENT)."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            f"""SELECT pu.id, pu.user_id, pu.created_at, pu.amount, pu.delivery_amount,
                      pr.name AS product_name, u.username, u.first_name,
                      {holder_sql()} AS who, pu.amount * {misha_tax_rate_sql()} AS tax
               FROM purchases pu
               LEFT JOIN products pr ON pr.id = pu.product_id
               LEFT JOIN users u ON u.user_id = pu.user_id
               WHERE strftime('%Y-%m', datetime(pu.created_at, '+3 hours')) = ?
               ORDER BY pu.created_at""",
            (month,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_refunds_by_month(month: str) -> float:
    """Возвраты покупателям за месяц (по МСК) — уменьшают доход Дани в месяце
    возврата (чек аннулируют с причиной «Возврат средств»)."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM refunds "
            "WHERE strftime('%Y-%m', datetime(created_at, '+3 hours')) = ?", (month,)) as cur:
            return float((await cur.fetchone())[0])


async def get_npd_payments_by_month(limit: int = 6) -> list[dict]:
    """Фактически оплаченный НПД по месяцам (по МСК): [{'month', 'total', 'count'}]."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT COALESCE(tax_month, strftime('%Y-%m', datetime(paid_at, '+3 hours'))) AS month,
                      COALESCE(SUM(amount), 0) AS total, COUNT(*) AS count
               FROM npd_payments GROUP BY month ORDER BY month DESC LIMIT ?""",
            (int(limit),),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


# ── Расходы ────────────────────────────────────────────────────────────

async def get_expense_categories() -> list[str]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT name FROM expense_categories ORDER BY position, name"
        ) as cur:
            return [r[0] for r in await cur.fetchall()]


async def add_expense_category(name: str) -> bool:
    """Новая статья расходов. False — если такая уже есть."""
    name = (name or "").strip()
    if not name:
        return False
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT COALESCE(MAX(position), 0) + 1 FROM expense_categories"
        ) as cur:
            pos = (await cur.fetchone())[0]
        cur = await db.execute(
            "INSERT OR IGNORE INTO expense_categories (name, position) VALUES (?, ?)",
            (name, pos),
        )
        await db.commit()
        return cur.rowcount > 0


PURPOSES = {"physical": "Физтовары", "digital": "Цифра", "general": "Общее"}


async def category_purpose(category: str) -> str:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT purpose FROM expense_categories WHERE name = ?",
                              (category,)) as cur:
            row = await cur.fetchone()
            return row[0] if row else "physical"


async def get_expenses_by_purpose(dt_from: str, dt_to: str) -> dict[str, float]:
    """Расходы за период по типу: physical / digital / general."""
    dt_from, dt_to = period_bounds(dt_from, dt_to)
    out = {k: 0.0 for k in PURPOSES}
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT purpose, COALESCE(SUM(amount), 0) FROM expenses "
            "WHERE datetime(spent_at) BETWEEN datetime(?) AND datetime(?) GROUP BY purpose",
            (dt_from, dt_to)) as cur:
            for purpose, total in await cur.fetchall():
                out[purpose if purpose in out else "physical"] += float(total)
    return out


async def add_expense(category: str, amount: float, comment: str = "",
                      user_id: int = 0, user_name: str = "", paid_by: str | None = None,
                      purpose: str | None = None) -> int:
    purpose = purpose or await category_purpose(category)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT INTO expenses (category, amount, comment, user_id, user_name, paid_by, purpose) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (category, float(amount), (comment or "").strip() or None,
             user_id, user_name, paid_by, purpose),
        )
        await db.commit()
        return cur.lastrowid


async def delete_expense(expense_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("DELETE FROM expenses WHERE id = ?", (expense_id,))
        await db.commit()
        return cur.rowcount > 0


async def get_expenses(date_from: str, date_to: str) -> list[dict]:
    """Расходы за период (даты 'ГГГГ-ММ-ДД' включительно), свежие сверху."""
    date_from, date_to = period_bounds(date_from, date_to)
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM expenses WHERE datetime(spent_at) BETWEEN datetime(?) AND datetime(?) "
            "ORDER BY spent_at DESC, id DESC",
            (date_from, date_to),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_expenses_summary(date_from: str, date_to: str) -> dict:
    """{'total': сумма, 'by_category': [{'category','total','cnt'}]}."""
    date_from, date_to = period_bounds(date_from, date_to)
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT category, COALESCE(SUM(amount), 0) AS total, COUNT(*) AS cnt "
            "FROM expenses WHERE datetime(spent_at) BETWEEN datetime(?) AND datetime(?) "
            "GROUP BY category ORDER BY total DESC",
            (date_from, date_to),
        ) as cur:
            rows = [dict(r) for r in await cur.fetchall()]
    return {"total": sum(r["total"] for r in rows), "by_category": rows}



async def get_personal_expenses(date_from: str, date_to: str) -> dict[str, float]:
    """Расходы, оплаченные кем-то лично, за период: {имя: сумма}. Эти деньги
    проект должен вернуть тому, кто платил, — при расчёте они прибавляются к
    его остатку. «Проект» и неуточнённые сюда не входят."""
    date_from, date_to = period_bounds(date_from, date_to)
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT paid_by, COALESCE(SUM(amount), 0) FROM expenses "
            "WHERE datetime(spent_at) BETWEEN datetime(?) AND datetime(?) "
            "AND paid_by IS NOT NULL AND paid_by != 'Проект' GROUP BY paid_by",
            (date_from, date_to),
        ) as cur:
            return {name: float(total) for name, total in await cur.fetchall()}

# ── Счёт СДЭК ──────────────────────────────────────────────────────────
#
# СДЭК работает постоплатой: мы отправляем посылки, а счёт за них приходит
# потом. Деньги на него клиент уже отдал вместе с заказом — доставка идёт
# транзитом и в дележ прибыли входит отдельно (services.payout.delivery_out).
#
# Отсюда две величины: сколько набежало по накладным и сколько мы уже
# отдали СДЭК по счетам. Разница — отложенные деньги, на которые придёт
# следующий счёт.

# Накладная набегает на счёт, когда заказ заведён в СДЭК (cdek_uuid) либо
# отмечен отправленным — накладную могли создать руками в кабинете.
# Покупки свёрнуты по заказу: в заказе из разных товаров строк purchases
# несколько, а накладная одна — фактическую сумму СДЭК считаем один раз
_CDEK_ACCRUED_FROM = """
               FROM orders o
               LEFT JOIN (SELECT telegram_payment_id,
                                 SUM(COALESCE(delivery_cost, 0)) AS delivery_cost,
                                 SUM(COALESCE(delivery_amount, 0)) AS delivery_amount
                            FROM purchases GROUP BY telegram_payment_id) pu
                      ON pu.telegram_payment_id = o.prodamus_order_id
               WHERE (o.cdek_uuid IS NOT NULL OR o.shipped_at IS NOT NULL)
                 AND (COALESCE(o.cdek_actual_cost, 0) > 0
                      OR COALESCE(o.covered_delivery_cost, 0) > 0
                      OR COALESCE(pu.delivery_cost, 0) > 0
                      OR COALESCE(pu.delivery_amount, 0) > 0)"""

# Сколько должны СДЭК (резерв «Отложено на СДЭК»): прежде всего фактическая
# сумма из API СДЭК (orders.cdek_actual_cost) — она сходится со счётом рубль
# в рубль. Пока её нет — наша оценка при оформлении (тариф + страховка + НДС),
# а у заказов до августа 2026 без оценки — delivery_amount за вычетом
# комиссии Prodamus (legacy, сводит services.payout.delivery_out).
_CDEK_ACCRUED_SUMS = """
                      COALESCE(SUM(CASE WHEN o.cdek_actual_cost IS NOT NULL
                                        THEN o.cdek_actual_cost
                                        WHEN COALESCE(pu.delivery_cost, 0) > 0
                                        THEN pu.delivery_cost
                                        ELSE COALESCE(o.covered_delivery_cost, 0)
                                   END
                                   -- обратная накладная по невыкупу; если её уже
                                   -- записали в возврат (refunds.return_delivery) — там
                                   + CASE WHEN EXISTS (SELECT 1 FROM refunds r
                                                        WHERE r.order_id = o.id
                                                          AND COALESCE(r.return_delivery, 0) > 0)
                                          THEN 0 ELSE COALESCE(o.cdek_return_cost, 0) END), 0) AS cost,
                      COALESCE(SUM(CASE WHEN o.cdek_actual_cost IS NULL
                                        AND COALESCE(pu.delivery_cost, 0) = 0
                                        AND COALESCE(o.covered_delivery_cost, 0) = 0
                                        THEN COALESCE(pu.delivery_amount, 0)
                                        ELSE 0 END), 0) AS legacy"""

# Дата, на которую набежала накладная: отправка, а пока её нет — дата
# заказа. Накладная заводится сразу после оплаты, счёт идёт с того же дня.
_CDEK_ACCRUED_DATE = "COALESCE(o.shipped_at, o.created_at)"


async def add_cdek_payment(amount: float, comment: str = "",
                           user_id: int = 0, user_name: str = "") -> int:
    """Оплаченный счёт СДЭК: сколько денег мы им отдали."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT INTO cdek_payments (amount, comment, user_id, user_name) "
            "VALUES (?, ?, ?, ?)",
            (float(amount), (comment or "").strip() or None, user_id, user_name),
        )
        await db.commit()
        return cur.lastrowid


async def delete_cdek_payment(payment_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("DELETE FROM cdek_payments WHERE id = ?", (payment_id,))
        await db.commit()
        return cur.rowcount > 0


async def get_cdek_payments(limit: int = 20) -> list[dict]:
    """Оплаченные счета, свежие сверху."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM cdek_payments ORDER BY paid_at DESC, id DESC LIMIT ?",
            (int(limit),),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_cdek_payments_summary(date_from: str | None = None,
                                    date_to: str | None = None) -> dict:
    """Оплаченные счета: {'total': сумма, 'count': сколько счетов}."""
    sql = ("SELECT COALESCE(SUM(amount), 0) AS total, COUNT(*) AS count "
           "FROM cdek_payments")
    params: tuple = ()
    if date_from and date_to:
        date_from, date_to = period_bounds(date_from, date_to)
        sql += " WHERE datetime(paid_at) BETWEEN datetime(?) AND datetime(?)"
        params = (date_from, date_to)
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(sql, params) as cur:
            return dict(await cur.fetchone())


def _cdek_total(row: dict) -> dict:
    """Дополняет строку выборки итогом: точные счета + оценка по старым."""
    import config
    from services.payout import delivery_out

    row = dict(row)
    row["cost"] = float(row["cost"])
    row["legacy"] = float(row["legacy"])
    row["total"] = delivery_out(row["cost"], row["legacy"],
                                config.PRODAMUS_FEE_PERCENT)
    return row


async def get_cdek_accrued(date_from: str | None = None,
                           date_to: str | None = None) -> dict:
    """Набежало по накладным: {'total', 'count', 'cost', 'legacy'}.

    legacy — часть суммы, посчитанная по старой формуле: у заказов до
    августа 2026 счёт СДЭК не сохранялся, и точной цифры для них нет.
    """
    sql = (f"SELECT COUNT(*) AS count,{_CDEK_ACCRUED_SUMS}{_CDEK_ACCRUED_FROM}")
    params: tuple = ()
    if date_from and date_to:
        date_from, date_to = period_bounds(date_from, date_to)
        sql += (f" AND datetime({_CDEK_ACCRUED_DATE}) "
                f"BETWEEN datetime(?) AND datetime(?)")
        params = (date_from, date_to)
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(sql, params) as cur:
            row = dict(await cur.fetchone())
        # Обратная доставка при возврате тоже приходит в счёте СДЭК
        back_sql = ("SELECT COUNT(*), COALESCE(SUM(return_delivery), 0) FROM refunds "
                    "WHERE COALESCE(return_delivery, 0) > 0")
        if params:
            back_sql += " AND datetime(created_at) BETWEEN datetime(?) AND datetime(?)"
        async with db.execute(back_sql, params) as cur:
            n, back = await cur.fetchone()
        row["count"] += n
        row["cost"] = float(row["cost"]) + float(back)
        adj_sql = "SELECT COALESCE(SUM(amount), 0) FROM cdek_adjustments"
        if params:
            adj_sql += " WHERE datetime(adj_date) BETWEEN datetime(?) AND datetime(?)"
        async with db.execute(adj_sql, params) as cur:
            row["cost"] += float((await cur.fetchone())[0])
        return _cdek_total(row)


async def get_cdek_accrued_by_month(limit: int = 6) -> list[dict]:
    """Накладные по месяцам (по МСК): [{'month': 'ГГГГ-ММ', 'total', 'count', …}]."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            f"SELECT strftime('%Y-%m', datetime({_CDEK_ACCRUED_DATE}, '+3 hours')) AS month, "
            f"COUNT(*) AS count,{_CDEK_ACCRUED_SUMS}{_CDEK_ACCRUED_FROM}"
            f" GROUP BY month ORDER BY month DESC LIMIT ?",
            (int(limit),),
        ) as cur:
            rows = {r["month"]: dict(r) for r in await cur.fetchall()}
        async with db.execute(
            "SELECT strftime('%Y-%m', datetime(created_at, '+3 hours')) AS month, "
            "COUNT(*), SUM(return_delivery) FROM refunds "
            "WHERE COALESCE(return_delivery, 0) > 0 GROUP BY month"
        ) as cur:
            for month, n, back in await cur.fetchall():
                r = rows.setdefault(month, {"month": month, "count": 0, "cost": 0.0, "legacy": 0.0})
                r["count"] += n
                r["cost"] = float(r["cost"]) + float(back)
        async with db.execute(
            "SELECT strftime('%Y-%m', datetime(adj_date, '+3 hours')) AS month, SUM(amount) "
            "FROM cdek_adjustments GROUP BY month"
        ) as cur:
            for month, amount in await cur.fetchall():
                r = rows.setdefault(month, {"month": month, "count": 0, "cost": 0.0, "legacy": 0.0})
                r["cost"] = float(r["cost"]) + float(amount)
    ordered = sorted(rows.values(), key=lambda r: r["month"], reverse=True)[:int(limit)]
    return [_cdek_total(r) for r in ordered]


async def get_cdek_account(date_from: str | None = None,
                           date_to: str | None = None) -> dict:
    """Состояние по СДЭК.

    due = набежало по накладным − оплачено счетов. Это отложенные деньги:
    столько мы должны СДЭК и столько придёт в следующем счёте. Минус
    означает переплату — оплатили вперёд.

    С границами периода те же суммы за него добавляются с префиксом period_.
    """
    accrued = await get_cdek_accrued()
    paid = await get_cdek_payments_summary()
    account = {
        "accrued": float(accrued["total"]),
        "accrued_count": int(accrued["count"]),
        # часть суммы посчитана по старой формуле — точного счёта нет
        "accrued_legacy": float(accrued["legacy"]),
        "paid": float(paid["total"]),
        "paid_count": int(paid["count"]),
        "due": float(accrued["total"]) - float(paid["total"]),
    }
    if date_from and date_to:
        p_accrued = await get_cdek_accrued(date_from, date_to)
        p_paid = await get_cdek_payments_summary(date_from, date_to)
        account["period_accrued"] = float(p_accrued["total"])
        account["period_accrued_count"] = int(p_accrued["count"])
        account["period_paid"] = float(p_paid["total"])
    return account


# ── Кассовый остаток: фактический НПД и выплаты партнёрам ────────────────
# (Взаиморасчёт считает НПД и доли начислением — сколько ДОЛЖНО уйти;
# здесь — сколько РЕАЛЬНО уже ушло, для сверки с банком.)

async def add_npd_payment(amount: float, comment: str = "",
                          user_id: int = 0, user_name: str = "",
                          paid_at: str | None = None, payer: str = "danya") -> int:
    """paid_at — если платёж закрывает конкретный прошлый месяц (кнопка
    «месяц оплачен»), иначе пишется CURRENT_TIMESTAMP (реально сегодня).
    payer — чей налог (danya | misha): у каждого свой «Мой налог» и свой
    резерв (services/settle.py)."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT INTO npd_payments (amount, comment, user_id, user_name, paid_at, payer) "
            "VALUES (?, ?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP), ?)",
            (float(amount), (comment or "").strip() or None, user_id, user_name, paid_at, payer),
        )
        await db.commit()
        return cur.lastrowid


async def delete_npd_payment(payment_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("DELETE FROM npd_payments WHERE id = ?", (payment_id,))
        await db.commit()
        return cur.rowcount > 0


async def get_npd_payments(limit: int = 20, tax_month: str | None = None) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        if tax_month:
            sql = """
                SELECT * FROM npd_payments
                WHERE COALESCE(tax_month, substr(datetime(paid_at, '+3 hours'), 1, 7)) = ?
                ORDER BY paid_at DESC, id DESC LIMIT ?
            """
            params = (tax_month, int(limit))
        else:
            sql = "SELECT * FROM npd_payments ORDER BY paid_at DESC, id DESC LIMIT ?"
            params = (int(limit),)
        async with db.execute(sql, params) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_npd_payments_summary(date_from: str | None = None,
                                   date_to: str | None = None) -> dict:
    sql = "SELECT COALESCE(SUM(amount), 0) AS total, COUNT(*) AS count FROM npd_payments"
    params: tuple = ()
    if date_from and date_to:
        date_from, date_to = period_bounds(date_from, date_to)
        sql += " WHERE datetime(paid_at) BETWEEN datetime(?) AND datetime(?)"
        params = (date_from, date_to)
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(sql, params) as cur:
            return dict(await cur.fetchone())


async def get_npd_payments_summary_by_tax_month(date_from: str, date_to: str) -> dict:
    """Payments tied to tax months inside a sales period, for reserve tracking."""
    date_from, date_to = period_bounds(date_from, date_to)
    sql = """
        SELECT COALESCE(SUM(amount), 0) AS total, COUNT(*) AS count
        FROM npd_payments
        WHERE tax_month IS NOT NULL
          AND datetime(tax_month || '-01') BETWEEN
              datetime(strftime('%Y-%m-01', datetime(?, '+3 hours'))) AND
              datetime(strftime('%Y-%m-01', datetime(?, '+3 hours')))
    """
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(sql, (date_from, date_to)) as cur:
            return dict(await cur.fetchone())


async def add_payout(recipient: str, amount: float, comment: str = "",
                     user_id: int = 0, user_name: str = "",
                     paid_at: str | None = None, source: str = "danya") -> int:
    """paid_at — UTC 'YYYY-MM-DD HH:MM:SS'; по умолчанию текущее время.
    source — чьими деньгами проекта заплачено (danya | misha)."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT INTO payouts (recipient, amount, comment, user_id, user_name, paid_at, source) "
            "VALUES (?, ?, ?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP), ?)",
            (recipient, float(amount), (comment or "").strip() or None, user_id, user_name,
             paid_at, source),
        )
        await db.commit()
        return cur.lastrowid


async def delete_payout(payout_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("DELETE FROM payouts WHERE id = ?", (payout_id,))
        await db.commit()
        return cur.rowcount > 0


async def get_payouts(limit: int = 20) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM payouts ORDER BY paid_at DESC, id DESC LIMIT ?",
            (int(limit),),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_payouts_summary(date_from: str | None = None,
                              date_to: str | None = None) -> dict:
    """{'total', 'count', 'by_recipient': {имя: сумма}}."""
    sql = "SELECT recipient, COALESCE(SUM(amount), 0) AS total, COUNT(*) AS count FROM payouts"
    params: tuple = ()
    if date_from and date_to:
        date_from, date_to = period_bounds(date_from, date_to)
        sql += " WHERE datetime(paid_at) BETWEEN datetime(?) AND datetime(?)"
        params = (date_from, date_to)
    sql += " GROUP BY recipient"
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(sql, params) as cur:
            rows = [dict(r) for r in await cur.fetchall()]
    by_recipient = {r["recipient"]: float(r["total"]) for r in rows}
    return {
        "total": sum(by_recipient.values()),
        "count": sum(int(r["count"]) for r in rows),
        "by_recipient": by_recipient,
    }


async def get_orders_for_finance_export(admin_ids: list[int] | None = None,
                                        partner_id: int | None = None) -> list[dict]:
    """Заказы для (пере)выгрузки в финансовый лист: order_code, дата, и
    сумма/отложено на СДЭК — суммой по всем purchases заказа (смешанный
    заказ из разных товаров хранится несколькими строками purchases с
    одним и тем же telegram_payment_id — здесь схлопываем их в одну).

    delivery_legacy — заказы до того, как в purchases стали сохранять
    точный счёт СДЭК (delivery_cost): для них точной цифры нет, отдаём
    сырую сумму доставки отдельно, чтобы вызывающий код прогнал её через
    services.payout.delivery_out() — ту же оценочную формулу, что и везде
    в боте для таких старых заказов.

    order_code бывает пуст у заказов до появления сквозной нумерации —
    для них берём prodamus_order_id (как и для цифровых покупок в
    get_digital_purchases_for_finance_export), иначе заказ молча
    выпадает из выгрузки.

    comment — названия товаров заказа через запятую (с «×N» при
    quantity > 1), для смешанного заказа — все позиции сразу.

    printer — ники (через запятую) всех, кто реально отмечал печать
    (order_prints), не тот, за кем заказ числится сейчас: заказ могли
    передать другому админу до печати, а могли и разделить между
    несколькими — здесь все, кто фактически напечатал хоть позицию.
    Подзапрос, а не JOIN — иначе с JOIN purchases он размножил бы строки
    заказа и испортил суммы.

    partner_positions — точное число позиций ЭТОГО заказа, напечатанных
    partner_id (см. order_print_credits) — для смешанных заказов из
    нескольких позиций, напечатанных разными людьми, точнее, чем строка
    printer (которая просто перечисляет всех причастных). Считается
    отдельным проходом в Python (не SQL) — order_print_credits разбирает
    routing/order_prints, это не выразить одним запросом. admin_ids не
    задан — колонки не будет (0 у всех), не задан только printer_id —
    пропускаем расчёт целиком."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT o.id, COALESCE(o.order_code, o.prodamus_order_id) AS order_code,
                      o.created_at,
                      COALESCE(SUM(pu.amount), 0) AS amount,
                      COALESCE(SUM(pu.delivery_cost), 0)
                          + COALESCE(MAX(o.covered_delivery_cost), 0) AS delivery_cost,
                      COALESCE(SUM(CASE WHEN COALESCE(pu.delivery_cost, 0) = 0
                                        THEN pu.delivery_amount ELSE 0 END), 0)
                          AS delivery_legacy,
                      COALESCE(GROUP_CONCAT(
                          p.name || CASE WHEN pu.quantity > 1
                                         THEN ' ×' || pu.quantity ELSE '' END,
                          ', '
                      ), 'Повтор: ' || op.name) AS comment,
                      (SELECT GROUP_CONCAT(DISTINCT op.user_name)
                         FROM order_prints op WHERE op.order_id = o.id) AS printer
               FROM orders o
               LEFT JOIN purchases pu ON pu.telegram_payment_id = o.prodamus_order_id
               LEFT JOIN products p ON p.id = pu.product_id
               LEFT JOIN products op ON op.id = o.product_id
               GROUP BY o.id
               ORDER BY o.created_at"""
        ) as cur:
            rows = [dict(r) for r in await cur.fetchall()]

    for r in rows:
        r["partner_positions"] = None
    if admin_ids and partner_id:
        for r in rows:
            order = await get_order(r["id"])
            prints = await get_order_prints(r["id"])
            # Тот же order_print_credits, что и в services.payout._print_credits
            # («Взаиморасчёт») — сколько именно сейчас числится, включая
            # заказы, ещё не тронутые печатью (тогда позиция засчитывается
            # по тому, за кем заказ вообще числится — так же, как в боте).
            credits = await order_print_credits(order, prints, admin_ids)
            r["partner_positions"] = credits.get(partner_id, 0)
    return rows


async def get_digital_purchases_for_finance_export() -> list[dict]:
    """Цифровые/инфобиз-покупки для финансового листа — в отличие от
    физтоваров, у них не бывает нескольких разных товаров в одной оплате,
    так что схлопывать нечего: каждая покупка — своя строка.

    Своего сквозного номера заказа (order_code) у них нет — в качестве
    идентификатора строки берём telegram_payment_id (id платежа в Prodamus)."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT pu.telegram_payment_id AS order_code, pu.created_at,
                      pu.amount, COALESCE(p.name, 'Проверка оплаты') AS product_name, p.category
               FROM purchases pu
               LEFT JOIN products p ON p.id = pu.product_id
               -- физтовар, проданный вне бота (/sale), заказа не имеет — тоже здесь;
               -- без товара — проверочные платежи (1 ₽ через PayAnyWay 23.10)
               WHERE COALESCE(p.category, 'digital') != 'physical'
                  OR pu.telegram_payment_id LIKE 'b2b-%'
               ORDER BY pu.created_at"""
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_expenses_for_finance_export() -> list[dict]:
    """Все расходы (см. /expenses) — расходные строки финансового листа."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, spent_at, category, amount, comment, paid_by, purpose FROM expenses ORDER BY spent_at"
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_payouts_for_finance_export() -> list[dict]:
    """Все выплаты партнёрам (см. «Взаиморасчёт») — тоже расходные строки
    финансового листа."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, paid_at, recipient, amount, comment FROM payouts ORDER BY paid_at"
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


WALLETS = {"payanyway": ("PayAnyWay", "paw-", "pawout", "PAYANYWAY_FEE_PERCENT"),
           "lava": ("lava.top", "lava-", "lavaout", "LAVA_FEE_PERCENT")}


def paw_withdrawal_fee(received: float) -> tuple[float, float]:
    """PayAnyWay при выводе берёт 4,5%, но не меньше 40 ₽. По сумме, пришедшей
    на карту, — (списано с баланса, комиссия)."""
    import config
    from decimal import Decimal, ROUND_HALF_UP
    pct, minimum = config.PAYANYWAY_FEE_PERCENT / 100, config.PAYANYWAY_FEE_MIN
    gross = received / (1 - pct)
    if gross * pct < minimum:
        gross = received + minimum
    gross = round(gross, 2)
    # PayAnyWay округляет комиссию от списанного до копейки вверх с половины,
    # и обратный пересчёт бывает неоднозначен на копейку (38 611,60 на карту ←
    # 40 431,00 или 40 430,99). Берём согласованный вариант, предпочитая целые
    # рубли — на балансе копятся суммы оплат, обычно без копеек.
    cents = Decimal("0.01")
    fits = []
    for g in (gross - 0.01, gross, gross + 0.01):
        g = Decimal(str(round(g, 2)))
        fee = max((g * Decimal(str(pct))).quantize(cents, ROUND_HALF_UP), Decimal(str(minimum)))
        if (Decimal(str(received)).quantize(cents) + fee) == g:
            fits.append(g)
    if fits:
        gross = float(next((g for g in fits if g == g.to_integral_value()), fits[len(fits) // 2]))
    return gross, round(gross - received, 2)


def paw_fee_from_gross(gross: float) -> float:
    """Комиссия PayAnyWay, если с баланса списано gross (4,5%, не меньше 40 ₽)."""
    import config
    from decimal import Decimal, ROUND_HALF_UP
    fee = (Decimal(str(round(gross, 2))) * Decimal(str(config.PAYANYWAY_FEE_PERCENT / 100))
           ).quantize(Decimal("0.01"), ROUND_HALF_UP)
    return float(max(fee, Decimal(str(config.PAYANYWAY_FEE_MIN))))


async def add_paw_withdrawal(amount: float, comment: str = "", user_id: int = 0,
                             user_name: str = "", provider: str = "payanyway",
                             gross: float | None = None) -> int:
    """amount — сколько пришло на карту; с баланса PayAnyWay списывается больше
    на его комиссию (paw_withdrawal_fee). gross — если известно, сколько списано
    с баланса («Вывел всё»): тогда amount не нужен, комиссию считаем от gross."""
    if gross is not None:
        fee = paw_fee_from_gross(gross) if provider == "payanyway" else 0.0
        gross = round(float(gross), 2)
    else:
        gross, fee = paw_withdrawal_fee(amount) if provider == "payanyway" else (float(amount), 0.0)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT INTO paw_withdrawals (amount, comment, user_id, user_name, provider, fee) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (gross, (comment or "").strip() or None, user_id, user_name, provider, fee))
        await db.commit()
        return cur.lastrowid


async def delete_paw_withdrawal(withdrawal_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("DELETE FROM paw_withdrawals WHERE id = ?", (withdrawal_id,))
        await db.commit()
        return cur.rowcount > 0


async def get_paw_withdrawals() -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM paw_withdrawals ORDER BY paid_at") as cur:
            return [dict(r) for r in await cur.fetchall()]


async def paw_balance(provider: str = "payanyway") -> float:
    """Сколько лежит на балансе PayAnyWay / lava.top: оплаты (у lava.top — за
    вычетом её комиссии) минус всё списанное выводами (/payments → «Вывод с …»)."""
    import config
    _, prefix, _, fee_attr = WALLETS[provider]
    async with aiosqlite.connect(DB_PATH) as db:
        # PayAnyWay держит оплаты целиком (комиссия — при выводе), lava.top
        # удерживает свою сразу
        pct = 0.0 if provider == "payanyway" else getattr(config, fee_attr) / 100
        net = (await (await db.execute(
            "SELECT COALESCE(SUM(amount * (1 - ?)), 0) FROM purchases "
            "WHERE telegram_payment_id LIKE ?", (pct, prefix + "%"))).fetchone())[0]
        out = (await (await db.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM paw_withdrawals "
            "WHERE COALESCE(provider, 'payanyway') = ?", (provider,))).fetchone())[0]
    return float(net) - float(out)


async def lava_usd_balance() -> float:
    """Сколько долларов на балансе lava.top — так, как Миша видит в кабинете:
    оплаты за вычетом комиссии lava.top. Выводы мы пишем в рублях, их вычитаем
    в той же пропорции, что рублёвый остаток (paw_balance("lava"))."""
    async with aiosqlite.connect(DB_PATH) as db:
        usd = (await (await db.execute(
            "SELECT COALESCE(SUM(amount_usd - COALESCE(fee_usd, 0)), 0) FROM lava_payments "
            "WHERE status = 'succeeded'")).fetchone())[0]
        out = (await (await db.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM paw_withdrawals WHERE provider = 'lava'")).fetchone())[0]
    if not usd:
        return 0.0
    left = await paw_balance("lava")
    total = left + float(out)
    return round(float(usd) * (left / total if total > 0 else 0.0), 2)


async def get_cdek_payments_for_finance_export() -> list[dict]:
    """Все оплаченные счета СДЭК (см. /cdek) — расходные строки финансового
    листа. В отличие от «Отложено на СДЭК» в строке прихода (это оценка
    с каждого заказа) — здесь факт: сколько реально ушло по счёту."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, paid_at, amount, comment FROM cdek_payments ORDER BY paid_at"
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_npd_payments_for_finance_export() -> list[dict]:
    """Все оплаты налога НПД (см. «Кассовый остаток») — расходные строки
    финансового листа. В отличие от «Налог» в строке прихода (начисление
    с каждого заказа) — здесь факт: сколько реально уплачено."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, paid_at, amount, comment, payer FROM npd_payments ORDER BY paid_at"
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_cashflow_export_rows(admin_ids: list[int] | None = None,
                                   partner_id: int | None = None) -> list[dict]:
    """Все операции для финансового листа — приходы (физ- и цифровые
    товары) и расходы (траты, выплаты партнёрам, оплаты СДЭК и налога
    НПД) одним списком, по дате.

    Общая форма строки: {code, created_at, amount, kind, comment,
    delivery_cost, delivery_legacy}. delivery_cost/delivery_legacy —
    только у приходов физтоваров (см. get_orders_for_finance_export);
    у остальных строк — None, чтобы вызывающий код (backfill_finance_rows)
    не считал для них формулу Комиссии/Налога/СДЭК/К выплате.

    admin_ids/partner_id — прокидываются в get_orders_for_finance_export
    для колонки «сколько позиций напечатал партнёр» (см. её докстринг);
    не заданы — колонка будет нулевой."""
    rows = []

    for r in await get_orders_for_finance_export(admin_ids, partner_id):
        rows.append({
            "code": r["order_code"], "created_at": r["created_at"], "amount": r["amount"],
            "kind": "Приход", "comment": r["comment"] or "",
            "delivery_cost": r["delivery_cost"], "delivery_legacy": r["delivery_legacy"],
            "goods_type": "Физический", "printer": r["printer"] or "",
            "partner_positions": r["partner_positions"],
        })

    for r in await get_digital_purchases_for_finance_export():
        rows.append({
            "code": r["order_code"], "created_at": r["created_at"], "amount": r["amount"],
            "kind": "Приход", "comment": r["product_name"] or "",
            "delivery_cost": 0.0, "delivery_legacy": 0.0,
            "goods_type": "Физический" if r.get("category") == "physical" else "Цифровой",
            "printer": "",
        })

    # Возврат — приход с минусом и своим типом «Возврат»: формулы сводки
    # считают выручку как всё, что не «Расход» (выручка, налог, СДЭК, доли). Комиссию Prodamus при
    # возврате не возвращают — у строки её нет (см. operation_values).
    for r in await get_refunds():
        num = (re.findall(r"\d+", r["order_code"] or "") or [str(r["order_id"])])[-1]
        comment = f"Возврат по заказу №{num}" + (f": {r['reason']}" if r["reason"] else "")
        rows.append({
            "code": f"refund-{r['id']}", "created_at": r["created_at"],
            "amount": -float(r["amount"]), "kind": "Возврат", "comment": comment,
            "delivery_cost": float(r["return_delivery"] or 0), "delivery_legacy": 0.0,
            "goods_type": "Возврат", "printer": "", "refund": True,
        })

    for r in await get_expenses_for_finance_export():
        comment = r["category"] if not r["comment"] else f"{r['category']}: {r['comment']}"
        rows.append({
            "code": f"exp-{r['id']}", "created_at": r["spent_at"], "amount": r["amount"],
            "kind": "Расход", "comment": comment, "paid_by": r["paid_by"] or "Не уточнено",
            "purpose": PURPOSES.get(r.get("purpose") or "physical", "Физтовары"),
            "delivery_cost": None, "delivery_legacy": None,
        })

    for r in await get_payouts_for_finance_export():
        comment = f"Выплата {r['recipient']}" + (f": {r['comment']}" if r["comment"] else "")
        rows.append({
            "code": f"payout-{r['id']}", "created_at": r["paid_at"], "amount": r["amount"],
            "kind": "Расход", "comment": comment,
            "delivery_cost": None, "delivery_legacy": None,
        })

    for r in await get_cdek_payments_for_finance_export():
        comment = "Оплата СДЭК" + (f": {r['comment']}" if r["comment"] else "")
        rows.append({
            "code": f"cdek-{r['id']}", "created_at": r["paid_at"], "amount": r["amount"],
            "kind": "Расход", "comment": comment,
            "delivery_cost": None, "delivery_legacy": None,
        })

    for r in await get_paw_withdrawals():
        name, _, code, _ = WALLETS.get(r.get("provider") or "payanyway", WALLETS["payanyway"])
        rows.append({
            "code": f"{code}-{r['id']}", "created_at": r["paid_at"], "amount": r["amount"],
            "kind": "Расход", "fee": float(r.get("fee") or 0),
            "comment": f"Вывод с баланса {name}" + (f": {r['comment']}" if r["comment"] else ""),
            "delivery_cost": None, "delivery_legacy": None,
        })

    for r in await get_npd_payments_for_finance_export():
        comment = "Налог НПД" + (f": {r['comment']}" if r["comment"] else "")
        rows.append({
            "code": f"npd-{r['id']}", "created_at": r["paid_at"], "amount": r["amount"],
            "kind": "Расход", "comment": comment,
            "delivery_cost": None, "delivery_legacy": None,
            "holder": "Миша" if r.get("payer") == "misha" else "Даня",
        })

    # Переводы между нами (взаиморасчёт): «Расход» с кодом transfer-N —
    # формулы «Финансов» его не считают (там коды exp/cdek/npd/payout),
    # лист «Взаиморасчёт» берёт: «У кого деньги» — кто отдал, «Получатель» — кто получил
    names = {"danya": "Даня", "misha": "Миша"}
    for r in await get_partner_transfers(limit=100000):
        rows.append({
            "code": f"transfer-{r['id']}", "created_at": r["paid_at"], "amount": r["amount"],
            "kind": "Расход",
            "comment": f"Перевод {names[r['from_who']]} → {names[r['to_who']]}"
                       + (f": {r['comment']}" if r.get("comment") else ""),
            "recipient": names[r["to_who"]], "holder": names[r["from_who"]],
            "delivery_cost": None, "delivery_legacy": None,
        })

    rows.sort(key=lambda r: r["created_at"] or "")
    return rows


async def get_orders(only_unshipped: bool = False) -> list[dict]:
    """Оплаченные заказы (для аналитики отправок), свежие сверху."""
    # Полный возврат до отправки — заказ отменён: печатать и слать нечего
    where = ("WHERE o.shipped_at IS NULL AND COALESCE(r.full, 0) = 0"
             if only_unshipped else "")
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            f"""SELECT o.*, pr.name AS product_name, u.username, u.first_name,
                       {_REFUND_COLS}
                FROM orders o
                LEFT JOIN products pr ON o.product_id = pr.id
                LEFT JOIN users u ON o.user_id = u.user_id
                LEFT JOIN refunds r ON r.order_id = o.id
                {where}
                ORDER BY o.created_at DESC"""
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]


async def get_pending_orders() -> list[dict]:
    """Незавершённые заказы: опрос заполнен, но оплаты не было.
    (После успешной оплаты вебхук удаляет строку.)"""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT pd.*, pr.name AS product_name, pr.price AS product_price,
                      u.username, u.first_name
               FROM pending_deliveries pd
               LEFT JOIN products pr ON pd.product_id = pr.id
               LEFT JOIN users u ON pd.user_id = u.user_id
               ORDER BY pd.created_at DESC"""
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]


async def get_pending_order(user_id: int, product_id: int) -> Optional[dict]:
    """Возвращает {delivery_str, survey_json} — детали заказа, сохранённые до оплаты."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM pending_deliveries WHERE user_id = ? AND product_id = ?",
            (user_id, product_id),
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None


async def get_pending_delivery(user_id: int, product_id: int) -> Optional[str]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT delivery_str FROM pending_deliveries WHERE user_id = ? AND product_id = ?",
            (user_id, product_id),
        ) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else None


async def mark_pending_nudged(user_id: int, product_id: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE pending_deliveries SET nudged_at = CURRENT_TIMESTAMP "
            "WHERE user_id = ? AND product_id = ?", (user_id, product_id))
        await db.commit()


async def recently_nudged_pending(user_id: int, days: int = 14) -> Optional[dict]:
    """Незавершённый заказ, про который клиента недавно спрашивали.

    Нужен, чтобы его ответ обычным текстом дошёл до админов: заказа у
    человека нет, просьбы об отзыве тоже — без этого сообщение бы пропало.
    """
    from datetime import datetime, timezone, timedelta
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT pd.*, pr.name AS product_name FROM pending_deliveries pd
               LEFT JOIN products pr ON pr.id = pd.product_id
               WHERE pd.user_id = ? AND pd.nudged_at >= ?
               ORDER BY pd.nudged_at DESC LIMIT 1""", (user_id, since),
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def delete_pending_delivery(user_id: int, product_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "DELETE FROM pending_deliveries WHERE user_id = ? AND product_id = ?",
            (user_id, product_id),
        )
        await db.commit()


# ── Бесплатный заказ для блогера (handlers/blogger_order.py) ──────────────────

async def _blogger_one(sql: str, args: tuple) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(sql, args) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def _blogger_write(sql: str, args: tuple) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(sql, args)
        await db.commit()
        return cur.rowcount > 0


async def open_blogger_invite_by_username(username: str) -> Optional[dict]:
    """Непогашенное приглашение на ник (без @, регистр не важен)."""
    return await _blogger_one(
        """SELECT * FROM blogger_invites WHERE username = lower(?)
             AND used_at IS NULL AND cancelled_at IS NULL
           ORDER BY id DESC LIMIT 1""", (username.lstrip("@"),))


async def create_blogger_invite(token: str, username: str, created_by: int) -> dict:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT INTO blogger_invites (token, username, created_by) "
                         "VALUES (?, lower(?), ?)", (token, username.lstrip("@"), created_by))
        await db.commit()
    return await get_blogger_invite(token)


async def get_blogger_invite(token: str) -> Optional[dict]:
    return await _blogger_one("SELECT * FROM blogger_invites WHERE token = ?", (token,))


async def get_blogger_invite_by_id(invite_id: int) -> Optional[dict]:
    return await _blogger_one("SELECT * FROM blogger_invites WHERE id = ?", (invite_id,))


async def bind_blogger_invite(invite_id: int, user_id: int) -> bool:
    """Привязывает приглашение к аккаунту при первом открытии."""
    return await _blogger_write(
        """UPDATE blogger_invites SET user_id = ?, opened_at = CURRENT_TIMESTAMP
           WHERE id = ? AND user_id IS NULL AND cancelled_at IS NULL""", (user_id, invite_id))


async def use_blogger_invite(invite_id: int, user_id: int) -> bool:
    """Гасит приглашение ровно один раз — второй заказ по нему не пройдёт."""
    return await _blogger_write(
        """UPDATE blogger_invites SET used_at = CURRENT_TIMESTAMP
           WHERE id = ? AND user_id = ? AND used_at IS NULL AND cancelled_at IS NULL""",
        (invite_id, user_id))


async def unuse_blogger_invite(invite_id: int) -> None:
    """Заказ не провёлся — приглашение снова в силе."""
    await _blogger_write("UPDATE blogger_invites SET used_at = NULL WHERE id = ? "
                         "AND order_code IS NULL", (invite_id,))


async def set_blogger_order_code(invite_id: int, order_code: str) -> None:
    await _blogger_write("UPDATE blogger_invites SET order_code = ? WHERE id = ?",
                         (order_code, invite_id))


async def cancel_blogger_invite(invite_id: int) -> bool:
    return await _blogger_write(
        """UPDATE blogger_invites SET cancelled_at = CURRENT_TIMESTAMP
           WHERE id = ? AND used_at IS NULL AND cancelled_at IS NULL""", (invite_id,))


async def list_blogger_invites(limit: int = 30) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM blogger_invites ORDER BY id DESC LIMIT ?",
                              (limit,)) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def upsert_user(user_id: int, username: Optional[str], first_name: str,
                      ref: Optional[str] = None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO users (user_id, username, first_name, launch_count, first_seen, last_seen, ref)
               VALUES (?, ?, ?, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, ?)
               ON CONFLICT(user_id) DO UPDATE SET
                   username     = excluded.username,
                   first_name   = excluded.first_name,
                   launch_count = launch_count + 1,
                   last_seen    = CURRENT_TIMESTAMP,
                   ref          = COALESCE(users.ref, excluded.ref)""",
            (user_id, username, first_name, ref),
        )
        await db.commit()


async def get_user_ref(user_id: int) -> Optional[str]:
    """Возвращает источник (ref) пользователя."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT ref FROM users WHERE user_id = ?", (user_id,)
        ) as cur:
            row = await cur.fetchone()
            return row[0] if row else None


async def add_settlement(gross: float, fee: float, net: float, count: int,
                         carry_owner: float = 0.0, carry_partner: float = 0.0):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO settlements (gross, fee, net, count, carry_owner, carry_partner) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (gross, fee, net, count, carry_owner, carry_partner),
        )
        await db.commit()


async def get_last_settlement() -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM settlements ORDER BY settled_at DESC LIMIT 1"
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def get_settlements(limit: int = 10) -> list[dict]:
    """Прошлые расчёты, свежие сверху — для «Истории взаиморасчётов»."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM settlements ORDER BY settled_at DESC LIMIT ?",
            (int(limit),),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_sales_by_product() -> list[dict]:
    """Разбивка продаж по товарам: name, count, revenue (по убыванию выручки)."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT COALESCE(pr.name, 'Товар #' || pu.product_id) AS name,
                      COUNT(*) AS count,
                      COALESCE(SUM(pu.amount), 0) AS revenue
               FROM purchases pu
               LEFT JOIN products pr ON pu.product_id = pr.id
               GROUP BY pu.product_id
               ORDER BY revenue DESC""",
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_purchases_export() -> list[dict]:
    """Все покупки для выгрузки в файл (свежие сверху)."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT pu.id, pu.created_at, pu.user_id, pu.username,
                      COALESCE(pr.name, 'Товар #' || pu.product_id) AS product,
                      pu.amount, pu.telegram_payment_id
               FROM purchases pu
               LEFT JOIN products pr ON pu.product_id = pr.id
               ORDER BY pu.created_at DESC""",
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_monthly_earnings_breakdown(months: int = 12) -> list[dict]:
    """
    Возвращает список последних N месяцев с суммами продаж.
    Каждая запись: year, month, count, total
    """
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            f"""SELECT
                strftime('%Y', created_at) AS year,
                strftime('%m', created_at) AS month,
                COUNT(*) AS count,
                COALESCE(SUM(amount), 0) AS total,
                COALESCE(SUM(delivery_amount), 0) AS delivery,
                {_DELIVERY_COST_SQL}
               FROM purchases
               GROUP BY year, month
               ORDER BY year DESC, month DESC
               LIMIT ?""",
            (months,),
        ) as cur:
            rows = await cur.fetchall()
            return [dict(r) for r in rows]


async def get_monthly_purchases_report(year: int, month: int) -> dict:
    """
    Полная сводка покупок за указанный месяц.
    Возвращает: count, total, by_product, new_users, avg_order, best_day.
    """
    month_from = f"{year:04d}-{month:02d}-01"
    # последний день месяца
    import calendar
    last_day = calendar.monthrange(year, month)[1]
    month_to = f"{year:04d}-{month:02d}-{last_day:02d}"

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row

        async with db.execute(
            f"""SELECT COUNT(*) as cnt, COALESCE(SUM(amount), 0) as total,
                      COALESCE(SUM(delivery_amount), 0) as delivery,
                      {_DELIVERY_COST_SQL}
               FROM purchases
               WHERE DATE(created_at, '+3 hours') BETWEEN ? AND ?""",
            (month_from, month_to),
        ) as cur:
            row = await cur.fetchone()
            count = int(row["cnt"])
            total = float(row["total"])
            delivery = float(row["delivery"])
            delivery_cost = float(row["delivery_cost"])
            delivery_legacy = float(row["delivery_legacy"])

        async with db.execute(
            """SELECT pr.name, COALESCE(SUM(pu.quantity), COUNT(*)) as cnt,
                      COALESCE(SUM(pu.amount), 0) as subtotal
               FROM purchases pu
               LEFT JOIN products pr ON pu.product_id = pr.id
               WHERE DATE(pu.created_at, '+3 hours') BETWEEN ? AND ?
               GROUP BY pu.product_id
               ORDER BY subtotal DESC""",
            (month_from, month_to),
        ) as cur:
            by_product = [dict(r) for r in await cur.fetchall()]

        async with db.execute(
            """SELECT COUNT(*) FROM users
               WHERE DATE(first_seen, '+3 hours') BETWEEN ? AND ?""",
            (month_from, month_to),
        ) as cur:
            new_users = (await cur.fetchone())[0]

        avg_order = round(total / count, 2) if count else 0

        # Лучший день по выручке
        async with db.execute(
            """SELECT DATE(created_at, '+3 hours') as day, COALESCE(SUM(amount), 0) as day_total
               FROM purchases
               WHERE DATE(created_at, '+3 hours') BETWEEN ? AND ?
               GROUP BY day
               ORDER BY day_total DESC
               LIMIT 1""",
            (month_from, month_to),
        ) as cur:
            row = await cur.fetchone()
            best_day = dict(row) if row else None

        # Уникальных покупателей
        async with db.execute(
            """SELECT COUNT(DISTINCT user_id) FROM purchases
               WHERE DATE(created_at, '+3 hours') BETWEEN ? AND ?""",
            (month_from, month_to),
        ) as cur:
            unique_buyers = (await cur.fetchone())[0]

    return {
        "count": count,
        "total": total,
        "delivery": delivery,
        "delivery_cost": delivery_cost,
        "delivery_legacy": delivery_legacy,
        "by_product": by_product,
        "new_users": new_users,
        "avg_order": avg_order,
        "best_day": best_day,
        "unique_buyers": unique_buyers,
    }


async def get_purchases_report(date_str: str) -> dict:
    """
    Возвращает сводку покупок за указанную дату (формат YYYY-MM-DD) по Москве —
    как и расчёт денег (payout.split), иначе ночные покупки попадают в
    заголовок отчёта не тем днём, что в «Чистыми».
    """
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            f"""SELECT COUNT(*) as cnt, COALESCE(SUM(amount), 0) as total,
                      COALESCE(SUM(delivery_amount), 0) as delivery,
                      {_DELIVERY_COST_SQL}
               FROM purchases
               WHERE DATE(created_at, '+3 hours') = ?""",
            (date_str,),
        ) as cur:
            row = await cur.fetchone()
            count = row["cnt"]
            total = row["total"]
            delivery = row["delivery"]
            delivery_cost = float(row["delivery_cost"])
            delivery_legacy = float(row["delivery_legacy"])

        async with db.execute(
            """SELECT pr.name, COALESCE(SUM(pu.quantity), COUNT(*)) as cnt,
                      COALESCE(SUM(pu.amount), 0) as subtotal
               FROM purchases pu
               LEFT JOIN products pr ON pu.product_id = pr.id
               WHERE DATE(pu.created_at, '+3 hours') = ?
               GROUP BY pu.product_id
               ORDER BY subtotal DESC""",
            (date_str,),
        ) as cur:
            rows = await cur.fetchall()
            by_product = [dict(r) for r in rows]

    return {"count": count, "total": total, "delivery": delivery,
            "delivery_cost": delivery_cost, "delivery_legacy": delivery_legacy,
            "by_product": by_product}


async def get_stats() -> dict:
    async with aiosqlite.connect(DB_PATH) as db:
        # --- Пользователи ---
        async with db.execute("SELECT COUNT(*), COALESCE(SUM(launch_count), 0) FROM users") as cur:
            total_users, total_launches = await cur.fetchone()
        async with db.execute(
            "SELECT COUNT(*) FROM users WHERE DATE(first_seen) = DATE('now')"
        ) as cur:
            new_today = (await cur.fetchone())[0]
        async with db.execute(
            "SELECT COUNT(*) FROM users WHERE first_seen >= DATE('now', '-7 days')"
        ) as cur:
            new_week = (await cur.fetchone())[0]
        async with db.execute(
            "SELECT COUNT(*) FROM users WHERE first_seen >= DATE('now', '-30 days')"
        ) as cur:
            new_month = (await cur.fetchone())[0]

        # --- Заказы и выручка (всё время) ---
        async with db.execute("SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM purchases") as cur:
            total_orders, total_revenue = await cur.fetchone()
        async with db.execute("SELECT COUNT(DISTINCT user_id) FROM purchases") as cur:
            unique_buyers = (await cur.fetchone())[0]

        # --- Заказы и выручка за периоды ---
        for period, col_o, col_r in [
            ("DATE('now')", "orders_today", "revenue_today"),
            ("DATE('now', '-7 days')", "orders_week", "revenue_week"),
            ("DATE('now', '-30 days')", "orders_month", "revenue_month"),
        ]:
            pass  # заполним ниже через отдельные запросы

        async with db.execute(
            "SELECT COUNT(*), COALESCE(SUM(amount),0) FROM purchases WHERE DATE(created_at)=DATE('now')"
        ) as cur:
            orders_today, revenue_today = await cur.fetchone()
        async with db.execute(
            "SELECT COUNT(*), COALESCE(SUM(amount),0) FROM purchases WHERE created_at >= DATE('now','-7 days')"
        ) as cur:
            orders_week, revenue_week = await cur.fetchone()
        async with db.execute(
            "SELECT COUNT(*), COALESCE(SUM(amount),0) FROM purchases WHERE created_at >= DATE('now','-30 days')"
        ) as cur:
            orders_month, revenue_month = await cur.fetchone()

        # --- Средний чек ---
        avg_order = round(total_revenue / total_orders, 0) if total_orders else 0

        # --- Топ товар ---
        async with db.execute(
            """SELECT pr.name, COUNT(*) as cnt
               FROM purchases pu LEFT JOIN products pr ON pu.product_id = pr.id
               GROUP BY pu.product_id ORDER BY cnt DESC LIMIT 1"""
        ) as cur:
            row = await cur.fetchone()
            top_product = f"{row[0]} ({row[1]} шт.)" if row and row[0] else "—"

        # --- Список ожидания ---
        async with db.execute("SELECT COUNT(*) FROM waitlist_entries") as cur:
            waitlist_total = (await cur.fetchone())[0]

        # --- Конверсия ---
        conversion = round(unique_buyers / total_users * 100, 1) if total_users else 0

        return {
            # пользователи
            "total_users":    total_users,
            "total_launches": total_launches,
            "new_today":      new_today,
            "new_week":       new_week,
            "new_month":      new_month,
            # продажи
            "total_orders":   total_orders,
            "total_revenue":  total_revenue,
            "unique_buyers":  unique_buyers,
            "avg_order":      int(avg_order),
            "orders_today":   orders_today,
            "revenue_today":  revenue_today,
            "orders_week":    orders_week,
            "revenue_week":   revenue_week,
            "orders_month":   orders_month,
            "revenue_month":  revenue_month,
            # прочее
            "top_product":    top_product,
            "waitlist_total": waitlist_total,
            "conversion":     conversion,
        }


# --- Курс: опции, доступы к разделам, очередь на разбор ---

async def get_course_product(include_inactive: bool = True) -> Optional[dict]:
    """Товар курса — тот, у которого заведены опции (см. course_options)."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT p.* FROM products p
               WHERE p.id IN (SELECT product_id FROM course_options)
               ORDER BY p.id LIMIT 1"""
        ) as cur:
            row = await cur.fetchone()
    product = dict(row) if row else None
    if product and not include_inactive and not product.get("active"):
        return None
    return product


async def get_course_options(product_id: int | None = None) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        sql = "SELECT * FROM course_options"
        args: tuple = ()
        if product_id is not None:
            sql += " WHERE product_id = ?"
            args = (product_id,)
        async with db.execute(sql + " ORDER BY position, id", args) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_course_option(option_id: int) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM course_options WHERE id = ?", (option_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def add_course_option(product_id: int, slug: str, title: str, sections: str,
                            price: int, price_full: int, position: int,
                            review_bonus: bool = False) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """INSERT INTO course_options
                   (product_id, slug, title, sections, price, price_full, position, review_bonus)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (product_id, slug, title, sections, price, price_full, position,
             1 if review_bonus else 0),
        )
        await db.commit()
        return cur.lastrowid


async def set_course_option_prices(slug: str, price: int, price_full: int,
                                   price_mid: int | None = None) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "UPDATE course_options SET price = ?, price_mid = ?, price_full = ? WHERE slug = ?",
            (price, price_mid, price_full, slug),
        )
        await db.commit()
        return cur.rowcount > 0


async def add_course_purchase(user_id: int, username: Optional[str], product_id: int,
                              option_id: int, payment_id: str, amount: int) -> Optional[int]:
    """Записывает покупку курса и возвращает её id. None — этот платёж уже
    записан (повторный вебхук), выдавать второй раз нечего."""
    async with aiosqlite.connect(DB_PATH) as db:
        # Проверка и запись одним запросом — два одновременных вебхука
        # одного платежа не проскочат оба
        cur = await db.execute(
            """INSERT INTO purchases
                   (user_id, username, product_id, telegram_payment_id, amount, course_option_id)
               SELECT ?, ?, ?, ?, ?, ?
               WHERE ? = '' OR NOT EXISTS
                   (SELECT 1 FROM purchases WHERE telegram_payment_id = ?)""",
            (user_id, username, product_id, payment_id, amount, option_id,
             payment_id or "", payment_id or ""),
        )
        await db.commit()
        return cur.lastrowid if cur.rowcount > 0 else None


async def grant_course_access(user_id: int, sections: list[str], purchase_id: int | None,
                              test: bool = False) -> list[str]:
    """Открывает разделы. Возвращает те, что открыты этой покупкой впервые
    (или заново после отзыва); уже открытые не трогает. Настоящая оплата
    перекрывает тестовый доступ, тестовая настоящий — нет."""
    granted = []
    async with aiosqlite.connect(DB_PATH) as db:
        for section in sections:
            cur = await db.execute(
                """INSERT INTO course_access (user_id, section, purchase_id, test)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(user_id, section) DO UPDATE
                       SET purchase_id = excluded.purchase_id,
                           test = excluded.test,
                           granted_at = CURRENT_TIMESTAMP,
                           revoked_at = NULL
                       WHERE course_access.revoked_at IS NOT NULL
                          OR (course_access.test = 1 AND excluded.test = 0)""",
                (user_id, section, purchase_id, 1 if test else 0),
            )
            if cur.rowcount > 0:
                granted.append(section)
        await db.commit()
    return granted


async def revoke_course_access(user_id: int, sections: list[str] | None = None) -> int:
    """Снимает доступ (возврат, бан). sections=None — ко всем разделам."""
    async with aiosqlite.connect(DB_PATH) as db:
        sql = ("UPDATE course_access SET revoked_at = CURRENT_TIMESTAMP "
               "WHERE user_id = ? AND revoked_at IS NULL")
        args: list = [user_id]
        if sections:
            sql += f" AND section IN ({','.join('?' * len(sections))})"
            args += sections
        cur = await db.execute(sql, args)
        await db.commit()
        return cur.rowcount


async def get_user_course_sections(user_id: int) -> set[str]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT section FROM course_access WHERE user_id = ? AND revoked_at IS NULL",
            (user_id,),
        ) as cur:
            return {r[0] for r in await cur.fetchall()}


async def get_user_test_course_sections(user_id: int) -> set[str]:
    """Разделы, открытые тестовой оплатой (без денег)."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT section FROM course_access WHERE user_id = ? AND revoked_at IS NULL AND test = 1",
            (user_id,),
        ) as cur:
            return {r[0] for r in await cur.fetchall()}


async def clear_test_course_access(user_id: int) -> int:
    """«Сбросить тест»: убирает тестовые доступы и тестовые заявки на разбор.
    Настоящие оплаты не трогает."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("DELETE FROM course_access WHERE user_id = ? AND test = 1", (user_id,))
        await db.execute("DELETE FROM course_review_requests WHERE user_id = ? AND test = 1", (user_id,))
        await db.execute("DELETE FROM course_calls WHERE user_id = ? AND test = 1", (user_id,))
        await db.execute("""DELETE FROM course_order_messages WHERE order_id IN
                            (SELECT id FROM course_orders WHERE user_id = ? AND test = 1)""", (user_id,))
        await db.execute("DELETE FROM course_orders WHERE user_id = ? AND test = 1", (user_id,))
        await db.execute("DELETE FROM course_nudges WHERE user_id = ?", (user_id,))
        await db.commit()
        return cur.rowcount


async def add_course_call(user_id: int, purchase_id: int | None, expires_at: str, test: bool) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT INTO course_calls (user_id, purchase_id, expires_at, test) VALUES (?, ?, ?, ?)",
            (user_id, purchase_id, expires_at, 1 if test else 0),
        )
        await db.commit()
        return cur.lastrowid


async def get_user_course_call(user_id: int) -> Optional[dict]:
    """Последнее право на созвон VIP (неважно, использовано ли)."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM course_calls WHERE user_id = ? ORDER BY id DESC LIMIT 1", (user_id,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def mark_course_call_requested(call_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE course_calls SET requested_at = CURRENT_TIMESTAMP WHERE id = ?",
                         (call_id,))
        await db.commit()


# --- Заказы по курсу ---

COURSE_ORDER_FIELDS = {"status", "link", "question", "scheduled_at", "done_at", "done_by",
                       "result", "reminded_day_at", "reminded_hour_at", "due_at"}


async def create_course_order(kind: str, user_id: int, due_at: str, test: bool,
                              link: str | None = None, question: str | None = None) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """INSERT INTO course_orders (kind, user_id, due_at, test, link, question)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (kind, user_id, due_at, 1 if test else 0, link, question))
        await db.commit()
        return cur.lastrowid


async def get_course_order(order_id: int) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT o.*, u.username, u.first_name FROM course_orders o
               LEFT JOIN users u ON u.user_id = o.user_id WHERE o.id = ?""", (order_id,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def update_course_order(order_id: int, **fields):
    bad = set(fields) - COURSE_ORDER_FIELDS
    if bad:
        raise ValueError(bad)
    sets = ", ".join(f"{k} = ?" for k in fields)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(f"UPDATE course_orders SET {sets}, updated_at = CURRENT_TIMESTAMP "
                         f"WHERE id = ?", (*fields.values(), order_id))
        await db.commit()


async def get_user_course_order(user_id: int, kind: str) -> Optional[dict]:
    """Последний заказ человека этого вида (любой статус, кроме отменённого)."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT * FROM course_orders WHERE user_id = ? AND kind = ?
               AND status != 'cancelled' ORDER BY id DESC LIMIT 1""", (user_id, kind)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def get_open_course_orders() -> list[dict]:
    """В работе: разборы без отправки, созвоны до проведения. Старые сверху."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT o.*, u.username, u.first_name FROM course_orders o
               LEFT JOIN users u ON u.user_id = o.user_id
               WHERE o.status IN ('open', 'scheduled') ORDER BY o.id"""
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def add_course_order_message(order_id: int, chat_id: int, message_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR REPLACE INTO course_order_messages VALUES (?, ?, ?)",
                         (order_id, chat_id, message_id))
        await db.commit()


async def get_course_order_messages(order_id: int) -> list[tuple[int, int]]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT chat_id, message_id FROM course_order_messages WHERE order_id = ?", (order_id,)
        ) as cur:
            return [(r[0], r[1]) for r in await cur.fetchall()]


async def course_order_by_card(chat_id: int, message_id: int) -> Optional[int]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT order_id FROM course_order_messages WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id)
        ) as cur:
            row = await cur.fetchone()
            return int(row[0]) if row else None


async def mark_course_nudge(user_id: int, kind: str) -> bool:
    """True — напоминание ещё не отправлялось и теперь отмечено."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("INSERT OR IGNORE INTO course_nudges (user_id, kind) VALUES (?, ?)",
                               (user_id, kind))
        await db.commit()
        return cur.rowcount > 0


async def get_bundle_review_holders() -> list[int]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT user_id FROM bundle_review_queue ORDER BY position") as cur:
            return [r[0] for r in await cur.fetchall()]


async def get_course_calls() -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM course_calls ORDER BY id") as cur:
            return [dict(r) for r in await cur.fetchall()]


async def record_quest_event(user_id: int, kind: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO quest_events (user_id, kind) VALUES (?, ?)
               ON CONFLICT(user_id, kind) DO UPDATE SET last_at = CURRENT_TIMESTAMP,
                   times = times + 1""",
            (user_id, kind),
        )
        await db.commit()


async def quest_funnel() -> dict[str, int]:
    """Сколько людей дошли до каждого шага демки; bought — из них потом купили монтаж."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT kind, COUNT(*) FROM quest_events GROUP BY kind") as cur:
            out = {k: n for k, n in await cur.fetchall()}
        async with db.execute(
            """SELECT COUNT(*) FROM quest_events e WHERE e.kind = 'demo_open'
                 AND EXISTS (SELECT 1 FROM course_access a WHERE a.user_id = e.user_id
                             AND a.section = 'editing' AND a.revoked_at IS NULL
                             AND a.granted_at >= e.first_at)""") as cur:
            out["bought"] = (await cur.fetchone())[0]
    return out


async def record_site_click(user_id: int, link: str):
    """Пришёл в бот по кнопке с сайта (до согласия — его ещё может не быть)."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO site_clicks (user_id, link) VALUES (?, ?)
               ON CONFLICT(user_id, link) DO UPDATE SET last_at = CURRENT_TIMESTAMP,
                   times = times + 1""",
            (user_id, link),
        )
        await db.commit()


async def mark_site_opened(user_id: int, link: str):
    """Дошёл до экрана, куда вела кнопка (согласие уже есть)."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO site_clicks (user_id, link, opened_at) VALUES (?, ?, CURRENT_TIMESTAMP)
               ON CONFLICT(user_id, link) DO UPDATE SET
                   opened_at = COALESCE(opened_at, CURRENT_TIMESTAMP)""",
            (user_id, link),
        )
        await db.commit()


def _site_paid_where(alias: str) -> str:
    """Оплата «по этой кнопке»: лут — товар лута; ссылка на товар (site_p6, p6_ig) —
    этот товар; остальное — любая опция курса. CAST('6_ig') в SQLite даёт 6."""
    return (f"(CASE WHEN {alias}.link = 'site_buy_lut' THEN p.product_id = ? "
            f"WHEN {alias}.link GLOB 'site_p[0-9]*' "
            f"THEN p.product_id = CAST(substr({alias}.link, 7) AS INTEGER) "
            f"WHEN {alias}.link GLOB 'p[0-9]*' "
            f"THEN p.product_id = CAST(substr({alias}.link, 2) AS INTEGER) "
            "ELSE p.course_option_id IS NOT NULL END)")


async def record_site_event(vid: str, event: str, detail: str | None, ref: str | None,
                            utm: list[str], width: int | None):
    utm = (list(utm) + [None] * 4)[:4]
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO site_events (vid, event, detail, ref, utm_source, utm_medium,
                                        utm_campaign, utm_content, width)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (vid, event, detail, ref, *utm, width),
        )
        await db.commit()


async def link_site_visit(vid: str, user_id: int, link: str):
    """Визит сайта нажал «Старт» в боте. Первый переход визита и остаётся."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO site_visit_users (vid, user_id, link) VALUES (?, ?, ?)",
                         (vid, user_id, link))
        await db.commit()


async def site_visits(since: str = "") -> list[dict]:
    """Визиты сайта, начавшиеся не раньше since (UTC): откуда пришёл (первое
    событие визита), дошёл ли до цен, дочитал ли, что нажал, нажал ли «Старт»
    в боте и оплатил ли после этого."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT g.vid, g.at, g.prices, g.click, g.deep, g.clicks,
                      f.ref, f.utm_source, f.utm_medium, f.utm_campaign
                 FROM (SELECT vid, MIN(id) AS first_id, MIN(at) AS at,
                              MAX(event = 'prices') AS prices, MAX(event = 'click') AS click,
                              MAX(event = 'scroll' AND detail = '90') AS deep,
                              GROUP_CONCAT(CASE WHEN event = 'click' THEN detail END) AS clicks
                         FROM site_events GROUP BY vid) g
                 JOIN site_events f ON f.id = g.first_id
                WHERE g.at >= ? ORDER BY g.at""", (since,)) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def site_visit_starts(lut_product_id: int | None = None) -> dict[str, dict]:
    """vid → {user_id, link, paid, amount}: нажал «Старт» и оплатил ли потом."""
    paid_where = _site_paid_where("s")
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            f"""SELECT s.vid, s.user_id, s.link,
                       EXISTS (SELECT 1 FROM purchases p WHERE p.user_id = s.user_id
                               AND p.created_at >= s.at AND {paid_where}) AS paid,
                       COALESCE((SELECT SUM(p.amount) FROM purchases p WHERE p.user_id = s.user_id
                                 AND p.created_at >= s.at AND {paid_where}), 0) AS amount
                  FROM site_visit_users s""",
            (lut_product_id or -1, lut_product_id or -1)) as cur:
            return {r["vid"]: dict(r) for r in await cur.fetchall()}


async def site_funnel(since: str | None = None, lut_product_id: int | None = None) -> list[dict]:
    """По каждой кнопке сайта: людей, нажатий, дошли до экрана оплаты, оплатили
    после перехода (курс — любая опция курса; лут — товар лута) и на сколько."""
    paid_where = _site_paid_where("c")
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            f"""SELECT c.link, COUNT(*) AS people, SUM(c.times) AS clicks,
                       SUM(c.opened_at IS NOT NULL) AS opened,
                       SUM(EXISTS (SELECT 1 FROM purchases p WHERE p.user_id = c.user_id
                                   AND p.created_at >= c.first_at AND {paid_where})) AS paid,
                       COALESCE(SUM((SELECT SUM(p.amount) FROM purchases p WHERE p.user_id = c.user_id
                                     AND p.created_at >= c.first_at AND {paid_where})), 0) AS amount,
                       MIN(c.first_at) AS since
                  FROM site_clicks c
                 WHERE c.first_at >= COALESCE(?, '')
                 GROUP BY c.link ORDER BY people DESC""",
            (lut_product_id or -1, lut_product_id or -1, since),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def record_course_view(user_id: int, source: str):
    """source: bot — экран курса в боте, app — мини-приложение."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO course_views (user_id, source) VALUES (?, ?)
               ON CONFLICT(user_id) DO UPDATE SET last_at = CURRENT_TIMESTAMP,
                   views = views + 1, source = excluded.source""",
            (user_id, source),
        )
        await db.commit()


async def record_product_view(user_id: int, product_id: int):
    """Открыл карточку товара в каталоге (кнопка или виджет)."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO product_views (user_id, product_id) VALUES (?, ?)
               ON CONFLICT(user_id, product_id) DO UPDATE SET last_at = CURRENT_TIMESTAMP,
                   views = views + 1""",
            (user_id, product_id),
        )
        await db.commit()


async def get_course_lookers(since: str | None = None, exclude: list[int] | None = None) -> list[dict]:
    """Смотрели курс, но так ничего и не купили (нет ни одного раздела).
    since — только те, кто впервые открыл курс начиная с этого момента (UTC).
    Свежие сверху."""
    sql = """SELECT v.*, u.username, u.first_name
             FROM course_views v LEFT JOIN users u ON u.user_id = v.user_id
             WHERE NOT EXISTS (SELECT 1 FROM course_access a
                               WHERE a.user_id = v.user_id AND a.revoked_at IS NULL)"""
    args: list = []
    if since:
        sql += " AND v.first_at >= ?"
        args.append(since)
    if exclude:
        sql += f" AND v.user_id NOT IN ({','.join('?' * len(exclude))})"
        args += exclude
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(sql + " ORDER BY v.last_at DESC", args) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_user_course_paid(user_id: int) -> int:
    """Сколько человек уже заплатил за курс (для доплаты при переходе на VIP)."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """SELECT COALESCE(SUM(amount), 0) FROM purchases
               WHERE user_id = ? AND course_option_id IS NOT NULL""", (user_id,)
        ) as cur:
            return int((await cur.fetchone())[0])


async def get_bundle_review_position(user_id: int) -> Optional[int]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT position FROM bundle_review_queue WHERE user_id = ?", (user_id,)
        ) as cur:
            row = await cur.fetchone()
            return int(row[0]) if row else None


async def add_course_review_request(user_id: int, link: str, question: str, test: bool) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT INTO course_review_requests (user_id, link, question, test) VALUES (?, ?, ?, ?)",
            (user_id, link, question, 1 if test else 0),
        )
        await db.commit()
        return cur.lastrowid


async def get_last_course_review_request(user_id: int) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT * FROM course_review_requests WHERE user_id = ?
               ORDER BY id DESC LIMIT 1""", (user_id,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def reserve_bundle_review(user_id: int, purchase_id: int, limit: int) -> Optional[int]:
    """Место в очереди на разбор (1..limit) или None, если мест нет.

    Одним запросом: SQLite держит блокировку записи на весь INSERT, так что
    две одновременные оплаты не получат одно место и не выйдут за limit.
    Если у человека место уже есть — возвращает его."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT OR IGNORE INTO bundle_review_queue (position, user_id, purchase_id)
               SELECT COALESCE(MAX(position), 0) + 1, ?, ?
               FROM bundle_review_queue
               HAVING COALESCE(MAX(position), 0) < ?""",
            (user_id, purchase_id, limit),
        )
        await db.commit()
        async with db.execute(
            "SELECT position FROM bundle_review_queue WHERE user_id = ?", (user_id,)
        ) as cur:
            row = await cur.fetchone()
            return int(row[0]) if row else None


async def count_bundle_reviews() -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT COUNT(*) FROM bundle_review_queue") as cur:
            return int((await cur.fetchone())[0])


async def get_course_buyers() -> list[dict]:
    """Все покупки курса для админского списка и CSV, по времени."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT pu.id AS purchase_id, pu.user_id, pu.amount, pu.created_at,
                      pu.telegram_payment_id,
                      COALESCE(u.username, pu.username) AS username, u.first_name,
                      o.slug, o.title, q.position AS review_position,
                      -- продажа вне бота (user_id 0): разделы того, кто открыл ссылку
                      CASE WHEN pu.user_id = 0
                           THEN (SELECT GROUP_CONCAT(a.section) FROM course_access a
                                 WHERE a.purchase_id = pu.id AND a.revoked_at IS NULL)
                           ELSE (SELECT GROUP_CONCAT(a.section) FROM course_access a
                                 WHERE a.user_id = pu.user_id AND a.revoked_at IS NULL) END AS sections
               FROM purchases pu
               JOIN course_options o ON o.id = pu.course_option_id
               LEFT JOIN users u ON u.user_id = pu.user_id
               LEFT JOIN bundle_review_queue q ON q.purchase_id = pu.id
               ORDER BY pu.created_at, pu.id"""
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_user_by_username(username: str) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM users WHERE lower(username) = lower(?) ORDER BY last_seen DESC LIMIT 1",
            (username,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def get_user(user_id: int) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


# ── Ссылки на оплату и ЮKassa (handlers/pay_router.py) ───────────────────────

async def record_pay_click(order_num: str, user_id: int, amount: int, name: str,
                           provider: str, manual: bool = False):
    """Переход по ссылке на оплату. Переход после уже пришедшей оплаты —
    новая покупка того же: прошлую оплату и запасную ссылку забываем. Через
    сутки запасную ссылку снова можно предложить.

    manual — ссылку админ сам отправил клиенту в личке: такой заказ ведёт
    админ, бот клиенту ничего не напоминает. Отметка остаётся навсегда,
    даже если потом клиент перейдёт по обычной кнопке в боте."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO pay_clicks (order_num, user_id, amount, name, provider, manual)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(order_num) DO UPDATE SET
                   amount = excluded.amount, name = excluded.name,
                   provider = excluded.provider, clicks = clicks + 1,
                   manual = MAX(COALESCE(manual, 0), excluded.manual),
                   backup_sent_at = CASE WHEN paid_at IS NOT NULL
                       OR clicked_at < datetime('now', '-1 day')
                       THEN NULL ELSE backup_sent_at END,
                   reminder_sent_at = CASE WHEN paid_at IS NOT NULL
                       OR clicked_at < datetime('now', '-1 day')
                       THEN NULL ELSE reminder_sent_at END,
                   paid_payment_id = CASE WHEN paid_at IS NOT NULL THEN NULL
                       ELSE paid_payment_id END,
                   paid_at = NULL,
                   clicked_at = CURRENT_TIMESTAMP""",
            (order_num, user_id, amount, name, provider, int(bool(manual))),
        )
        await db.commit()


async def mark_pay_manual(order_num: str, user_id: int, amount: int, name: str):
    """Админ взял заказ в личку (сгенерировал ссылку для отправки сам): бот
    больше не напоминает клиенту об этом заказе. Переход не засчитывается."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO pay_clicks (order_num, user_id, amount, name, provider, clicks, manual)
               VALUES (?, ?, ?, ?, 'manual', 0, 1)
               ON CONFLICT(order_num) DO UPDATE SET manual = 1""",
            (order_num, user_id, amount, name))
        await db.commit()


async def manual_pay_orders() -> set[str]:
    """Заказы, которые админ ведёт в личке (pay_clicks.manual)."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT order_num FROM pay_clicks WHERE manual = 1") as cur:
            return {r[0] for r in await cur.fetchall()}


async def get_pay_click(order_num: str) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM pay_clicks WHERE order_num = ?",
                              (order_num,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def mark_pay_paid(order_num: str, payment_id: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """UPDATE pay_clicks SET paid_at = CURRENT_TIMESTAMP, paid_payment_id = ?
               WHERE order_num = ?""", (payment_id, order_num))
        await db.commit()


async def due_pay_backups(delay_min: int) -> list[dict]:
    """Перешли на Prodamus delay_min+ минут назад (но не больше 2 часов) и не
    оплатили, запасную ссылку ещё не предлагали."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT * FROM pay_clicks
               WHERE provider IN ('prodamus', 'payanyway') AND paid_at IS NULL AND backup_sent_at IS NULL
                 AND clicked_at <= datetime('now', ?) AND clicked_at >= datetime('now', '-2 hours')""",
            (f"-{int(delay_min)} minutes",),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def claim_pay_backup(order_num: str) -> bool:
    """Отмечает, что запасная ссылка отправлена. False — её уже отправили."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """UPDATE pay_clicks SET backup_sent_at = CURRENT_TIMESTAMP
               WHERE order_num = ? AND backup_sent_at IS NULL""", (order_num,))
        await db.commit()
        return cur.rowcount > 0


async def due_pay_reminders(delay_min: int) -> list[dict]:
    """Перешли к оплате delay_min+ минут назад (но не раньше суток), не
    оплатили, напоминания ещё не было, после этого перехода человек ничего
    не купил и не начал оплачивать другой заказ. Зарубежная карта (lava)
    и ссылки из лички (manual) — не наши: их ведёт человек или админ."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT pc.* FROM pay_clicks pc
               WHERE pc.provider IN ('prodamus', 'payanyway', 'yookassa')
                 AND substr(pc.order_num, 1, 2) IN ('p_', 'c_', 'd_')
                 AND pc.paid_at IS NULL AND pc.reminder_sent_at IS NULL
                 AND COALESCE(pc.manual, 0) = 0
                 AND pc.clicked_at <= datetime('now', ?)
                 AND pc.clicked_at >= datetime('now', '-1 day')
                 AND NOT EXISTS (SELECT 1 FROM purchases pu WHERE pu.user_id = pc.user_id
                                 AND pu.created_at >= pc.clicked_at)
                 AND NOT EXISTS (SELECT 1 FROM pay_clicks o WHERE o.user_id = pc.user_id
                                 AND o.order_num != pc.order_num AND o.clicked_at > pc.clicked_at)""",
            (f"-{int(delay_min)} minutes",),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def claim_pay_reminder(order_num: str) -> bool:
    """Отмечает, что напоминание об оплате отправлено. False — уже было."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """UPDATE pay_clicks SET reminder_sent_at = CURRENT_TIMESTAMP
               WHERE order_num = ? AND reminder_sent_at IS NULL""", (order_num,))
        await db.commit()
        return cur.rowcount > 0


async def pay_stats(hours: int = 24) -> dict:
    since = f"-{int(hours)} hours"
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """SELECT COUNT(*), SUM(paid_at IS NOT NULL),
                      SUM(backup_sent_at >= datetime('now', ?))
               FROM pay_clicks WHERE clicked_at >= datetime('now', ?)""",
            (since, since)) as cur:
            clicks, paid, backups = await cur.fetchone()
        async with db.execute(
            """SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM yk_payments
               WHERE status = 'succeeded' AND done_at >= datetime('now', ?)""",
            (since,)) as cur:
            yk_count, yk_sum = await cur.fetchone()
    return {"clicks": clicks or 0, "paid": paid or 0, "backups": backups or 0,
            "yk_count": yk_count or 0, "yk_sum": yk_sum or 0}


async def add_yk_payment(payment_id: str, order_num: str, kind: str, amount: int,
                         confirmation_url: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT OR IGNORE INTO yk_payments (id, order_num, kind, amount, confirmation_url)
               VALUES (?, ?, ?, ?, ?)""",
            (payment_id, order_num, kind, amount, confirmation_url))
        await db.commit()


async def add_sale_message(payment_id: str, chat_id: int, message_id: int, text: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR REPLACE INTO sale_messages(payment_id, chat_id, message_id, text) "
            "VALUES (?, ?, ?, ?)", (payment_id, chat_id, message_id, text))
        await db.commit()


async def add_sale_notice(payment_id: str, chat_id: int, message_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR REPLACE INTO sale_notices(payment_id, chat_id, message_id) VALUES (?, ?, ?)",
            (payment_id, chat_id, message_id))
        await db.commit()


async def get_purchase_notices(purchase_id: int) -> dict[int, int]:
    """{chat_id: message_id} уведомлений «Курс оплачен» по покупке."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """SELECT n.chat_id, n.message_id FROM sale_notices n
               JOIN purchases p ON p.telegram_payment_id = n.payment_id
               WHERE p.id = ? AND p.telegram_payment_id != ''""", (purchase_id,)) as cur:
            return {r[0]: r[1] for r in await cur.fetchall()}


async def get_bundle_review_purchase(user_id: int) -> Optional[int]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT purchase_id FROM bundle_review_queue WHERE user_id = ?",
                              (user_id,)) as cur:
            row = await cur.fetchone()
            return row[0] if row else None


async def get_sale_messages(payment_id: str) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM sale_messages WHERE payment_id = ?",
                              (payment_id,)) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_order_id_by_payment(payment_id: str) -> Optional[int]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT id FROM orders WHERE prodamus_order_id = ? "
                              "ORDER BY id LIMIT 1", (payment_id,)) as cur:
            row = await cur.fetchone()
            return row[0] if row else None


async def set_order_receipt_line(order_id: int, line: str | None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE orders SET receipt_line = ? WHERE id = ?", (line, order_id))
        await db.commit()


async def add_npd_receipt(payment_id: str, user_id: int | None, name: str, amount: float,
                          paid_at: str | None, account: str = "danya") -> bool:
    """False — по этому платежу чек уже заведён. account — чей «Мой налог»."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """INSERT OR IGNORE INTO npd_receipts (payment_id, user_id, name, amount, paid_at, account)
               VALUES (?, ?, ?, ?, ?, ?)""", (payment_id, user_id, name, amount, paid_at, account))
        await db.commit()
        return cur.rowcount > 0


async def get_npd_receipt(payment_id: str) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM npd_receipts WHERE payment_id = ?", (payment_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def get_npd_receipts(statuses: tuple[str, ...] | None = None) -> list[dict]:
    sql = "SELECT * FROM npd_receipts"
    args: tuple = ()
    if statuses:
        sql += f" WHERE status IN ({','.join('?' * len(statuses))})"
        args = statuses
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(sql + " ORDER BY created_at", args) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def set_npd_receipt(payment_id: str, status: str, receipt_uuid: str | None = None,
                          error: str | None = None):
    sets = ["status = ?", "error = ?", "attempts = attempts + (? = 'failed')"]
    args: list = [status, error, status]
    if receipt_uuid:
        sets.append("receipt_uuid = ?")
        args.append(receipt_uuid)
    if status == "issued":
        sets.append("issued_at = CURRENT_TIMESTAMP")
    if status == "cancelled":
        sets.append("cancelled_at = CURRENT_TIMESTAMP")
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(f"UPDATE npd_receipts SET {', '.join(sets)} WHERE payment_id = ?",
                         (*args, payment_id))
        await db.commit()


async def get_yk_payment(payment_id: str) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM yk_payments WHERE id = ?", (payment_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def get_user_email(user_id: int) -> Optional[str]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT email FROM users WHERE user_id = ?", (user_id,)) as cur:
            row = await cur.fetchone()
            return row[0] if row and row[0] else None


async def set_user_email(user_id: int, email: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET email = ? WHERE user_id = ?", (email, user_id))
        await db.commit()


async def add_lava_payment(invoice_id: str, order_num: str, kind: str, amount_rub: int,
                           amount_usd: int, rate: float, email: str, name: str, url: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT OR IGNORE INTO lava_payments
               (id, order_num, kind, amount_rub, amount_usd, rate, email, name, url)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (invoice_id, order_num, kind, amount_rub, amount_usd, rate, email, name, url))
        await db.commit()


async def get_lava_payment(invoice_id: str) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM lava_payments WHERE id = ?", (invoice_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def fresh_lava_payment(order_num: str, amount_rub: int, email: str,
                             minutes: int = 60) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT * FROM lava_payments WHERE order_num = ? AND amount_rub = ? AND email = ?
                 AND status = 'pending' AND created_at >= datetime('now', ?)
               ORDER BY created_at DESC LIMIT 1""",
            (order_num, amount_rub, email, f"-{int(minutes)} minutes")) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def lava_payments_to_check() -> list[dict]:
    """Неоплаченные счета последних суток — опрашиваем на случай, если вебхук не дошёл."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT * FROM lava_payments WHERE status = 'pending'
                 AND created_at >= datetime('now', '-1 day')""") as cur:
            return [dict(r) for r in await cur.fetchall()]


async def claim_lava_payment(invoice_id: str, paid_rub: int, fee_usd: float | None) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """UPDATE lava_payments SET status = 'succeeded', paid_rub = ?, fee_usd = ?,
                   done_at = CURRENT_TIMESTAMP WHERE id = ? AND status != 'succeeded'""",
            (paid_rub, fee_usd, invoice_id))
        await db.commit()
        return cur.rowcount > 0


async def set_lava_status(invoice_id: str, status: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE lava_payments SET status = ? WHERE id = ? AND status = 'pending'",
                         (status, invoice_id))
        await db.commit()


async def add_paw_payment(txn: str, order_num: str, kind: str, amount: int, name: str, url: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT OR IGNORE INTO paw_payments (id, order_num, kind, amount, name, url)
               VALUES (?, ?, ?, ?, ?, ?)""", (txn, order_num, kind, amount, name, url))
        await db.commit()


async def get_paw_payment(txn: str) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM paw_payments WHERE id = ?", (txn,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def fresh_paw_payment(order_num: str, amount: int, minutes: int = 60) -> Optional[dict]:
    """Неоплаченная оплата PayAnyWay на тот же заказ и сумму — повторный
    переход ведём на неё (у неё тот же номер — дважды не оплатить)."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT * FROM paw_payments
               WHERE order_num = ? AND amount = ? AND status = 'pending'
                 AND created_at >= datetime('now', ?)
               ORDER BY created_at DESC LIMIT 1""",
            (order_num, amount, f"-{int(minutes)} minutes")) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def claim_paw_payment(txn: str, operation_id: str) -> bool:
    """Берёт оплату в выдачу ровно один раз (PayAnyWay повторяет уведомления)."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """UPDATE paw_payments SET status = 'succeeded', operation_id = ?,
                   done_at = CURRENT_TIMESTAMP
               WHERE id = ? AND status != 'succeeded'""", (operation_id, txn))
        await db.commit()
        return cur.rowcount > 0


async def fresh_yk_payment(order_num: str, amount: int, minutes: int = 20) -> Optional[dict]:
    """Неоплаченный платёж ЮKassa на тот же заказ и сумму, созданный только
    что, — повторный переход ведём на него, а не плодим новые."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT * FROM yk_payments
               WHERE order_num = ? AND amount = ? AND status = 'pending'
                 AND confirmation_url IS NOT NULL
                 AND created_at >= datetime('now', ?)
               ORDER BY created_at DESC LIMIT 1""",
            (order_num, amount, f"-{int(minutes)} minutes")) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def yk_payments_to_check() -> list[dict]:
    """Ждущие оплаты платежи ЮKassa: первый час — каждый проход опроса,
    потом до двух суток — не чаще раза в 10 минут."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT * FROM yk_payments
               WHERE status = 'pending' AND created_at >= datetime('now', '-2 days')
                 AND (created_at >= datetime('now', '-1 hour') OR checked_at IS NULL
                      OR checked_at <= datetime('now', '-10 minutes'))"""
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def set_yk_status(payment_id: str, status: str, income: float | None = None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """UPDATE yk_payments SET status = ?, income = COALESCE(?, income),
                   checked_at = CURRENT_TIMESTAMP,
                   done_at = CASE WHEN ? != 'pending' THEN CURRENT_TIMESTAMP ELSE done_at END
               WHERE id = ?""",
            (status, income, status, payment_id))
        await db.commit()


async def claim_yk_payment(payment_id: str) -> bool:
    """Берёт оплаченный платёж в выдачу ровно один раз (опрос и уведомление
    ЮKassa могут прийти одновременно). False — его уже взяли."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """UPDATE yk_payments SET status = 'succeeded', done_at = CURRENT_TIMESTAMP,
                   checked_at = CURRENT_TIMESTAMP
               WHERE id = ? AND status != 'succeeded'""", (payment_id,))
        await db.commit()
        return cur.rowcount > 0


# ── /forget: удаление данных пользователя по его запросу ───────────────────────

async def orders_in_progress(user_id: int) -> list[int]:
    """Заказы, которые ещё могут ехать: за 60 дней и без отметки о прибытии в
    пункт выдачи. Пока они есть, данные получателя удалять нельзя."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """SELECT id FROM orders WHERE user_id = ? AND arrived_notified_at IS NULL
                  AND created_at >= datetime('now', '-60 days') ORDER BY id""", (user_id,)
        ) as cur:
            return [r[0] for r in await cur.fetchall()]


# Удаляются целиком: переписка, отзывы, рассылки, интерес к курсу, ссылки на
# видео, неоплаченные корзины и переходы к оплате, email.
FORGET_DELETE = ("support_messages", "reviews", "funnel_queue", "review_push_queue",
                 "course_nudges", "course_views", "course_review_requests", "course_orders", "course_survey",
                 "waitlist_entries", "bonus_reviews", "channel_access", "pending_deliveries",
                 "product_views", "quest_events", "site_clicks", "site_visit_users")


async def forget_user(user_id: int) -> None:
    """Удаляет персональные данные по запросу пользователя (/forget).

    Остаются только сведения о покупках и платежах — их по закону хранят
    5 лет (политика, п. 5.2): сумма, дата, товар, номер платежа и Telegram ID
    как номер покупателя в учёте. Доступ к оплаченному курсу привязан к
    покупке и тоже остаётся — вернётся, если человек снова даст согласие.
    Имя, username, email, данные получателя, переписка и отзывы удаляются."""
    async with aiosqlite.connect(DB_PATH) as db:
        for table in FORGET_DELETE:
            await db.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
        await db.execute("DELETE FROM pay_clicks WHERE user_id = ? AND paid_at IS NULL", (user_id,))
        await db.execute("UPDATE purchases SET username = NULL WHERE user_id = ?", (user_id,))
        await db.execute("UPDATE orders SET recipient_name = NULL, recipient_phone = NULL "
                         "WHERE user_id = ?", (user_id,))
        await db.execute("UPDATE npd_receipts SET user_id = NULL WHERE user_id = ? "
                         "AND status = 'issued'", (user_id,))
        await db.execute("DELETE FROM users WHERE user_id = ?", (user_id,))
        await db.commit()


# ── Курс в подарок ─────────────────────────────────────────────────────────────

async def last_course_purchase(user_id: int) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT pu.*, o.title FROM purchases pu
               JOIN course_options o ON o.id = pu.course_option_id
               WHERE pu.user_id = ? ORDER BY pu.id DESC LIMIT 1""", (user_id,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def purchase_sections(purchase_id: int) -> list[str]:
    """Разделы, открытые этой покупкой (в том числе уже придержанные)."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT section FROM course_access WHERE purchase_id = ? "
                              "AND test = 0 ORDER BY section", (purchase_id,)) as cur:
            return [r[0] for r in await cur.fetchall()]


async def create_course_gift(token: str, purchase_id: int, buyer_id: int, sections: list[str],
                             recipient: str | None = None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT INTO course_gifts (token, purchase_id, buyer_id, sections, recipient) "
                         "VALUES (?, ?, ?, ?, ?)",
                         (token, purchase_id, buyer_id, ",".join(sections), recipient))
        await db.commit()


async def create_course_offer(token: str, option_id: int, price: int, user_id: int,
                              valid_until: str, note: str | None = None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT INTO course_offers (token, option_id, price, user_id, valid_until, note) "
                         "VALUES (?, ?, ?, ?, ?, ?)",
                         (token, option_id, price, user_id, valid_until, note))
        await db.commit()


async def get_course_offer(token: str) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM course_offers WHERE token = ?", (token,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def cancel_course_offer(token: str) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("UPDATE course_offers SET cancelled_at = CURRENT_TIMESTAMP "
                               "WHERE token = ? AND cancelled_at IS NULL", (token,))
        await db.commit()
        return cur.rowcount > 0


async def get_active_course_offers(today: str) -> list[dict]:
    """Не отменённые и с valid_until не раньше today (YYYY-MM-DD по Москве)."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
                "SELECT o.*, u.username, u.first_name, x.title, x.slug FROM course_offers o "
                "LEFT JOIN users u ON u.user_id = o.user_id "
                "LEFT JOIN course_options x ON x.id = o.option_id "
                "WHERE o.cancelled_at IS NULL AND o.valid_until >= ? "
                "ORDER BY o.valid_until, o.created_at", (today,)) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def latest_course_offer(user_id: int, option_id: int) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM course_offers WHERE user_id = ? AND option_id = ? "
                              "AND cancelled_at IS NULL ORDER BY created_at DESC, rowid DESC LIMIT 1",
                              (user_id, option_id)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def add_course_offer_event(token: str, user_id: int, kind: str, detail: str = "") -> bool:
    """Одно событие каждого вида на предложение. True — записано впервые."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("INSERT OR IGNORE INTO course_offer_events (token, user_id, kind, detail) "
                               "VALUES (?, ?, ?, ?)", (token, user_id, kind, detail))
        await db.commit()
        return cur.rowcount > 0


async def get_course_offer_events(token: str | None = None, unsynced: bool = False) -> list[dict]:
    sql, args = "SELECT * FROM course_offer_events WHERE 1 = 1", []
    if token:
        sql += " AND token = ?"
        args.append(token)
    if unsynced:
        sql += " AND synced = 0"
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(sql + " ORDER BY id", args) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def mark_course_offer_event_synced(event_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE course_offer_events SET synced = 1 WHERE id = ?", (event_id,))
        await db.commit()


async def set_gift_recipient(token: str, recipient: str | None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE course_gifts SET recipient = ? WHERE token = ? AND claimed_by IS NULL",
                         (recipient, token))
        await db.commit()


async def get_course_gift(token: str) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM course_gifts WHERE token = ?", (token,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def get_free_gifts() -> list[dict]:
    """Подарки от нас (/gift без покупки): purchase_id = 0, buyer_id — админ."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM course_gifts WHERE purchase_id = 0 "
                              "ORDER BY created_at") as cur:
            return [dict(r) for r in await cur.fetchall()]


async def delete_unclaimed_gift(token: str) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("DELETE FROM course_gifts WHERE token = ? AND claimed_by IS NULL",
                               (token,))
        await db.commit()
        return cur.rowcount > 0


async def get_open_gift_for_purchase(purchase_id: int) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM course_gifts WHERE purchase_id = ? AND claimed_by IS NULL "
                              "ORDER BY created_at DESC LIMIT 1", (purchase_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def claim_course_gift(token: str, user_id: int) -> bool:
    """Отдаёт подарок ровно одному человеку."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("UPDATE course_gifts SET claimed_by = ?, claimed_at = CURRENT_TIMESTAMP "
                               "WHERE token = ? AND claimed_by IS NULL", (user_id, token))
        await db.commit()
        return cur.rowcount > 0


# ── Просмотры уроков (плеер Bunny) ───────────────────────────────────────────────

async def record_lesson_view(user_id: int, section: str, lesson: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO course_lesson_views (user_id, section, lesson) VALUES (?, ?, ?)
               ON CONFLICT(user_id, section, lesson) DO UPDATE
                   SET last_at = CURRENT_TIMESTAMP, licenses = licenses + 1""",
            (user_id, section, lesson))
        await db.commit()


async def get_lesson_views(user_id: int) -> dict[str, list[int]]:
    """{раздел: [номера просмотренных уроков]}."""
    out: dict[str, list[int]] = {}
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT section, lesson FROM course_lesson_views WHERE user_id = ? "
                              "ORDER BY section, lesson", (user_id,)) as cur:
            for section, lesson in await cur.fetchall():
                out.setdefault(section, []).append(lesson)
    return out


# ── Сообщения об открытии уроков ───────────────────────────────────────────────

async def get_course_open_recipients(wave: str, only_not_started: bool = False) -> list[tuple[int, set[str]]]:
    """Покупатели (без тестовых доступов) с их разделами, кому эту волну ещё не слали.
    only_not_started — только те, кто ещё не запускал ни одного урока."""
    sql = """SELECT a.user_id, a.section FROM course_access a
             WHERE a.test = 0 AND a.revoked_at IS NULL
               AND NOT EXISTS (SELECT 1 FROM course_open_notices n
                               WHERE n.user_id = a.user_id AND n.wave = ?)"""
    if only_not_started:
        sql += " AND NOT EXISTS (SELECT 1 FROM course_lesson_views v WHERE v.user_id = a.user_id)"
    out: dict[int, set[str]] = {}
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(sql + " ORDER BY a.user_id", (wave,)) as cur:
            for user_id, section in await cur.fetchall():
                out.setdefault(user_id, set()).add(section)
    return list(out.items())


async def mark_course_open_notice(user_id: int, wave: str, ok: bool):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO course_open_notices (user_id, wave, ok) VALUES (?, ?, ?)",
                         (user_id, wave, int(ok)))
        await db.commit()


# ── Продажи вне бота (/sale) ───────────────────────────────────────────────────

async def add_manual_sale(product_id: int, option: dict | None, amount: float, buyer_kind: str,
                          buyer_inn: str | None, buyer_name: str | None, wallet: str, receipt: str,
                          created_by: int) -> dict:
    """Записывает продажу курса и покупку b2b-<id> (user_id 0 — ученик получит
    доступ ссылкой). wallet — у кого лежат деньги (misha | danya): по нему
    взаиморасчёт считает, у кого сколько денег проекта (services/settle.py)."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT INTO manual_sales (product_id, option_id, amount, buyer_kind, buyer_inn, "
            "buyer_name, wallet, receipt, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (product_id, option["id"] if option else None, float(amount), buyer_kind, buyer_inn,
             buyer_name, wallet, receipt, created_by))
        sale_id = cur.lastrowid
        cur = await db.execute(
            "INSERT INTO purchases (user_id, username, product_id, telegram_payment_id, amount, "
            "course_option_id) VALUES (0, NULL, ?, ?, ?, ?)",
            (product_id, f"b2b-{sale_id}", int(round(float(amount))), option["id"] if option else None))
        await db.execute("UPDATE manual_sales SET purchase_id = ? WHERE id = ?",
                         (cur.lastrowid, sale_id))
        await db.commit()
    return await get_manual_sale(sale_id)


async def get_manual_sale_by_gift(token: str) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM manual_sales WHERE gift_token = ?", (token,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def get_manual_sale(sale_id: int) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM manual_sales WHERE id = ?", (sale_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def update_manual_sale(sale_id: int, **fields):
    cols = ", ".join(f"{k} = ?" for k in fields)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(f"UPDATE manual_sales SET {cols} WHERE id = ?", (*fields.values(), sale_id))
        await db.commit()


# ── Чьи деньги: взаиморасчёт (services/settle.py) ──────────────────────────────

def holder_sql(alias: str = "pu") -> str:
    """У кого лежат деньги за покупку: PayAnyWay, lava.top и переводы Мише —
    у Миши (его кабинеты и его «Мой налог»), остальное (Prodamus, ЮKassa,
    переводы Дане) — у Дани."""
    return (f"""(CASE WHEN {alias}.telegram_payment_id LIKE 'paw-%'
                      OR {alias}.telegram_payment_id LIKE 'lava-%'
                      OR EXISTS (SELECT 1 FROM manual_sales ms
                                 WHERE 'b2b-' || ms.id = {alias}.telegram_payment_id
                                   AND ms.wallet = 'misha')
                 THEN 'misha' ELSE 'danya' END)""")


def misha_tax_rate_sql(alias: str = "pu") -> str:
    """Налог Миши с покупки: 6% — если платило юрлицо или ИП (/sale), иначе 4%."""
    import config
    return (f"""(CASE WHEN EXISTS (SELECT 1 FROM manual_sales ms
                                  WHERE 'b2b-' || ms.id = {alias}.telegram_payment_id
                                    AND ms.buyer_kind = 'legal')
                 THEN 0.06 ELSE {float(config.NPD_PERCENT) / 100} END)""")


async def misha_tax_codes() -> dict[str, float]:
    """{код строки финансового листа: ставка НПД} для покупок, деньги и чек
    по которым у Миши. Код у цифры — id платежа."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            f"""SELECT pu.telegram_payment_id, {misha_tax_rate_sql()} FROM purchases pu
                WHERE {holder_sql()} = 'misha'""") as cur:
            return {str(code): float(rate) for code, rate in await cur.fetchall()}


def _money(value: float) -> float:
    """До копеек, 0,5 копейки — вверх (как money() в services/finance_sheet)."""
    from decimal import Decimal, ROUND_HALF_UP
    return float(Decimal(str(value)).quantize(Decimal(".01"), rounding=ROUND_HALF_UP))


async def income_by_holder() -> dict:
    """Всё принятое и комиссия по тому, у кого лежат деньги, за всё время.
    {'danya': {'gross', 'fee'}, 'misha': {...}}; налог Миши — 'misha_tax'."""
    import config
    from collections import defaultdict
    rate = _yk_fee_rate_sql()
    prodamus = float(config.PRODAMUS_FEE_PERCENT) / 100
    out = {"danya": {"gross": 0.0, "fee": 0.0, "paw_fee": 0.0},
           "misha": {"gross": 0.0, "fee": 0.0, "paw_fee": 0.0}}
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            f"""SELECT {holder_sql()} who, pu.telegram_payment_id, pu.amount,
                       CASE WHEN pu.telegram_payment_id LIKE 'yk-%'
                                 OR pu.telegram_payment_id LIKE 'paw-%'
                                 OR pu.telegram_payment_id LIKE 'lava-%'
                                 OR pu.telegram_payment_id LIKE 'b2b-%'
                            THEN {rate} ELSE {prodamus} END,
                       CASE WHEN {holder_sql()} = 'misha'
                            THEN pu.amount * {misha_tax_rate_sql()} ELSE 0 END
                FROM purchases pu {_YK_JOIN}""") as cur:
            rows = await cur.fetchall()
    # Комиссия — как в листе cashflow и как берут Prodamus/ЮKassa: с оплаты
    # целиком (заказ из нескольких товаров — одна оплата), до копеек по
    # правилам арифметики (0,5 копейки — вверх). Раньше округлялась каждая
    # позиция отдельно и средствами SQLite — расходилось с листом на копейки.
    per_payment = defaultdict(float)
    misha_tax = 0.0
    for who, tid, amount, fee_rate, tax in rows:
        out[who]["gross"] += float(amount or 0)
        per_payment[(who, str(tid or ""))] += float(amount or 0) * float(fee_rate or 0)
        misha_tax += float(tax or 0)
    for (who, tid), fee in per_payment.items():
        fee = _money(fee)
        out[who]["fee"] += fee
        if tid.startswith("paw-"):
            # начислена в прибыль, но PayAnyWay возьмёт её только при выводе
            out[who]["paw_fee"] += fee
    for who in ("danya", "misha"):
        out[who]["fee"] = round(out[who]["fee"], 2)
        out[who]["paw_fee"] = round(out[who]["paw_fee"], 2)
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT COALESCE(SUM(amount), 0) FROM refunds") as cur:
            out["danya"]["refunds"] = float((await cur.fetchone())[0])   # возвраты — физтовары, у Дани
        async with db.execute("SELECT COALESCE(SUM(fee), 0) FROM paw_withdrawals") as cur:
            out["misha"]["withdraw_fee"] = float((await cur.fetchone())[0])   # выводит Миша
    out["misha_tax"] = misha_tax
    return out


async def npd_paid_by() -> dict:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT payer, COALESCE(SUM(amount), 0) FROM npd_payments "
                              "GROUP BY payer") as cur:
            return {who: float(v) for who, v in await cur.fetchall()}


async def payouts_by_source() -> dict:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT source, COALESCE(SUM(amount), 0) FROM payouts "
                              "GROUP BY source") as cur:
            return {who: float(v) for who, v in await cur.fetchall()}


async def expenses_by_payer() -> dict:
    """{'project': со счёта проекта (у Дани), 'Миша'/'Даня': своими деньгами}."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT COALESCE(paid_by, 'Проект'), COALESCE(SUM(amount), 0) "
                              "FROM expenses GROUP BY 1") as cur:
            rows = {who: float(v) for who, v in await cur.fetchall()}
    return {"project": rows.pop("Проект", 0.0), **rows}


async def add_partner_transfer(from_who: str, to_who: str, amount: float, comment: str = "",
                               user_id: int = 0, user_name: str = "",
                               paid_at: str | None = None) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT INTO partner_transfers (from_who, to_who, amount, comment, user_id, user_name, "
            "paid_at) VALUES (?, ?, ?, ?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP))",
            (from_who, to_who, float(amount), comment or None, user_id, user_name, paid_at))
        await db.commit()
        return cur.lastrowid


async def get_partner_transfers(limit: int = 50) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM partner_transfers ORDER BY paid_at DESC, id DESC "
                              "LIMIT ?", (limit,)) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def transfers_net() -> dict:
    """Сколько денег проекта каждый получил переводами от другого минус отдал."""
    net = {"danya": 0.0, "misha": 0.0}
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT from_who, to_who, amount FROM partner_transfers") as cur:
            for src, dst, amount in await cur.fetchall():
                net[src] -= float(amount)
                net[dst] += float(amount)
    return net



async def holders_by_code() -> dict[str, str]:
    """{id платежа: 'Даня' | 'Миша'} — у кого деньги за покупку (лист cashflow)."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(f"SELECT pu.telegram_payment_id, {holder_sql()} FROM purchases pu") as cur:
            return {str(code): ("Миша" if who == "misha" else "Даня")
                    for code, who in await cur.fetchall() if code}


async def payout_sources() -> dict[int, str]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT id, source FROM payouts") as cur:
            return {i: ("Миша" if src == "misha" else "Даня") for i, src in await cur.fetchall()}
