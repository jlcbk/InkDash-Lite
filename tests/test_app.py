import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import app


class ConfigTests(unittest.TestCase):
    def test_merge_config_ignores_malformed_sections(self):
        merged = app.normalize_config({
            "server": "bad",
            "refresh": {"interval_seconds": "90"},
            "codex": {"source": "unknown", "session_file_limit": "bad"},
            "z_ai": {"enabled": "yes", "region": "unknown", "api_key": " token "},
            "display": {"text_scale_percent": "999"},
        })

        self.assertEqual(merged["server"]["port"], 8080)
        self.assertEqual(merged["refresh"]["interval_seconds"], 90)
        self.assertEqual(merged["codex"]["source"], "auto")
        self.assertEqual(merged["codex"]["session_file_limit"], 10)
        self.assertTrue(merged["z_ai"]["enabled"])
        self.assertEqual(merged["z_ai"]["region"], "bigmodel-cn")
        self.assertEqual(merged["z_ai"]["api_key"], "token")
        self.assertFalse(merged["display"]["show_codex_five_hour_quota"])
        self.assertEqual(merged["display"]["text_scale_percent"], 500)

    def test_normalizes_codex_five_hour_display_setting(self):
        merged = app.normalize_config({
            "display": {"show_codex_five_hour_quota": "yes"},
        })

        self.assertTrue(merged["display"]["show_codex_five_hour_quota"])

    def test_public_config_redacts_zai_api_key(self):
        configured = app.normalize_config({
            "z_ai": {"enabled": True, "api_key": "secret-token"},
        })
        with mock.patch.object(app, "config", configured):
            public = app.public_config()

        self.assertEqual(public["z_ai"]["api_key"], "")
        self.assertTrue(public["z_ai"]["api_key_configured"])

    def test_save_config_keeps_zai_key_out_of_tracked_config(self):
        configured = app.normalize_config({
            "z_ai": {
                "enabled": True,
                "region": "global",
                "api_key": "secret-token",
            },
        })
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            app, "CONFIG_FILE", Path(tmp) / "config.json"
        ), mock.patch.object(
            app, "LOCAL_CONFIG_FILE", Path(tmp) / "config.local.json"
        ), mock.patch.object(app, "config", app.normalize_config({})):
            app.save_config(configured)
            tracked = json.loads(app.CONFIG_FILE.read_text(encoding="utf-8"))
            local = json.loads(app.LOCAL_CONFIG_FILE.read_text(encoding="utf-8"))

        self.assertNotIn("api_key", tracked["z_ai"])
        self.assertEqual(local["z_ai"]["api_key"], "secret-token")

    def test_load_config_reads_zai_key_from_local_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_file = Path(tmp) / "config.json"
            local_file = Path(tmp) / "config.local.json"
            config_file.write_text(
                json.dumps({"z_ai": {"enabled": True, "region": "global"}}),
                encoding="utf-8",
            )
            local_file.write_text(
                json.dumps({"z_ai": {"api_key": "local-secret"}}),
                encoding="utf-8",
            )
            with mock.patch.object(
                app, "CONFIG_FILE", config_file
            ), mock.patch.object(
                app, "LOCAL_CONFIG_FILE", local_file
            ):
                loaded = app.load_config()

        self.assertTrue(loaded["z_ai"]["enabled"])
        self.assertEqual(loaded["z_ai"]["api_key"], "local-secret")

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
        self.assertNotIn("5 小时额度", html)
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
        self.assertNotIn("5 小时额度", text)
        self.assertIn("周额度：70%", text)

    def test_codex_five_hour_quota_can_be_enabled(self):
        usage = app.CodexUsage()
        usage.five_hour_percent_left = 60
        usage.five_hour_reset = "12:30"
        usage.weekly_percent_left = 80
        configured = app.normalize_config({
            "display": {"show_codex_five_hour_quota": True},
        })

        with mock.patch.object(app, "config", configured):
            html = app.generate_main_html(usage)
            text = app.generate_status_text(usage)
            settings_html = app.generate_settings_html()

        self.assertIn("5 小时额度", html)
        self.assertIn("重置 12:30", html)
        self.assertIn("5 小时额度：60%", text)
        self.assertIn(
            'name="show_codex_five_hour_quota" type="checkbox" checked',
            settings_html,
        )

    def test_settings_form_updates_codex_five_hour_display_setting(self):
        with mock.patch.object(app, "config", app.normalize_config({})):
            enabled = app.config_from_form({
                "show_codex_five_hour_quota": ["on"],
            })
            disabled = app.config_from_form({})

        self.assertTrue(enabled["display"]["show_codex_five_hour_quota"])
        self.assertFalse(disabled["display"]["show_codex_five_hour_quota"])

    def test_dashboard_shows_optional_zai_limits(self):
        usage = app.CodexUsage()
        usage.weekly_percent_left = 70
        usage.zai_usage.source = "zai-api-bigmodel-cn"
        usage.zai_usage.plan_type = "Pro"
        usage.zai_usage.last_updated = "2026-07-25 10:00:00"
        usage.zai_usage.limits = [
            {
                "type": "TOKENS_LIMIT",
                "label": "5 小时额度",
                "percent_left": 75,
                "used_percent": 25.0,
                "window_minutes": 300,
                "reset": "12:30",
            },
            {
                "type": "TOKENS_LIMIT",
                "label": "周 Token",
                "percent_left": 91,
                "used_percent": 9.0,
                "window_minutes": 10080,
                "reset": "07-31 12:30",
            },
            {
                "type": "TIME_LIMIT",
                "label": "MCP 月额度",
                "percent_left": 78,
                "used_percent": 22.0,
                "window_minutes": 1,
                "reset": "",
            },
        ]

        html = app.generate_main_html(usage)
        text = app.generate_status_text(usage)

        self.assertIn("z.ai 余量", html)
        self.assertIn("5 小时额度", html)
        self.assertNotIn("周 Token", html)
        self.assertNotIn("MCP 月额度", html)
        self.assertIn("z.ai 5 小时额度：75%", text)
        self.assertNotIn("z.ai 周 Token", text)
        self.assertNotIn("z.ai MCP", text)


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

    def test_session_fallback_uses_latest_rate_limit_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            sessions = home / "sessions"
            sessions.mkdir()
            now = datetime.now(timezone.utc)

            def event(timestamp, used_percent):
                return {
                    "type": "event_msg",
                    "timestamp": timestamp.isoformat(),
                    "payload": {
                        "type": "token_count",
                        "rate_limits": {
                            "primary": {
                                "window_minutes": 300,
                                "used_percent": used_percent,
                            },
                            "secondary": {
                                "window_minutes": 10080,
                                "used_percent": used_percent,
                            },
                        },
                    },
                }

            events = [
                event(now - timedelta(hours=1), 10),
                event(now, 40),
            ]
            (sessions / "session.jsonl").write_text(
                "\n".join(json.dumps(item) for item in events) + "\n",
                encoding="utf-8",
            )

            usage = app.fetch_codex_status_session(home)

            self.assertEqual(usage.five_hour_percent_left, 60)
            self.assertEqual(usage.weekly_percent_left, 60)

    def test_weekly_only_primary_window_is_classified_as_weekly(self):
        usage = app.CodexUsage()

        app.apply_codex_rate_windows(
            usage,
            {
                "windowDurationMins": 10080,
                "usedPercent": 50,
                "resetsAt": 1893456000,
            },
            {},
        )

        self.assertEqual(usage.five_hour_percent_left, -1)
        self.assertEqual(usage.weekly_percent_left, 50)
        self.assertTrue(usage.weekly_reset)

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


class ZaiUsageTests(unittest.TestCase):
    def test_parses_five_hour_weekly_and_mcp_limits(self):
        payload = {
            "code": 200,
            "success": True,
            "data": {
                "limits": [
                    {
                        "type": "TOKENS_LIMIT",
                        "unit": 3,
                        "number": 5,
                        "percentage": 25,
                        "nextResetTime": 1775020168897,
                    },
                    {
                        "type": "TOKENS_LIMIT",
                        "unit": 6,
                        "number": 1,
                        "percentage": 9,
                        "nextResetTime": 1775588029998,
                    },
                    {
                        "type": "TIME_LIMIT",
                        "unit": 5,
                        "number": 1,
                        "usage": 1000,
                        "currentValue": 224,
                        "remaining": 776,
                        "percentage": 22,
                    },
                ],
                "planName": "Pro",
            },
        }

        usage = app.parse_zai_usage_response(payload, "bigmodel-cn")

        self.assertEqual(usage.plan_type, "Pro")
        self.assertEqual(
            [item["label"] for item in usage.limits],
            ["5 小时额度", "周 Token", "MCP 月额度"],
        )
        self.assertEqual(
            [item["percent_left"] for item in usage.limits],
            [75, 91, 78],
        )
        self.assertEqual(
            app.zai_five_hour_limit(usage)["percent_left"],
            75,
        )

    def test_rejects_response_without_five_hour_limit(self):
        payload = {
            "code": 200,
            "success": True,
            "data": {
                "limits": [{
                    "type": "TIME_LIMIT",
                    "unit": 5,
                    "number": 1,
                    "percentage": 10,
                }],
            },
        }

        with self.assertRaisesRegex(ValueError, "没有 5 小时额度"):
            app.parse_zai_usage_response(payload, "bigmodel-cn")

    def test_computes_usage_from_remaining_without_inventing_zero(self):
        raw = {
            "usage": 100,
            "currentValue": 10,
            "remaining": 80,
            "percentage": 1,
        }
        self.assertEqual(app.zai_used_percent(raw), 20)
        self.assertIsNone(app.zai_used_percent({}))

    def test_fetch_uses_bearer_token_and_selected_region(self):
        payload = {
            "code": 200,
            "success": True,
            "data": {
                "limits": [{
                    "type": "TOKENS_LIMIT",
                    "unit": 3,
                    "number": 5,
                    "percentage": 10,
                }],
            },
        }
        captured = {}

        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self):
                return json.dumps(payload).encode()

        def opener(request, timeout):
            captured["request"] = request
            captured["timeout"] = timeout
            return FakeResponse()

        configured = app.normalize_config({
            "z_ai": {
                "enabled": True,
                "region": "bigmodel-cn",
                "api_key": "zai-secret",
            },
        })
        with mock.patch.object(app, "config", configured):
            usage = app.fetch_zai_usage(opener=opener)

        request = captured["request"]
        self.assertEqual(
            request.full_url,
            "https://open.bigmodel.cn/api/monitor/usage/quota/limit",
        )
        self.assertEqual(request.get_header("Authorization"), "Bearer zai-secret")
        self.assertEqual(captured["timeout"], app.ZAI_REQUEST_TIMEOUT_SECONDS)
        self.assertTrue(app.zai_fetch_succeeded(usage))


class ReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.old_usage_cache = app.usage_cache
        self.old_fetch_count = app.fetch_count
        self.old_last_fetch_time = app.last_fetch_time

    def tearDown(self):
        app.usage_cache = self.old_usage_cache
        app.fetch_count = self.old_fetch_count
        app.last_fetch_time = self.old_last_fetch_time

    def test_failed_refresh_keeps_last_successful_quota(self):
        successful = app.CodexUsage()
        successful.five_hour_percent_left = 55
        successful.weekly_percent_left = 80
        successful.last_updated = "2026-07-10 08:00:00"
        app.usage_cache = successful

        failed = app.CodexUsage()
        failed.error = "读取 Codex 用量失败：No response"
        failed.last_updated = "2026-07-10 08:05:00"

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            app, "USAGE_CACHE_FILE", Path(tmp) / "last-good.json"
        ):
            published = app.publish_usage(failed)

        self.assertEqual(published.five_hour_percent_left, 55)
        self.assertEqual(published.weekly_percent_left, 80)
        self.assertEqual(published.last_updated, "2026-07-10 08:00:00")
        self.assertTrue(published.stale)
        self.assertEqual(published.consecutive_failures, 1)
        self.assertIn("No response", published.error)

    def test_successful_refresh_is_persisted_and_clears_stale_state(self):
        app.usage_cache = app.CodexUsage()
        successful = app.CodexUsage()
        successful.five_hour_percent_left = 50
        successful.last_updated = "2026-07-10 08:00:00"
        successful.stale = True
        successful.consecutive_failures = 3

        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "last-good.json"
            with mock.patch.object(app, "USAGE_CACHE_FILE", cache_file):
                published = app.publish_usage(successful)
                restored = app.load_last_good_usage()

        self.assertFalse(published.stale)
        self.assertEqual(published.consecutive_failures, 0)
        self.assertEqual(restored.five_hour_percent_left, 50)
        self.assertTrue(restored.stale)

    def test_disabling_monitoring_clears_previous_quota(self):
        successful = app.CodexUsage()
        successful.five_hour_percent_left = 55
        app.usage_cache = successful

        disabled = app.CodexUsage()
        disabled.source = "disabled"
        disabled.error = "Codex 监控已关闭"
        published = app.publish_usage(disabled)

        self.assertEqual(published.five_hour_percent_left, -1)
        self.assertFalse(published.stale)

    def test_rpc_timeout_is_retried_once(self):
        failed = app.CodexUsage()
        failed.error = "读取 Codex 用量失败：No response"
        successful = app.CodexUsage()
        successful.five_hour_percent_left = 50

        with mock.patch.object(
            app,
            "_fetch_codex_status_cli_once",
            side_effect=[failed, successful],
        ) as fetch_once, mock.patch.object(app.time, "sleep"), mock.patch.object(
            app.logger, "warning"
        ):
            usage = app.fetch_codex_status_cli()

        self.assertEqual(fetch_once.call_count, 2)
        self.assertEqual(usage.five_hour_percent_left, 50)

    def test_unexpected_refresh_error_does_not_replace_valid_cache(self):
        successful = app.CodexUsage()
        successful.five_hour_percent_left = 55
        successful.last_updated = "2026-07-10 08:00:00"
        app.usage_cache = successful

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            app, "USAGE_CACHE_FILE", Path(tmp) / "last-good.json"
        ), mock.patch.object(
            app, "fetch_codex_usage", side_effect=RuntimeError("boom")
        ), mock.patch.object(app.logger, "exception"), mock.patch.object(
            app.logger, "warning"
        ):
            published = app.refresh_cache_once()

        self.assertEqual(published.five_hour_percent_left, 55)
        self.assertTrue(published.stale)
        self.assertIn("boom", published.error)

    def test_failed_zai_refresh_keeps_last_successful_zai_quota(self):
        previous = app.CodexUsage()
        previous.weekly_percent_left = 80
        previous.zai_usage.source = "zai-api-bigmodel-cn"
        previous.zai_usage.limits = [{
            "type": "TOKENS_LIMIT",
            "label": "5 小时额度",
            "percent_left": 90,
            "used_percent": 10.0,
            "window_minutes": 300,
            "reset": "",
        }]
        app.usage_cache = previous

        candidate = app.CodexUsage()
        candidate.weekly_percent_left = 75
        candidate.zai_usage.source = "zai-api-bigmodel-cn"
        candidate.zai_usage.error = "timeout"

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            app, "USAGE_CACHE_FILE", Path(tmp) / "last-good.json"
        ):
            published = app.publish_usage(candidate)

        self.assertEqual(published.weekly_percent_left, 75)
        self.assertEqual(published.zai_usage.limits[0]["percent_left"], 90)
        self.assertTrue(published.zai_usage.stale)
        self.assertIn("timeout", published.zai_usage.error)


if __name__ == "__main__":
    unittest.main()
