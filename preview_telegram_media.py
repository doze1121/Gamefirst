"""Read-only live preview: no AI calls, no Telegram/VK, no state writes."""
import os
import json
from datetime import datetime, timezone, timedelta
from html import escape

os.environ["TELEGRAM_TOKEN"] = "preview-only"
os.environ["TELEGRAM_CHANNEL"] = "@preview-only"
import bot

def main():
    os.makedirs("telegram_preview", exist_ok=True)
    now = datetime.now(timezone.utc)
    candidates = bot.collect_candidates({"ids": []}, set(), now - timedelta(hours=48))
    results = []
    counts = {}
    for _, source, entry, _ in candidates[:24]:
        link = entry.get("link", "")
        if not link:
            continue
        try:
            image = bot.find_image(entry, link)
            media = bot.find_post_media(entry, link, image)
            images = list(dict.fromkeys(([image] if image else []) + media["images"]))[:4]
            kind = "video" if media["videos"] or media.get("streams") else "youtube-preview" if media["embeds"] else "album" if len(images) >= 2 else "photo" if images else "text"
            row = {"source": source, "title": bot.clean(entry.get("title")), "link": link,
                   "format_candidate": kind, "videos": media["videos"], "streams": media.get("streams", []), "embeds": media["embeds"], "images": images}
            if (media["videos"] or media.get("streams")) and not any(x.get("download_attempted") for x in results):
                import tempfile
                import shutil
                with tempfile.TemporaryDirectory() as work:
                    row["download_attempted"] = True
                    path = bot.download_article_video((media["videos"] + media.get("streams", []))[0], work, native_only=True)
                    row["download_ok"] = bool(path)
                    print("NATIVE_DOWNLOAD", row["download_ok"])
                    if path:
                        shutil.copy2(path, "telegram_preview/article.mp4")
                        row["local_video"] = "article.mp4"
                        row["format_candidate"] = kind = "video"
            results.append(row)
            counts[kind] = counts.get(kind, 0) + 1
            print("MEDIA_PREVIEW", json.dumps(row, ensure_ascii=False))
        except Exception as ex:
            print("PREVIEW_ERROR", source, type(ex).__name__)
    with open("telegram_preview/results.json", "w", encoding="utf-8") as f:
        json.dump({"counts": counts, "items": results}, f, ensure_ascii=False, indent=2)
    cards = []
    for item in results:
        media = ""
        if item.get("local_video"):
            media = '<video controls preload="metadata" src="article.mp4"></video>'
        elif item["videos"]:
            media = '<video controls preload="none" src="' + escape(item["videos"][0], quote=True) + '"></video>'
        else:
            media = "".join('<img loading="lazy" src="' + escape(u, quote=True) + '">' for u in item["images"])
        if item["embeds"]:
            media += '<p><a href="' + escape(item["embeds"][0], quote=True) + '">Смотреть видео</a></p>'
        cards.append('<article><small>' + escape(item["source"] + " · " + item["format_candidate"]) + '</small>' + media + '<h3>' + escape(item["title"]) + '</h3><a href="' + escape(item["link"], quote=True) + '">Источник</a></article>')
    with open("telegram_preview/index.html", "w", encoding="utf-8") as f:
        f.write('<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Gamefirst media preview</title><style>body{background:#e8edf2;font:16px system-ui;max-width:620px;margin:20px auto;padding:10px}article{background:white;border-radius:12px;padding:12px;margin:16px 0}img,video{max-width:100%;border-radius:8px;display:block;margin:6px 0}small{color:#536575}a{color:#176ab0}</style><h1>Gamefirst — медиатест</h1><p>Предварительный формат. Заголовки оригинальные; медиа загружаются с сайтов. Отправки в Telegram не было.</p>' + "".join(cards))
    print("MEDIA_TOTALS", json.dumps(counts))
    if not results:
        raise RuntimeError("No RSS news previews found")

if __name__ == "__main__":
    main()
