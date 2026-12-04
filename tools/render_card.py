"""Карточка истории в стиле @terrible_history: белый фон, текст с засечками, подпись внизу.
Использование: python3 render_card.py stories.json out_dir
"""
import json, sys, os
from PIL import Image, ImageDraw, ImageFont

W, H = 1080, 1350
MARGIN_X, MARGIN_TOP, FOOTER_H = 90, 110, 150
FONT_PATH = "/usr/share/fonts/truetype/liberation/LiberationSerif-Regular.ttf"
SIG_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def wrap(draw, text, font, width):
    words, lines, cur = text.split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if draw.textlength(t, font=font) <= width:
            cur = t
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def render(paragraphs, path):
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    area_h = H - MARGIN_TOP - FOOTER_H - 40
    # подбираем самый крупный кегль, при котором текст помещается
    for size in range(52, 26, -1):
        font = ImageFont.truetype(FONT_PATH, size)
        lh, gap = int(size * 1.5), int(size * 0.9)
        blocks = [wrap(d, p, font, W - 2 * MARGIN_X) for p in paragraphs]
        total = sum(len(b) * lh for b in blocks) + gap * (len(blocks) - 1)
        if total <= area_h:
            break
    y = MARGIN_TOP
    for b in blocks:
        for line in b:
            d.text((MARGIN_X, y), line, font=font, fill=(20, 20, 20))
            y += lh
        y += gap
    ly = H - FOOTER_H
    d.line((MARGIN_X, ly, W - MARGIN_X, ly), fill=(60, 60, 60), width=3)
    d.text((MARGIN_X, ly + 25), "@terrible_history", font=ImageFont.truetype(SIG_FONT, 22), fill=(20, 20, 20))
    img.save(path, quality=95)


if __name__ == "__main__":
    stories = json.load(open(sys.argv[1], encoding="utf-8"))
    os.makedirs(sys.argv[2], exist_ok=True)
    for s in stories:
        render(s["paragraphs"], os.path.join(sys.argv[2], s["id"] + ".jpg"))
        print("ok", s["id"])
