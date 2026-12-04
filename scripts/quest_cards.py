"""Карточки 1080×1920 для сторис из квеста «Практика» (как в прототипе Миши).

Запуск: python scripts/quest_cards.py <шрифт DrukWideCyr-Bold.otf> <папка квеста>
Кладёт hook_card.png (финал демки) и final_card.png (квест пройден) в папку квеста.
"""
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

W, H, MAXW = 1080, 1920, 940
HOOK = [("CUT BY MALIMABI", 300, 36, "#7d7d7d"), ("МОЙ ХУК", 860, 130, "#f5f5f5"),
        ("СОБРАН", 1030, 150, "#e10600"), ("ПЕРВЫЕ 3 СЕКУНДЫ", 1230, 40, "#a8a8a8"),
        ("@BARYSHOVV", 1700, 48, "#f5f5f5")]
FINAL = [("СВОЙ РОЛИК", 820, 100, "#f5f5f5"), ("СОБРАН", 960, 130, "#e10600"),
         ("CUT BY MALIMABI", 1120, 38, "#7d7d7d"), ("MALIMABI.COM", 1780, 44, "#f5f5f5")]


def card(font_path: str, lines, bar: bool) -> Image.Image:
    im = Image.new("RGB", (W, H), "#0a0a0a")
    g = ImageDraw.Draw(im)
    for text, y, size, color in lines:
        f = ImageFont.truetype(font_path, size)
        while g.textlength(text, font=f) > MAXW and size > 10:   # как maxWidth у canvas
            size -= 2
            f = ImageFont.truetype(font_path, size)
        g.text((W / 2, y), text, font=f, fill=color, anchor="ms")
    if bar:
        g.rectangle([440, 1120, 640, 1128], fill="#e10600")
    return im


if __name__ == "__main__":
    font, out = sys.argv[1], Path(sys.argv[2])
    card(font, HOOK, True).save(out / "hook_card.png", optimize=True)
    card(font, FINAL, False).save(out / "final_card.png", optimize=True)
    print("ok", out)
