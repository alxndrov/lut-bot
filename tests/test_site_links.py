"""Кнопки «Купить» на malimabi.com → сразу экран оплаты в боте (06.12.2026)."""
import json
import os
import tempfile
import unittest
from datetime import datetime
from unittest import mock

import aiosqlite

import config
import database as db
from handlers import site_links, start
from services import course as svc


def message(user_id=5, text=""):
    msg = mock.AsyncMock()
    msg.from_user.id = user_id
    msg.from_user.username = "u"
    msg.from_user.first_name = "U"
    msg.text = text
    return msg


def buttons(call):
    return [b for row in call.kwargs["reply_markup"].inline_keyboard for b in row]


class SiteLinksTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "t.db")
        await db.init_db()
        async with aiosqlite.connect(db.DB_PATH) as c:
            await c.execute("INSERT INTO products(id, name, description, price, category, active) "
                            "VALUES (14, 'Курс', '', 0, 'infobiz', 1), "
                            "(6, 'MALIMABI LUT APPLE LOG', 'Лут', 500, 'digital', 1)")
            for row in [(1, "shooting", "Shot on iPhone — съёмка", "shooting", 2990, 3990, 4990, 0),
                        (2, "editing", "Cut by MALIMABI — монтаж", "editing", 3490, 4790, 5990, 0),
                        (3, "bundle", "Пакет: съёмка + монтаж", "shooting,editing", 4990, 6990, 8990, 0),
                        (4, "vip", "VIP: пакет + созвон с Мишей", "shooting,editing", 12490, 12490, 12490, 1)]:
                await c.execute("INSERT INTO course_options (id, product_id, slug, title, sections, "
                                "price, price_mid, price_full, call_bonus) "
                                "VALUES (?, 14, ?, ?, ?, ?, ?, ?, ?)", row)
            await c.commit()
        for target, attr, value in [
                (svc, "now_msk", mock.Mock(return_value=datetime(2026, 12, 6, 13, 0, tzinfo=svc.MSK))),
                (config, "POLICY_REQUIRED", True), (config, "LAVA_ENABLED", True),
                (config, "PRODAMUS_SHOP_URL", "https://shop.example"),
                (config, "PAY_BASE_URL", "https://app.malimabi.com")]:
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)

    async def asyncTearDown(self):
        db.DB_PATH = self.old
        self.tmp.cleanup()

    async def test_tariff_link_opens_payment_after_consent(self):
        """Новый человек: /start site_buy_cut → галочки → сразу оплата монтажа."""
        msg = message(text="/start site_buy_cut")
        await start.cmd_start(msg, mock.Mock())
        self.assertIn("формальностей", msg.answer.await_args.args[0])   # сначала согласие
        self.assertEqual((await db.get_user(5))["ref"], "site_buy_cut")

        cb = mock.AsyncMock()
        cb.from_user.id = 5
        cb.message.reply_markup = start.policy_keyboard(offer_on=True, consent_on=True)
        await start.cb_policy_accept(cb, mock.AsyncMock())
        call = cb.message.answer.await_args
        self.assertIn("Cut by MALIMABI — монтаж", call.args[0])
        self.assertIn(svc.rub(svc.price_for((await db.get_course_option(2)))), call.args[0])
        urls = [b.url for b in buttons(call) if b.url]
        self.assertEqual(len(urls), 2)                                      # РФ и зарубежная карта
        self.assertTrue(all(u.startswith("https://app.malimabi.com/pay/") for u in urls))
        self.assertIn("course:show", [b.callback_data for b in buttons(call)])

    async def test_stats(self):
        """Нажал на сайте «Купить» дважды → согласился → оплатил: всё видно в /site."""
        for _ in range(2):
            await start.cmd_start(message(text="/start site_buy_cut"), mock.Mock())
        await start.cmd_start(message(6, "/start site_buy_lut"), mock.Mock())   # не дал согласие
        rows = {r["link"]: r for r in await db.site_funnel(lut_product_id=6)}
        self.assertEqual((rows["site_buy_cut"]["people"], rows["site_buy_cut"]["clicks"],
                          rows["site_buy_cut"]["opened"]), (1, 2, 0))

        await db.accept_policy(5)
        await start.cmd_start(message(text="/start site_buy_cut"), mock.Mock())
        async with aiosqlite.connect(db.DB_PATH) as c:
            await c.execute("INSERT INTO purchases (user_id, product_id, amount, course_option_id, "
                            "created_at) VALUES (5, 14, 5990, 2, '2999-01-01 00:00:00'), "
                            "(6, 14, 4990, 1, '2999-01-01 00:00:00')")   # 6 купил курс, а пришёл за лутом
            await c.commit()
        rows = {r["link"]: r for r in await db.site_funnel(lut_product_id=6)}
        cut, lut = rows["site_buy_cut"], rows["site_buy_lut"]
        self.assertEqual((cut["people"], cut["clicks"], cut["opened"], cut["paid"], cut["amount"]),
                         (1, 3, 1, 1, 5990))
        self.assertEqual((lut["opened"], lut["paid"]), (0, 0))

        msg = message(config.ADMIN_IDS[0], "/site")
        await site_links.cmd_site(msg, mock.Mock(args=None))
        text = msg.answer.await_args_list[0].args[0]
        self.assertIn("Cut by MALIMABI</b>: пришли 1, нажатий 3 → дошли до оплаты 1 → оплатили <b>1</b>",
                      text)
        self.assertIn("Всего: 2 → 1 → оплатили 1 на 5 990 ₽", text)

    async def test_owned_tariff_shows_course(self):
        await db.accept_policy(5)
        with mock.patch.object(db, "get_user_course_sections", mock.AsyncMock(return_value={"editing"})), \
                mock.patch("handlers.course.send_course", mock.AsyncMock()) as send:
            msg = message(text="/start site_buy_cut")
            await start.cmd_start(msg, mock.Mock())
        self.assertIn("уже есть", msg.answer.await_args.args[0])
        send.assert_awaited_once()

    async def test_lut_card_with_pay_buttons(self):
        await db.accept_policy(5)
        msg = message(text="/start site_buy_lut")
        await start.cmd_start(msg, mock.Mock())
        call = msg.answer.await_args
        self.assertIn("MALIMABI LUT APPLE LOG", call.args[0])
        self.assertIn("500 ₽", call.args[0])
        self.assertTrue(any(b.url for b in buttons(call)))

    async def test_free_pdf(self):
        await db.accept_policy(5)
        await db.set_setting("course_files", json.dumps(
            {"00_nastroyki_blackmagic": {"file_id": "PDF1", "title": "Настройки Blackmagic Camera"}}))
        msg = message(text="/start site_free")
        await start.cmd_start(msg, mock.Mock())
        self.assertEqual(msg.answer_document.await_args.args[0], "PDF1")

    async def test_unknown_site_link_shows_course_and_other_links_untouched(self):
        await db.accept_policy(5)
        with mock.patch("handlers.course.send_course", mock.AsyncMock()) as send:
            self.assertTrue(await site_links.open_link(message(), 5, "site_new_button"))
        send.assert_awaited_once()
        self.assertFalse(await site_links.open_link(message(), 5, "lm_x"))
        self.assertFalse(await site_links.open_link(message(), 5, None))

    async def test_product_link_from_instagram_opens_card_and_counts(self):
        """Миша, 11.12: ссылка на любой товар — сразу карточка, переход и оплата в статистике."""
        msg = message(text="/start p6_ig")
        await start.cmd_start(msg, mock.Mock())
        self.assertIn("формальностей", msg.answer.await_args.args[0])   # сначала согласие
        self.assertEqual((await db.get_user(5))["ref"], "p6_ig")

        cb = mock.AsyncMock()
        cb.from_user.id = 5
        cb.message.reply_markup = start.policy_keyboard(offer_on=True, consent_on=True)
        await start.cb_policy_accept(cb, mock.AsyncMock())
        call = cb.message.answer.await_args
        self.assertIn("MALIMABI LUT APPLE LOG", call.args[0])
        self.assertIn("500 ₽", call.args[0])
        self.assertTrue(any(b.url for b in buttons(call)))

        async with aiosqlite.connect(db.DB_PATH) as c:
            await c.execute("INSERT INTO purchases (user_id, product_id, amount) VALUES (5, 6, 500)")
            await c.commit()
        rows = await db.site_funnel(lut_product_id=site_links.LUT_PRODUCT_ID)
        self.assertEqual([(r["link"], r["people"], r["opened"], r["paid"], r["amount"]) for r in rows],
                         [("p6_ig", 1, 1, 1, 500)])
        names = await site_links.link_names(["p6_ig", "site_p6", "p6_tg", "p99"])
        self.assertEqual(names["p6_ig"], "MALIMABI LUT APPLE LOG · Instagram")
        self.assertEqual(names["site_p6"], "MALIMABI LUT APPLE LOG · сайт")
        self.assertEqual(names["p6_tg"], "MALIMABI LUT APPLE LOG · Telegram")
        self.assertEqual(names["p99"], "товар 99 · ссылка")
        self.assertIn("MALIMABI LUT APPLE LOG · Instagram</b>: пришли 1",
                      site_links.site_report(rows, names))

    async def test_product_link_course_hidden_and_site_visit(self):
        await db.accept_policy(5)
        with mock.patch("handlers.course.send_course", mock.AsyncMock()) as send:
            self.assertTrue(await site_links.open_link(message(), 5, "site_p14"))
        send.assert_awaited_once()                      # курс — свой экран тарифов
        async with aiosqlite.connect(db.DB_PATH) as c:
            await c.execute("UPDATE products SET active = 0 WHERE id = 6")
            await c.commit()
        with mock.patch("handlers.start.show_catalog", mock.AsyncMock()) as catalog:
            self.assertTrue(await site_links.open_link(message(), 5, "p6_tg"))
        catalog.assert_awaited_once()                   # скрытый товар — каталог
        self.assertEqual(site_links.split_visit("site_p6_vab12cd34"), ("site_p6", "ab12cd34"))
        for bad in ("p", "p6_", "pp6", "p6_IG", "promo", "p6_ig_x!"):
            self.assertFalse(site_links.is_link(bad), bad)

    async def test_admin_link_button(self):
        from handlers import admin
        from keyboards.admin import admin_product_keyboard
        kb = admin_product_keyboard(await db.get_product(6))
        self.assertIn("admin:link:6", [b.callback_data for row in kb.inline_keyboard for b in row])
        cb = mock.AsyncMock()
        cb.from_user.id = 1
        cb.data = "admin:link:6"
        cb.bot.get_me.return_value = mock.Mock(username="malimabibot")
        with mock.patch.object(admin, "ADMIN_IDS", [1]):
            await admin.cb_product_link(cb)
        text = cb.message.answer.await_args.args[0]
        for tail in ("site_p6", "p6_ig", "p6_tg"):
            self.assertIn(f"https://t.me/malimabibot?start={tail}</code>", text)
        self.assertNotIn("скрыт", text)


if __name__ == "__main__":
    unittest.main()


class SiteCounterTest(unittest.IsolatedAsyncioTestCase):
    """Счётчик сайта: POST /site-event → /site, визит связывается с ботом через _v<номер>."""

    async def asyncSetUp(self):
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        self.tmp = tempfile.TemporaryDirectory()
        self.old = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "t.db")
        await db.init_db()
        site_links._rate.clear()
        p = mock.patch.object(config, "POLICY_REQUIRED", False)
        p.start()
        self.addCleanup(p.stop)
        app = web.Application()
        site_links.setup_web(app)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        db.DB_PATH = self.old
        self.tmp.cleanup()

    async def send(self, body, origin="https://malimabi.com"):
        r = await self.client.post("/site-event", data=json.dumps(body) if isinstance(body, dict) else body,
                                   headers={"Content-Type": "text/plain", "Origin": origin})
        self.assertEqual(r.status, 204)
        self.assertEqual(r.headers["Access-Control-Allow-Origin"], "https://malimabi.com")

    def test_split_visit(self):
        self.assertEqual(site_links.split_visit("site_buy_pack_vab12cd34"), ("site_buy_pack", "ab12cd34"))
        self.assertEqual(site_links.split_visit("site_free_vAB12cd3Z"), ("site_free", "AB12cd3Z"))
        self.assertEqual(site_links.split_visit("site_buy_pack"), ("site_buy_pack", None))
        self.assertEqual(site_links.split_visit("site_buy_vip_vshort"), ("site_buy_vip_vshort", None))

    async def test_events_saved_and_junk_ignored(self):
        await self.send({"v": "ab12cd34", "e": "view", "t": 1, "w": 390,
                         "ref": "https://l.instagram.com/?u=https%3A%2F%2Fmalimabi.com",
                         "utm": "instagram|bio|dec||"})
        await self.send({"v": "ab12cd34", "e": "click", "x": "buy_cut"})
        await self.send({"v": "ab12cd34", "e": "hack"})                     # нет такого события
        await self.send({"v": "../etc", "e": "view"})                       # кривой номер визита
        await self.send(b"not json")
        await self.send({"v": "zz12cd34", "e": "view"}, origin="https://evil.example")
        async with aiosqlite.connect(db.DB_PATH) as c:
            rows = await (await c.execute(
                "SELECT vid, event, detail, ref, utm_source, utm_medium, utm_campaign, utm_content, width "
                "FROM site_events ORDER BY id")).fetchall()
        self.assertEqual(rows, [("ab12cd34", "view", None, "instagram.com", "instagram", "bio", "dec", None, 390),
                                ("ab12cd34", "click", "buy_cut", None, None, None, None, None, None)])
        r = await self.client.options("/site-event", headers={"Origin": "https://malimabi.com"})
        self.assertEqual(r.status, 204)

    async def test_full_funnel_in_report(self):
        for vid, ref, utm, events in [
                ("aaaaaaa1", "https://l.instagram.com/", "", ["view", "prices", "click"]),
                ("aaaaaaa2", "https://www.instagram.com/", "", ["view", "prices"]),
                ("aaaaaaa3", "", "telegram|channel|x|", ["view"]),
                ("aaaaaaa4", "", "", ["view", "prices", "click"])]:
            for e in events:
                await self.send({"v": vid, "e": e, "x": "buy_pack" if e == "click" else None,
                                 "ref": ref, "utm": utm})
        await self.send({"v": "aaaaaaa1", "e": "scroll", "x": "90"})
        await start.cmd_start(message(7, "/start site_buy_pack_vaaaaaaa1"), mock.Mock())
        await start.cmd_start(message(8, "/start site_buy_pack_vaaaaaaa4"), mock.Mock())
        self.assertEqual((await db.get_user(7))["ref"], "site_buy_pack")    # источник — без номера визита
        async with aiosqlite.connect(db.DB_PATH) as c:
            await c.execute("INSERT INTO purchases (user_id, product_id, amount, course_option_id, created_at) "
                            "VALUES (7, 14, 8990, 3, '2999-01-01 00:00:00')")
            await c.commit()

        msg = message(config.ADMIN_IDS[0], "/site")
        await site_links.cmd_site(msg, mock.Mock(args="all"))
        text = msg.answer.await_args_list[0].args[0]
        self.assertIn("Зашли <b>4</b> → до цен 3 (75%) → нажали «Купить» 2 (50%) → «Старт» в боте 2 → "
                      "оплатили <b>1</b> · 8 990 ₽", text)
        self.assertIn("Дочитали страницу до конца: 1 (25%)", text)
        self.assertIn("• Instagram: 2 → 2 → 1 → 1 → 1 · 8 990 ₽", text)
        self.assertIn("• Telegram: 1 → 0 → 0 → 0 → 0", text)
        self.assertIn("• прямой заход: 1 → 1 → 1 → 1 → 0", text)
        self.assertIn("Пакет 2", text)
        bot_side = msg.answer.await_args_list[0].args[0]
        self.assertIn("Пакет</b>: пришли 2", bot_side)

    async def test_empty_report(self):
        msg = message(config.ADMIN_IDS[0], "/site")
        await site_links.cmd_site(msg, mock.Mock(args=None))
        self.assertIn("ни одного визита", msg.answer.await_args_list[0].args[0])


class StatsButtonsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "t.db")
        await db.init_db()
        await db.record_site_event("aaaaaaa1", "view", None, "instagram.com", [], None)
        async with aiosqlite.connect(db.DB_PATH) as c:   # визит 20 дней назад
            await c.execute("INSERT INTO site_events (vid, event, at) VALUES "
                            "('old00001', 'view', datetime('now', '-20 days'))")
            await c.commit()

    async def asyncTearDown(self):
        db.DB_PATH = self.old
        self.tmp.cleanup()

    async def test_period_buttons(self):
        text, kb = await site_links.stats_screen(7)
        self.assertIn("за 7 дн.", text)
        self.assertIn("Зашли <b>1</b>", text)
        self.assertIn("Переходы в бота по кнопкам", text)               # одно сообщение — обе части
        labels = [b.text for row in kb.inline_keyboard for b in row]
        self.assertEqual(labels, ["Сегодня", "• 7 дней", "30 дней", "Всё время", "🔄 Обновить"])

        cb = mock.AsyncMock()
        cb.from_user.id = config.ADMIN_IDS[0]
        cb.data = "site:all"
        await site_links.cb_site(cb)
        text = cb.message.edit_text.await_args.args[0]
        self.assertIn("за всё время", text)
        self.assertIn("Зашли <b>2</b>", text)
        today, _ = await site_links.stats_screen(1)
        self.assertIn("сегодня", today)

    async def test_strangers_get_nothing(self):
        cb = mock.AsyncMock()
        cb.from_user.id = 999999
        cb.data = "site:7"
        await site_links.cb_site(cb)
        cb.message.edit_text.assert_not_awaited()
