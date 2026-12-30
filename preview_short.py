"""Безопасная сборка тестового Shorts без отправки в Telegram и без изменения state-файлов."""
import os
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

    item, data = video.write_script(items)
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
        if clip:
            overlay = os.path.join(work, "overlay.png")
            video.make_overlay(data["screen_title"], channel, overlay)
            video.render_clip(clip, overlay, subs, audio, total, out)
        else:
            video.render(bg, fg, subs, audio, total, out)

        cover_path = os.path.join(work, "cover.jpg")
        try:
            cover_text = video.cover_text(data)
        except Exception as ex:
            print("Текст обложки ИИ недоступен, использую заголовок:", ex)
            cover_text = None
        video.make_cover(img, data["screen_title"], channel, cover_path, cover_text)

        shutil.copy2(out, "preview_output/gamefirst-preview.mp4")
        shutil.copy2(cover_path, "preview_output/gamefirst-cover.jpg")

    print("PREVIEW_READY: видео и обложка сохранены. Публикации и отправки не выполнялись.")


if __name__ == "__main__":
    main()
