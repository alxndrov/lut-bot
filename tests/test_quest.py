"""Квест «Практика»: в демо закрытые миссии (шаги и скрины) с сервера не уходят."""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import database as db
from handlers import course as course_handler
from handlers import quest
from services import course as svc


def mission(n, lvl, course="cut", lesson_num=2, **kw):
    m = {"n": n, "lvl": lvl, "title": f"Миссия {n}", "red": "красным", "mins": 5,
         "lesson": f"Урок {lesson_num:02d}", "course": course, "lesson_num": lesson_num, "lesson_t": [38],
         "goal": f"Цель {n}", "steps": [{"html": f"Шаг <b>{n}</b> <kbd>⌘</kbd>", "img": f"m{n:02d}.jpg"}],
         "ok": ["Готово"], "bad": ["Ошибка"], "own": "Своё", "result": f"r{n:02d}.jpg"}
    m.update(kw)
    return m


QUEST = {
    "title": "Собери свой ролик", "sources": "Мои или свои",
    "levels": [{"n": i, "title": f"Уровень {i}", "lesson": "Урок", "course": "cut"} for i in range(4)],
    "missions": [mission(0, 0, course="shot", lesson_num=4), mission(1, 1), mission(2, 1),
                 mission(5, 2, lesson_num=3), mission(6, 2, lesson_num=3), mission(7, 3, lesson_num=4)],
}


class CleanTest(unittest.TestCase):
    def test_only_b_and_kbd_survive(self):
        self.assertEqual(quest.clean("Жми <kbd>⌘K</kbd> и <b>Enter</b>"), "Жми <kbd>⌘K</kbd> и <b>Enter</b>")
        self.assertEqual(quest.clean('<img src=x onerror=alert(1)>'), '&lt;img src=x onerror=alert(1)&gt;')
        self.assertEqual(quest.clean("<b onclick=x>a</b>"), "&lt;b onclick=x&gt;a</b>")
        self.assertEqual(quest.clean("Shot &amp; Cut"), "Shot &amp; Cut")
        self.assertEqual(quest.clean(None), "")


class PayloadTest(unittest.TestCase):
    def test_demo_hides_closed_missions(self):
        p = quest.payload(QUEST, full=False, owned=set())
        by_n = {m["n"]: m for m in p["missions"]}
        self.assertEqual({n for n, m in by_n.items() if not m["locked"]}, {1, 2, 6})
        for n in (0, 5, 7):
            m = by_n[n]
            self.assertEqual(set(m), {"n", "lvl", "title", "red", "mins", "lesson", "section", "lesson_num",
                                      "goal", "locked"})
        dump = json.dumps([by_n[n] for n in (0, 5, 7)], ensure_ascii=False)
        for secret in ("m05.jpg", "r07.jpg", "Шаг", "Своё", "Ошибка"):
            self.assertNotIn(secret, dump)
        self.assertEqual(by_n[0]["section"], "shooting")

    def test_shot_owner_gets_the_shot_mission(self):
        p = quest.payload(QUEST, full=False, owned={"shooting"})
        self.assertFalse(next(m for m in p["missions"] if m["n"] == 0)["locked"])

    def test_full_opens_everything_with_signed_images(self):
        p = quest.payload(QUEST, full=True, owned={"editing"})
        self.assertTrue(all(not m["locked"] for m in p["missions"]))
        m = p["missions"][1]
        self.assertTrue(m["steps"][0]["img"].startswith("/app/quest/img/m01.jpg?e="))
        self.assertEqual(m["steps"][0]["html"], "Шаг <b>1</b> <kbd>⌘</kbd>")
        self.assertEqual(m["lesson_t"], [38])

    def test_bad_image_name_is_dropped(self):
        q = {"levels": [], "missions": [mission(1, 1, steps=[{"html": "x", "img": "../bot.db"}])]}
        self.assertEqual(quest.payload(q, True, {"editing"})["missions"][0]["steps"][0]["img"], "")


class QuestWebTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "t.db")
        await db.init_db()
        qdir = Path(self.tmp.name) / "quest"
        (qdir / "img").mkdir(parents=True)
        (qdir / "quest.json").write_text(json.dumps(QUEST, ensure_ascii=False), encoding="utf-8")
        (qdir / "img" / "m05.jpg").write_bytes(b"jpg5")
        (qdir / "img" / "m01.jpg").write_bytes(b"jpg1")
        (qdir / "hook_card.png").write_bytes(b"png")
        app = web.Application()
        app["bot"] = mock.AsyncMock()
        course_handler.setup_web(app)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.patches = [mock.patch.object(quest, "QUEST_DIR", qdir),
                        mock.patch.object(quest.svc, "verify_init_data", lambda s: {"id": int(s)} if s else None),
                        mock.patch.object(svc, "is_open", lambda now=None: True)]
        for p in self.patches:
            p.start()
        quest._cache.update(mtime=None, data=None)

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        await self.client.close()
        db.DB_PATH = self.old_path
        self.tmp.cleanup()

    async def post(self, path, user, **body):
        r = await self.client.post(path, json={"initData": str(user) if user else ""} | body)
        return r.status, await r.json()

    async def test_needs_login(self):
        self.assertEqual((await self.post("/api/course/quest", None))[0], 401)

    async def test_buyer_gets_all_stranger_gets_demo(self):
        await db.grant_course_access(5, ["editing"], None)
        status, full = await self.post("/api/course/quest", 5)
        self.assertEqual(status, 200)
        self.assertTrue(full["full"])
        self.assertFalse(any(m["locked"] for m in full["missions"]))
        status, demo = await self.post("/api/course/quest", 9)
        self.assertFalse(demo["full"])
        self.assertTrue(demo["demo_sources"].startswith("https://disk.yandex.ru/"))
        self.assertNotIn("steps", next(m for m in demo["missions"] if m["n"] == 5))

    async def test_closed_before_start_is_demo(self):
        await db.grant_course_access(5, ["editing"], None)
        with mock.patch.object(svc, "is_open", lambda now=None: False):
            _, p = await self.post("/api/course/quest", 5)
        self.assertFalse(p["full"])

    async def test_images_need_a_valid_signature(self):
        await db.grant_course_access(5, ["editing"], None)
        _, full = await self.post("/api/course/quest", 5)
        url = next(m for m in full["missions"] if m["n"] == 5)["steps"][0]["img"]
        r = await self.client.get(url)
        self.assertEqual((r.status, await r.read()), (200, b"jpg5"))
        # подпись от m01 не открывает m05
        url1 = next(m for m in full["missions"] if m["n"] == 1)["steps"][0]["img"]
        self.assertEqual((await self.client.get(url1.replace("m01.jpg", "m05.jpg"))).status, 403)
        self.assertEqual((await self.client.get("/app/quest/img/m05.jpg")).status, 403)
        old = int(time.time()) - 10
        self.assertEqual((await self.client.get(
            f"/app/quest/img/m05.jpg?e={old}&s={quest.sign('m05.jpg', old)}")).status, 403)

    async def test_public_files(self):
        r = await self.client.get("/app/quest/pub/hook_card.png")
        self.assertEqual((r.status, await r.read()), (200, b"png"))
        self.assertEqual((await self.client.get("/app/quest/pub/quest.json")).status, 404)
        self.assertEqual((await self.client.get("/app/quest/pub/../quest.json")).status, 404)

    async def test_events_and_funnel(self):
        self.assertEqual((await self.post("/api/course/quest/event", 9, kind="hack"))[0], 400)
        for kind in ("demo_open", "demo_open", "hook_done", "hook_share"):
            self.assertEqual((await self.post("/api/course/quest/event", 9, kind=kind))[0], 200)
        await self.post("/api/course/quest/event", 10, kind="demo_open")
        await db.grant_course_access(9, ["editing"], None)
        f = await db.quest_funnel()
        self.assertEqual((f["demo_open"], f["hook_done"], f["hook_share"], f["bought"]), (2, 1, 1, 1))


class AppButtonTest(unittest.TestCase):
    def test_open_quest_link(self):
        with mock.patch.object(course_handler.config, "MINIAPP_URL", "https://app.example/app/"):
            self.assertEqual(course_handler.app_button("x").web_app.url, "https://app.example/app/")
            self.assertEqual(course_handler.app_button("x", open_="quest").web_app.url,
                             "https://app.example/app/?open=quest")


if __name__ == "__main__":
    unittest.main()
