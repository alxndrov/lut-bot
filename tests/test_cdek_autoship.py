"""СДЭК принял посылку, а «Отправлен» не нажали — бот отмечает сам (Даня, 06.12.2026)."""
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import database as db
from handlers import order_actions
from services import cdek_tracker as tracker

RECEIVED = "2026-12-04T17:18:00+0300"


def info(*codes, dates=None):
    """Статусы как их отдаёт CdekClient.get_order_info: коды — от новых к старым."""
    dates = dates or {c: "2026-12-02T10:24:00+0300" for c in codes}
    return {"status_codes": list(codes),
            "status_dates": {c: dates.get(c) for c in reversed(codes)},
            "keep_free_until": None, "total_sum": None}


class TrackerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "test.db")
        await db.init_db()
        self.order_id = await db.create_order(5, 10, "pay", "x", order_code="malimabi-store-135")
        await db.set_order_cdek(self.order_id, "uuid-135")
        self.client = SimpleNamespace(get_order_info=AsyncMock(), get_return_cost=AsyncMock())
        self.ship = AsyncMock(return_value=True)
        self.patches = [patch("services.cdek_accounts.client_for_order", return_value=self.client),
                        patch.object(order_actions, "auto_ship_from_cdek", self.ship),
                        patch.object(tracker, "_notify_admins", AsyncMock()),
                        patch.object(tracker, "_after_final", AsyncMock()),
                        patch.object(tracker.asyncio, "sleep", AsyncMock())]
        for p in self.patches:
            p.start()
        self.bot = SimpleNamespace(send_message=AsyncMock())

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        db.DB_PATH = self.old_path
        self.tmp.cleanup()

    async def test_created_only_is_not_shipped(self):
        self.client.get_order_info.return_value = info("CREATED", "ACCEPTED")
        await tracker._check_once(self.bot)
        self.ship.assert_not_awaited()

    async def test_received_by_cdek_marks_shipped_at_its_time(self):
        self.client.get_order_info.return_value = info(
            "READY_FOR_SHIPMENT_IN_SENDER_CITY", "RECEIVED_AT_SHIPMENT_WAREHOUSE", "CREATED", "ACCEPTED",
            dates={"ACCEPTED": "2026-12-02T10:24:00+0300", "CREATED": "2026-12-02T10:24:00+0300",
                   "RECEIVED_AT_SHIPMENT_WAREHOUSE": RECEIVED,
                   "READY_FOR_SHIPMENT_IN_SENDER_CITY": "2026-12-04T17:36:00+0300"})
        await tracker._check_once(self.bot)
        _, order, at = self.ship.await_args.args
        self.assertEqual(order["id"], self.order_id)
        self.assertEqual(at, "2026-12-04 14:18:00")                     # UTC
        self.assertEqual(self.ship.await_args.kwargs["status"], "принят на склад отправителя")

    async def test_already_shipped_is_left_alone(self):
        await db.set_order_shipped(self.order_id, 1, "@a")
        self.client.get_order_info.return_value = info("RECEIVED_AT_SHIPMENT_WAREHOUSE", "CREATED")
        await tracker._check_once(self.bot)
        self.ship.assert_not_awaited()


class AutoShipTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "test.db")
        await db.init_db()
        self.order_id = await db.create_order(5, 10, "pay", "x", order_code="malimabi-store-135")
        await db.set_order_cdek(self.order_id, "uuid-135")
        self.stock = AsyncMock(return_value=set())
        self.client_note = AsyncMock()
        self.admins = AsyncMock()
        self.patches = [patch("handlers.consumables.apply_stock_delta", self.stock),
                        patch.object(order_actions, "_sync_order_messages", AsyncMock()),
                        patch.object(order_actions, "_notify_client_shipped", self.client_note),
                        patch.object(order_actions, "_ensure_admin_names", AsyncMock()),
                        patch.object(order_actions, "request_sync", lambda: None),
                        patch("handlers.prodamus_webhook._send_notify", self.admins)]
        for p in self.patches:
            p.start()

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        db.DB_PATH = self.old_path
        self.tmp.cleanup()

    async def test_marks_like_the_button_on_behalf_of_assignee(self):
        await db.force_set_order_assignee(self.order_id, 111, "@pasha")
        order = await db.get_order(self.order_id)
        ok = await order_actions.auto_ship_from_cdek(None, order, "2026-12-04 14:18:00",
                                                     status="принят на склад отправителя")
        self.assertTrue(ok)
        order = await db.get_order(self.order_id)
        self.assertEqual((order["shipped_at"], order["shipped_by_id"], order["shipped_by_name"]),
                         ("2026-12-04 14:18:00", 111, "@pasha"))
        self.assertEqual(self.stock.await_args.args[0], 111)            # расходники — с исполнителя
        self.client_note.assert_awaited_once()
        text = self.admins.await_args.args[1]
        self.assertIn("СДЭК принял посылку 04.12 в 17:18", text)
        self.assertIn("Расходники списаны у @pasha", text)

    async def test_unshipped_by_hand_is_not_marked_again(self):
        order = await db.get_order(self.order_id)
        await order_actions.auto_ship_from_cdek(None, order, "2026-12-04 14:18:00")
        await db.clear_order_shipped(self.order_id)
        order = await db.get_order(self.order_id)
        self.assertFalse(await order_actions.auto_ship_from_cdek(None, order, "2026-12-04 14:18:00"))
        self.assertIsNone((await db.get_order(self.order_id))["shipped_at"])

    async def test_no_assignee_no_consumables(self):
        await db.set_order_printers(self.order_id, [111, 222])
        order = await db.get_order(self.order_id)
        await order_actions.auto_ship_from_cdek(None, order, None)
        order = await db.get_order(self.order_id)
        self.assertIsNotNone(order["shipped_at"])
        self.assertEqual((order["shipped_by_id"], order["shipped_by_name"]), (None, "СДЭК"))
        self.stock.assert_not_awaited()
        self.assertIn("расходники не списаны", self.admins.await_args.args[1])

    async def test_pickup_is_never_auto_shipped(self):
        order = dict(await db.get_order(self.order_id), pickup=1)
        self.assertFalse(await order_actions.auto_ship_from_cdek(None, order, None))


if __name__ == "__main__":
    unittest.main()
