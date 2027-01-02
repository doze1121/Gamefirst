"""Короткие вертикальные ролики (YouTube Shorts / TikTok) из игровых новостей.

Запускается после основного бота. В заданное время (по Москве) выбирает самую
интересную свежую новость, пишет сценарий, озвучивает мужским голосом, собирает
видео 1080x1920 и присылает его владельцу в Telegram вместе с текстами для загрузки.
"""
import asyncio
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from io import BytesIO

import feedparser
import requests
from PIL import Image, ImageDraw, ImageFilter, ImageFont

import bot  # берём источники, поиск картинок и ИИ из основного бота

# ====== НАСТРОЙКИ ======
VIDEO_TIMES = os.getenv("VIDEO_TIMES", "12:00,19:00")  # когда делать ролики, по Москве
VOICE = os.getenv("VIDEO_VOICE", "ru-RU-DmitryNeural")  # мужской голос
VOICE_RATE = os.getenv("VIDEO_VOICE_RATE", "+8%")       # скорость речи
CHANNEL_NAME = os.getenv("VIDEO_CHANNEL_NAME", "Первый игровой")
FORCE = os.getenv("VIDEO_FORCE", "").lower() in ("1", "true", "yes")
OWNER_ID = os.getenv("TELEGRAM_OWNER_ID", "")
STATE_FILE = "video_state.json"
LOGO_FILE = "logo.png"  # необязательно: загрузите логотип канала в репозиторий

MSK = timezone(timedelta(hours=3))
W, H, FPS = 1080, 1920, 30
IMG_W, IMG_H, IMG_Y = 1000, 760, 235
SUB_Y, SUB_H = 1280, 260

BG = (24, 25, 64)
ACCENT = (46, 211, 198)
WHITE = (255, 255, 255)


# ====== СОСТОЯНИЕ ======
def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            s = json.load(f)
    else:
        s = {}
    s.setdefault("done", [])
    s.setdefault("used", [])
    return s


def save_state(s):
    s["done"] = s["done"][-60:]
    s["used"] = s["used"][-300:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=1)


def due_slot(state, now):
    """Возвращает метку слота, если пора делать ролик (в течение 3 часов после времени слота)."""
    local = now.astimezone(MSK)
    for t in [x.strip() for x in VIDEO_TIMES.split(",") if x.strip()]:
        h, m = map(int, t.split(":"))
        start = local.replace(hour=h, minute=m, second=0, microsecond=0)
        label = start.strftime("%Y-%m-%d %H:%M")
        if start <= local < start + timedelta(hours=3) and label not in state["done"]:
            return label
    return None


# ====== ШРИФТЫ ======
def find_font(bold=True):
    names = ["DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"]
    for d in ("/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/dejavu", "/usr/share/fonts/TTF"):
        for n in names:
            p = os.path.join(d, n)
            if os.path.exists(p):
                return p
    try:
        q = "DejaVu Sans:bold" if bold else "DejaVu Sans"
        p = subprocess.run(["fc-match", q, "-f", "%{file}"], capture_output=True, text=True).stdout.strip()
        if p and os.path.exists(p):
            return p
    except Exception:
        pass
    subprocess.run(["sudo", "apt-get", "install", "-y", "-q", "fonts-dejavu-core"], check=False)
    return f"/usr/share/fonts/truetype/dejavu/{names[0]}"


FONT_BOLD = None
FONT_REG = None


def font(size, bold=True):
    return ImageFont.truetype(FONT_BOLD if bold else FONT_REG, size)


def wrap(draw, text, fnt, max_w):
    words, lines, cur = text.split(), [], ""
    for w in words:
        test = f"{cur} {w}".strip()
        if draw.textlength(test, font=fnt) <= max_w:
            cur = test
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def fit_text(draw, text, max_w, max_lines, start, minimum):
    size = start
    while size > minimum:
        lines = wrap(draw, text, font(size), max_w)
        if len(lines) <= max_lines:
            return font(size), lines
        size -= 4
    fnt = font(minimum)
    lines = wrap(draw, text, fnt, max_w)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1].rstrip(".,") + "…"
    return fnt, lines


# ====== КАРТИНКИ ======
def cover(img, w, h):
    r = max(w / img.width, h / img.height)
    img = img.resize((max(w, int(img.width * r + 0.5)), max(h, int(img.height * r + 0.5))), Image.LANCZOS)
    x, y = (img.width - w) // 2, (img.height - h) // 2
    return img.crop((x, y, x + w, y + h))


def load_image(url):
    if not url:
        return None
    try:
        r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        img = Image.open(BytesIO(r.content)).convert("RGB")
        return img if img.width >= 300 else None
    except Exception as ex:
        print("Не удалось скачать картинку:", ex)
        return None


def placeholder():
    img = Image.new("RGB", (1600, 900), BG)
    d = ImageDraw.Draw(img)
    for i in range(0, 1600, 80):
        d.rectangle((i, 0, i + 40, 900), fill=(30, 32, 80))
    if os.path.exists(LOGO_FILE):
        logo = Image.open(LOGO_FILE).convert("RGBA").resize((600, 600))
        img.paste(logo, (500, 150), logo)
    return img


def rounded_mask(size, radius):
    m = Image.new("L", size, 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius, fill=255)
    return m


def make_background(img, title, channel_handle, path):
    """Статичный фон: размытая картинка, шапка, заголовок, подвал."""
    bg = cover(img, W, H).filter(ImageFilter.GaussianBlur(40))
    bg = Image.blend(bg, Image.new("RGB", (W, H), BG), 0.72)
    d = ImageDraw.Draw(bg)

    # шапка: логотип + плашка с названием
    x = 40
    if os.path.exists(LOGO_FILE):
        logo = Image.open(LOGO_FILE).convert("RGBA").resize((110, 110))
        bg.paste(logo, (40, 100), rounded_mask((110, 110), 55))
        x = 170
    f = font(46)
    label = CHANNEL_NAME.upper()
    tw = d.textlength(label, font=f)
    d.rounded_rectangle((x, 118, x + tw + 56, 192), 37, fill=ACCENT)
    d.text((x + 28, 155), label, font=f, fill=BG, anchor="lm")
    date = datetime.now(MSK).strftime("%d.%m.%Y")
    d.text((W - 40, 155), date, font=font(36, False), fill=(200, 205, 255), anchor="rm")

    # рамка под картинку новости
    d.rounded_rectangle((IMG_X - 6, IMG_Y - 6, IMG_X + IMG_W + 5, IMG_Y + IMG_H + 5), 28, fill=ACCENT)

    # заголовок
    fnt, lines = fit_text(d, title, 980, 2, 66, 46)
    y = IMG_Y + IMG_H + 50
    lh = int(fnt.size * 1.18)
    for line in lines:
        d.text((W // 2, y), line, font=fnt, fill=WHITE, anchor="mt")
        y += lh

    # подвал с призывом
    d.text((W // 2, 1570), "Больше новостей — в Telegram", font=font(40, False), fill=(210, 214, 255), anchor="mm")
    d.text((W // 2, 1630), channel_handle or CHANNEL_NAME, font=font(54), fill=ACCENT, anchor="mm")
    bg.save(path)


def make_foreground(img, path):
    """Картинка новости в 2x размере, чтобы плавное приближение было чётким."""
    fg = cover(img, IMG_W * 2, IMG_H * 2)
    fg.save(path)


def make_sub(text, path, active=-1):
    """Фиксированная подложка и размер; меняется только цвет слова."""
    im = Image.new("RGBA", (W, SUB_H), (0, 0, 0, 0))
    if text:
        d = ImageDraw.Draw(im)
        fnt = font(58)
        lines, line = [], ""
        for word in text.split():
            test = (line + " " + word).strip()
            if line and d.textlength(test, font=fnt) > 880:
                lines.append(line)
                line = word
            else:
                line = test
        if line:
            lines.append(line)
        d.rounded_rectangle((65, 20, W-65, 220), 26, fill=(10, 10, 30, 205))
        idx = 0
        for i, line in enumerate(lines):
            x = 100
            for word in line.split():
                d.text((x, 95 + i*70), word, font=fnt,
                       fill=ACCENT if idx == active else WHITE, anchor="ls",
                       stroke_width=2, stroke_fill=(0, 0, 0))
                x += d.textlength(word + " ", font=fnt)
                idx += 1
    im.save(path)


IMG_X = (W - IMG_W) // 2


# ====== НОВОСТЬ И СЦЕНАРИЙ ======
def gather(state, now):
    used = set(state["used"])
    cutoff = now - timedelta(hours=18)
    items = []
    for name, url in bot.FEEDS:
        try:
            feed = feedparser.parse(url)
        except Exception as ex:
            print("Feed error", name, ex)
            continue
        for e in feed.entries[:20]:
            link = e.get("link", "")
            eid = e.get("id") or link
            if not eid or eid in used or bot.is_video(link):
                continue
            if bot.entry_time(e) < cutoff:
                continue
            items.append({"id": eid, "source": name, "entry": e, "link": link,
                          "title": bot.clean(e.get("title")), "text": bot.clean(e.get("summary") or "")[:300]})
    items.sort(key=lambda i: bot.entry_time(i["entry"]), reverse=True)
    return items[:25]


def sentences(text):
    parts = re.split(r"(?<=[.!?…])\s+", text.strip())
    return [p.strip() for p in parts if p.strip()]


async def tts_one(text, path):
    import edge_tts

    await edge_tts.Communicate(text, VOICE, rate=VOICE_RATE).save(path)


def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"Команда не выполнилась: {' '.join(cmd[:3])}...\n{r.stderr[-800:]}")
    return r


def duration(path):
    r = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", path])
    return float(r.stdout.strip())


def synthesize(script, work):
    """Озвучивает по предложениям, чтобы точно знать, когда показывать субтитры."""
    parts, wavs = [], []
    for i, s in enumerate(sentences(script)):
        mp3 = os.path.join(work, f"s{i}.mp3")
        wav = os.path.join(work, f"s{i}.wav")
        for attempt in range(3):
            try:
                asyncio.run(tts_one(s, mp3))
                break
            except Exception as ex:
                if attempt == 2:
                    raise RuntimeError(f"Озвучка не удалась: {ex}")
        run(["ffmpeg", "-y", "-v", "error", "-i", mp3, "-af", "apad=pad_dur=0.18", "-ar", "44100", "-ac", "1", wav])
        parts.append((s, duration(wav)))
        wavs.append(wav)
    lst = os.path.join(work, "audio.txt")
    with open(lst, "w") as f:
        f.writelines(f"file '{os.path.abspath(w)}'\n" for w in wavs)
    audio = os.path.join(work, "audio.wav")
    run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", audio])
    return audio, parts


def chunks_for(sentence, max_chars=46):
    # Проверяем реальную ширину текста, а не только число символов.
    d = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    fnt = font(58)
    def fits(words):
        rows, line = 1, ""
        for word in words:
            test = (line + " " + word).strip()
            if line and d.textlength(test, font=fnt) > 880:
                rows += 1
                line = word
            else:
                line = test
        return rows <= 2
    out, cur = [], []
    for word in sentence.split():
        if cur and (len(cur) >= 5 or len(" ".join(cur + [word])) > max_chars
                    or not fits(cur + [word])):
            out.append(" ".join(cur))
            cur = []
        cur.append(word)
    if cur:
        out.append(" ".join(cur))
    return out


def build_subs(parts, work):
    blank = os.path.abspath(os.path.join(work, "sub_blank.png"))
    make_sub("", blank)
    lines, n = [], 0
    for sentence, dur in parts:
        speech = max(dur - 0.18, dur * 0.5)
        pieces = chunks_for(sentence)
        total = sum(max(2, len(w)) for p in pieces for w in p.split()) or 1
        for p in pieces:
            for j, word in enumerate(p.split()):
                png = os.path.join(work, f"sub{n}.png")
                make_sub(p, png, j)
                lines.append(f"file '{os.path.abspath(png)}'\nduration {speech * max(2, len(word)) / total:.3f}\n")
                n += 1
        lines.append(f"file '{blank}'\nduration {dur - speech:.3f}\n")
    lines.append(f"file '{blank}'\nduration 1.0\nfile '{blank}'\n")
    lst = os.path.join(work, "subs.txt")
    with open(lst, "w") as f:
        f.writelines(lines)
    return lst


async def tts_one(text, path, rate):
    import edge_tts

    kwargs = {"rate": rate} if rate else {}
    await edge_tts.Communicate(text, VOICE, **kwargs).save(path)


def edge_say(text, path):
    """Озвучка Microsoft (лучшее качество). Пробует со скоростью и без неё."""
    import time

    last = None
    for rate in (VOICE_RATE, None, None):
        try:
            asyncio.run(tts_one(text, path, rate))
            if os.path.exists(path) and os.path.getsize(path) > 1000:
                return
        except Exception as ex:
            last = ex
        time.sleep(2)
    raise RuntimeError(f"edge-tts: {last}")


PIPER_VOICE = os.getenv("PIPER_VOICE", "ru_RU-denis-medium")  # мужской голос, запасной
_piper = None


def piper_say(text, path):
    """Запасная озвучка Piper: работает без интернета после загрузки голоса."""
    global _piper
    import wave

    if _piper is None:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "piper-tts"], check=True)
        from piper import PiperVoice

        lang, name, quality = PIPER_VOICE.split("-")
        base = (f"https://huggingface.co/rhasspy/piper-voices/resolve/main/"
                f"{lang.split('_')[0]}/{lang}/{name}/{quality}/{PIPER_VOICE}")
        os.makedirs("piper_voice", exist_ok=True)
        model = os.path.join("piper_voice", PIPER_VOICE + ".onnx")
        for suffix in (".onnx", ".onnx.json"):
            dst = model if suffix == ".onnx" else model + ".json"
            if not os.path.exists(dst):
                r = requests.get(base + suffix, timeout=120)
                r.raise_for_status()
                with open(dst, "wb") as f:
                    f.write(r.content)
        _piper = PiperVoice.load(model)
    with wave.open(path, "wb") as wf:
        if hasattr(_piper, "synthesize_wav"):  # новые версии piper
            _piper.synthesize_wav(text, wf)
        else:  # старые версии
            _piper.synthesize(text, wf)


def speak_all(script, work, engine):
    parts, wavs = [], []
    for i, s in enumerate(sentences(script)):
        raw = os.path.join(work, f"s{i}.{'mp3' if engine == 'edge' else 'raw.wav'}")
        wav = os.path.join(work, f"s{i}.wav")
        clean_s = s.replace("«", "").replace("»", "").replace("—", ",")
        (edge_say if engine == "edge" else piper_say)(clean_s, raw)
        run(["ffmpeg", "-y", "-v", "error", "-i", raw, "-af", "apad=pad_dur=0.18", "-ar", "44100", "-ac", "1", wav])
        parts.append((s, duration(wav)))
        wavs.append(wav)
    return parts, wavs


def synthesize(script, work):
    """Озвучивает по предложениям, чтобы точно знать, когда показывать субтитры."""
    try:
        parts, wavs = speak_all(script, work, "edge")
    except Exception as ex:
        print("Голос Microsoft не сработал, включаю запасной голос Piper:", ex)
        try:
            parts, wavs = speak_all(script, work, "piper")
        except Exception as ex2:
            raise RuntimeError(f"Озвучка не удалась. Microsoft: {ex}. Piper: {ex2}")
    lst = os.path.join(work, "audio.txt")
    with open(lst, "w") as f:
        f.writelines(f"file '{os.path.abspath(w)}'\n" for w in wavs)
    audio = os.path.join(work, "audio.wav")
    run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", audio])
    return audio, parts

GEMINI_VOICE = os.getenv("GEMINI_VOICE", "Charon")  # мужские голоса: Charon, Fenrir, Orus, Puck
_gemini_tts = None


def gemini_tts_model():
    """Находит модель Gemini, которая умеет озвучивать текст."""
    global _gemini_tts
    if _gemini_tts:
        return _gemini_tts
    if os.getenv("GEMINI_TTS_MODEL"):
        _gemini_tts = os.environ["GEMINI_TTS_MODEL"]
        return _gemini_tts
    r = requests.get("https://generativelanguage.googleapis.com/v1beta/models?pageSize=200",
                     headers={"x-goog-api-key": bot.GEMINI_KEY}, timeout=30)
    r.raise_for_status()
    names = [m["name"].replace("models/", "") for m in r.json().get("models", [])
             if "tts" in m["name"] and "generateContent" in m.get("supportedGenerationMethods", [])]
    print("Модели озвучки Gemini:", ", ".join(names) or "нет")
    if not names:
        raise RuntimeError("для вашего ключа нет моделей озвучки Gemini")
    flash = [n for n in names if "flash" in n] or names
    _gemini_tts = sorted(flash)[-1]
    print("Голос Gemini через модель:", _gemini_tts)
    return _gemini_tts


def gemini_say(text, path):
    """Озвучка Gemini: живой голос, весь текст одним запросом (бережёт лимиты)."""
    import base64
    import wave

    prompt = text  # только сам текст: иначе модель иногда зачитывает и инструкцию
    r = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{gemini_tts_model()}:generateContent",
        headers={"x-goog-api-key": bot.GEMINI_KEY},
        json={
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": GEMINI_VOICE}}},
            },
        },
        timeout=180,
    )
    if not r.ok:
        raise RuntimeError(f"Gemini TTS {r.status_code}: {r.text[:300]}")
    data = None
    for part in r.json()["candidates"][0]["content"]["parts"]:
        if "inlineData" in part:
            data = base64.b64decode(part["inlineData"]["data"])
            break
    if not data:
        raise RuntimeError("Gemini не вернул звук")
    with wave.open(path, "wb") as wf:  # Gemini отдаёт 16-бит PCM, 24 кГц, моно
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        wf.writeframes(data)


def synthesize(script, work):
    """Цельная озвучка Gemini без стыков между предложениями."""
    if bot.GEMINI_KEY and os.getenv("VIDEO_TTS", "gemini") == "gemini":
        try:
            raw = os.path.join(work, "gemini_full.wav")
            audio = os.path.join(work, "audio.wav")
            gemini_say(script.replace("«", "").replace("»", ""), raw)
            run(["ffmpeg", "-y", "-v", "error", "-i", raw,
                 "-af", "highpass=f=80,lowpass=f=8500,afftdn=nr=8:nf=-45,silenceremove=start_periods=1:start_threshold=-50dB,areverse,silenceremove=start_periods=1:start_duration=0.10:start_threshold=-32dB:start_silence=0.12,afade=t=in:d=0.12,areverse,apad=pad_dur=0.18",
                 "-ar", "44100", "-ac", "1", audio])
            sents = sentences(script)
            weights = [max(1, len(sentence)) for sentence in sents]
            total = duration(audio)
            parts = [(sentence, total * weight / sum(weights))
                     for sentence, weight in zip(sents, weights)]
            print("Gemini TTS: цельная озвучка, приблизительные тайминги")
            return audio, parts
        except Exception as ex:
            print("Gemini TTS не сработал, пробую Microsoft:", ex)
    try:
        parts, wavs = speak_all(script, work, "edge")
        print("Озвучено голосом Microsoft")
    except Exception as ex:
        print("Голос Microsoft не сработал, включаю запасной голос Piper:", ex)
        try:
            parts, wavs = speak_all(script, work, "piper")
            print("Озвучено запасным голосом Piper")
        except Exception as ex2:
            raise RuntimeError(f"Озвучка не удалась. Microsoft: {ex}. Piper: {ex2}")
    lst = os.path.join(work, "audio.txt")
    with open(lst, "w") as f:
        f.writelines(f"file '{os.path.abspath(w)}'\n" for w in wavs)
    audio = os.path.join(work, "audio.wav")
    run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", audio])
    return audio, parts
    
# ====== СБОРКА ======
def ensure_ffmpeg():
    if shutil.which("ffmpeg") and shutil.which("ffprobe"):
        return
    subprocess.run(["sudo", "apt-get", "update", "-q"], check=False)
    subprocess.run(["sudo", "apt-get", "install", "-y", "-q", "ffmpeg"], check=False)


def render(bg, fg, subs, audio, total, out):
    frames = int(total * FPS) + 1
    zoom = f"min(1+0.10*on/{frames},1.10)"
    graph = (
        f"[1:v]zoompan=z='{zoom}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
        f":d={frames}:s={IMG_W}x{IMG_H}:fps={FPS}[fg];"
        f"[0:v][fg]overlay={IMG_X}:{IMG_Y}[v1];"
        f"[2:v]format=rgba[sub];"
        f"[v1][sub]overlay=0:{SUB_Y}:eof_action=pass,format=yuv420p[v]"
    )
    run([
        "ffmpeg", "-y", "-v", "error",
        "-loop", "1", "-framerate", str(FPS), "-t", f"{total:.2f}", "-i", bg,
        "-i", fg,
        "-f", "concat", "-safe", "0", "-i", subs,
        "-i", audio,
        "-filter_complex", graph,
        "-map", "[v]", "-map", "3:a",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-r", str(FPS),
        "-af", "apad", "-c:a", "aac", "-b:a", "160k",
        "-t", f"{total:.2f}", "-movflags", "+faststart", out,
    ])


# ====== ОБЛОЖКА ======
# Пары цветов (верх, низ) для главного слова заголовка
PALETTES = [
    ((255, 240, 80), (255, 150, 0)),    # жёлтый -> оранжевый
    ((255, 110, 90), (210, 15, 35)),    # красный
    ((255, 130, 235), (175, 45, 255)),  # розовый -> фиолетовый
    ((170, 255, 100), (30, 190, 90)),   # зелёный
    ((100, 245, 255), (40, 125, 255)),  # голубой
]
DARK = (10, 10, 30)


def cover_text(data):
    """Просит ИИ придумать короткий текст для обложки: верхняя строка, главное слово, плашка."""
    prompt = f"""Нужен текст для яркой обложки YouTube Shorts про игры.
Тема: {data.get('screen_title', '')}
Сценарий ролика: {str(data.get('script', ''))[:700]}

Ответь ТОЛЬКО JSON: {{"top": "...", "hl": "...", "badge": "..."}}
top: 1-3 слова, верхняя строка (например «НАКОНЕЦ-ТО», «РОCKSTAR СКОПИРОВАЛА»).
hl: 1-2 слова, главная цепляющая фраза, можно с ?! или ! (например «БЕСПЛАТНОЙ!», «НОВЫЙ РЕКОРД!»). Не длиннее 14 символов в слове.
badge: короткая плашка до 14 символов: дата, число или процент, которые ЕСТЬ в сценарии (например «11 ДЕКАБРЯ», «-42%»). Если такого нет, пустая строка.
Русский язык. Каждое утверждение должно прямо следовать из сценария. Не подменяй изменение политики обвинением в слежке, утечке или незаконных действиях. Не выдавай слухи и предположения за факты. Не выдумывай даты и цифры. Названия игр можно латиницей. Буквы пиши заглавными."""
    out = bot.ask_llm(prompt)
    m = re.search(r"\{.*\}", out, re.S)
    d = json.loads(m.group(0))
    clean = {k: re.sub(r"\s+", " ", str(d.get(k, "")).strip()).upper()
             for k in ("top", "hl", "badge")}
    # Ограничиваем длину, чтобы текст не перегружал мобильную обложку.
    clean["top"] = clean["top"][:32]
    clean["hl"] = clean["hl"][:22]
    clean["badge"] = clean["badge"][:14]
    return clean


def fit_width(draw, text, max_w, max_lines, start, minimum):
    """Подбирает размер шрифта так, чтобы и число строк, и ширина каждой строки влезали."""
    size = start
    while size >= minimum:
        fnt = font(size)
        lines = wrap(draw, text, fnt, max_w)
        if len(lines) <= max_lines and all(draw.textlength(l, font=fnt) <= max_w for l in lines):
            return fnt, lines
        size -= 4
    fnt = font(minimum)
    return fnt, wrap(draw, text, fnt, max_w)[:max_lines]


def _text_layer(lines, fnt, lh, width, fill1, fill2, stroke):
    """Слой с крупным текстом: градиентная заливка, тёмная обводка, тень."""
    pad = stroke + 16
    h = lh * len(lines) + pad * 2 + 14
    mask = Image.new("L", (width, h), 0)
    outline = Image.new("L", (width, h), 0)
    md, od = ImageDraw.Draw(mask), ImageDraw.Draw(outline)
    y = pad
    for line in lines:
        md.text((width // 2, y), line, font=fnt, fill=255, anchor="mt")
        od.text((width // 2, y), line, font=fnt, fill=255, anchor="mt", stroke_width=stroke)
        y += lh
    grad = Image.new("RGB", (1, h))
    for yy in range(h):
        t = yy / max(h - 1, 1)
        grad.putpixel((0, yy), tuple(int(fill1[i] + (fill2[i] - fill1[i]) * t) for i in range(3)))
    grad = grad.resize((width, h))
    layer = Image.new("RGBA", (width, h), (0, 0, 0, 0))
    layer.paste((0, 0, 0, 150), (0, 12), outline)       # тень
    layer.paste(DARK + (255,), (0, 0), outline)         # обводка
    layer.paste(grad, (0, 0), mask)                     # заливка
    return layer


def make_cover(img, title, channel_handle, path, ct=None):
    """Обложка 1080x1920 в стиле ярких Shorts: сочная картинка, крупный заголовок, плашка."""
    from PIL import ImageEnhance

    base = cover(img, W, H)
    base = ImageEnhance.Color(base).enhance(1.35)
    base = ImageEnhance.Contrast(base).enhance(1.12)
    # затемнение: чуть сверху (под плашку) и снизу (под заголовок)
    mask = Image.new("L", (1, H))
    for y in range(H):
        low = max(0.0, (y - H * 0.45) / (H * 0.55)) ** 1.2 * 0.88
        top = max(0.0, 1 - y / (H * 0.14)) * 0.5
        mask.putpixel((0, y), int(255 * max(low, top)))
    mask = mask.resize((W, H))
    base = Image.composite(Image.new("RGB", (W, H), (12, 12, 36)), base, mask).convert("RGBA")
    d = ImageDraw.Draw(base)

    # шапка: логотип + плашка канала
    x = 40
    if os.path.exists(LOGO_FILE):
        logo = Image.open(LOGO_FILE).convert("RGBA").resize((110, 110))
        base.paste(logo, (40, 100), rounded_mask((110, 110), 55))
        x = 170
    f = font(46)
    label = CHANNEL_NAME.upper()
    tw = d.textlength(label, font=f)
    d.rounded_rectangle((x, 118, x + tw + 56, 192), 37, fill=ACCENT)
    d.text((x + 28, 155), label, font=f, fill=BG, anchor="lm")

    # текст: верхняя строка + главное слово (если ИИ не помог, весь заголовок идёт как главный)
    top = (ct or {}).get("top", "")
    hl = (ct or {}).get("hl", "") or title.upper()
    badge = (ct or {}).get("badge", "")
    c1, c2 = PALETTES[sum(ord(c) for c in hl) % len(PALETTES)]
    maxw = 900

    hl_font, hl_lines = fit_width(d, hl, maxw, 2, 190, 60)
    hl_layer = _text_layer(hl_lines, hl_font, int(hl_font.size * 1.1), 1000, c1, c2, 12)
    hl_layer = hl_layer.rotate(4, resample=Image.BICUBIC, expand=True)

    badge_h = 120 if badge else 0
    bottom = H - 570 - (badge_h + 30 if badge else 0)
    hl_y = bottom - hl_layer.height
    base.alpha_composite(hl_layer, ((W - hl_layer.width) // 2, hl_y))

    if top:
        t_font, t_lines = fit_width(d, top, maxw, 2, 104, 48)
        t_layer = _text_layer(t_lines, t_font, int(t_font.size * 1.1), 1000, (255, 255, 255), (225, 228, 255), 9)
        t_layer = t_layer.rotate(4, resample=Image.BICUBIC, expand=True)
        base.alpha_composite(t_layer, ((W - t_layer.width) // 2, hl_y - t_layer.height + 80))

    # плашка с датой или цифрой
    d = ImageDraw.Draw(base)
    if badge:
        bf = font(70)
        bw = d.textlength(badge, font=bf) + 110
        by = H - 570 - badge_h
        d.rounded_rectangle(((W - bw) / 2, by, (W + bw) / 2, by + badge_h), 30,
                            fill=(225, 30, 55), outline=(255, 255, 255), width=6)
        d.text((W / 2, by + badge_h / 2), badge, font=bf, fill=(255, 255, 255), anchor="mm")

    # подвал
    d.text((W // 2, H - 220), "Больше новостей — в Telegram", font=font(38, False),
           fill=(225, 228, 255), anchor="mm", stroke_width=2, stroke_fill=DARK)
    d.text((W // 2, H - 160), channel_handle or CHANNEL_NAME, font=font(56), fill=ACCENT,
           anchor="mm", stroke_width=3, stroke_fill=DARK)
    base.convert("RGB").save(path, quality=92)


# ====== ОТПРАВКА ======
def tiktok_caption(data):
    """Единая подпись TikTok: заголовок без #Shorts и тематические хэштеги."""
    title = re.sub(r"(?<!\w)#shorts\b", "", str(data.get("yt_title", "")), flags=re.I)
    title = " ".join(title.split()) or data["screen_title"]
    seen = {tag.casefold() for tag in re.findall(r"#\w+", title)}
    tags = []
    for tag in data.get("hashtags", [])[:7]:
        tag = tag.strip()
        key = tag.casefold()
        if key and key != "#shorts" and key not in seen:
            tags.append(tag)
            seen.add(key)
    return " ".join([title, *tags])


def send_to_owner(video, data, cover_path=None):
    if not OWNER_ID:
        print("Не задан TELEGRAM_OWNER_ID, ролик некому отправить")
        return False
    base = f"https://api.telegram.org/bot{bot.TG_TOKEN}"
    tags = " ".join(data.get("hashtags", [])[:7])
    with open(video, "rb") as f:
        r = requests.post(f"{base}/sendVideo", timeout=120, data={
            "chat_id": OWNER_ID, "supports_streaming": "true", "width": W, "height": H,
            "caption": f"🎬 Ролик готов: {data['screen_title']}",
        }, files={"video": ("short.mp4", f, "video/mp4")})
    if not r.ok:
        print("Telegram error:", r.status_code, r.text)
        return False
    if cover_path and os.path.exists(cover_path):
        try:
            with open(cover_path, "rb") as f:  # документом, чтобы Telegram не сжимал картинку
                rc = requests.post(f"{base}/sendDocument", timeout=60, data={
                    "chat_id": OWNER_ID, "caption": "🖼 Обложка для ролика (1080x1920)",
                }, files={"document": ("cover.jpg", f, "image/jpeg")})
            if not rc.ok:
                print("Telegram error (обложка):", rc.status_code, rc.text)
        except Exception as ex:
            print("Не удалось отправить обложку:", ex)
    desc = data.get("description", "").strip()
    link = "https://t.me/" + str(bot.TG_CHAT).lstrip("@")
    text = (
        f"YouTube — название:\n{data['yt_title']}\n\n"
        f"YouTube — описание:\n{desc}\nБольше новостей — в Telegram: {link}\n{tags}\n\n"
        f"TikTok — название и хэштеги:\n{tiktok_caption(data)}"
        + (f"\n\nИсточник видеоряда (проверь права на использование):\n{data['source_video_title']}\n{data['source_video_url']}" if data.get("source_video_url") else "")
    )
    requests.post(f"{base}/sendMessage", timeout=30, data={"chat_id": OWNER_ID, "text": text})
    return True


def notify(text):
    if OWNER_ID:
        requests.post(f"https://api.telegram.org/bot{bot.TG_TOKEN}/sendMessage", timeout=30,
                      data={"chat_id": OWNER_ID, "text": text})


# ====== ВИДЕО ИГРЫ (дополнение) ======
USE_STEAM_VIDEO = os.getenv("VIDEO_STEAM", "1") == "1"  # брать видео игры из Steam


STEAM_HEADERS = {"User-Agent": "Mozilla/5.0", "Accept-Language": "en"}


ROMAN = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6",
         "vii": "7", "viii": "8", "ix": "9", "x": "10"}
NOISE = {"the", "of", "a", "edition", "remastered", "definitive", "deluxe",
         "goty", "enhanced", "legacy", "complete", "ultimate", "standard"}


def _tok(t):
    out = set()
    for w in re.findall(r"[a-z0-9]+", str(t).lower()):
        w = ROMAN.get(w, w)
        if w not in NOISE:
            out.add(w)
    return out


def steam_find(game):
    """Ищет игру в Steam. Название должно совпасть по словам и по номеру части."""
    if not game:
        return None
    r = requests.get("https://store.steampowered.com/api/storesearch/",
                     params={"term": game, "l": "english", "cc": "US"},
                     headers=STEAM_HEADERS, timeout=20)
    r.raise_for_status()
    q = _tok(game)
    for it in r.json().get("items", [])[:10]:
        n = _tok(it.get("name", ""))
        # точное совпадение, либо название из Steam целиком входит в запрос
        # (например, запрос с подзаголовком DLC)
        if n == q or (len(n) >= 2 and n <= q):
            print(f"Steam: {it['name']}")
            return it["id"]
    print("Steam: точного совпадения нет для", game)
    return None


def steam_media(appid):
    r = requests.get("https://store.steampowered.com/api/appdetails",
                     params={"appids": appid, "cc": "US", "l": "english"}, headers=STEAM_HEADERS, timeout=20)
    r.raise_for_status()
    data = (r.json().get(str(appid)) or {}).get("data") or {}
    trailers = []
    for m in data.get("movies", []):
        url = m.get("hls_h264") or (m.get("mp4") or {}).get("max") or (m.get("mp4") or {}).get("480")
        if url:
            trailers.append(url)
    shots = [s.get("path_full") for s in data.get("screenshots", []) if s.get("path_full")]
    return trailers, shots


def clip_from_trailer(url, need, out):
    """Собирает короткий ролик из нескольких разных фрагментов трейлера."""
    try:
        source_duration = duration(url)
    except Exception as ex:
        print("Не удалось определить длительность трейлера, беру обычный фрагмент:", str(ex)[:160])
        source_duration = 0

    # Первый кадр короче и энергичнее; остальные планы равномерно распределены по трейлеру.
    shot_count = 4 if need >= 12 else 3
    first_len = min(2.2, need * 0.18)
    lengths = [first_len] + [(need - first_len) / (shot_count - 1)] * (shot_count - 1)
    max_start = max(0.0, source_duration - max(lengths) - 0.25) if source_duration else 0.0
    fractions = (0.04, 0.34, 0.64, 0.88)[:shot_count]
    starts = [8.0 + f * max(0.0, max_start - 8.0) for f in fractions] if max_start > 8 else [f * max_start for f in fractions]
    if not source_duration:
        starts = [8.0, 0.0, 0.0, 0.0][:shot_count]

    parts = []
    for i, (start, length) in enumerate(zip(starts, lengths)):
        if i and source_duration and any(abs(start - prev) < length * 0.7 for prev in starts[:i]):
            continue
        segment = os.path.join(os.path.dirname(out), f"trailer_cut_{i}.mp4")
        cmd = [
            "ffmpeg", "-y", "-v", "error", "-ss", f"{start:.2f}", "-i", url,
            "-t", f"{length:.2f}", "-map", "0:v:0",
            "-vf", "scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720,fps=30,setsar=1",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-an",
            "-pix_fmt", "yuv420p", segment,
        ]
        try:
            run(cmd)
            if duration(segment) >= min(length * 0.75, 1.0):
                parts.append(segment)
        except Exception as ex:
            print(f"Фрагмент трейлера {i + 1} пропущен:", str(ex)[:160])

    if len(parts) >= 2:
        listing = os.path.join(os.path.dirname(out), "trailer_cuts.txt")
        with open(listing, "w", encoding="utf-8") as f:
            f.writelines(f"file '{os.path.abspath(p)}'\\n" for p in parts)
        try:
            run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0",
                 "-i", listing, "-c", "copy", out])
            if duration(out) >= min(need * 0.65, 8):
                print(f"Видеоряд: {len(parts)} смены сцен из трейлера")
                return True
        except Exception as ex:
            print("Не удалось склеить сцены, использую один фрагмент:", str(ex)[:160])

    # Надёжный запасной вариант: один фрагмент, как в прежней версии.
    for start in (8, 0):
        cmd = ["ffmpeg", "-y", "-v", "error", "-ss", str(start), "-i", url, "-t", f"{need:.1f}",
               "-map", "0:v:0", "-vf", "scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720,fps=30,setsar=1",
               "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-an", out]
        try:
            run(cmd)
            if duration(out) >= min(need, 8):
                return True
        except Exception as ex:
            print("Трейлер не скачался:", str(ex)[:200])
    return False


def clip_from_screens(shots, need, work, out):
    """Слайд-шоу из скриншотов игры с плавным приближением."""
    shots = shots[:6]
    if len(shots) < 2:
        return False
    per = max(need / len(shots), 3.0)
    frames = int(per * FPS)
    parts = []
    for i, url in enumerate(shots):
        img = load_image(url)
        if not img:
            continue
        src = os.path.join(work, f"shot{i}.jpg")
        cover(img, 2560, 1440).save(src, quality=92)
        seg = os.path.join(work, f"shot{i}.mp4")
        z = f"min(1+0.12*on/{frames},1.12)" if i % 2 == 0 else f"max(1.12-0.12*on/{frames},1)"
        run(["ffmpeg", "-y", "-v", "error", "-i", src, "-vf",
             f"zoompan=z='{z}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s=1280x720:fps={FPS},setsar=1",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", seg])
        parts.append(seg)
    if len(parts) < 2:
        return False
    lst = os.path.join(work, "shots.txt")
    with open(lst, "w") as f:
        f.writelines(f"file '{os.path.abspath(p)}'\n" for p in parts)
    run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", out])
    return True


def is_gta6(text):
    value = str(text or "").lower()
    return bool(re.search(r"\b(?:gta\s*(?:6|vi)|grand theft auto\s*(?:6|vi))\b", value))


def youtube_gta6_clip(need, work, out):
    """Ищет только официальный трейлер Rockstar Games и скачивает его без аудио."""
    try:
        from yt_dlp import YoutubeDL
    except ImportError:
        print("YouTube GTA 6: yt-dlp не установлен")
        return False, None

    query = "ytsearch10:Grand Theft Auto VI official trailer Rockstar Games"
    search_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "playlistend": 10,
        "socket_timeout": 25,
    }
    try:
        with YoutubeDL(search_opts) as ydl:
            result = ydl.extract_info(query, download=False)
        entries = (result or {}).get("entries") or []
    except Exception as ex:
        print("YouTube GTA 6: поиск не удался:", str(ex)[:220])
        return False, None

    chosen = None
    for entry in entries:
        if not entry:
            continue
        title = str(entry.get("title") or "")
        uploader = str(entry.get("channel") or entry.get("uploader") or "").strip().casefold()
        channel_url = str(entry.get("channel_url") or "").lower().rstrip("/")
        channel_id = str(entry.get("channel_id") or entry.get("uploader_id") or "")
        video_url = entry.get("webpage_url") or entry.get("url")
        if not video_url and entry.get("id"):
            video_url = "https://www.youtube.com/watch?v=" + str(entry["id"])
        official_channel = (
            channel_url.endswith("/@rockstargames")
            or channel_url.endswith("/channel/uc6vcwc1raowdbcm0jxrrq3a")
            or channel_id == "UC6VcWc1rAoWdBCM0JxrRQ3A"
        )
        official_name = uploader == "rockstar games"
        relevant_title = is_gta6(title) and "trailer" in title.lower()
        length = entry.get("duration")
        if official_channel and official_name and relevant_title and video_url and (not length or length >= need + 8):
            chosen = {"url": video_url, "title": title}
            break

    if not chosen:
        print("YouTube GTA 6: официальный трейлер Rockstar Games не найден")
        return False, None

    print("YouTube GTA 6: найден официальный источник:", chosen["title"])
    download_opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "format": "bestvideo[height<=1080][ext=mp4]/best[height<=1080][ext=mp4]/best",
        "outtmpl": os.path.join(work, "gta6_source.%(ext)s"),
        "merge_output_format": "mp4",
        "retries": 2,
        "fragment_retries": 2,
        "socket_timeout": 35,
    }
    try:
        with YoutubeDL(download_opts) as ydl:
            ydl.download([chosen["url"]])
        candidates = [p for p in glob.glob(os.path.join(work, "gta6_source.*"))
                      if not p.endswith((".part", ".ytdl"))]
        if not candidates:
            raise RuntimeError("yt-dlp не создал видеофайл")
        source = max(candidates, key=os.path.getsize)
        if os.path.getsize(source) < 100_000:
            raise RuntimeError("скачанный файл слишком маленький")
        if clip_from_trailer(source, need, out):
            return True, chosen
    except Exception as ex:
        print("YouTube GTA 6: скачивание/обрезка не удались:", str(ex)[:220])
    return False, None


def media_urls(page, official=False):
    """Extract actual media links from HTML, not invented asset URLs."""
    from html import unescape
    from urllib.parse import urljoin, urlsplit
    from html.parser import HTMLParser
    class MediaParser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.urls = []
            self.article = 0
        def handle_starttag(self, tag, attrs):
            if tag == "article":
                self.article += 1
            if not official and not self.article:
                return
            attrs = dict(attrs)
            if tag in ("img", "source", "video", "a"):
                for key in ("src", "data-src", "data-original", "href"):
                    if attrs.get(key):
                        self.urls.append(attrs[key])
                if attrs.get("srcset"):
                    self.urls.extend(x.strip().split()[0] for x in attrs["srcset"].split(",") if x.strip())
        def handle_endtag(self, tag):
            if tag == "article":
                self.article = max(0, self.article - 1)
    response = requests.get(page, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
    response.raise_for_status()
    parser = MediaParser()
    parser.feed(response.text)
    raw = parser.urls
    if official:
        # Next.js may embed media links in serialized page data.
        body = unescape(response.text).replace(r"\/", "/").replace(r"\u0026", "&")
        raw += re.findall(r'https?://[^\s"<>\\]+?\.(?:mp4|webm|jpg|jpeg|png|webp)(?:\?[^"\s<>\\]*)?', body, re.I)
    result = []
    for value in raw:
        url = urljoin(response.url, unescape(value))
        p = urlsplit(url)
        if p.scheme != "https" or not p.hostname:
            continue
        if official and not (p.hostname == "rockstargames.com" or p.hostname.endswith(".rockstargames.com")):
            continue
        if not re.search(r"\.(mp4|webm|jpg|jpeg|png|webp)$", p.path, re.I):
            continue
        if re.search(r"logo|avatar|favicon|sprite|icon|banner|store|thumbnail", p.path, re.I):
            continue
        if url not in result:
            result.append(url)
    return result


def rockstar_gta6_clip(need, work, out):
    """Try official video only; never substitute unrelated gallery screenshots."""
    base = "https://www.rockstargames.com/VI/media"
    try:
        urls = media_urls(base + "/videos", official=True)
        for url in [u for u in urls if re.search(r"\.(mp4|webm)(?:\?|$)", u, re.I)][:3]:
            try:
                if clip_from_trailer(url, need, out):
                    print("GTA VI: видео из медиатеки Rockstar")
                    return True, {"url": url, "title": "Rockstar Games — GTA VI official media"}
            except Exception as ex:
                print("Rockstar video:", str(ex)[:160])
    except Exception as ex:
        print("Rockstar media:", str(ex)[:160])
    return False, None


def article_clip(item, need, work):
    """Use images from the source article only; never unrelated search results."""
    try:
        urls = [bot.find_image(item["entry"], item["link"])]
        urls += media_urls(item["link"])
        urls = list(dict.fromkeys(u for u in urls if u))
        urls = [u for u in urls if not re.search(r"\.(mp4|webm)(?:\?|$)", u, re.I)]
        out = os.path.join(work, "article_clip.mp4")
        if clip_from_screens(urls, need, work, out):
            print("Фон: несколько изображений исходной статьи")
            return out
    except Exception as ex:
        print("Article images:", str(ex)[:180])
    return None


def get_game_clip(game, need, work, news_context=""):
    """Для GTA 6 приоритет — официальный YouTube-ролик Rockstar; для остальных — Steam."""
    combined = str(game or "") + " " + str(news_context or "")
    out = os.path.join(work, "clip.mp4")
    if is_gta6(combined):
        ok, source = rockstar_gta6_clip(need, work, out)
        if ok:
            return out, source
        ok, source = youtube_gta6_clip(need, work, out)
        if ok:
            print("Фон: официальный трейлер GTA 6 с YouTube")
            return out, source
        print("Фон GTA 6: видеоряд не найден, будет использована картинка новости")
        return None, None

    if not USE_STEAM_VIDEO or not game:
        return None, None
    try:
        appid = steam_find(game)
        if not appid:
            return None, None
        trailers, shots = steam_media(appid)
        for url in trailers[:2]:
            if clip_from_trailer(url, need, out):
                print("Фон: трейлер из Steam")
                return out, None
        if clip_from_screens(shots, need, work, out):
            print("Фон: скриншоты из Steam")
            return out, None
    except Exception as ex:
        print("Steam недоступен:", str(ex)[:200])
    return None, None


def make_overlay(title, channel_handle, path):
    """Прозрачный слой поверх видео: шапка, рамка, заголовок, подвал."""
    ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(ov)
    x = 40
    if os.path.exists(LOGO_FILE):
        logo = Image.open(LOGO_FILE).convert("RGBA").resize((110, 110))
        ov.paste(logo, (40, 100), rounded_mask((110, 110), 55))
        x = 170
    f = font(46)
    label = CHANNEL_NAME.upper()
    tw = d.textlength(label, font=f)
    d.rounded_rectangle((x, 118, x + tw + 56, 192), 37, fill=ACCENT)
    d.text((x + 28, 155), label, font=f, fill=BG, anchor="lm")
    date = datetime.now(MSK).strftime("%d.%m.%Y")
    d.text((W - 40, 155), date, font=font(36, False), fill=(200, 205, 255), anchor="rm")
    d.rounded_rectangle((IMG_X - 6, IMG_Y - 6, IMG_X + IMG_W + 5, IMG_Y + IMG_H + 5), 12, outline=ACCENT, width=8)
    fnt, lines = fit_text(d, title, 980, 2, 66, 46)
    y = IMG_Y + IMG_H + 50
    lh = int(fnt.size * 1.18)
    for line in lines:
        d.text((W // 2, y), line, font=fnt, fill=WHITE, anchor="mt", stroke_width=3, stroke_fill=(10, 10, 30))
        y += lh
    d.text((W // 2, 1570), "Больше новостей — в Telegram", font=font(40, False), fill=(225, 228, 255), anchor="mm",
           stroke_width=2, stroke_fill=(10, 10, 30))
    d.text((W // 2, 1630), channel_handle or CHANNEL_NAME, font=font(54), fill=ACCENT, anchor="mm",
           stroke_width=3, stroke_fill=(10, 10, 30))
    ov.save(path)


def render_clip(clip, overlay, subs, audio, total, out):
    """Видео игры: размытое на весь экран + чёткое в рамке, сверху надписи и субтитры."""
    graph = (
        "[0:v]split=2[a][b];"
        f"[a]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
        "eq=saturation=1.12:contrast=1.04,boxblur=25:2,"
        f"drawbox=x=0:y=0:w={W}:h={H}:color=0x181940@0.62:t=fill[bgv];"
        f"[b]scale={IMG_W}:{IMG_H}:force_original_aspect_ratio=increase,crop={IMG_W}:{IMG_H},"
        "eq=saturation=1.18:contrast=1.05,"
        f"zoompan=z='if(lte(on,60),1+0.0013*on,min(1.078+0.00008*(on-60),1.10))':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s={IMG_W}x{IMG_H}:fps={FPS},setsar=1[fgv];"
        f"[bgv][fgv]overlay={IMG_X}:{IMG_Y}[v1];"
        "[v1][1:v]overlay=0:0[v2];"
        "[2:v]format=rgba[sub];"
        f"[v2][sub]overlay=0:{SUB_Y}:eof_action=pass,fps={FPS},format=yuv420p[v]"
    )
    run([
        "ffmpeg", "-y", "-v", "error",
        "-stream_loop", "-1", "-i", clip,
        "-loop", "1", "-framerate", str(FPS), "-i", overlay,
        "-f", "concat", "-safe", "0", "-i", subs,
        "-i", audio,
        "-filter_complex", graph,
        "-map", "[v]", "-map", "3:a",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-r", str(FPS),
        "-af", "apad", "-c:a", "aac", "-b:a", "160k",
        "-t", f"{total:.2f}", "-movflags", "+faststart", out,
    ])


def validate_short(path, expected_duration):
    """Technical quality gate before delivery."""
    probe = json.loads(run(["ffprobe", "-v", "error", "-show_streams",
                            "-show_format", "-of", "json", path]).stdout)
    streams = probe.get("streams", [])
    v = next((x for x in streams if x.get("codec_type") == "video"), None)
    a = next((x for x in streams if x.get("codec_type") == "audio"), None)
    if not v or not a:
        raise RuntimeError("QC: отсутствует видео или звук")
    if (v.get("width"), v.get("height")) != (W, H):
        raise RuntimeError("QC: неверное разрешение")
    actual = float(probe["format"]["duration"])
    if not 3 <= actual <= 180 or abs(actual - expected_duration) > 0.6:
        raise RuntimeError(f"QC: неожиданная длительность {actual:.2f} с")
    run(["ffmpeg", "-v", "error", "-xerror", "-i", path, "-map", "0:v:0",
         "-map", "0:a:0", "-f", "null", "-"])
    stats = run(["ffmpeg", "-hide_banner", "-i", path, "-vn",
                 "-af", "volumedetect", "-f", "null", "-"]).stderr
    peak = re.search(r"max_volume:\s*(-?[\d.]+) dB", stats)
    mean = re.search(r"mean_volume:\s*(-?[\d.]+) dB", stats)
    if not peak or not mean or float(peak.group(1)) < -40 or float(mean.group(1)) < -45:
        raise RuntimeError("QC: отсутствует слышимая озвучка")
    report = {"duration": round(actual, 2), "width": W, "height": H,
              "peak_db": float(peak.group(1)), "mean_db": float(mean.group(1))}
    print("QC_PASS:", json.dumps(report))
    return report


def main():
    global FONT_BOLD, FONT_REG
    state = load_state()
    now = datetime.now(timezone.utc)
    slot = "вручную " + now.astimezone(MSK).strftime("%Y-%m-%d %H:%M") if FORCE else due_slot(state, now)
    if not slot:
        print("Ролик сейчас не нужен")
        save_state(state)
        return

    items = gather(state, now)
    if not items:
        print("Нет свежих новостей для ролика")
        state["done"].append(slot)
        save_state(state)
        return

    # Не помечаем слот выполненным заранее: при сбое GitHub Actions повторит попытку.

    ensure_ffmpeg()
    FONT_BOLD, FONT_REG = find_font(True), find_font(False)
    item, data = write_script(items)
    print("Новость для ролика:", item["title"])

    img = load_image(bot.find_image(item["entry"], item["link"])) or placeholder()
    channel = bot.TG_CHAT if str(bot.TG_CHAT).startswith("@") else ""

    with tempfile.TemporaryDirectory() as work:
        bg, fg = os.path.join(work, "bg.png"), os.path.join(work, "fg.png")
        make_background(img, data["screen_title"], channel, bg)
        make_foreground(img, fg)
        audio, parts = synthesize(data["script"], work)
        subs = build_subs(parts, work)
        total = duration(audio) + 1.0
        out = os.path.join(work, "short.mp4")
        clip, source_video = get_game_clip(str(data.get("game_en", "")).strip(), total, work, item["title"] + " " + item["text"])
        if not clip and not is_gta6(item["title"] + " " + item["text"]):
            clip = article_clip(item, total, work)
        if clip:
            overlay = os.path.join(work, "overlay.png")
            make_overlay(data["screen_title"], channel, overlay)
            render_clip(clip, overlay, subs, audio, total, out)
        else:
            print("Фон: картинка новости")
            render(bg, fg, subs, audio, total, out)
        print(f"Ролик собран: {total:.1f} с, {os.path.getsize(out) / 1e6:.1f} МБ")
        cover_path = os.path.join(work, "cover.jpg")
        try:
            try:
                ct = cover_text(data)
            except Exception as ex:
                print("Текст обложки от ИИ не получен, беру заголовок:", ex)
                ct = None
            make_cover(img, data["screen_title"], channel, cover_path, ct)
        except Exception as ex:
            print("Обложка не создана:", ex)
            cover_path = None
        if source_video:
            data["source_video_url"] = source_video["url"]
            data["source_video_title"] = source_video["title"]
        validate_short(out, total)
        sent = send_to_owner(out, data, cover_path)

    if not sent:
        raise RuntimeError("ролик собран, но не отправлен в Telegram (нажмите Start у бота канала)")

    # Историю и слот обновляем только после успешной отправки.
    state["used"].append(item["id"])
    state["done"].append(slot)
    save_state(state)

# ====== НАДЁЖНОЕ ЧТЕНИЕ ОТВЕТА ИИ ======
_std_json_loads = json.loads


def _tolerant_json_loads(text, *args, **kwargs):
    """Как json.loads, но чинит битые \\-последовательности, которые иногда пишет ИИ."""
    try:
        return _std_json_loads(text, *args, **kwargs)
    except json.JSONDecodeError:
        fixed = re.sub(r'\\(?!["\\/bfnrt]|u[0-9a-fA-F]{4})', r"\\\\", text)
        return _std_json_loads(fixed, *args, strict=False)


json.loads = _tolerant_json_loads
# ====== РАЗНЫЕ ТЕМЫ РОЛИКОВ ======
# Про одну игру можно делать ролики хоть каждый день,
# но не про одно и то же событие (те же скриншоты, тот же трейлер) с разных сайтов.
TOPIC_HOURS = int(os.getenv("VIDEO_TOPIC_HOURS", "48"))  # сколько часов помнить события
STOP = {"with", "from", "that", "this", "have", "will", "your", "about", "after", "before",
        "ahead", "gets", "more", "than", "into", "over", "just", "what", "when", "here",
        "first", "look", "says", "game", "games", "news", "new", "now", "out", "the", "and",
        "for", "its", "has", "all", "rockstar", "official", "officially", "reveals", "shares"}


def _load_topics():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f).get("topics", [])
    except Exception:
        return []


TOPICS = _load_topics()
_save_state_base = save_state


def save_state(s):
    s["topics"] = TOPICS[-40:]
    _save_state_base(s)


def _norm(t):
    return re.sub(r"[^a-zа-я0-9 ]", "", str(t).lower()).strip()


def _keywords(title, game):
    """Слова, описывающие само событие (без названия игры)."""
    game_words = set(_norm(game).split()) | {"gta", "vi", "6"}
    words = re.findall(r"[a-z0-9]{3,}", str(title).lower())
    return {w for w in words if (w not in STOP and w not in game_words and (not w.isdigit() or len(w) >= 2))}


def is_same_event(new_title, new_game, old):
    if not new_game or _norm(new_game) != _norm(old.get("game", "")):
        return False
    a = _keywords(new_title, new_game)
    b = _keywords(old.get("src", ""), new_game)
    if not a or not b:
        return False
    return len(a & b) / min(len(a), len(b)) >= 0.5


def recent_topics():
    border = datetime.now(timezone.utc) - timedelta(hours=TOPIC_HOURS)
    return [t for t in TOPICS if datetime.fromisoformat(t["ts"]) >= border]


def _script_avoiding(items, avoid, category=""):
    listing = "\n".join(f"{i}. [{it['source']}] {it['title']} — {it['text']}" for i, it in enumerate(items))
    avoid_txt = "\n".join(f"- {t['game'] or '—'}: {t.get('src') or t['title']}" for t in avoid) or "—"
    prompt = f"""Ты сценарист коротких вертикальных видео (YouTube Shorts, TikTok) для игрового канала «{CHANNEL_NAME}».
Свежие новости:
{listing}
Категория теста (если задана, строго соблюдай): {category or "любая"}

Недавно уже вышли ролики про эти события (игра: новость):
{avoid_txt}

1) Выбери ОДНУ новость, которая больше всего зацепит русскоязычных геймеров (громкий анонс, дата релиза, скандал, неожиданный поворот). Не выбирай скидки, гайды, подборки, рекламу.
   ВАЖНО: не повторяй событие из списка выше (те же скриншоты, тот же трейлер, тот же анонс), даже если о нём пишет другой сайт.
   Про ту же игру выбирать можно, если это действительно новое событие.
2) Напиши закадровый текст на русском, разговорно и энергично. ДЛИНА СВОБОДНАЯ И ЗАВИСИТ ОТ НОВОСТИ: для простой новости хватит 2-3 коротких предложений, для сложной можно 4-6. Не добивай текст до заданного количества слов и не растягивай простую новость. Если в источнике мало фактов — скажи только главное; если много важных деталей — раскрой их кратко. Ориентируйся на естественную длительность ролика примерно 15-45 секунд, но смысл и ясность важнее секунд.
   ПЕРВЫЕ 1-2 СЕКУНДЫ РЕШАЮТ: начни с короткого сильного хука, сразу назови интригу, конфликт, неожиданность или выгоду. Не начинай с «Стало известно», «Компания объявила», «В мире игр» и других канцелярских вступлений. Не обещай того, чего нет в фактах.
   Дальше — только самое важное: что произошло, почему это важно игрокам и конкретные детали или последствия. Убирай повторы и вводные фразы.
   Последнее предложение ровно такое: «Больше новостей — в телеграм-канале «{CHANNEL_NAME}».»
   Названия игр и компаний пиши так, как их произносят по-русски (например, «Гта шесть», «Сони», «Нинтендо»), без латиницы, цифры — словами.
   Не выдумывай факты, даты, цифры или цитаты, которых нет в новости.
3) Заголовки должны точно отражать источник: не превращай слух в подтверждение, судебное обвинение в доказанный факт, изменение политики в слежку. Короткий заголовок для экрана (до 60 символов, можно латиницей для названий игр).
4) Название для YouTube (до 90 символов, в конце #Shorts), описание (1-2 предложения) и 5-7 хэштегов.
5) Официальное английское название ОДНОЙ игры, о которой новость (как в Steam). Если новость не про конкретную игру — пустая строка.

Ответь ТОЛЬКО JSON без пояснений:
{{"index": 0, "screen_title": "...", "script": "...", "yt_title": "...", "description": "...", "hashtags": ["#игры", "..."], "game_en": "..."}}"""
    def parse_model_json(raw):
        cleaned = str(raw or "").strip()
        cleaned = re.sub(r"^\s*\x60\x60\x60(?:json)?\s*", "", cleaned, flags=re.I)
        cleaned = re.sub(r"\s*\x60\x60\x60$", "", cleaned)
        start_json = cleaned.find("{")
        if start_json < 0:
            raise RuntimeError("ИИ вернул не JSON: " + cleaned[:200])
        depth, quoted, escaped, end_json = 0, False, False, -1
        for pos in range(start_json, len(cleaned)):
            ch = cleaned[pos]
            if quoted:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"' :
                    quoted = False
                continue
            if ch == '"' :
                quoted = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end_json = pos
                    break
        if end_json < 0:
            raise RuntimeError("ИИ вернул обрезанный JSON: " + cleaned[:200])
        return json.loads(cleaned[start_json:end_json + 1])

    data = parse_model_json(bot.ask_llm(prompt, json_mode=True))
    idx = int(data.get("index", 0))
    if not 0 <= idx < len(items):
        idx = 0
    for k in ("screen_title", "script", "yt_title"):
        if not str(data.get(k, "")).strip():
            raise RuntimeError(f"В ответе ИИ нет поля {k}")

    # Длина сценария зависит от сложности новости: не растягиваем простое и не обрезаем сложное.
    # Контролируем только наличие текста и обязательного финального призыва.
    script = str(data["script"]).strip()
    cta = f"Больше новостей — в телеграм-канале «{CHANNEL_NAME}»."
    if cta not in script:
        script = script.rstrip(" .!?…") + ". " + cta
    elif not script.endswith(cta):
        script = script.replace(cta, "").strip().rstrip(" .!?…") + ". " + cta
    data["script"] = script
    return items[idx], data


def write_script(items):
    """Сценарий про новое событие: повторы одного и того же события отбрасываются."""
    avoid = recent_topics()
    pool, last = list(items), None
    for attempt in range(4):
        if not pool:
            break
        try:
            item, data = _script_avoiding(pool, avoid)
        except Exception as ex:
            last = ex
            print(f"Сценарий не разобрался (попытка {attempt + 1}):", str(ex)[:150])
            continue
        game = str(data.get("game_en", "")).strip()
        if any(is_same_event(item["title"], game, old) for old in avoid):
            print("ИИ выбрал уже показанное событие, убираю эту новость:", item["title"])
            pool = [it for it in pool if it is not item]
            last = f"повтор события: {item['title']}"
            continue
        TOPICS.append({"ts": datetime.now(timezone.utc).isoformat(), "game": game,
                       "title": data["screen_title"], "src": item["title"]})
        return item, data
    raise RuntimeError(f"Не удалось подобрать новую тему: {last}")
    
if __name__ == "__main__":
    try:
        main()
    except Exception as ex:
        print("Ошибка при создании ролика:", ex)
        notify(f"⚠️ Не получилось сделать ролик: {str(ex)[:300]}")
        sys.exit(1)
