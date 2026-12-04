"""Сборка медиа для Instagram по заданиям из jobs/*.json.

Типы заданий:
  post_image  — фото, обрезанное до 4:5 (1080x1350)
  story_image — фото для сторис 1080x1920 с размытым фоном и подписью автора
  reel        — вертикальное видео 1080x1920: слайды с медленным приближением,
                озвучка (edge-tts) и субтитры

Готовый файл кладётся в поле "out". Уже собранные файлы пропускаются.
"""
import asyncio, glob, io, json, os, re, subprocess, sys, tempfile, textwrap

import requests
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

UA = {"User-Agent": "smm-media-builder/1.0 (https://github.com/vorobevartem347-dotcom/smm-media)"}
FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
FONT_REG = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


def wm_thumb(url, width=1920):
    """Оригинал с Wikimedia → кэшированная миниатюра (так просит политика Wikimedia)."""
    m = re.match(r"https://upload\.wikimedia\.org/wikipedia/commons/([0-9a-f])/([0-9a-f]{2})/([^/?]+)$", url)
    if not m:
        return url
    a, ab, name = m.groups()
    return f"https://upload.wikimedia.org/wikipedia/commons/thumb/{a}/{ab}/{name}/{width}px-{name}"


def fetch(url):
    import time
    last = None
    for candidate in (wm_thumb(url), url):
        for attempt in range(5):
            time.sleep(2)
            r = requests.get(candidate, headers=UA, timeout=60)
            if r.status_code == 429:
                last = r
                time.sleep(15 * (attempt + 1))
                continue
            if r.ok:
                return ImageOps.exif_transpose(Image.open(io.BytesIO(r.content))).convert("RGB")
            last = r
            break
    last.raise_for_status()


def cover(img, w, h):
    return ImageOps.fit(img, (w, h), Image.LANCZOS, centering=(0.5, 0.5))


def framed(img, w, h, blur=40):
    """Фото целиком по центру, фон — размытая копия того же фото."""
    bg = cover(img, w, h).filter(ImageFilter.GaussianBlur(blur))
    bg = Image.blend(bg, Image.new("RGB", (w, h), "black"), 0.35)
    fg = img.copy()
    fg.thumbnail((w, h), Image.LANCZOS)
    bg.paste(fg, ((w - fg.width) // 2, (h - fg.height) // 2))
    return bg


def credit(img, text, size=24):
    if not text:
        return img
    d = ImageDraw.Draw(img)
    f = ImageFont.truetype(FONT_REG, size)
    tw = d.textlength(text, font=f)
    x, y = img.width - tw - 30, img.height - size - 40
    d.rounded_rectangle((x - 12, y - 8, x + tw + 12, y + size + 10), 10, fill=(0, 0, 0))
    d.text((x, y), text, font=f, fill=(235, 235, 235))
    return img


def build_post_image(job):
    img = fetch(job["src"])
    ratio = img.width / img.height
    out = cover(img, 1080, 1350) if ratio < 1.25 or job.get("crop") else framed(img, 1080, 1350)
    out.save(job["out"], quality=92)


def build_story_image(job):
    img = fetch(job["src"])
    out = credit(framed(img, 1080, 1920), job.get("credit", ""))
    out.save(job["out"], quality=92)


# ---------- reels ----------

def split_sentences(text):
    parts = re.split(r"(?<=[.!?…])\s+", text.strip())
    return [p for p in parts if p]


def caption_layer(w, h, text, title=None):
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    # затемнение снизу и сверху для читаемости
    for i in range(700):
        a = int(200 * (i / 700) ** 1.6)
        d.line((0, h - 700 + i, w, h - 700 + i), fill=(0, 0, 0, a))
    if title:
        for i in range(380):
            a = int(170 * (1 - i / 380) ** 1.6)
            d.line((0, i, w, i), fill=(0, 0, 0, a))
        ft = ImageFont.truetype(FONT_BOLD, 64)
        lines = textwrap.wrap(title, 24)
        y = 150
        for ln in lines:
            tw = d.textlength(ln, font=ft)
            d.text(((w - tw) / 2, y), ln, font=ft, fill="white", stroke_width=3, stroke_fill="black")
            y += 80
    f = ImageFont.truetype(FONT_BOLD, 52)
    lines = textwrap.wrap(text, 26)
    y = h - 330 - (len(lines) - 1) * 70 // 2
    for ln in lines:
        tw = d.textlength(ln, font=f)
        d.text(((w - tw) / 2, y), ln, font=f, fill="white", stroke_width=3, stroke_fill="black")
        y += 70
    return layer


async def tts(text, voice, path, rate):
    import edge_tts
    last = None
    for attempt in range(8):
        try:
            await edge_tts.Communicate(text, voice, rate=rate).save(path)
            if os.path.getsize(path) > 1000:
                return
        except Exception as e:  # noqa: BLE001 — сервис озвучки иногда обрывает соединение
            last = e
        await asyncio.sleep(10 + attempt * 10)
    raise last or RuntimeError("tts failed")


def duration(path):
    out = subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                   "-of", "default=nw=1:nk=1", path])
    return float(out)


def build_reel(job):
    W, H, FPS = 1080, 1920, 30
    tmp = tempfile.mkdtemp()
    sentences = split_sentences(job["narration"])
    slides = job["slides"]
    audio = os.path.join(tmp, "voice.mp3")
    asyncio.run(tts(job["narration"], job.get("voice", "ru-RU-DmitryNeural"), audio, job.get("rate", "+8%")))
    total = duration(audio) + 0.6
    # распределяем предложения по слайдам по порядку
    n = len(slides)
    groups = [[] for _ in range(n)]
    for i, s in enumerate(sentences):
        groups[min(i * n // len(sentences), n - 1)].append(s)
    chars = [max(1, sum(len(s) for s in g)) for g in groups]
    seg_paths = []
    for i, (slide, g) in enumerate(zip(slides, groups)):
        dur = total * chars[i] / sum(chars)
        base = framed(fetch(slide["src"]), W, H, blur=30) if slide.get("fit") else cover(fetch(slide["src"]), W, H)
        base = credit(base, slide.get("credit", ""), 22)
        frame = base.convert("RGBA")
        frame.alpha_composite(caption_layer(W, H, " ".join(g), job.get("title") if i == 0 else None))
        still = os.path.join(tmp, f"s{i}.png")
        frame.convert("RGB").save(still)
        seg = os.path.join(tmp, f"s{i}.mp4")
        frames = int(dur * FPS) + 1
        zoom = "min(zoom+0.0006,1.12)" if i % 2 == 0 else "if(eq(on,0),1.12,max(zoom-0.0006,1.0))"
        subprocess.check_call([
            "ffmpeg", "-y", "-loglevel", "error", "-loop", "1", "-i", still,
            "-vf", f"scale={W*2}:{H*2},zoompan=z='{zoom}':d={frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={W}x{H}:fps={FPS}",
            "-t", f"{dur:.3f}", "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", seg])
        seg_paths.append(seg)
    lst = os.path.join(tmp, "list.txt")
    with open(lst, "w") as fh:
        fh.writelines(f"file '{p}'\n" for p in seg_paths)
    video = os.path.join(tmp, "video.mp4")
    subprocess.check_call(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", lst,
                           "-c", "copy", video])
    subprocess.check_call(["ffmpeg", "-y", "-loglevel", "error", "-i", video, "-i", audio,
                           "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-shortest",
                           "-movflags", "+faststart", job["out"]])
    # обложка — первый кадр
    cover_path = job["out"].rsplit(".", 1)[0] + "_cover.jpg"
    Image.open(os.path.join(tmp, "s0.png")).convert("RGB").save(cover_path, quality=90)


BUILDERS = {"post_image": build_post_image, "story_image": build_story_image, "reel": build_reel}

if __name__ == "__main__":
    files = sys.argv[1:] or sorted(glob.glob("jobs/*.json"))
    failed = 0
    for f in files:
        for job in json.load(open(f, encoding="utf-8")):
            if os.path.exists(job["out"]):
                continue
            os.makedirs(os.path.dirname(job["out"]), exist_ok=True)
            try:
                BUILDERS[job["type"]](job)
                print("built", job["out"])
            except Exception as e:  # noqa: BLE001
                failed += 1
                print("FAILED", job["out"], repr(e))
    sys.exit(1 if failed else 0)
