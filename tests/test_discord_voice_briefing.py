# -*- coding: utf-8 -*-
"""Unit tests for discord_voice_briefing.py (Mai 1.16x primary + edge-tts fallback)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import discord_voice_briefing as dvb


class TestDiscordVoiceBriefing(unittest.TestCase):
    def test_ssot_mai_defaults(self) -> None:
        self.assertEqual(dvb.AIVIS_MODEL_UUID, "e9339137-2ae3-4d41-9394-fb757a7e61e6")
        self.assertEqual(dvb.AIVIS_STYLE_NAME, "ノーマル")
        self.assertEqual(dvb.AIVIS_FALLBACK_SPEAKER_ID, 1431611904)
        self.assertAlmostEqual(dvb.AIVIS_SPEED_SCALE, 1.16, places=2)
        self.assertAlmostEqual(dvb.AIVIS_INTONATION_SCALE, 0.95, places=2)
        self.assertAlmostEqual(dvb.AIVIS_PAUSE_SEC, 0.18, places=2)

    def test_split_speech_sentences_preserves_content_and_bounds(self) -> None:
        long_clause = "あ" * 200 + "、" + "い" * 50 + "。"
        text = "こんにちは！\n今日は良い天気です。テストですか？\n\n" + long_clause
        parts = dvb.split_speech_sentences(text, max_chars=80)
        self.assertGreaterEqual(len(parts), 5)
        for p in parts:
            self.assertGreater(len(p), 0)
            self.assertLessEqual(len(p), 80)
        self.assertEqual("".join(parts), text.replace("\n", ""))

    def test_split_discord_text_respects_limit_including_megaline(self) -> None:
        lines = [f"行{i}: " + ("X" * 100) for i in range(30)]
        lines.append("Y" * 2500)
        text = "\n".join(lines)
        chunks = dvb.split_discord_text(text, max_chars=1900)
        self.assertGreaterEqual(len(chunks), 3)
        for ch in chunks:
            self.assertLessEqual(len(ch), 1900)
            self.assertGreater(len(ch), 0)

    def test_synthesize_briefing_falls_back_to_edge_tts_when_aivis_offline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_mp3 = Path(td) / "out.mp3"
            with patch.object(dvb, "ensure_aivis_engine_running", return_value=False), patch.object(
                dvb, "synthesize_edge_tts_mp3", return_value=out_mp3
            ) as mock_edge:
                path, label = dvb.synthesize_briefing_mp3("テストです。", out_mp3)
                self.assertEqual(path, out_mp3)
                self.assertIn("edge-tts", label)
                mock_edge.assert_called_once()

    def test_send_briefing_uses_payload_json_and_never_leaks_webhook_on_error(self) -> None:
        secret_url = "https://discord.com/api/webhooks/123456789/SUPER_SECRET_TOKEN"
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cred = td_path / "cred.json"
            cred.write_text(json.dumps({"webhooks": {"test4_backtest": secret_url}}), encoding="utf-8")
            mp3 = td_path / "sample.mp3"
            mp3.write_bytes(b"ID3fake")

            # Error path must not leak secret_url
            bad_resp = MagicMock(status_code=500)
            with patch.object(dvb.requests, "post", return_value=bad_resp):
                with self.assertRaises(RuntimeError) as ctx:
                    dvb.send_briefing_to_discord(mp3, "cap", "body", cred_path=cred)
                self.assertNotIn("SUPER_SECRET_TOKEN", str(ctx.exception))

            # Happy path uses payload_json for both audio and text
            ok_resp = MagicMock(status_code=200)
            with patch.object(dvb.requests, "post", return_value=ok_resp) as mock_post:
                statuses = dvb.send_briefing_to_discord(mp3, "日本語テスト", "本文1\n本文2", cred_path=cred)
                self.assertEqual(statuses, [200, 200])
                self.assertEqual(mock_post.call_count, 2)
                for call in mock_post.call_args_list:
                    self.assertIn("payload_json", call.kwargs["data"])
                    payload = json.loads(call.kwargs["data"]["payload_json"])
                    self.assertIn("content", payload)


if __name__ == "__main__":
    unittest.main()
