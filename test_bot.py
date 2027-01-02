import os
import unittest
import tempfile
from datetime import datetime, timezone
from unittest.mock import Mock, patch

os.environ.setdefault("TELEGRAM_TOKEN", "test-token")
os.environ.setdefault("TELEGRAM_CHANNEL", "@test")
import bot
import video

BROKEN = "<b>Конец сказки для NIKKE</b>\n\nВ GODDESS OF VICTORY: NIKKE стартовало новогоднее обновление с трогательным сюжетным собы"
VALID = "<b>Новогоднее обновление</b>\n\nВ NIKKE стартовало новое сюжетное событие.\n\n#новости"


def response(text, reason="STOP", parts=None):
    value = Mock(status_code=200)
    value.json.return_value = {"candidates": [{"finishReason": reason, "content": {
        "parts": parts if parts is not None else [{"text": text}]}}]}
    return value


class PostIntegrityTests(unittest.TestCase):
    def test_incomplete_gemini_response_is_retried(self):
        with patch.object(bot, "GEMINI_KEY", "fake"), patch.object(bot, "pick_gemini_model", return_value="primary"), patch.object(bot.time, "sleep"), patch.object(bot.requests, "post", side_effect=[response(BROKEN, "MAX_TOKENS"), response(VALID)]):
            self.assertEqual(bot.ask_llm("test"), VALID)

    def test_reason_stop_but_incomplete_news_is_retried(self):
        with patch.object(bot, "GEMINI_KEY", "fake"), patch.object(bot, "pick_gemini_model", return_value="primary"), patch.object(bot.time, "sleep"), patch.object(bot.requests, "post", side_effect=[response(BROKEN), response(VALID)]):
            self.assertEqual(bot.rewrite("title", "source", "test", False, []), VALID)

    def test_invalid_queued_news_never_reaches_publication(self):
        now = datetime(2027, 1, 1, 15, tzinfo=timezone.utc)
        state = {"queue": [{"post": BROKEN + "\n\n" + bot.SIGNATURE, "image": None}, {"post": VALID + "\n\n" + bot.SIGNATURE, "image": None}], "published": [], "last_post": None}
        with patch.object(bot, "in_quiet_hours", return_value=False), patch.object(bot, "send_post", return_value=True) as send:
            bot.publish_due(state, now)
        self.assertEqual(send.call_args.args[0], VALID + "\n\n" + bot.SIGNATURE)
        self.assertEqual(len(state["queue"]), 0)

    def test_gemini_combines_visible_text_parts(self):
        parts = [{"text": "internal", "thought": True}, {"text": "first "}, {"text": "second"}]
        with patch.object(bot, "GEMINI_KEY", "fake"), patch.object(bot, "pick_gemini_model", return_value="primary"), patch.object(bot.time, "sleep"), patch.object(bot.requests, "post", return_value=response("", parts=parts)):
            self.assertEqual(bot.ask_llm("test"), "first second")

    def test_invalid_sentence_even_with_hashtag_is_retried(self):
        with patch.object(bot, "GEMINI_KEY", "fake"), patch.object(bot, "pick_gemini_model", return_value="primary"), patch.object(bot.time, "sleep"), patch.object(bot.requests, "post", side_effect=[response(BROKEN + "\n\n#новости"), response(VALID)]):
            self.assertEqual(bot.rewrite("title", "source", "test", False, []), VALID)

    def test_switches_to_backup_model_after_three_incomplete_responses(self):
        with patch.object(bot, "GEMINI_KEY", "fake"), patch.object(bot, "pick_gemini_model", return_value="primary"), patch.object(bot, "GEMINI_FALLBACKS", ["backup"]), patch.object(bot.time, "sleep"), patch.object(bot.requests, "post", side_effect=[response(BROKEN)] * 3 + [response(VALID)]) as post:
            self.assertEqual(bot.rewrite("title", "source", "test", False, []), VALID)
            self.assertIn("/backup:generateContent", post.call_args.args[0])

    def test_all_invalid_responses_raise_instead_of_returning_partial_post(self):
        with patch.object(bot, "GEMINI_KEY", "fake"), patch.object(bot, "pick_gemini_model", return_value="primary"), patch.object(bot, "GEMINI_FALLBACKS", ["backup"]), patch.object(bot.time, "sleep"), patch.object(bot.requests, "post", return_value=response(BROKEN)):
            with self.assertRaises(RuntimeError):
                bot.rewrite("title", "source", "test", False, [])

    def test_trailer_with_link_and_digest_with_signature_pass_queue_validation(self):
        trailer = VALID.replace("#новости", "#трейлер") + '\n\n<a href="https://example.com">Смотреть трейлер</a>\n\n' + bot.SIGNATURE
        digest = "<b>Итоги недели</b>\n\n1. Вышла игра.\n2. Вышло обновление.\n\n#итогинедели\n\n" + bot.SIGNATURE
        self.assertTrue(bot.valid_queued_post({"post": trailer}))
        self.assertTrue(bot.valid_queued_post({"post": digest, "digest": True}))

    def test_json_retry_preserves_short_generation(self):
        with patch.object(bot, "GEMINI_KEY", "fake"), patch.object(bot, "pick_gemini_model", return_value="primary"), patch.object(bot.time, "sleep"), patch.object(bot.requests, "post", side_effect=[response('{"x":'), response('{"x": 1}')]):
            self.assertEqual(bot.ask_llm("test", json_mode=True), '{"x": 1}')

    def test_claude_truncated_text_is_retried(self):
        def message(text, reason):
            return Mock(stop_reason=reason, content=[Mock(type="text", text=text)])
        with patch.object(bot, "GEMINI_KEY", None), patch.object(bot.time, "sleep"), patch("anthropic.Anthropic") as client:
            client.return_value.messages.create.side_effect = [message(BROKEN, "max_tokens"), message(VALID, "end_turn")]
            self.assertEqual(bot.rewrite("title", "source", "test", False, []), VALID)

    def test_skip_is_accepted_without_retry(self):
        with patch.object(bot, "GEMINI_KEY", "fake"), patch.object(bot, "pick_gemini_model", return_value="primary"), patch.object(bot.time, "sleep"), patch.object(bot.requests, "post", return_value=response("SKIP")) as post:
            self.assertIsNone(bot.rewrite("title", "source", "test", False, []))
            self.assertEqual(post.call_count, 1)


class OwnerVideoMetadataTests(unittest.TestCase):
    def test_tiktok_caption_uses_title_and_tags_without_shorts(self):
        data = {"yt_title": "Новая игра удивила фанатов #Shorts", "screen_title": "Новая игра",
                "hashtags": ["#игры", "#Shorts", "#новости", "#ИГРЫ"]}
        self.assertEqual(video.tiktok_caption(data), "Новая игра удивила фанатов #игры #новости")

    def test_caption_without_hashtags(self):
        self.assertEqual(video.tiktok_caption({"yt_title": "Анонс #SHORTS", "screen_title": "Анонс"}), "Анонс")

    def test_owner_message_keeps_youtube_and_source_and_adds_tiktok(self):
        data = {"yt_title": "Анонс игры #Shorts", "screen_title": "Анонс",
                "description": "Подробности анонса.", "hashtags": ["#игры", "#новости"],
                "source_video_title": "Трейлер", "source_video_url": "https://example.com/trailer"}
        with tempfile.NamedTemporaryFile() as short, patch.object(video, "OWNER_ID", "123"), patch.object(video.requests, "post", return_value=Mock(ok=True)) as post:
            self.assertTrue(video.send_to_owner(short.name, data))
        self.assertEqual(post.call_count, 2)
        message = post.call_args.kwargs["data"]["text"]
        self.assertIn("YouTube — название:\nАнонс игры #Shorts", message)
        self.assertIn("YouTube — описание:\nПодробности анонса.", message)
        self.assertIn("TikTok — название и хэштеги:\nАнонс игры #игры #новости", message)
        self.assertIn("https://example.com/trailer", message)
        self.assertNotIn("Instagram", message)
        self.assertEqual(message.count("Подробности анонса."), 1)


if __name__ == "__main__":
    unittest.main()
