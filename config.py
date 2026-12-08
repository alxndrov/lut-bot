import os
import logging
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN: str = os.getenv("BOT_TOKEN", "")
ADMIN_IDS: list[int] = [
    int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()
]

# СДЭК. Без account/password модуль не подключается, и адрес доставки
# собирается по-старому — свободным текстом.
CDEK_ACCOUNT: str = os.getenv("CDEK_ACCOUNT", "")
CDEK_SECURE_PASSWORD: str = os.getenv("CDEK_SECURE_PASSWORD", "")
# Прежний договор нужен до завершения старых отправлений и для их наклеек.
CDEK_ACCOUNT_OLD: str = os.getenv("CDEK_ACCOUNT_OLD", "")
CDEK_SECURE_PASSWORD_OLD: str = os.getenv("CDEK_SECURE_PASSWORD_OLD", "")
CDEK_FROM_CITY: str = os.getenv("CDEK_FROM_CITY", "Москва")
CDEK_TEST_MODE: bool = os.getenv("CDEK_TEST_MODE", "false").lower() in ("1", "true", "yes")
# Доставка только до пункта выдачи. 136 — склад-склад, тариф «интернет-магазин».
# При обычном договоре (не ИМ) заменить на 234.
CDEK_TARIFF_PVZ: int = int(os.getenv("CDEK_TARIFF_PVZ", "136"))
# Включён ли автоматический расчёт доставки. Когда True — текстовый блок
# доставки в опросе не используется, адрес собирается по шагам через СДЭК.
CDEK_ENABLED: bool = bool(CDEK_ACCOUNT and CDEK_SECURE_PASSWORD)

# Код ПВЗ СДЭК, куда вы сдаёте посылки (например, MSK123). Без него заказы
# в СДЭК не создаются — бот только считает доставку, а заказ заводится вручную.
CDEK_SHIPMENT_POINT: str = os.getenv("CDEK_SHIPMENT_POINT", "")

# Товары, на которые считаются расходники (см. handlers/consumables.py)
MIC_PRODUCT_ID: int = int(os.getenv("MIC_PRODUCT_ID", "10"))
CASE_PRODUCT_ID: int = int(os.getenv("CASE_PRODUCT_ID", "11"))
# Габариты и вес посылки по умолчанию (вес в граммах, размеры в см)
CDEK_PACKAGE_WEIGHT: int = int(os.getenv("CDEK_PACKAGE_WEIGHT", "500"))
CDEK_PACKAGE_LENGTH: int = int(os.getenv("CDEK_PACKAGE_LENGTH", "20"))
CDEK_PACKAGE_WIDTH: int = int(os.getenv("CDEK_PACKAGE_WIDTH", "15"))
CDEK_PACKAGE_HEIGHT: int = int(os.getenv("CDEK_PACKAGE_HEIGHT", "5"))
# Создавать ли заказ в СДЭК автоматически после оплаты
CDEK_AUTO_ORDER: bool = CDEK_ENABLED and bool(CDEK_SHIPMENT_POINT)
# Формат наклейки ШК-места: A4, A5, A6 или A7. A6 (105×148 мм) — под рулон
# термоэтикеток 100×150 мм. Если ваш принтер под 75×100 мм, ставьте A7.
CDEK_BARCODE_FORMAT: str = os.getenv("CDEK_BARCODE_FORMAT", "A6").upper()
# НДС в счёте СДЭК. Калькулятор тарифов отдаёт цену БЕЗ него, а в акт он
# попадает — без этой поправки каждая посылка обходится нам на 7% дороже,
# чем мы взяли с клиента.
CDEK_VAT_PERCENT: float = float(os.getenv("CDEK_VAT_PERCENT", "7"))
# «Дополнительный сбор за объявленную стоимость» — страховка, процент от
# цены товара, которую мы объявляем в накладной. В калькулятор не входит.
CDEK_INSURANCE_PERCENT: float = float(os.getenv("CDEK_INSURANCE_PERCENT", "0.75"))
# НПД самозанятого. Платится со ВСЕЙ принятой суммы, включая доставку,
# поэтому цену доставки для клиента поднимаем и на него тоже.
NPD_PERCENT: float = float(os.getenv("NPD_PERCENT", "4"))
# «Мой налог» (lknpd.nalog.ru) не пускает зарубежные IP — запросы к нему идут
# через российский прокси: http://user:pass@host:port
NPD_PROXY: str = os.getenv("NPD_PROXY", "")

WAITLIST_BOT_TOKEN: str = os.getenv("WAITLIST_BOT_TOKEN", "")
WAITLIST_CHAT_ID: int = int(os.getenv("WAITLIST_CHAT_ID", "0") or "0") or (ADMIN_IDS[0] if ADMIN_IDS else 0)

# Prodamus
PRODAMUS_SECRET: str = os.getenv("PRODAMUS_SECRET", "")
PRODAMUS_SHOP_URL: str = os.getenv("PRODAMUS_SHOP_URL", "")
PRODAMUS_WEBHOOK_PORT: int = int(os.getenv("PRODAMUS_WEBHOOK_PORT", "8080"))
# Снаружи сервер бота закрыт: запросы приходят только через Caddy (https://app.malimabi.com).
# WEB_HOST=0.0.0.0 в .env вернёт прямой доступ к порту, если понадобится.
WEB_HOST: str = os.getenv("WEB_HOST", "127.0.0.1")
# Куда Prodamus должен слать webhook об оплате. Передаётся в ссылке (urlNotification),
# поэтому не зависит от настроек кабинета Prodamus и переживает переезд сервера.
PRODAMUS_WEBHOOK_URL: str = os.getenv("PRODAMUS_WEBHOOK_URL", "")

# Отдельный магазин Prodamus для ФИЗИЧЕСКИХ товаров (order_type="p").
# Если не заданы — используются реквизиты основного (цифрового) магазина.
# У физического магазина свой секрет и своя ссылка уведомления:
#   PRODAMUS_WEBHOOK_URL_PHYSICAL должен указывать на /prodamus/webhook/physical
PRODAMUS_SHOP_URL_PHYSICAL: str = os.getenv("PRODAMUS_SHOP_URL_PHYSICAL", "") or PRODAMUS_SHOP_URL
PRODAMUS_SECRET_PHYSICAL: str = os.getenv("PRODAMUS_SECRET_PHYSICAL", "") or PRODAMUS_SECRET
PRODAMUS_WEBHOOK_URL_PHYSICAL: str = os.getenv("PRODAMUS_WEBHOOK_URL_PHYSICAL", "") or PRODAMUS_WEBHOOK_URL
# Секрет ПРЕДЫДУЩЕЙ платёжной страницы физтоваров. Пока она не отключена в
# Prodamus, оплата по оставшейся у клиента старой ссылке приходит с подписью
# на старом секрете — принимаем и её, иначе заказ потеряется. Убрать, когда
# старая страница будет окончательно выключена.
PRODAMUS_SECRET_PHYSICAL_OLD: str = os.getenv("PRODAMUS_SECRET_PHYSICAL_OLD", "")

# Комиссия Prodamus 3,8% — столько он присылает в каждом уведомлении об оплате
PRODAMUS_FEE_PERCENT: float = float(os.getenv("PRODAMUS_FEE_PERCENT", "3.8"))
# Комиссия ЮKassa: 3,5% + НДС 22% с комиссии = 4,27% (реестр платежей за 13.10.2026).
# Фактическую комиссию бот берёт из самого платежа (income_amount); этот процент —
# только запасной, если ЮKassa сумму после комиссии не вернула.
YOOKASSA_FEE_PERCENT: float = float(os.getenv("YOOKASSA_FEE_PERCENT", "4.27"))

# ЮKassa — второй способ оплаты. Какой из двух отдаёт ссылка, решает
# настройка в malimadmins (/payments), см. handlers/pay_router.py.
# Ключи физтоваров, если не заданы, — те же, что у основного магазина.
YOOKASSA_SHOP_ID: str = os.getenv("YOOKASSA_SHOP_ID", "")
YOOKASSA_SECRET_KEY: str = os.getenv("YOOKASSA_SECRET_KEY", "")
YOOKASSA_SHOP_ID_PHYSICAL: str = os.getenv("YOOKASSA_SHOP_ID_PHYSICAL", "") or YOOKASSA_SHOP_ID
YOOKASSA_SECRET_KEY_PHYSICAL: str = os.getenv("YOOKASSA_SECRET_KEY_PHYSICAL", "") or YOOKASSA_SECRET_KEY
YOOKASSA_ENABLED: bool = bool(YOOKASSA_SHOP_ID and YOOKASSA_SECRET_KEY)

# PayAnyWay (НКО «МОНЕТА») — основная оплата с 23.10.2026, платежи принимает
# самозанятый Барышов М. П.; чеки в «Мой налог» делает сам PayAnyWay.Self.
# PAYANYWAY_SECRET — «Код проверки целостности данных» из кабинета («Мой магазин»).
PAYANYWAY_MNT_ID: str = os.getenv("PAYANYWAY_MNT_ID", "34903086")
PAYANYWAY_SECRET: str = os.getenv("PAYANYWAY_SECRET", "")
PAYANYWAY_TEST_MODE: bool = os.getenv("PAYANYWAY_TEST_MODE", "0") == "1"
PAYANYWAY_URL: str = os.getenv("PAYANYWAY_URL", "https://www.payanyway.ru/assistant.htm")
PAYANYWAY_ENABLED: bool = bool(PAYANYWAY_MNT_ID and PAYANYWAY_SECRET)
# lava.top — цифровые товары картой зарубежного банка (кабинет Миши), в USD.
# Цена: рубли ÷ курс ЦБ × (1 + LAVA_MARKUP_PERCENT), вверх до $1, минимум $5.
# LAVA_WEBHOOK_SECRET — ключ из настроек вебхука в кабинете (необязателен:
# оплату бот всё равно перепроверяет запросом счёта своим API-ключом).
LAVA_API_KEY: str = os.getenv("LAVA_API_KEY", "")
LAVA_WEBHOOK_SECRET: str = os.getenv("LAVA_WEBHOOK_SECRET", "")
LAVA_OFFER_COURSE: str = os.getenv("LAVA_OFFER_COURSE", "5cbea9ec-43ca-4c8a-a4cc-4818e2a55a72")
LAVA_OFFER_LUT: str = os.getenv("LAVA_OFFER_LUT", "bc78be2f-b9f4-47d2-b7b2-0b721744bbd4")
LAVA_MARKUP_PERCENT: float = float(os.getenv("LAVA_MARKUP_PERCENT", "5"))
LAVA_FEE_PERCENT: float = float(os.getenv("LAVA_FEE_PERCENT", "8"))
LAVA_ENABLED: bool = bool(LAVA_API_KEY and LAVA_OFFER_COURSE and LAVA_OFFER_LUT)

# Комиссия PayAnyWay по договору — 4% от оплаты (Даня, 23.10.2026)
# Комиссия PayAnyWay — 4,5%, но не меньше 40 ₽ с платежа (условия на 27.10.2026)
PAYANYWAY_FEE_PERCENT: float = float(os.getenv("PAYANYWAY_FEE_PERCENT", "4.5"))
PAYANYWAY_FEE_MIN: float = float(os.getenv("PAYANYWAY_FEE_MIN", "40"))
# Ссылки на оплату ведут на наш адрес (/pay/…), а он уже отправляет в
# Prodamus или ЮKassa — так видно переход и работает переключение. Пусто —
# ссылки по-старому, прямо на Prodamus. По умолчанию — домен мини-приложения.
PAY_BASE_URL: str = (os.getenv("PAY_BASE_URL", "")
                     or "/".join(os.getenv("MINIAPP_URL", "").split("/")[:3])).rstrip("/")
# Через сколько минут после перехода на Prodamus без оплаты предложить ЮKassa
PAY_BACKUP_DELAY_MIN: int = int(os.getenv("PAY_BACKUP_DELAY_MIN", "3"))
# Через сколько после последнего перехода к оплате напомнить, если не оплатил
PAY_REMIND_DELAY_MIN: int = int(os.getenv("PAY_REMIND_DELAY_MIN", "60"))

# Условия с партнёром. Физтовары (микрофоны): Даня получает процент от
# стоимости товара плюс фиксированную сумму за каждую напечатанную им ручку,
# Миша — весь остаток прибыли. Цифровые товары делятся по-старому.
PARTNER_ID: int = int(os.getenv("PARTNER_ID", "140657458"))          # @alxndrov
PARTNER_NAME: str = os.getenv("PARTNER_NAME", "Даня")
OWNER_NAME: str = os.getenv("OWNER_NAME", "Миша")
PARTNER_GOODS_PERCENT: float = float(os.getenv("PARTNER_GOODS_PERCENT", "10"))
PARTNER_PRINT_FEE: int = int(os.getenv("PARTNER_PRINT_FEE", "200"))
PARTNER_DIGITAL_PERCENT: float = float(os.getenv("PARTNER_DIGITAL_PERCENT", "20"))
# Общие расходы магазина (не физтовары и не цифра) — поровну (решение Дани 28.10.2026)
PARTNER_GENERAL_PERCENT: float = float(os.getenv("PARTNER_GENERAL_PERCENT", "50"))
# С 02.09.2026 условия по физтоварам другие: печатает всё Даня, отдельной
# платы за печать нет, прибыль с таких заказов делится 60/40 в пользу Миши.
# Заказы до этой даты считаются по-старому — задним числом ничего не
# переигрываем, расчёты по ним уже проведены.
PARTNER_GOODS_PERCENT_NEW: float = float(os.getenv("PARTNER_GOODS_PERCENT_NEW", "40"))
NEW_SPLIT_FROM: str = os.getenv("NEW_SPLIT_FROM", "2026-09-02")      # дата по Москве

# Согласие на обработку персональных данных и оферта. Пока ссылки не заданы,
# согласие не спрашивается — бот работает как раньше.
PRIVACY_POLICY_URL: str = os.getenv("PRIVACY_POLICY_URL", "")
OFFER_URL: str = os.getenv("OFFER_URL", "")
# Согласие на обработку ПДн — отдельный документ (ч. 1 ст. 9 152-ФЗ с 01.09.2025);
# пока его ссылки нет, ведём на политику (в старой редакции согласие было внутри)
CONSENT_URL: str = os.getenv("CONSENT_URL", "") or PRIVACY_POLICY_URL

# Bunny Stream — видео уроков (services/bunny.py). Ключи библиотеки из кабинета
# Миши кладёт в .env Даня: ID библиотеки, её API-ключ и ключ подписи ссылок
# (Security → Embed view token authentication)
BUNNY_LIBRARY_ID: str = os.getenv("BUNNY_LIBRARY_ID", "").strip()
BUNNY_API_KEY: str = os.getenv("BUNNY_API_KEY", "").strip().lstrip("…")
BUNNY_TOKEN_KEY: str = os.getenv("BUNNY_TOKEN_KEY", "").strip().lstrip("…")
POLICY_REQUIRED: bool = bool(PRIVACY_POLICY_URL)

# Google Таблица (финансовый лист). Пока не заданы — выгрузка выключена.
GOOGLE_SHEET_ID: str = os.getenv("GOOGLE_SHEET_ID", "")
GOOGLE_CREDENTIALS_FILE: str = os.getenv("GOOGLE_CREDENTIALS_FILE", "google-service-account.json")
# Отдельный лист той же таблицы — финансовая книга по заказам (по строке на
# заказ, с формулами комиссии/налога/к выплате). Лист создаётся сам при
# первой записи, если его ещё нет.
# Ранние выплаты (8 967,44 ₽ из старой таблицы) с 28.10.2026 — обычная строка
# payout «Даня и Миша» от 26.07.2026 в cashflow; константа больше не нужна,
# 0 оставлен для старой сводки (finance_sheet.dashboard)
EARLY_PAYOUTS: float = float(os.getenv("EARLY_PAYOUTS", "0"))
GOOGLE_SHEET_FINANCE_TAB: str = os.getenv("GOOGLE_SHEET_FINANCE_TAB", "Финансы")
METRICS_SHEET_ID: str = os.getenv("METRICS_SHEET_ID", "")
# «Миша Стор база заинтересованных»: кто интересовался и не купил (services/leads_sheet.py)
LEADS_SHEET_ID: str = os.getenv("LEADS_SHEET_ID", "1pylb-CN-6PsII9bMDnUhGGAtwmGV3vZTw3dAb9H8Op8")
GSHEETS_ENABLED: bool = bool(GOOGLE_SHEET_ID)
DAILY_REPORT_HOUR_MSK: int = int(os.getenv("DAILY_REPORT_HOUR_MSK", "9"))

# Курс Shot on iPhone + Cut by MALIMABI. Даты — по Москве: с COURSE_OPEN_AT
# в приложении открываются уроки. Цена каскадом: до COURSE_MID_PRICE_FROM —
# предпродажа (course_options.price), до COURSE_FULL_PRICE_FROM — середина
# между предпродажей и полной, дальше — полная (course_options.price_full).
COURSE_OPEN_AT: str = os.getenv("COURSE_OPEN_AT", "2026-11-08")
COURSE_MID_PRICE_FROM: str = os.getenv("COURSE_MID_PRICE_FROM", "2026-11-01")
COURSE_FULL_PRICE_FROM: str = os.getenv("COURSE_FULL_PRICE_FROM", "2026-11-08")
BUNDLE_REVIEW_LIMIT: int = int(os.getenv("BUNDLE_REVIEW_LIMIT", "10"))
# Адрес мини-приложения курса (только https). Пока не задан — кнопки
# приложения не показываются.
# Кто делает личный разбор для первых покупателей пакета — так в текстах бота
COURSE_REVIEWER: str = os.getenv("COURSE_REVIEWER", "Миша")
MINIAPP_URL: str = os.getenv("MINIAPP_URL", "")
# Где проходит созвон VIP — так в подтверждении и напоминаниях клиенту
COURSE_CALL_WHERE: str = os.getenv("COURSE_CALL_WHERE", "звонок в Telegram")
COURSE_OFFER_URL: str = os.getenv("COURSE_OFFER_URL", "") or OFFER_URL
# Сколько живёт подпись initData мини-приложения
WEBAPP_AUTH_MAX_AGE: int = int(os.getenv("WEBAPP_AUTH_MAX_AGE", str(24 * 3600)))

if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN не задан в .env")
if not ADMIN_IDS:
    raise ValueError("ADMIN_IDS не задан в .env")
if not PRODAMUS_SECRET:
    logging.warning("PRODAMUS_SECRET не задан в .env — подпись вебхуков не будет проверяться")
if not PRODAMUS_SHOP_URL:
    logging.warning("PRODAMUS_SHOP_URL не задан в .env — платежи будут недоступны")
