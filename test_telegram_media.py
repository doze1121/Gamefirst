import os
import unittest
from unittest.mock import patch, Mock

os.environ["TELEGRAM_TOKEN"] = "test-only"
os.environ["TELEGRAM_CHANNEL"] = "@test-only"
import bot


def response(status=200):
    return Mock(ok=status == 200, status_code=status)


class MediaTests(unittest.TestCase):
    def test_extract_article(self):
        page = response()
        page.text = '''
        <video src="https://ads.example/ad.mp4"></video>
        <article><video><source src="/trailer.mp4"></video>
        <iframe src="https://www.youtube.com/embed/example"></iframe>
        <img src="/one.jpg" width="800">
        <img src="/two.jpg" width="1000"></article>
        '''
        with patch.object(bot.requests, "get", return_value=page):
            media = bot.find_post_media({}, "https://news.example/story")
        self.assertEqual(media["videos"], ["https://news.example/trailer.mp4"])
        self.assertEqual(len(media["images"]), 2)
        self.assertEqual(len(media["embeds"]), 1)

    def test_video_priority(self):
        with patch.object(bot, "tg", return_value=response()) as tg:
            self.assertTrue(bot.send_telegram_media("News", "https://news.example/photo.jpg",
                {"videos": ["https://news.example/trailer.mp4"]}))
        self.assertEqual(tg.call_args.args[0], "sendVideo")

    def test_video_rejected_fallback(self):
        with patch.object(bot, "tg", side_effect=[response(400), response()]) as tg:
            self.assertTrue(bot.send_telegram_media("News", "https://news.example/photo.jpg",
                {"videos": ["https://news.example/trailer.mp4"]}))
        self.assertEqual([x.args[0] for x in tg.call_args_list], ["sendVideo", "sendPhoto"])

    def test_album(self):
        with patch.object(bot, "tg", return_value=response()) as tg:
            self.assertTrue(bot.send_telegram_media("News", None,
                {"images": ["https://news.example/a.jpg", "https://news.example/b.jpg"]}))
        self.assertEqual(tg.call_args.args[0], "sendMediaGroup")
        import json
        album = json.loads(tg.call_args.kwargs["media"])
        self.assertEqual(album[0]["caption"], "News")
        self.assertNotIn("caption", album[1])

    def test_embed_link_fallback(self):
        with patch.object(bot, "download_article_video", return_value=None), patch.object(bot, "tg", return_value=response()) as tg:
            self.assertTrue(bot.send_telegram_media("News", "https://news.example/photo.jpg",
                {"embeds": ["https://www.youtube.com/embed/example"]}))
        self.assertEqual(tg.call_args.args[0], "sendPhoto")
        self.assertIn("Смотреть видео", tg.call_args.kwargs["caption"])

    def test_native_stream_upload(self):
        with patch.object(bot, "download_article_video", return_value="/tmp/article.mp4") as download, patch.object(bot, "upload_article_video", return_value=response()) as upload, patch.object(bot, "tg") as tg:
            self.assertTrue(bot.send_telegram_media("News", None, {"streams": ["https://news.example/video.m3u8"]}))
        self.assertEqual(download.call_args.args[0], "https://news.example/video.m3u8")
        upload.assert_called_once()
        tg.assert_not_called()

    def test_native_player(self):
        page = response()
        page.text = '<article><div data-hls="https://cdn.example/video.m3u8"></div><aside><video src="/unrelated.mp4"></video></aside></article>'
        with patch.object(bot.requests, "get", return_value=page):
            media = bot.find_post_media({}, "https://news.example/story")
        self.assertEqual(media["streams"], ["https://cdn.example/video.m3u8"])
        self.assertEqual(media["videos"], [])

    def test_external_embed_preview_above_text(self):
        import json
        with patch.object(bot, "download_article_video") as download, patch.object(bot, "tg", return_value=response()) as tg:
            self.assertTrue(bot.send_telegram_media("News", "https://news.example/photo.jpg",
                {"embeds": ["https://www.youtube.com/watch?v=ZZPt34BFNOQ"]}))
        download.assert_not_called()
        self.assertEqual(tg.call_args.args[0], "sendMessage")
        self.assertEqual(tg.call_args.kwargs["text"], "News")
        self.assertEqual(json.loads(tg.call_args.kwargs["link_preview_options"]), {
            "is_disabled": False, "url": "https://www.youtube.com/watch?v=ZZPt34BFNOQ",
            "prefer_large_media": True, "show_above_text": True})

    def test_preview_rejected_fallback(self):
        with patch.object(bot, "tg", side_effect=[response(400), response()]) as tg:
            self.assertTrue(bot.send_telegram_media("News", "https://news.example/photo.jpg",
                {"embeds": ["https://www.youtube.com/watch?v=ZZPt34BFNOQ"]}))
        self.assertEqual([x.args[0] for x in tg.call_args_list], ["sendMessage", "sendPhoto"])
        self.assertIn("Смотреть видео", tg.call_args.kwargs["caption"])

    def test_article_youtube_figure(self):
        page = response()
        page.text = '<article><figure class="youtube with-primis" data-videoid="ZZPt34BFNOQ"></figure><aside><figure class="youtube" data-videoid="8i2vvu-qeBQ"></figure></aside></article>'
        with patch.object(bot.requests, "get", return_value=page):
            media = bot.find_post_media({}, "https://www.nintendolife.com/news/example")
        self.assertEqual(media["embeds"], ["https://www.youtube.com/watch?v=ZZPt34BFNOQ"])

    def test_article_body_without_article_tag(self):
        page = response()
        page.text = '<main><div class="article-body"><figure class="youtube" data-videoid="ZZPt34BFNOQ"></figure></div><div class="related"><div class="article-body"><figure class="youtube" data-videoid="8i2vvu-qeBQ"></figure></div></div></main>'
        with patch.object(bot.requests, "get", return_value=page):
            media = bot.find_post_media({}, "https://www.nintendolife.com/news/example")
        self.assertEqual(media["embeds"], ["https://www.youtube.com/watch?v=ZZPt34BFNOQ"])

    def test_gematsu_entry_content(self):
        page = response()
        page.text = '<div class="entry-content"><iframe src="https://www.youtube.com/embed/OHRt2vSwaGs?feature=oembed"></iframe></div>'
        with patch.object(bot.requests, "get", return_value=page):
            media = bot.find_post_media({}, "https://www.gematsu.com/example")
        self.assertEqual(media["embeds"], ["https://www.youtube.com/watch?v=OHRt2vSwaGs"])

    def test_reject_unrelated_download_host(self):
        self.assertIsNone(bot.download_article_video("https://news.example/other", "/tmp"))

    def test_ambiguous_error(self):
        with patch.object(bot, "tg", return_value=response(503)) as tg:
            self.assertFalse(bot.send_telegram_media("News", None,
                {"videos": ["https://news.example/trailer.mp4"]}))
        self.assertEqual(tg.call_count, 1)

    def test_legacy_post(self):
        with patch.object(bot, "tg", return_value=response()) as tg:
            self.assertTrue(bot.send_telegram_media("News", "https://news.example/a.jpg"))
        self.assertEqual(tg.call_args.args[0], "sendPhoto")


if __name__ == "__main__":
    unittest.main()
