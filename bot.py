import html
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone

import feedparser
import requests

# ====== НАСТРОЙКИ ======
# (название источника, адрес RSS). Добавляйте и убирайте строки.
FEEDS = [
    ("IGN", "https://feeds.feedburner.com/ign/all"),
    ("PC Gamer", "https://www.pcgamer.com/rss/"),
    ("Eurogamer", "https://www.eurogamer.net/feed"),
    ("Rock Paper Shotgun", "https://www.rockpapershotgun.com/feed"),
    ("Gematsu", "https://www.gematsu.com/feed"),
    ("Push Square", "https://www.pushsquare.com/feeds/latest"),
    ("Nintendo Life", "https://www.nintendolife.com/feeds/latest"),
    ("Xbox Wire", "https://news.xbox.com/en-us/feed/"),
    ("Games Press", "https://www.gamespress.com/News/RSS"),
    # Трейлеры с YouTube: подставьте ID канала (UC...) и уберите #
    # ("IGN Video", "https://www.youtube.com/feeds/videos.xml?channel_id=ID_КАНАЛА"),
]

POST_INTERVAL_MIN = int(os.getenv("POST_INTERVAL_MIN", "90"))  # пауза между постами
MAX_QUEUE = int(os.getenv("MAX_QUEUE", "3"))                   # сколько постов держим в очереди
MAX_LLM_CALLS = int(os.getenv("MAX_LLM_CALLS", "8"))           # лимит обращений к ИИ за запуск
MAX_AGE_HOURS = int(os.getenv("MAX_AGE_HOURS", "24"))          # новости старше не берём
QUEUE_MAX_AGE_HOURS = int(os.getenv("QUEUE_MAX_AGE_HOURS", "12"))  # пост в очереди старше не публикуем
STATE_FILE = "state.json"
SIGNATURE = os.getenv("POST_SIGNATURE", "🎮 Первый игровой")  # подпись в конце каждого поста

# Еженедельный дайджест «Итоги недели»
DIGEST_WEEKDAY = int(os.getenv("DIGEST_WEEKDAY", "6"))  # 0=понедельник ... 6=воскресенье
DIGEST_HOUR = int(os.getenv("DIGEST_HOUR", "18"))       # час по Москве, раньше не публикуем
DIGEST_MIN_POSTS = int(os.getenv("DIGEST_MIN_POSTS", "5"))  # меньше постов за неделю: дайджест пропускаем
MSK = timezone(timedelta(hours=3))

# Если задан GEMINI_API_KEY, используется бесплатный Gemini, иначе Claude.
GEMINI_KEY = os.getenv("GEMINI_API_KEY")
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-haiku-5-5")

TG_TOKEN = os.environ["TELEGRAM_TOKEN"]
TG_CHAT = os.environ["TELEGRAM_CHANNEL"]  # @username канала или -100...

feedparser.USER_AGENT = "Mozilla/5.0 (compatible; GameNewsBot/1.0)"


# ====== СОСТОЯНИЕ ======
def load_state():
    state = {}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
    state.setdefault("ids", [])
    state.setdefault("titles", [])
    state.setdefault("queue", [])
    state.setdefault("last_post", None)
    state.setdefault("published", [])
    state.setdefault("last_digest", None)
    return state


def save_state(state):
    state["ids"] = state["ids"][-3000:]
    state["titles"] = state["titles"][-20:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


# ====== ВСПОМОГАТЕЛЬНОЕ ======
def clean(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def entry_time(e):
    t = e.get("published_parsed") or e.get("updated_parsed")
    if t:
        return datetime(*t[:6], tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


def is_video(link):
    return "youtube.com" in link or "youtu.be" in link


def meta_image(page):
    """Достаёт большую обложку статьи (og:image / twitter:image) из кода страницы."""
    for prop in ("og:image", "twitter:image"):
        key = re.escape(prop)
        m = re.search(r'<meta[^>]+(?:property|name)=["\']' + key + r'["\'][^>]*content=["\']([^"\']+)', page, re.I)
        if not m:
            m = re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*(?:property|name)=["\']' + key + r'["\']', page, re.I)
        if m:
            return html.unescape(m.group(1))
    return None

def find_image(e, link):
    """Ищет самую крупную картинку: сначала обложка статьи, потом картинки из ленты."""
    from urllib.parse import urljoin

    # 1. Обложка статьи: сайты делают её большой (для соцсетей)
    try:
        page = requests.get(link, timeout=10, headers={"User-Agent": "Mozilla/5.0"}).text
        img = meta_image(page)
        if img:
            img = urljoin(link, img)
            if img.startswith("http"):
                return img
    except Exception:
        pass
    # 2. Картинки из ленты: берём самую широкую
    best, best_w = None, -1
    for key in ("media_content", "media_thumbnail"):
        for item in e.get(key, []) or []:
            url = item.get("url")
            if not url:
                continue
            try:
                w = int(item.get("width") or 0)
            except ValueError:
                w = 0
            if w > best_w:
                best, best_w = url, w
    if best:
        return best
    for enc in e.get("enclosures", []):
        if str(enc.get("type", "")).startswith("image"):
            return enc.get("href")
    blob = (e.get("summary") or "") + " ".join(c.get("value", "") for c in e.get("content", []))
    m = re.search(r'<img[^>]+src="([^"]+)"', blob)
    return m.group(1) if m else None
    
# ====== ПРОВЕРКА ЦЕЛОСТНОСТИ ПОСТА ======
NEWS_TAGS = {"#новости", "#трейлер", "#релиз", "#анонс", "#индустрия",
             "#PlayStation", "#Xbox", "#Nintendo"}


def complete_post(text, digest=False):
    """Проверяем структуру и окончание текста, не дописывая факты за модель."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) < 3 or not re.fullmatch(r"<b>[^<>]+</b>", lines[0]):
        return False
    tags = lines[-1].split()
    if digest:
        if tags != ["#итогинедели"]:
            return False
    elif not (1 <= len(tags) <= 2 and all(tag in NEWS_TAGS for tag in tags)):
        return False
    body = html.unescape(re.sub(r"<[^>]+>", "", " ".join(lines[1:-1]))).strip()
    # Разрешаем кавычки/скобки после знака конца предложения.
    return bool(body and re.search(r'[.!?…][»”"\')\]]*$', body))


def valid_queued_post(item):
    """Убираем только добавленные ботом подпись и ссылку на трейлер."""
    text = item["post"].strip()
    signature = SIGNATURE.strip()
    if signature:
        suffix = "\n\n" + signature
        if not text.endswith(suffix):
            return False
        text = text[:-len(suffix)].rstrip()
    text = re.sub(r'\n\n<a href="[^"]+">Смотреть трейлер</a>$', '', text)
    return complete_post(text, digest=bool(item.get("digest")))


# ====== ПЕРЕПИСЫВАНИЕ ЧЕРЕЗ ИИ ======
def rewrite(title, text, source, video, recent_titles):
    recent = "\n".join(f"- {t}" for t in recent_titles) or "—"
    prompt = f"""Ты редактор русскоязычного Telegram-канала про игровую индустрию.
Источник: {source}. Тип материала: {"видео (трейлер)" if video else "новость"}.
Заголовок: {title}
Текст: {text[:1500]}

Недавно уже опубликованные заголовки:
{recent}

Задача: напиши пост на русском СВОИМИ СЛОВАМИ, не дословным переводом.
Формат: первая строка <b>цепкий заголовок</b>, затем пустая строка, затем {"1 предложение" if video else "2-3 предложения"} сути. Весь текст до 450 символов.
Разрешён только тег <b>. Без markdown. Названия игр и компаний оставляй на латинице.
В конце, после пустой строки, добавь одну строку с 1-2 хэштегами только из списка: #новости #трейлер #релиз #анонс #индустрия #PlayStation #Xbox #Nintendo (для видео обязательно #трейлер). Хэштег платформы (#PlayStation, #Xbox, #Nintendo) ставь только если новость именно про эту платформу; если игра выходит сразу на нескольких платформах или платформа не главная в новости, платформенный хэштег не ставь.
Если это не игровая новость (скидки, промокоды, подборки «лучшие X», гайды, реклама) или то же событие уже публиковалось выше, ответь одним словом SKIP.
Отвечай только текстом поста."""
    out = ask_llm(prompt, validator=lambda value: value.strip().upper() == "SKIP" or complete_post(value)).strip()
    return None if out.upper() == "SKIP" else out


_gemini_model = None


def pick_gemini_model():
    """Спрашивает у Google список моделей и выбирает дешёвую текстовую."""
    global _gemini_model
    if _gemini_model:
        return _gemini_model
    if os.getenv("GEMINI_MODEL"):
        _gemini_model = os.environ["GEMINI_MODEL"]
        return _gemini_model
    r = requests.get(
        "https://generativelanguage.googleapis.com/v1beta/models?pageSize=200",
        headers={"x-goog-api-key": GEMINI_KEY},
        timeout=30,
    )
    r.raise_for_status()
    bad = ("image", "tts", "live", "audio", "embedding", "robotics", "veo", "imagen", "native")
    names = []
    for m in r.json().get("models", []):
        n = m["name"].replace("models/", "")
        if "generateContent" not in m.get("supportedGenerationMethods", []):
            continue
        if n.startswith("gemini") and not any(b in n for b in bad):
            names.append(n)
    print("Доступные модели Gemini:", ", ".join(names))
    for key in ("flash-lite", "flash"):
        stable = [n for n in names if key in n and "preview" not in n and "exp" not in n]
        anyv = [n for n in names if key in n]
        for group in (stable, anyv):
            if group:
                _gemini_model = sorted(group)[-1]
                print("Выбрана модель:", _gemini_model)
                return _gemini_model
    raise RuntimeError("Не нашёл подходящую модель Gemini")


# ====== ОТПРАВКА В TELEGRAM ======
def tg(method, **data):
    return requests.post(
        f"https://api.telegram.org/bot{TG_TOKEN}/{method}",
        data={"chat_id": TG_CHAT, **data},
        timeout=30,
    )


def find_post_media(entry, link, image=None):
    """Only explicit media in the RSS entry or article; never search unrelated videos."""
    from html.parser import HTMLParser
    from urllib.parse import urljoin, urlsplit
    videos, embeds, images, streams = [], [], [], []
    image_keys = set()

    def image_key(url):
        p = urlsplit(url)
        path = p.path.lower()
        # Nintendo Life / Push Square use a stable asset directory.
        if p.hostname in ("images.nintendolife.com", "images.pushsquare.com"):
            return p.hostname + "/" + path.split("/")[1]
        # Future CDN and WordPress use size suffixes for the same image.
        path = re.sub(r"-\d+x\d+(?=\.[a-z]+$)|-\d{3,5}-\d{2}(?=\.[a-z]+$)", "", path)
        return p.hostname + path

    def add(raw, kind):
        if not raw:
            return
        url = urljoin(link, html.unescape(str(raw)))
        p = urlsplit(url)
        if p.scheme != "https" or not p.hostname or p.username or p.password:
            return
        path = p.path.lower()
        host = p.hostname.lower()
        target = None
        if kind == "video" and path.endswith(".mp4"):
            target = videos
        elif kind == "video" and path.endswith(".m3u8"):
            target = streams
        elif kind in ("video", "embed") and host in ("youtube.com", "www.youtube.com", "youtu.be", "www.youtube-nocookie.com", "player.vimeo.com"):
            from urllib.parse import parse_qs
            vid = (p.path.split("/")[-1] if host == "youtu.be" or path.startswith("/embed/") else parse_qs(p.query).get("v", [""])[0])
            if host != "player.vimeo.com" and re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
                # Preserve case-sensitive video ID from the original path.
                vid = p.path.split("/")[-1] if host == "youtu.be" or path.startswith("/embed/") else vid
                url = "https://www.youtube.com/watch?v=" + vid
            target = embeds
        elif kind == "image" and path.endswith((".jpg", ".jpeg", ".png", ".webp")) and not re.search(r"logo|avatar|icon|sprite|advert|banner|pixel", path):
            target = images
        if target is images:
            key = image_key(url)
            if key in image_keys:
                return
            image_keys.add(key)
        if target is not None and url not in target:
            target.append(url)

    class Parser(HTMLParser):
        VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

        def __init__(self, inside=False):
            super().__init__()
            self.inside = inside
            self.stack = []

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            marker = " ".join(str(attrs.get(k) or "") for k in ("class", "id", "role")).lower()
            # Match block names, not arbitrary substrings such as video-advertisement-player.
            blocked = tag in ("aside", "nav", "footer", "header") or bool(re.search(r"(?:^|[\s_-])(?:related|recommend(?:ed|ations)?|read[-_ ]more|popular|sidebar|advert(?:isement|ising|s)?|sponsor(?:ed)?|newsletter|outbrain|taboola|trending|social[-_ ]share)(?:$|[\s_-])", marker))
            if tag not in self.VOID:
                self.stack.append((tag, blocked, bool(re.search(r"(?:^|\s)(?:article[-_]{1,2}(?:body|content)|entry-content|post-content|content-body|articleBody)(?:$|\s)", marker, re.I)) or str(attrs.get("itemprop") or "").lower() == "articlebody"))
            if blocked or any(flag for _, flag, _ in self.stack):
                return
            if tag == "meta":
                prop = attrs.get("property", "").lower()
                if prop in ("og:video", "og:video:url", "og:video:secure_url"):
                    add(attrs.get("content"), "video")
                return
            in_article = self.inside or any(t == "article" or body for t, _, body in self.stack)
            if not in_article:
                return
            if tag == "video":
                for attr in ("src", "data-src", "data-video-src", "data-hls"):
                    add(attrs.get(attr), "video")
            elif tag == "source" and any(t == "video" for t, _, _ in self.stack):
                add(attrs.get("src"), "video")
            elif tag == "a":
                add(attrs.get("href"), "video")
            elif tag == "iframe":
                for attr in ("data-src", "src", "data-lazy-src"):
                    add(attrs.get(attr), "embed")
            elif tag in ("div", "figure", "video-js", "jwplayer", "brightcove-player"):
                if tag == "figure" and urlsplit(link).hostname in ("www.nintendolife.com", "www.pushsquare.com", "nintendolife.com", "pushsquare.com") and "youtube" in marker.split():
                    vid = attrs.get("data-videoid") or ""
                    if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
                        add("https://www.youtube.com/watch?v=" + vid, "embed")
                for attr in ("data-video-src", "data-video-url", "data-hls", "data-mp4", "data-stream-url", "data-content-url", "data-file"):
                    add(attrs.get(attr), "video")
            elif tag == "img":
                try:
                    if int(attrs.get("width") or 800) < 400 or re.search(r"[-.]\d{2,3}x\d{2,3}\.", str(attrs.get("src") or "")):
                        return
                    if int(attrs.get("height") or 600) < 220:
                        return
                except ValueError:
                    pass
                add(attrs.get("data-src") or attrs.get("src"), "image")

        def handle_startendtag(self, tag, attrs):
            self.handle_starttag(tag, attrs)
            if tag not in self.VOID:
                self.handle_endtag(tag)

        def handle_endtag(self, tag):
            for i in range(len(self.stack) - 1, -1, -1):
                if self.stack[i][0] == tag:
                    del self.stack[i:]
                    break

    add(image, "image")
    if is_video(link):
        add(link, "embed")
    for item in (entry.get("media_content") or []) + (entry.get("enclosures") or []):
        mime = str(item.get("type") or "")
        kind = str(item.get("medium") or "")
        url = item.get("url") or item.get("href")
        if mime.startswith("video/") or kind == "video":
            add(url, "video")
        elif mime.startswith("image/") or kind == "image":
            add(url, "image")
    parser = Parser(inside=True)
    parser.feed((entry.get("summary") or "") + " ".join(c.get("value", "") for c in entry.get("content", [])))
    if link and not is_video(link):
        try:
            response = requests.get(link, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
            response.raise_for_status()
            Parser().feed(response.text)
            # Structured video metadata explicitly associated with the page.
            for blob in re.findall(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', response.text, re.I | re.S):
                try:
                    root = json.loads(blob)
                except ValueError:
                    continue
                nodes = root if isinstance(root, list) else [root]
                for node in nodes:
                    if not isinstance(node, dict):
                        continue
                    for obj in [node] + (node.get("@graph") or []) + ([node["video"]] if isinstance(node.get("video"), dict) else []):
                        if isinstance(obj, dict) and "VideoObject" in str(obj.get("@type", "")):
                            add(obj.get("contentUrl"), "video")
                            add(obj.get("embedUrl"), "embed")
            # Native player URLs inside article content only; do not scan related
            # stories or arbitrary page-wide recommendations for video.
        except requests.RequestException:
            pass
    return {"videos": videos[:2], "streams": streams[:1], "embeds": embeds[:1], "images": images[:4]}


def download_article_video(url, directory, native_only=False):
    """Fetch only the explicitly embedded video, without searching or bypassing access controls."""
    import subprocess
    from pathlib import Path
    from urllib.parse import urlsplit
    p = urlsplit(url)
    if p.scheme != "https" or not p.hostname or p.username or p.password:
        return None
    if p.hostname not in ("www.youtube.com", "youtube.com", "youtu.be", "www.youtube-nocookie.com", "player.vimeo.com") and not p.path.lower().endswith((".m3u8", ".mp4")):
        return None
    native = p.path.lower().endswith((".m3u8", ".mp4"))
    if native_only and not native:
        return None
    # Keep original duration and audio; select a small compatible MP4 rendition.
    command = [
        "python", "-m", "yt_dlp", "--no-playlist", "--no-progress",
        "--no-warnings", "--socket-timeout", "10", "--retries", "0",
        "--extractor-retries", "0", "--max-filesize", "45M",
        "-f", "b[ext=mp4][height<=720][vcodec^=avc1][acodec^=mp4a]",
        "-o", str(Path(directory) / "article.%(ext)s"), "--", url
    ]
    if native:
        # ffmpeg remuxes the public source without changing duration or sound.
        # Reject encrypted or live HLS rather than bypassing restrictions or truncating.
        if p.path.lower().endswith(".m3u8"):
            try:
                manifest = requests.get(url, timeout=10)
                manifest.raise_for_status()
                if not manifest.text.startswith("#EXTM3U") or "#EXT-X-KEY" in manifest.text or "#EXT-X-SESSION-KEY" in manifest.text:
                    return None
                if "#EXT-X-ENDLIST" not in manifest.text:
                    return None  # conservative: finite media playlists only
            except requests.RequestException:
                return None
        command = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-rw_timeout", "10000000",
                   "-protocol_whitelist", "https,tls,tcp,crypto", "-i", url,
                   "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-movflags", "+faststart",
                   "-fs", "47185920", str(Path(directory) / "article.mp4")]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=60)
        file = Path(directory) / "article.mp4"
        if result.returncode or not file.is_file() or not 0 < file.stat().st_size < 45 * 1024 * 1024:
            print("Article video unavailable:", (result.stderr or "no compatible file").splitlines()[-1][:250])
            return None
        check = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(file)], capture_output=True, text=True, timeout=10)
        if check.returncode == 0 and check.stdout.strip() == "h264":
            return str(file)
    except (OSError, subprocess.TimeoutExpired) as ex:
        print("Article video unavailable:", type(ex).__name__)
    return None


def upload_article_video(path, text):
    with open(path, "rb") as file:
        return requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendVideo",
            data={"chat_id": TG_CHAT, "caption": text, "parse_mode": "HTML", "supports_streaming": "true"},
            files={"video": ("article.mp4", file, "video/mp4")}, timeout=90,
        )


def send_telegram_media(text, image, media=None):
    """Use native video, then YouTube preview, then article album or photo."""
    media = media or {}
    embeds = media.get("embeds") or []
    if len(text) <= 1024:
        for url in (media.get("videos") or [])[:2]:
            response = tg("sendVideo", video=url, caption=text, parse_mode="HTML", supports_streaming="true")
            if response.ok:
                return True
            # Only definite client rejection allows a fallback; ambiguous errors could duplicate posts.
            if response.status_code not in (400, 413, 415):
                return False
        candidates = (media.get("streams") or [])[:1]
        if candidates:
            import tempfile
            with tempfile.TemporaryDirectory() as work:
                video_path = download_article_video(candidates[0], work, native_only=True)
                if video_path:
                    response = upload_article_video(video_path, text)
                    if response.ok:
                        return True
                    if response.status_code not in (400, 413, 415):
                        return False
    # Telegram handles the YouTube preview; never download external embeds.
    from urllib.parse import urlsplit, parse_qs
    if embeds:
        url = embeds[0]
        p = urlsplit(url)
        vid = parse_qs(p.query).get("v", [""])[0] if p.path == "/watch" else p.path.rsplit("/", 1)[-1]
        if p.scheme == "https" and p.hostname in ("www.youtube.com", "youtube.com", "youtu.be", "www.youtube-nocookie.com") and re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
            url = "https://www.youtube.com/watch?v=" + vid
            response = tg("sendMessage", text=text, parse_mode="HTML",
                          link_preview_options=json.dumps({"is_disabled": False, "url": url, "prefer_large_media": True, "show_above_text": True}))
            if response.ok:
                return True
            if response.status_code not in (400, 413, 415):
                return False
        if url not in text:
            text += '\n\n<a href="' + html.escape(url, quote=True) + '">Смотреть видео</a>'
    if len(text) <= 1024:
        images = list(dict.fromkeys(([image] if image else []) + (media.get("images") or [])))[:4]
        if len(images) >= 2:
            album = [{"type": "photo", "media": url} for url in images]
            album[0].update(caption=text, parse_mode="HTML")
            response = tg("sendMediaGroup", media=json.dumps(album, ensure_ascii=False))
            if response.ok:
                return True
            if response.status_code not in (400, 413, 415):
                return False
    return send_telegram(text, image or next(iter(media.get("images") or []), None))


def send_telegram(text, image):
    if image and len(text) <= 1024:
        r = tg("sendPhoto", photo=image, caption=text, parse_mode="HTML")
        if r.ok:
            return True
    r = tg("sendMessage", text=text, parse_mode="HTML")
    if r.ok:
        return True
    plain = re.sub(r"<[^>]+>", "", text)  # запасной вариант без разметки
    r = tg("sendMessage", text=plain)
    if not r.ok:
        print("Telegram error:", r.status_code, r.text)
    return r.ok


# ====== ПУБЛИКАЦИЯ В ВК ======
# Если VK_TOKEN и VK_GROUP_ID не заданы, публикация в ВК просто пропускается.
VK_TOKEN = os.getenv("VK_TOKEN")
VK_GROUP_ID = (os.getenv("VK_GROUP_ID") or "").strip().lstrip("-")  # число, без минуса
# Токен сообщества не умеет загружать фото на стену (ошибка 27), для картинок нужен
# токен администратора группы (права photos, wall, offline). Он необязателен.
VK_USER_TOKEN = os.getenv("VK_USER_TOKEN")
VK_API = "https://api.vk.com/method/"
VK_VERSION = "5.199"


def vk(method, _token=None, **params):
    r = requests.post(
        VK_API + method,
        data={**params, "access_token": _token or VK_TOKEN, "v": VK_VERSION},
        timeout=30,
    )
    data = r.json()
    if "error" in data:
        err = data["error"]
        raise RuntimeError(f"VK {method}: {err.get('error_code')} {err.get('error_msg')}")
    return data["response"]


def html_to_vk_text(text):
    """ВК не понимает HTML: убираем теги, ссылки оставляем в виде «Текст: адрес»."""
    text = re.sub(
        r'<a\s+href="([^"]+)"[^>]*>(.*?)</a>',
        lambda m: f"{html.unescape(m.group(2))}: {html.unescape(m.group(1))}",
        text,
        flags=re.S,
    )
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).strip()


def vk_upload_photo(image_url):
    """Скачивает картинку, переводит в JPEG и загружает на стену группы. Возвращает attachment."""
    from io import BytesIO

    from PIL import Image

    raw = requests.get(image_url, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
    raw.raise_for_status()
    im = Image.open(BytesIO(raw.content)).convert("RGB")
    im.thumbnail((2560, 2560))
    buf = BytesIO()
    im.save(buf, "JPEG", quality=90)
    buf.seek(0)

    server = vk("photos.getWallUploadServer", _token=VK_USER_TOKEN, group_id=VK_GROUP_ID)
    up = requests.post(
        server["upload_url"], files={"photo": ("photo.jpg", buf, "image/jpeg")}, timeout=60
    ).json()
    saved = vk(
        "photos.saveWallPhoto",
        _token=VK_USER_TOKEN,
        group_id=VK_GROUP_ID,
        photo=up["photo"],
        server=up["server"],
        hash=up["hash"],
    )
    p = saved[0]
    return f"photo{p['owner_id']}_{p['id']}"


def send_vk(text, image, link=None):
    """Публикует пост на стене группы ВК. Любая ошибка только пишется в лог."""
    if not (VK_TOKEN and VK_GROUP_ID):
        return False
    try:
        params = {
            "owner_id": -int(VK_GROUP_ID),
            "from_group": 1,
            "message": html_to_vk_text(text),
        }
        if image and VK_USER_TOKEN:
            try:
                params["attachments"] = vk_upload_photo(image)
            except Exception as ex:
                print("VK: не удалось загрузить картинку:", ex)
        if "attachments" not in params and link:
            params["attachments"] = link  # ВК сам сделает карточку-превью с картинкой
        try:
            vk("wall.post", **params)
        except Exception as ex:
            if "attachments" not in params:
                raise
            print("VK: не вышло с вложением, публикую только текст:", ex)
            params.pop("attachments")
            vk("wall.post", **params)
        print("VK: пост опубликован")
        return True
    except Exception as ex:
        print("VK error:", ex)
        return False


def send_post(text, image, link=None, media=None):
    """Публикует пост в Telegram, а при успехе дублирует его в группу ВК."""
    ok = send_telegram_media(text, image, media)
    if ok:
        send_vk(text, image, link)  # сбой ВК не должен повторять отправку в Telegram
    return ok


# ====== ОЧЕРЕДЬ ======
def collect_candidates(state, seen, cutoff):
    candidates = []
    for name, url in FEEDS:
        try:
            feed = feedparser.parse(url)
        except Exception as ex:
            print("Feed error", name, ex)
            continue
        for e in feed.entries[:30]:
            eid = e.get("id") or e.get("link")
            if not eid or eid in seen:
                continue
            t = entry_time(e)
            if t < cutoff:
                state["ids"].append(eid)  # старьё просто помечаем прочитанным
                seen.add(eid)
                continue
            candidates.append((t, name, e, eid))
    candidates.sort(key=lambda c: c[0], reverse=True)
    return candidates


def fill_queue(state, now):
    """Готовит посты (перевод и переписывание) и кладёт их в очередь."""
    if len(state["queue"]) >= MAX_QUEUE:
        return
    seen = set(state["ids"])
    candidates = collect_candidates(state, seen, now - timedelta(hours=MAX_AGE_HOURS))
    calls = 0
    for t, name, e, eid in candidates:
        if len(state["queue"]) >= MAX_QUEUE or calls >= MAX_LLM_CALLS:
            break
        link = e.get("link", "")
        video = is_video(link)
        recent = state["titles"]
        try:
            calls += 1
            post = rewrite(clean(e.get("title")), clean(e.get("summary") or ""), name, video, recent)
        except Exception as ex:
            print("LLM error:", ex)
            break  # скорее всего лимит или сбой: попробуем в следующий запуск
        time.sleep(4)  # бесплатный тариф ограничивает запросы в минуту
        state["ids"].append(eid)
        if not post:
            continue
        if video:
            post += f'\n\n<a href="{html.escape(link, quote=True)}">Смотреть трейлер</a>'
        post += f"\n\n{SIGNATURE}"
        image = None if video else find_image(e, link)
        media = find_post_media(e, link, image)
        state["queue"].append({"post": post, "image": image, "link": link, "media": media, "ts": now.isoformat(), "tries": 0})
        state["titles"].append(re.sub(r"<[^>]+>", "", post.split("\n")[0]))


def post_parts(post):
    """Достаёт из готового поста заголовок и краткое описание без хэштегов, ссылок и подписи."""
    lines = [re.sub(r"<[^>]+>", "", l).strip() for l in post.split("\n")]
    lines = [l for l in lines if l and not l.startswith("#") and l != SIGNATURE and l != "Смотреть трейлер"]
    if not lines:
        return "", ""
    return lines[0], " ".join(lines[1:])[:220]


def maybe_queue_digest(state, now):
    """В воскресенье вечером готовит пост «Итоги недели» и ставит его первым в очередь."""
    local = now.astimezone(MSK)
    if local.weekday() != DIGEST_WEEKDAY or local.hour < DIGEST_HOUR:
        return
    iso = local.isocalendar()
    week_id = f"{iso[0]}-W{iso[1]}"
    if state.get("last_digest") == week_id:
        return
    week_ago = now - timedelta(days=7)
    posts = [p for p in state["published"] if datetime.fromisoformat(p["ts"]) >= week_ago]
    if len(posts) < DIGEST_MIN_POSTS:
        state["last_digest"] = week_id
        return
    lines = "\n".join(f"- {p['title']}: {p['body']}" for p in posts[-60:])
    prompt = f"""Ты редактор русскоязычного Telegram-канала про игровую индустрию.
Ниже посты канала за неделю (заголовок: описание).

{lines}

Задача: составь пост «Итоги недели». Выбери 5-7 самых важных событий (не повторяй одно и то же), по каждому одно короткое предложение своими словами.
Формат: первая строка <b>Итоги недели</b>, пустая строка, затем нумерованный список (1., 2., ...), одно событие на строку.
Разрешён только тег <b>. Без markdown. Весь текст до 1200 символов.
В конце, после пустой строки, одна строка: #итогинедели
Отвечай только текстом поста."""
    try:
        text = ask_llm(prompt, validator=lambda value: complete_post(value, digest=True)).strip()
    except Exception as ex:
        print("LLM error (digest):", ex)
        return  # попробуем в следующий запуск, пока не кончилось воскресенье
    if not text:
        return
    text += f"\n\n{SIGNATURE}"
    state["queue"].insert(0, {"post": text, "image": None, "ts": now.isoformat(), "tries": 0, "digest": True})
    state["last_digest"] = week_id
    print("Дайджест поставлен в очередь")


QUIET_START = os.getenv("QUIET_START", "23:30")  # начало тихих часов, по Москве
QUIET_END = os.getenv("QUIET_END", "08:00")      # конец тихих часов, по Москве
QUEUE_MAX_AGE_HOURS = max(QUEUE_MAX_AGE_HOURS, 16)  # ночью посты ждут дольше


def to_minutes(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def in_quiet_hours(now):
    """True, если сейчас (по Москве) идут тихие часы."""
    local = now.astimezone(MSK)
    cur = local.hour * 60 + local.minute
    a, b = to_minutes(QUIET_START), to_minutes(QUIET_END)
    if a == b:
        return False
    return (a <= cur < b) if a < b else (cur >= a or cur < b)


def publish_due(state, now):
    """Публикует один пост из очереди: не в тихие часы и не чаще заданной паузы."""
    if not state["queue"]:
        print("Очередь пуста")
        return
    if in_quiet_hours(now):
        print("Тихие часы, публикация отложена. В очереди:", len(state["queue"]))
        return
    last = state.get("last_post")
    need = timedelta(minutes=max(POST_INTERVAL_MIN - 5, 0))
    if last and now - datetime.fromisoformat(last) < need:
        print("Ещё рано публиковать, в очереди:", len(state["queue"]))
        return
    while state["queue"] and not valid_queued_post(state["queue"][0]):
        rejected = state["queue"].pop(0)
        print("Пропущен неполный пост из очереди:", post_parts(rejected["post"])[0])
        if rejected.get("digest"):
            state["last_digest"] = None
    if not state["queue"]:
        return
    item = state["queue"][0]
    if send_post(item["post"], item["image"], item.get("link"), item.get("media")):
        state["queue"].pop(0)
        state["last_post"] = now.isoformat()
        if not item.get("digest"):
            title, body = post_parts(item["post"])
            state["published"].append({"ts": now.isoformat(), "title": title, "body": body})
        print("Опубликован пост, осталось в очереди:", len(state["queue"]))
    else:
        item["tries"] = item.get("tries", 0) + 1
        if item["tries"] >= 3:
            state["queue"].pop(0)  # не блокируем очередь из-за проблемного поста

# ====== НАДЁЖНЫЙ ЗАПРОС К ИИ (повторы и запасные модели) ======
GEMINI_FALLBACKS = ["gemini-2.5-flash", "gemini-flash-latest", "gemini-2.5-flash-lite"]


def ask_llm(prompt, json_mode=False, validator=None):
    """Повторяем запрос при сбоях или неполном ответе, затем пробуем резервные модели."""
    if not GEMINI_KEY:
        import anthropic

        client = anthropic.Anthropic()
        last = None
        for wait in (0, 8, 20):
            time.sleep(wait)
            msg = client.messages.create(
                model=CLAUDE_MODEL, max_tokens=1500, messages=[{"role": "user", "content": prompt}]
            )
            result = "".join(block.text for block in msg.content if block.type == "text")
            if msg.stop_reason == "end_turn" and result.strip() and (validator is None or validator(result)):
                return result
            last = f"stop_reason={msg.stop_reason}, неполный или некорректный ответ"
            print("Claude:", last)
        raise RuntimeError(f"Claude не вернул полный ответ: {last}")
    primary = pick_gemini_model()
    models = [primary] + [m for m in GEMINI_FALLBACKS if m != primary]
    last = None
    for model in models:
        for wait in (0, 8, 20):
            time.sleep(wait)
            try:
                r = requests.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                    headers={"x-goog-api-key": GEMINI_KEY},
                    json={"contents": [{"parts": [{"text": prompt}]}],
                          **({"generationConfig": {"responseMimeType": "application/json",
                                                   "maxOutputTokens": 8192}} if json_mode else {})},
                    timeout=90,
                )
            except requests.RequestException as ex:
                last = ex
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                last = f"{model}: {r.status_code}"
                print(f"Gemini {model} занят ({r.status_code}), жду и пробую снова")
                continue
            if r.status_code == 404:
                last = f"{model}: нет такой модели"
                break  # сразу к следующей модели
            r.raise_for_status()
            candidates = r.json().get("candidates") or []
            candidate = candidates[0] if candidates else {}
            reason = candidate.get("finishReason", "")
            parts = candidate.get("content", {}).get("parts", [])
            result = "".join(part.get("text", "") for part in parts if not part.get("thought"))
            if reason != "STOP" or not result.strip():
                last = f"{model}: неполный ответ, finishReason={reason}"
                print(last)
                continue
            if validator is not None and not validator(result):
                last = f"{model}: ответ не прошёл проверку целостности поста"
                print(last)
                continue
            if json_mode:
                try:
                    parsed = json.loads(result)
                    if not isinstance(parsed, dict):
                        raise ValueError("JSON root is not an object")
                except (ValueError, TypeError) as ex:
                    last = f"{model}: некорректный JSON: {ex}"
                    print(last)
                    continue
            return result
    raise RuntimeError(f"Gemini недоступен: {last}")
    
def main():
    state = load_state()
    now = datetime.now(timezone.utc)
    fresh = timedelta(hours=QUEUE_MAX_AGE_HOURS)
    state["queue"] = [q for q in state["queue"] if now - datetime.fromisoformat(q["ts"]) < fresh]
    state["published"] = [
        p for p in state["published"] if now - datetime.fromisoformat(p["ts"]) < timedelta(days=8)
    ]
    fill_queue(state, now)
    maybe_queue_digest(state, now)
    publish_due(state, now)
    save_state(state)


if __name__ == "__main__":
    main()
