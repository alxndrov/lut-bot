"""Квест «Собери свой ролик» — вкладка «Практика» в мини-приложении курса.

Миссии к урокам Cut (и одна к Shot): ученик по шагам собирает свой ролик.
Данные — quest.json и скрины img/ от Миши. В репозиторий их НЕ кладём
(он публичный, а это платный материал): они лежат на сервере в QUEST_DIR
(по умолчанию data/quest/ рядом с ботом, папка в .gitignore).

Доступ проверяем здесь, а не в приложении:
• купил монтаж (и уроки открыты) — все миссии;
• иначе демо: миссии DEMO_OPEN (уровень «Отбор» и «Хук на 3 секунды»), у
  остальных — только название, цель и замок, без шагов и картинок; плюс
  миссия к уроку Shot, если куплена съёмка.
Картинки — по подписанным ссылкам: подпись выдаём только к картинкам открытых
миссий, поэтому в демо закрытые скрины не скачать, даже зная имя файла.

Прогресс (какие миссии готовы) хранит само приложение в Telegram CloudStorage.
Сюда приходят только события воронки демки — quest_events.
"""
import hashlib
import hmac
import html
import json
import logging
import os
import re
import time
from pathlib import Path

from aiohttp import web

import config
import database as db
from services import course as svc

logger = logging.getLogger(__name__)

QUEST_DIR = Path(os.getenv("QUEST_DIR") or Path(__file__).resolve().parent.parent / "data" / "quest")
COURSE_SLUG = {"cut": "editing", "shot": "shooting"}
# Открыты в демо: весь уровень 1 «Отбор» и миссия 6 «Хук на 3 секунды»
DEMO_LEVELS = {1}
DEMO_MISSIONS = {6}
# Файлы, которые отдаём всем без подписи: карточки для сторис
PUBLIC_FILES = {
    "hook_card.png": "image/png",
    "final_card.png": "image/png",
}
# Бесплатные исходники для демки (15 клипов RNDM FEST + RISER и CLICK, 165 МБ) — на Яндекс Диске
DEMO_SOURCES_URL = os.getenv("QUEST_SOURCES_URL", "https://disk.yandex.ru/d/5D217GnP3CxygA")
EVENTS = {"demo_open", "hook_done", "hook_share", "buy_click", "quest_done", "final_share"}
_IMG_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,80}\.(jpg|jpeg|png|webp)$")
_KEY = hashlib.sha256(b"quest-img:" + config.BOT_TOKEN.encode()).digest()
_WEEK = 7 * 24 * 3600

_cache: dict = {"mtime": None, "data": None}


def load() -> dict | None:
    """quest.json с диска; перечитываем, только если файл поменялся."""
    path = QUEST_DIR / "quest.json"
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    if _cache["mtime"] != mtime:
        try:
            _cache["data"] = json.loads(path.read_text(encoding="utf-8"))
            _cache["mtime"] = mtime
        except Exception as e:
            logger.error(f"quest.json не читается: {e}")
            return _cache["data"]
    return _cache["data"]


_ALLOWED = re.compile(r"&lt;(/?)(b|kbd)&gt;")


def clean(text) -> str:
    """Текст миссии → безопасный HTML: всё экранируем, обратно пускаем только <b> и <kbd>."""
    if text is None:
        return ""
    return _ALLOWED.sub(r"<\1\2>", html.escape(html.unescape(str(text)), quote=False))


def _exp(now: float) -> int:
    # Срок подписи — конец следующей недели: ссылки на неделю одинаковые
    # (картинки кэшируются), а утёкшая ссылка живёт не дольше двух недель
    return (int(now) // _WEEK + 2) * _WEEK


def sign(name: str, exp: int) -> str:
    return hmac.new(_KEY, f"{name}:{exp}".encode(), hashlib.sha256).hexdigest()[:24]


def img_url(name: str, now: float | None = None) -> str:
    exp = _exp(time.time() if now is None else now)
    return f"/app/quest/img/{name}?e={exp}&s={sign(name, exp)}"


def mission_open(m: dict, full: bool, owned: set[str]) -> bool:
    if full:
        return True
    if m.get("course") == "shot":
        return "shooting" in owned
    return m.get("lvl") in DEMO_LEVELS or m.get("n") in DEMO_MISSIONS


def _mission(m: dict, is_open: bool, now: float) -> dict:
    out = {
        "n": m["n"], "lvl": m["lvl"], "title": clean(m.get("title")), "red": clean(m.get("red")),
        "mins": m.get("mins"), "lesson": clean(m.get("lesson")),
        "section": COURSE_SLUG.get(m.get("course"), "editing"), "lesson_num": m.get("lesson_num"),
        "goal": clean(m.get("goal")), "locked": not is_open,
    }
    if not is_open:
        return out
    steps = []
    for s in m.get("steps") or []:
        img = s.get("img")
        steps.append({"html": clean(s.get("html")),
                      "img": img_url(img, now) if img and _IMG_NAME.match(img) else ""})
    out.update({
        "lesson_t": [int(t) for t in m.get("lesson_t") or []],
        "steps": steps,
        "layers": [[clean(a), clean(b)] for a, b in m.get("layers") or []],
        # Схема дорожек — под шагом 1, у «Текста за человеком» (миссия 8) — под шагом 2
        "layers_at": 2 if m["n"] == 8 else 1,
        "result": img_url(m["result"], now) if m.get("result") and _IMG_NAME.match(m["result"]) else "",
        "ok": [clean(x) for x in m.get("ok") or []],
        "bad": [clean(x) for x in m.get("bad") or []],
        "own": clean(m.get("own")),
        "bonus": clean(m.get("bonus")),
        "copy": [str(x) for x in m.get("copy") or []],
        "optional": bool(m.get("optional")),
    })
    return out


def payload(q: dict, full: bool, owned: set[str], now: float | None = None) -> dict:
    now = time.time() if now is None else now
    missions = [_mission(m, mission_open(m, full, owned), now) for m in q.get("missions") or []]
    return {
        "title": clean(q.get("title")),
        "sources": clean(q.get("sources")),
        "full": full,
        "levels": [{"n": l["n"], "title": clean(l.get("title")), "lesson": clean(l.get("lesson"))}
                   for l in q.get("levels") or []],
        "missions": missions,
        "demo_sources": DEMO_SOURCES_URL,
        "hook_card": "/app/quest/pub/hook_card.png",
        "final_card": "/app/quest/pub/final_card.png",
    }


async def _user(request: web.Request) -> tuple[dict | None, dict]:
    try:
        body = await request.json()
    except Exception:
        return None, {}
    if not isinstance(body, dict):
        return None, {}
    return svc.verify_init_data(str(body.get("initData") or "")), body


async def api_quest(request: web.Request) -> web.Response:
    user, body = await _user(request)
    if not user:
        return web.json_response({"error": "unauthorized"}, status=401)
    q = load()
    if not q:
        return web.json_response({"error": "Квест скоро появится."}, status=404)
    admin = user["id"] in config.ADMIN_IDS
    is_open = svc.is_open() or (admin and bool(body.get("preview_open")))
    owned = await db.get_user_course_sections(user["id"]) if is_open else set()
    return web.json_response(payload(q, "editing" in owned, owned))


async def api_event(request: web.Request) -> web.Response:
    user, body = await _user(request)
    if not user:
        return web.json_response({"error": "unauthorized"}, status=401)
    kind = str(body.get("kind") or "")
    if kind not in EVENTS:
        return web.json_response({"error": "bad kind"}, status=400)
    await db.record_quest_event(user["id"], kind)
    logger.info(f"quest: {user['id']} {kind}")
    return web.json_response({"ok": True})


def _file_response(path: Path, ctype: str, cache: str) -> web.StreamResponse:
    # С диска потоком (sendfile), а не read_bytes целиком
    return web.FileResponse(path, headers={"Content-Type": ctype, "Cache-Control": cache})


async def quest_img(request: web.Request) -> web.StreamResponse:
    name = request.match_info["name"]
    try:
        exp = int(request.query.get("e", ""))
    except ValueError:
        raise web.HTTPForbidden()
    if (not _IMG_NAME.match(name) or exp < time.time()
            or not hmac.compare_digest(request.query.get("s", ""), sign(name, exp))):
        raise web.HTTPForbidden()
    path = QUEST_DIR / "img" / name
    if not path.is_file():
        raise web.HTTPNotFound()
    ctype = "image/png" if name.endswith(".png") else "image/webp" if name.endswith(".webp") else "image/jpeg"
    return _file_response(path, ctype, "private, max-age=604800")


async def quest_pub(request: web.Request) -> web.StreamResponse:
    name = request.match_info["name"]
    ctype = PUBLIC_FILES.get(name)
    path = QUEST_DIR / name
    if not ctype or not path.is_file():
        raise web.HTTPNotFound()
    return _file_response(path, ctype, "public, max-age=86400")


def setup_web(app: web.Application):
    app.router.add_post("/api/course/quest", api_quest)
    app.router.add_post("/api/course/quest/event", api_event)
    app.router.add_get("/app/quest/img/{name}", quest_img)
    app.router.add_get("/app/quest/pub/{name}", quest_pub)
