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


def chunk_phrases(sentence, max_chars=70):
    """Длинное предложение режем на фразы для субтитров (по запятым/тире, иначе по словам)."""
    parts, cur = [], ""
    for piece in re.split(r"(?<=[,;:])\s+|\s+(?=— )", sentence):
        if len(cur) + len(piece) + 1 <= max_chars or not cur:
            cur = (cur + " " + piece).strip()
        else:
            parts.append(cur)
            cur = piece
    if cur:
        parts.append(cur)
    out = []
    for p in parts:
        out.extend(textwrap.wrap(p, max_chars) if len(p) > max_chars * 1.3 else [p])
    return out


def shade_layer(w, h, title=None):
    """Статичный слой: затемнения сверху/снизу и заголовок (на первом слайде)."""
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    for i in range(900):
        a = int(190 * (i / 900) ** 1.5)
        d.line((0, h - 900 + i, w, h - 900 + i), fill=(0, 0, 0, a))
    if title:
        for i in range(520):
            a = int(180 * (1 - i / 520) ** 1.5)
            d.line((0, i, w, i), fill=(0, 0, 0, a))
        ft = ImageFont.truetype(FONT_BOLD, 64)
        y = 230
        for ln in textwrap.wrap(title, 24):
            tw = d.textlength(ln, font=ft)
            d.text(((w - tw) / 2, y), ln, font=ft, fill="white", stroke_width=3, stroke_fill="black")
            y += 82
    return layer


def subtitle_layer(w, h, text):
    """Субтитр в безопасной зоне Reels: выше нижних ~420px интерфейса Instagram."""
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    f = ImageFont.truetype(FONT_BOLD, 56)
    lines = textwrap.wrap(text, 24)
    lh = 74
    y = h - 480 - len(lines) * lh
    for ln in lines:
        tw = d.textlength(ln, font=f)
        d.text(((w - tw) / 2, y), ln, font=f, fill="white", stroke_width=4, stroke_fill="black")
        y += lh
    return layer


PIPER_VOICE = "ru_RU-dmitri-medium"
PIPER_URL = "https://huggingface.co/rhasspy/piper-voices/resolve/main/ru/ru_RU/dmitri/medium/"


def piper_tts(text, path):
    """Запасная офлайн-озвучка Piper (русский голос Дмитрий)."""
    model = f"/tmp/{PIPER_VOICE}.onnx"
    for ext in (".onnx", ".onnx.json"):
        if not os.path.exists(model.replace(".onnx", ext)):
            r = requests.get(PIPER_URL + PIPER_VOICE + ext, timeout=120)
            r.raise_for_status()
            open(model.replace(".onnx", ext), "wb").write(r.content)
    wav = path + ".wav"
    subprocess.run(["piper", "--model", model, "--output_file", wav, "--length_scale", "0.95"],
                   input=text.encode("utf-8"), check=True)
    subprocess.check_call(["ffmpeg", "-y", "-loglevel", "error", "-i", wav, "-b:a", "160k", path])


async def tts(text, voice, path, rate):
    """Озвучка только голосом edge-tts (по умолчанию «Светлана»). Без подмены голоса:
    если сервис недоступен, задание падает и пересобирается следующим запуском."""
    import edge_tts
    last = None
    for attempt in range(6):
        try:
            await edge_tts.Communicate(text, voice, rate=rate).save(path)
            if os.path.getsize(path) > 1000:
                return
        except Exception as e:  # noqa: BLE001
            last = e
            print("edge-tts:", repr(e)[:120])
        await asyncio.sleep(15 + attempt * 15)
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
    asyncio.run(tts(job["narration"], job.get("voice", "ru-RU-SvetlanaNeural"), audio, job.get("rate", "+8%")))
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
        still = os.path.join(tmp, f"s{i}.png")
        base.save(still)
        # статичный слой: затемнение, заголовок, подпись автора фото
        static = shade_layer(W, H, job.get("title") if i == 0 else None)
        if slide.get("credit"):
            d = ImageDraw.Draw(static)
            fc = ImageFont.truetype(FONT_REG, 22)
            tw = d.textlength(slide["credit"], font=fc)
            d.text((W - tw - 36, H - 440), slide["credit"], font=fc, fill=(220, 220, 220), stroke_width=2, stroke_fill="black")
        static_path = os.path.join(tmp, f"o{i}.png")
        static.save(static_path)
        # субтитры: короткие фразы по очереди, время по длине фразы
        phrases = [p for s in g for p in chunk_phrases(s)] or [""]
        weights = [max(1, len(p)) for p in phrases]
        inputs, filters, t0 = [], [], 0.0
        prev = "[v0]"
        for k, (p, wgt) in enumerate(zip(phrases, weights)):
            t1 = t0 + dur * wgt / sum(weights)
            sp = os.path.join(tmp, f"t{i}_{k}.png")
            subtitle_layer(W, H, p).save(sp)
            inputs += ["-i", sp]
            nxt = f"[v{k+1}]"
            filters.append(f"{prev}[{k+2}:v]overlay=0:0:enable='between(t,{t0:.3f},{t1:.3f})'{nxt}")
            prev, t0 = nxt, t1
        frames = int(dur * FPS) + 1
        zoom = "min(zoom+0.0006,1.12)" if i % 2 == 0 else "if(eq(on,0),1.12,max(zoom-0.0006,1.0))"
        fc_graph = (f"[0:v]scale={W*2}:{H*2},zoompan=z='{zoom}':d={frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={W}x{H}:fps={FPS}[z];"
                    f"[z][1:v]overlay=0:0[v0];" + ";".join(filters))
        seg = os.path.join(tmp, f"s{i}.mp4")
        subprocess.check_call([
            "ffmpeg", "-y", "-loglevel", "error", "-loop", "1", "-i", still, "-i", static_path, *inputs,
            "-filter_complex", fc_graph, "-map", prev,
            "-t", f"{dur:.3f}", "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-r", str(FPS), seg])
        if i == 0:
            first = Image.open(still).convert("RGBA")
            first.alpha_composite(static)
            first.convert("RGB").save(os.path.join(tmp, "cover.jpg"), quality=90)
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
    Image.open(os.path.join(tmp, "cover.jpg")).save(cover_path, quality=90)


def commit_now(path):
    """В GitHub Actions сразу публикуем каждый готовый файл, чтобы он был доступен до конца сборки."""
    if not os.environ.get("GITHUB_ACTIONS"):
        return
    cover = path.rsplit(".", 1)[0] + "_cover.jpg"
    files = [path] + ([cover] if os.path.exists(cover) else [])
    subprocess.run(["git", "add", *files], check=False)
    subprocess.run(["git", "-c", "user.name=smm-media-bot", "-c", "user.email=actions@github.com",
                    "commit", "-q", "-m", "Собрано: " + os.path.basename(path)], check=False)
    for _ in range(5):
        if subprocess.run(["git", "pull", "-q", "--rebase"]).returncode == 0 and \
           subprocess.run(["git", "push", "-q"]).returncode == 0:
            return
        import time; time.sleep(5)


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
                commit_now(job["out"])
            except Exception as e:  # noqa: BLE001
                failed += 1
                print("FAILED", job["out"], repr(e))
    sys.exit(1 if failed else 0)
