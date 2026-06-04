import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import app


class ConfigTests(unittest.TestCase):
    def test_merge_config_ignores_malformed_sections(self):
        merged = app.normalize_config({
            "server": "bad",
            "refresh": {"interval_seconds": "90"},
            "codex": {"source": "unknown", "session_file_limit": "bad"},
            "display": {"text_scale_percent": "999"},
        })

        self.assertEqual(merged["server"]["port"], 8080)
        self.assertEqual(merged["refresh"]["interval_seconds"], 90)
        self.assertEqual(merged["codex"]["source"], "auto")
        self.assertEqual(merged["codex"]["session_file_limit"], 10)
        self.assertEqual(merged["display"]["text_scale_percent"], 500)

    def test_percent_left_from_used_clamps_values(self):
        self.assertEqual(app.percent_left_from_used(25), 75)
        self.assertEqual(app.percent_left_from_used(-10), 100)
        self.assertEqual(app.percent_left_from_used(150), 0)
        self.assertIsNone(app.percent_left_from_used("NaN"))


class RenderingTests(unittest.TestCase):
    def test_dashboard_has_core_usage_without_status_board(self):
        usage = app.CodexUsage()
        usage.five_hour_percent_left = 60
        usage.weekly_percent_left = 80
        usage.source = "session"
        usage.last_updated = "2026-06-03 08:00:00"

        html = app.generate_main_html(usage)

        self.assertIn("Codex 余量", html)
        self.assertIn("5 小时额度", html)
        self.assertIn("周额度", html)
        self.assertIn("近 24 小时 Token", html)
        self.assertNotIn("当前任务", html)
        self.assertNotIn("/api/status", html)

    def test_status_text_is_plain_usage_summary(self):
        usage = app.CodexUsage()
        usage.five_hour_percent_left = 40
        usage.weekly_percent_left = 70
        text = app.generate_status_text(usage)

        self.assertIn("InkDash Lite", text)
        self.assertIn("5 小时额度：40%", text)
        self.assertIn("周额度：70%", text)


class SessionParsingTests(unittest.TestCase):
    def test_session_fallback_reads_rate_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            sessions = home / "sessions"
            sessions.mkdir()
            event = {
                "type": "event_msg",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "payload": {
                    "type": "token_count",
                    "rate_limits": {
                        "primary": {
                            "window_minutes": 300,
                            "used_percent": 20,
                            "resets_at": 1893456000,
                        },
                        "secondary": {
                            "window_minutes": 10080,
                            "used_percent": 35,
                            "resets_at": 1893456000,
                        },
                        "plan_type": "plus",
                    },
                },
            }
            (sessions / "session.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")

            usage = app.fetch_codex_status_session(home)

            self.assertEqual(usage.five_hour_percent_left, 80)
            self.assertEqual(usage.weekly_percent_left, 65)
            self.assertEqual(usage.plan_type, "Plus")

    def test_local_token_usage_windows(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            sessions = home / "sessions"
            sessions.mkdir()
            now = datetime.now(timezone.utc)
            event = {
                "type": "event_msg",
                "timestamp": (now - timedelta(hours=1)).isoformat(),
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {
                            "input_tokens": 100,
                            "cached_input_tokens": 25,
                            "output_tokens": 50,
                            "reasoning_output_tokens": 10,
                            "total_tokens": 160,
                        }
                    },
                },
            }
            (sessions / "tokens.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")

            usage = app.compute_local_token_usage(home, now=now, session_file_limit=10)

            self.assertEqual(usage["windows"]["24h"]["total_tokens"], 160)
            self.assertEqual(usage["windows"]["7d"]["total_tokens"], 160)
            self.assertEqual(usage["windows"]["24h"]["cache_hit_percent"], 25.0)


if __name__ == "__main__":
    unittest.main()
