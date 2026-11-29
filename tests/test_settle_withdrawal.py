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

    async def test_settle_go_asks_after_fixing(self):
        cb = _cb("fin_settle_go")
        with mock.patch("services.settle.settle", mock.AsyncMock(return_value={
                "state": {"transfer": None}, "paid": {}, "carry": {}})), \
             mock.patch("services.settle.settled_text", lambda res: "ok"), \
             mock.patch("services.gsheets.request_finance_sync", lambda *a, **k: None):
            await finance.cb_fin_settle_go(cb)
        text = cb.message.answer.await_args.args[0]
        self.assertIn("Выводили деньги", text)


if __name__ == "__main__":
    unittest.main()
