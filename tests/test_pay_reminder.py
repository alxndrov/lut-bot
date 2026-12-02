"""Напоминание об оплате через час после перехода, если человек не оплатил."""
import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

import aiosqlite

import config
import database as db
from handlers import pay_router
from services import paylinks

DAY = datetime(2026, 12, 2, 9, 30, tzinfo=timezone.utc)     # 12:30 МСК
NIGHT = datetime(2026, 12, 2, 20, 30, tzinfo=timezone.utc)  # 23:30 МСК


class PayReminderTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "t.db")
        await db.init_db()
        async with aiosqlite.connect(db.DB_PATH) as c:
            await c.execute("INSERT INTO users (user_id, username, first_name) VALUES (7, 'buyer', 'Аня')")
            await c.execute("INSERT INTO products (id, name, description, price, category) "
                            "VALUES (10, 'Kit', '-', 999, 'physical')")
            await c.commit()
        for k, v in dict(PAY_REMIND_DELAY_MIN=60, YOOKASSA_ENABLED=True).items():
            p = mock.patch.object(config, k, v)
            p.start()
            self.addCleanup(p.stop)
        self.notify = mock.AsyncMock()
        p = mock.patch.object(pay_router, "_notify", self.notify)
        p.start(); self.addCleanup(p.stop)
        # есть ли незавершённый заказ — проверяет _backup_allowed, тут считаем, что есть
        p = mock.patch.object(db, "get_pending_order", mock.AsyncMock(return_value={"friend_by": None}))
        p.start(); self.addCleanup(p.stop)
        self.bot = mock.AsyncMock()

    async def asyncTearDown(self):
        db.DB_PATH = self.old
        self.tmp.cleanup()

    async def _age(self, order_num, minutes):
        async with aiosqlite.connect(db.DB_PATH) as c:
            await c.execute("UPDATE pay_clicks SET clicked_at = datetime('now', ?) WHERE order_num = ?",
                            (f"-{minutes} minutes", order_num))
            await c.commit()

    def _sent(self):
        return [c.args for c in self.bot.send_message.await_args_list]

    async def test_reminds_once_after_an_hour_with_yookassa_button(self):
        await db.record_pay_click("p_7_10", 7, 1269, "🎤 Kit", "prodamus")
        await db.claim_pay_backup("p_7_10")            # запасную уже давали — не мешает
        await self._age("p_7_10", 30)
        await pay_router._send_reminders(self.bot, DAY)
        self.assertEqual(self._sent(), [])              # рано

        await self._age("p_7_10", 61)
        await pay_router._send_reminders(self.bot, DAY)
        (uid, text), = self._sent()
        self.assertEqual(uid, 7)
        self.assertIn("заказ «🎤 Kit» на 1269 ₽ так и не оплачен", text)
        kb = self.bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard
        link = paylinks.parse_token(kb[0][0].url.rsplit("/", 1)[1])
        self.assertEqual((link["order_num"], link["amount"], link["via"]), ("p_7_10", 1269, "yk"))
        self.assertEqual([r[0].callback_data for r in kb[1:]], ["payforeign:p_7_10", "payq:p_7_10"])
        self.assertIn("@buyer", self.notify.await_args.args[1])

        await pay_router._send_reminders(self.bot, DAY)  # второй раз — нет
        self.assertEqual(len(self._sent()), 1)

    async def test_not_at_night(self):
        await db.record_pay_click("c_7_3", 7, 4990, "Курс", "payanyway")
        await self._age("c_7_3", 90)
        await pay_router._send_reminders(self.bot, NIGHT)
        self.assertEqual(self._sent(), [])
        await pay_router._send_reminders(self.bot, DAY)
        self.assertIn("Доступ откроется сразу после оплаты", self._sent()[0][1])

    async def test_paid_manual_foreign_or_bought_later_get_nothing(self):
        await db.record_pay_click("c_7_3", 7, 4990, "Курс", "payanyway")
        await db.mark_pay_paid("c_7_3", "x")
        await db.record_pay_click("c_8_3", 8, 4990, "Курс", "payanyway", manual=True)
        await db.record_pay_click("c_9_3", 9, 4990, "Курс", "lava")
        await db.record_pay_click("c_11_1", 11, 4990, "Курс", "payanyway")
        for o in ("c_7_3", "c_8_3", "c_9_3", "c_11_1"):
            await self._age(o, 90)
        async with aiosqlite.connect(db.DB_PATH) as c:   # 11 купил потом другим заказом
            await c.execute("INSERT INTO purchases (user_id, product_id, telegram_payment_id, amount) "
                            "VALUES (11, 10, 'gift', 0)")
            await c.commit()
        await pay_router._send_reminders(self.bot, DAY)
        self.assertEqual(self._sent(), [])

    async def test_only_latest_order_of_a_person(self):
        await db.record_pay_click("c_7_1", 7, 4990, "Съёмка", "payanyway")
        await self._age("c_7_1", 120)
        await db.record_pay_click("c_7_3", 7, 6990, "Пакет", "payanyway")
        await self._age("c_7_3", 90)
        await pay_router._send_reminders(self.bot, DAY)
        self.assertEqual(len(self._sent()), 1)
        self.assertIn("«Пакет»", self._sent()[0][1])

    async def test_question_button_opens_support_with_order(self):
        cb = mock.MagicMock()
        cb.data = "payq:p_7_10"
        cb.answer = mock.AsyncMock()
        cb.message.answer = mock.AsyncMock()
        state = mock.AsyncMock()
        await pay_router.cb_pay_question(cb, state)
        from handlers.support import SupportState
        state.set_state.assert_awaited_with(SupportState.waiting_text)
        state.update_data.assert_awaited_with(course_outreach=False, pending_pid=10)
        self.assertIn("что не получилось", cb.message.answer.await_args.args[0])


if __name__ == "__main__":
    unittest.main()
