"""Безопасная сборка тестового Shorts без отправки в Telegram и без изменения state-файлов."""
import os
import json
import shutil
import tempfile
from datetime import datetime, timezone

import video


def main():
    os.makedirs("preview_output", exist_ok=True)
    video.ensure_ffmpeg()
    video.FONT_BOLD = video.find_font(True)
    video.FONT_REG = video.find_font(False)

    state = video.load_state()
    items = video.gather(state, datetime.now(timezone.utc))
    if not items:
        raise RuntimeError("Не нашёл свежих новостей за последние 18 часов.")

    results = []
    used = set()
    for category, label in [
        ("game", "новость о конкретной игре, кроме GTA VI"),
        ("industry", "новость об игровой индустрии, компании или платформе, не о конкретной игре"),
        ("gta6", "новость о GTA VI"),
    ]:
        pool = [i for i in items if i["id"] not in used
                and video.is_gta6(i["title"] + " " + i["text"]) == (category == "gta6")]
        try:
            if not pool:
                raise RuntimeError("Нет подходящей свежей новости")
            for attempt in range(4):
                item, data = video._script_avoiding(pool, [], label)
                game = str(data.get("game_en", "")).strip()
                if category == "gta6" or bool(game) == (category == "game"):
                    break
                pool = [i for i in pool if i["id"] != item["id"]]
                if not pool:
                    raise RuntimeError("Нет новости нужной категории")
            else:
                raise RuntimeError("Не удалось выбрать категорию")
            used.add(item["id"])
            build_one(item, data, category)
            results.append({"category": category, "title": item["title"], "status": "ok"})
        except Exception as ex:
            print(category, ":", ex)
            results.append({"category": category, "status": "failed", "error": str(ex)})
    with open("preview_output/results.json", "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    if not any(r["status"] == "ok" for r in results):
        raise RuntimeError("Ни один тестовый ролик не создан")


def build_one(item, data, category):
    print("ТЕСТОВАЯ НОВОСТЬ:", item["title"])
    print("СЦЕНАРИЙ:", data["script"])

    img_url = video.bot.find_image(item["entry"], item["link"])
    img = video.load_image(img_url) or video.placeholder()
    channel = video.bot.TG_CHAT if str(video.bot.TG_CHAT).startswith("@") else ""

    with tempfile.TemporaryDirectory() as work:
        bg = os.path.join(work, "bg.png")
        fg = os.path.join(work, "fg.png")
        video.make_background(img, data["screen_title"], channel, bg)
        video.make_foreground(img, fg)
        audio, parts = video.synthesize(data["script"], work)
        subs = video.build_subs(parts, work)
        total = video.duration(audio) + 1.0
        out = os.path.join(work, "gamefirst-preview.mp4")

        clip, source_video = video.get_game_clip(
            str(data.get("game_en", "")).strip(),
            total,
            work,
            item["title"] + " " + item["text"],
        )
        if not clip and category != "gta6":
            clip = video.article_clip(item, total, work)
        print("VIDEO_SOURCE:", source_video, "clip:", bool(clip))
        if clip:
            overlay = os.path.join(work, "overlay.png")
            video.make_overlay(data["screen_title"], channel, overlay)
            video.render_clip(clip, overlay, subs, audio, total, out)
        else:
            video.render(bg, fg, subs, audio, total, out)

        qc = video.validate_short(out, total)
        with open(f"preview_output/{category}-qc.json", "w", encoding="utf-8") as f:
            json.dump(qc, f, ensure_ascii=False, indent=2)
        cover_path = os.path.join(work, "cover.jpg")
        try:
            cover_text = video.cover_text(data)
        except Exception as ex:
            print("Текст обложки ИИ недоступен, использую заголовок:", ex)
            cover_text = None
        video.make_cover(img, data["screen_title"], channel, cover_path, cover_text)

        shutil.copy2(out, f"preview_output/{category}-preview.mp4")
        shutil.copy2(cover_path, f"preview_output/{category}-cover.jpg")

    print("PREVIEW_READY: видео и обложка сохранены. Публикации и отправки не выполнялись.")


if __name__ == "__main__":
    main()
