"""После «✅ Да, перевели» бот спрашивает, выводили ли деньги с PayAnyWay/lava.top."""
import os
import tempfile
import unittest
from unittest import mock

import aiosqlite

import config
import database as db
from handlers import finance


def _cb(data: str, uid: int | None = None):
    cb = mock.MagicMock()
    cb.data = data
    cb.from_user.id = uid or config.ADMIN_IDS[0]
    cb.from_user.username = "misha"
    cb.answer = mock.AsyncMock()
    cb.message.edit_text = mock.AsyncMock()
    cb.message.answer = mock.AsyncMock()
    return cb


def _datas(markup) -> list[str]:
    return [b.callback_data for row in markup.inline_keyboard for b in row]


class SettleWithdrawalTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "t.db")
        await db.init_db()
        async with aiosqlite.connect(db.DB_PATH) as c:
            await c.execute("INSERT INTO products (id, name, description, price, category) "
                            "VALUES (1, 'Курс', '-', 1000, 'digital')")
            for code, amount in (("paw-1", 67077), ("paw-2", 20970)):
                await c.execute("INSERT INTO purchases (user_id, product_id, telegram_payment_id, amount) "
                                "VALUES (7, 1, ?, ?)", (code, amount))
            await c.commit()
        for k, v in dict(PAYANYWAY_FEE_PERCENT=4.5, PAYANYWAY_FEE_MIN=40.0,
                         PAYANYWAY_ENABLED=True, LAVA_ENABLED=False).items():
            p = mock.patch.object(config, k, v)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch("services.finance_sheet.request_finance_sync", lambda *a, **k: None)
        p.start(); self.addCleanup(p.stop)

    async def asyncTearDown(self):
        db.DB_PATH = self.old
        self.tmp.cleanup()

    async def test_question_shows_balance_and_card_amount(self):
        text, kb = await finance.withdrawal_question()
        self.assertIn("88 047.00 ₽", text)
        self.assertIn("84 084.88 ₽", text)            # 88 047 − 3 962,12 комиссии
        self.assertEqual(_datas(kb), ["fin_wd:all:8804700", "pay:pawout:payanyway", "fin_wd:none"])

    async def test_no_question_when_balance_empty(self):
        await db.add_paw_withdrawal(0, gross=88047)
        self.assertIsNone(await finance.withdrawal_question())

    async def test_withdrew_all_records_gross_once_and_can_undo(self):
        cb = _cb("fin_wd:all:8804700")
        await finance.cb_withdrawal(cb)
        self.assertEqual(await db.paw_balance("payanyway"), 0)
        w = (await db.get_paw_withdrawals())[0]
        self.assertEqual((w["amount"], w["fee"]), (88047.0, 3962.12))
        text = cb.message.edit_text.await_args.args[0]
        self.assertIn("на карту 84 084.88 ₽", text)
        undo = _datas(cb.message.edit_text.await_args.kwargs["reply_markup"])
        self.assertEqual(undo, [f"fin_wd:undo:{w['id']}"])

        # повторное нажатие той же кнопки второй вывод не пишет
        again = _cb("fin_wd:all:8804700")
        await finance.cb_withdrawal(again)
        self.assertEqual(len(await db.get_paw_withdrawals()), 1)
        self.assertTrue(again.answer.await_args.kwargs.get("show_alert"))

        await finance.cb_withdrawal(_cb(undo[0]))
        self.assertEqual(await db.get_paw_withdrawals(), [])
        self.assertEqual(await db.paw_balance("payanyway"), 88047)

    async def test_fee_from_gross_matches_fee_from_card_amount(self):
        for gross in (67077, 20970, 540, 10000, 40431):
            fee = db.paw_fee_from_gross(gross)
            self.assertEqual(db.paw_withdrawal_fee(round(gross - fee, 2)), (float(gross), fee))

    async def test_not_withdrawn_records_nothing(self):
        cb = _cb("fin_wd:none")
        await finance.cb_withdrawal(cb)
        self.assertEqual(await db.get_paw_withdrawals(), [])
        self.assertIn("ничего не записал", cb.message.edit_text.await_args.args[0])

    def _settle_patches(self, nothing=False):
        async def fake_settle(uid, name, st=None):
            await db.add_settlement(gross=1, fee=0, net=1, count=1, carry_owner=0, carry_partner=0)
            return {"state": {"transfer": None}, "paid": {}, "carry": {}}
        return [mock.patch("services.settle.state", mock.AsyncMock(return_value={})),
                mock.patch("services.settle.nothing_to_fix", lambda st: nothing),
                mock.patch("services.settle.settle", fake_settle),
                mock.patch("services.settle.settled_text", lambda res, by="": f"ok {by}"),
                mock.patch("services.gsheets.request_finance_sync", lambda *a, **k: None),
                mock.patch.object(config, "ADMIN_IDS", [111, 222])]

    async def _go(self, data, uid=111, nothing=False):
        cb = _cb(data, uid)
        cb.bot.send_message = mock.AsyncMock()
        cb.bot.edit_message_text = mock.AsyncMock()
        cb.message.edit_reply_markup = mock.AsyncMock()
        ps = self._settle_patches(nothing)
        for p in ps:
            p.start()
        try:
            await finance.cb_fin_settle_go(cb)
        finally:
            for p in reversed(ps):
                p.stop()
        return cb

    async def test_settle_go_tells_both_admins_and_asks_both(self):
        cb = await self._go("fin_settle_go:0")
        self.assertEqual(cb.message.edit_text.await_args.args[0], "ok @misha")
        self.assertIn("Выводили деньги", cb.message.answer.await_args.args[0])
        sent = [(c.args[0], c.args[1]) for c in cb.bot.send_message.await_args_list]
        self.assertEqual(sent[0], (222, "ok @misha"))          # итог — второму админу
        self.assertEqual(sent[1][0], 222)
        self.assertIn("Выводили деньги", sent[1][1])            # и вопрос о выводе
        self.assertEqual(len(sent), 2)

        # «Не выводил» у одного — тот же ответ у второго
        wd = _cb("fin_wd:none")
        wd.message.chat.id, wd.message.message_id = finance._wd_msgs[0]
        wd.bot.edit_message_text = mock.AsyncMock()
        await finance.cb_withdrawal(wd)
        other = wd.bot.edit_message_text.await_args
        self.assertEqual(other.kwargs["chat_id"], 222)
        self.assertEqual(other.args[0], wd.message.edit_text.await_args.args[0])

    async def test_second_press_does_not_settle_again(self):
        await self._go("fin_settle_go:0")
        n = len(await db.get_settlements())
        late = await self._go("fin_settle_go:0", uid=222)      # кнопка с того же экрана
        self.assertEqual(len(await db.get_settlements()), n)
        self.assertIn("уже зафиксирован", late.answer.await_args.args[0])
        late.message.edit_text.assert_not_awaited()
        late.bot.send_message.assert_not_awaited()

    async def test_nothing_to_fix_is_not_recorded(self):
        cb = await self._go("fin_settle_go", nothing=True)     # старая кнопка без id
        self.assertEqual(await db.get_settlements(), [])
        self.assertIn("нечего", cb.answer.await_args.args[0])
        cb.bot.send_message.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
