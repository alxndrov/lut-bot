"""Кнопка «📄 Дублировать» в карточке товара: новый LUT по образцу старого (11.12.2026)."""
import os
import tempfile
import unittest
from unittest import mock

import aiosqlite

import database as db
from handlers import admin
from keyboards.admin import admin_product_keyboard


def labels(kb):
    return [b.text for row in kb.inline_keyboard for b in row]


class DuplicateProductTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "t.db")
        await db.init_db()
        async with aiosqlite.connect(db.DB_PATH) as c:
            await c.execute(
                "INSERT INTO products (id, name, description, price, file_id, file_name, photo_id, "
                "active, category, instruction_file_id, video_url, post_payment_text, "
                "review_push_delay, sort_order) VALUES "
                "(6, 'LUT APPLE LOG', 'Лут для iPhone', 500, 'F1', 'apple.cube', 'P1', 1, "
                "'digital', 'I1', 'https://v', 'Спасибо!', 24, 3), "
                "(14, 'Курс', '', 0, NULL, NULL, NULL, 1, 'infobiz', NULL, NULL, NULL, NULL, 1), "
                "(20, 'Кулон', 'Серебро', 3000, NULL, NULL, 'P2', 1, 'physical', NULL, NULL, "
                "NULL, NULL, 2)")
            await c.execute("INSERT INTO course_options (product_id, slug, title, sections, price, "
                            "price_full) VALUES (14, 'bundle', 'Пакет', 'shooting', 1, 1)")
            await c.execute("INSERT INTO product_questions (product_id, position, text) "
                            "VALUES (20, 1, 'Какой размер?'), (20, 2, 'Гравировка?')")
            await c.execute("INSERT INTO product_variants (product_id, position, name, stock) "
                            "VALUES (20, 0, 'Золото', 3)")
            await c.execute("INSERT INTO purchases (user_id, product_id, amount) VALUES (5, 6, 500)")
            await c.commit()
        p = mock.patch.object(admin, "ADMIN_IDS", [1])
        p.start()
        self.addCleanup(p.stop)

    async def asyncTearDown(self):
        db.DB_PATH = self.old
        self.tmp.cleanup()

    async def test_copy_keeps_settings_hidden_without_sales(self):
        new_id = await db.duplicate_product(6)
        copy = await db.get_product(new_id)
        self.assertEqual(copy["name"], "LUT APPLE LOG (копия)")
        self.assertEqual(copy["active"], 0)
        self.assertEqual(copy["sort_order"], 4)          # в конец каталога
        for key in ("description", "price", "file_id", "file_name", "photo_id", "category",
                    "instruction_file_id", "video_url", "post_payment_text", "review_push_delay"):
            self.assertEqual(copy[key], (await db.get_product(6))[key], key)
        self.assertEqual(await db.get_product_purchase_count(new_id), 0)
        self.assertEqual((await db.get_product(6))["name"], "LUT APPLE LOG")   # оригинал цел

    async def test_questions_copied_and_variants_without_stock(self):
        new_id = await db.duplicate_product(20)
        self.assertEqual([q["text"] for q in await db.get_product_questions(new_id)],
                         ["Какой размер?", "Гравировка?"])
        variants = await db.get_product_variants(new_id)
        self.assertEqual([(v["name"], v["stock"]) for v in variants], [("Золото", 0)])
        self.assertEqual(len(await db.get_product_questions(20)), 2)

    async def test_missing_product(self):
        self.assertIsNone(await db.duplicate_product(999))

    async def test_button_not_on_course(self):
        self.assertIn("📄 Дублировать", labels(admin_product_keyboard(await db.get_product(6))))
        self.assertNotIn("📄 Дублировать", labels(admin_product_keyboard(await db.get_product(14))))

    async def test_callback_shows_copy_card(self):
        cb = mock.AsyncMock()
        cb.from_user.id = 1
        cb.data = "admin:dup:6"
        cb.message.photo = None
        await admin.cb_duplicate(cb)
        text = cb.message.edit_text.await_args.args[0]
        self.assertIn("Копия готова", text)
        self.assertIn("Замени файл", text)
        kb = cb.message.edit_text.await_args.kwargs["reply_markup"]
        self.assertTrue(any(b.callback_data == "admin:dup:21" for row in kb.inline_keyboard
                            for b in row if b.callback_data))
        cb.answer.assert_awaited_with("Скопировано")

    async def test_course_and_strangers_refused(self):
        cb = mock.AsyncMock()
        cb.from_user.id = 1
        cb.data = "admin:dup:14"
        await admin.cb_duplicate(cb)
        cb.answer.assert_awaited_with("Этот товар не копируется.", show_alert=True)

        cb = mock.AsyncMock()
        cb.from_user.id = 99
        cb.data = "admin:dup:6"
        await admin.cb_duplicate(cb)
        cb.message.edit_text.assert_not_awaited()
        async with aiosqlite.connect(db.DB_PATH) as c:
            n = (await (await c.execute("SELECT COUNT(*) FROM products")).fetchone())[0]
        self.assertEqual(n, 3)
