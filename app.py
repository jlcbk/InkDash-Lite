#!/usr/bin/env python3
"""InkDash Lite: Kindle-friendly Codex usage dashboard."""

import argparse
from collections import deque
from copy import deepcopy
import json
import logging
from logging.handlers import RotatingFileHandler
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs
from urllib.request import Request, urlopen


APP_NAME = "InkDash Lite"
BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.json"
LOCAL_CONFIG_FILE = BASE_DIR / "config.local.json"
LOG_DIR = BASE_DIR / "logs"
LOG_FILE = LOG_DIR / "inkdash-lite.log"
USAGE_CACHE_FILE = LOG_DIR / "last-good-usage.json"

# POST /settings 表单体积上限（字节）。设置表单远小于此值，超出即拒绝，避免内存被恶意大 body 占用。
MAX_POST_BYTES = 16 * 1024

DEFAULT_CONFIG: Dict[str, Dict[str, Any]] = {
    "server": {
        "host": "0.0.0.0",
        "port": 8080,
    },
    "refresh": {
        "interval_seconds": 300,
        "auto_refresh_page_ms": 300000,
    },
    "codex": {
        "enabled": True,
        "source": "auto",
        "session_file_limit": 10,
    },
    "z_ai": {
        "enabled": False,
        "region": "bigmodel-cn",
        "api_key": "",
    },
    "display": {
        "show_codex_five_hour_quota": False,
        "show_plan_type": True,
        "show_data_source": False,
        "show_last_updated": True,
        "text_scale_percent": 125,
    },
}

TOKEN_USAGE_FIELDS = [
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
]

RPC_REQUEST_TIMEOUT_SECONDS = 10.0
RPC_MAX_ATTEMPTS = 2
RPC_RETRY_DELAY_SECONDS = 1.0
ZAI_REQUEST_TIMEOUT_SECONDS = 10.0
ZAI_QUOTA_URLS = {
    "global": "https://api.z.ai/api/monitor/usage/quota/limit",
    "bigmodel-cn": "https://open.bigmodel.cn/api/monitor/usage/quota/limit",
}

logger = logging.getLogger("inkdash-lite")
config_lock = threading.RLock()
cache_lock = threading.Lock()
config: Dict[str, Any] = {}
usage_cache: "CodexUsage"
last_fetch_time = 0.0
fetch_count = 0


class ZaiUsage:
    """Normalized optional z.ai quota data."""

    def __init__(self) -> None:
        self.plan_type = ""
        self.limits = []
        self.last_updated = ""
        self.source = "disabled"
        self.error = ""
        self.stale = False
        self.last_attempt = ""
        self.consecutive_failures = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "plan_type": self.plan_type,
            "limits": self.limits,
            "last_updated": self.last_updated,
            "source": self.source,
            "error": self.error,
            "stale": self.stale,
            "last_attempt": self.last_attempt,
            "consecutive_failures": self.consecutive_failures,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "ZaiUsage":
        usage = cls()
        if not isinstance(raw, dict):
            return usage
        usage.plan_type = str(raw.get("plan_type") or "")
        usage.last_updated = str(raw.get("last_updated") or "")
        usage.source = str(raw.get("source") or "disabled")
        usage.error = str(raw.get("error") or "")
        usage.stale = bool_value(raw.get("stale"), False)
        usage.last_attempt = str(raw.get("last_attempt") or "")
        usage.consecutive_failures = int_range(
            raw.get("consecutive_failures"), 0, 0, 1_000_000
        )
        limits = raw.get("limits")
        if isinstance(limits, list):
            usage.limits = [
                {
                    "type": str(item.get("type") or ""),
                    "label": str(item.get("label") or ""),
                    "percent_left": int_range(
                        item.get("percent_left"), -1, -1, 100
                    ),
                    "used_percent": finite_number(item.get("used_percent")),
                    "window_minutes": int_range(
                        item.get("window_minutes"), 0, 0, 10_000_000
                    ),
                    "reset": str(item.get("reset") or ""),
                }
                for item in limits
                if isinstance(item, dict)
            ]
        return usage


class CodexUsage:
    """Normalized Codex usage shown by the dashboard."""

    def __init__(self) -> None:
        self.five_hour_percent_left = -1
        self.five_hour_reset = ""
        self.weekly_percent_left = -1
        self.weekly_reset = ""
        self.plan_type = ""
        self.last_updated = ""
        self.source = ""
        self.error = ""
        self.stale = False
        self.last_attempt = ""
        self.consecutive_failures = 0
        self.local_token_usage = default_local_token_usage()
        self.zai_usage = ZaiUsage()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "five_hour_percent_left": self.five_hour_percent_left,
            "five_hour_reset": self.five_hour_reset,
            "weekly_percent_left": self.weekly_percent_left,
            "weekly_reset": self.weekly_reset,
            "plan_type": self.plan_type,
            "last_updated": self.last_updated,
            "source": self.source,
            "error": self.error,
            "stale": self.stale,
            "last_attempt": self.last_attempt,
            "consecutive_failures": self.consecutive_failures,
            "local_token_usage": self.local_token_usage,
            "z_ai": self.zai_usage.to_dict(),
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "CodexUsage":
        usage = cls()
        if not isinstance(raw, dict):
            return usage
        for name in ("five_hour_percent_left", "weekly_percent_left"):
            setattr(usage, name, int_range(raw.get(name), -1, -1, 100))
        usage.consecutive_failures = int_range(
            raw.get("consecutive_failures"), 0, 0, 1_000_000
        )
        for name in (
            "five_hour_reset",
            "weekly_reset",
            "plan_type",
            "last_updated",
            "source",
            "error",
            "last_attempt",
        ):
            setattr(usage, name, str(raw.get(name) or ""))
        usage.stale = bool_value(raw.get("stale"), False)
        local = raw.get("local_token_usage")
        if isinstance(local, dict):
            usage.local_token_usage = local
        usage.zai_usage = ZaiUsage.from_dict(raw.get("z_ai"))
        return usage


def setup_logging() -> None:
    LOG_DIR.mkdir(exist_ok=True)
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    logger.addHandler(console)

    file_handler = RotatingFileHandler(
        LOG_FILE,
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)


def merge_config(defaults: Dict[str, Any], overrides: Any) -> Dict[str, Any]:
    """Merge only object config sections, ignoring malformed override sections."""
    merged: Dict[str, Any] = {}
    source = overrides if isinstance(overrides, dict) else {}
    for key, default_value in defaults.items():
        override_value = source.get(key)
        if isinstance(default_value, dict):
            if isinstance(override_value, dict):
                merged[key] = merge_config(default_value, override_value)
            else:
                merged[key] = dict(default_value)
        else:
            merged[key] = override_value if override_value is not None else default_value
    return merged


def load_config() -> Dict[str, Any]:
    raw: Dict[str, Any] = {}
    if CONFIG_FILE.exists():
        try:
            with CONFIG_FILE.open("r", encoding="utf-8") as f:
                loaded = json.load(f)
            raw = loaded if isinstance(loaded, dict) else {}
        except Exception as exc:
            logger.warning("读取 config.json 失败，使用默认配置：%s", exc)

    if LOCAL_CONFIG_FILE.exists():
        try:
            with LOCAL_CONFIG_FILE.open("r", encoding="utf-8") as f:
                local = json.load(f)
            local_zai = dict_or_empty(
                local.get("z_ai") if isinstance(local, dict) else None
            )
            api_key = str(local_zai.get("api_key") or "").strip()
            raw_zai = raw.setdefault("z_ai", {})
            if isinstance(raw_zai, dict):
                raw_zai["api_key"] = api_key
        except Exception as exc:
            logger.warning("读取 config.local.json 失败，忽略本地密钥：%s", exc)
    return merge_config(DEFAULT_CONFIG, raw)


def write_json_atomic(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
        text=True,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    finally:
        try:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        except OSError:
            pass


def usage_has_quota(usage: CodexUsage) -> bool:
    return usage.five_hour_percent_left >= 0 or usage.weekly_percent_left >= 0


def usage_fetch_succeeded(usage: CodexUsage) -> bool:
    return not usage.error and usage_has_quota(usage)


def zai_five_hour_limit(usage: ZaiUsage) -> Optional[Dict[str, Any]]:
    for item in usage.limits:
        if (
            isinstance(item, dict)
            and item.get("type") == "TOKENS_LIMIT"
            and int_range(item.get("window_minutes"), 0, 0, 10_000_000) == 5 * 60
            and int_range(item.get("percent_left"), -1, -1, 100) >= 0
        ):
            return item
    return None


def zai_has_quota(usage: ZaiUsage) -> bool:
    return zai_five_hour_limit(usage) is not None


def zai_fetch_succeeded(usage: ZaiUsage) -> bool:
    return not usage.error and zai_has_quota(usage)


def usage_has_any_quota(usage: CodexUsage) -> bool:
    return usage_has_quota(usage) or zai_has_quota(usage.zai_usage)


def save_last_good_usage(usage: CodexUsage) -> None:
    try:
        write_json_atomic(USAGE_CACHE_FILE, usage.to_dict())
    except Exception as exc:
        logger.warning("保存最后成功用量失败：%s", exc)


def load_last_good_usage() -> CodexUsage:
    try:
        with USAGE_CACHE_FILE.open("r", encoding="utf-8") as f:
            usage = CodexUsage.from_dict(json.load(f))
    except FileNotFoundError:
        return CodexUsage()
    except Exception as exc:
        logger.warning("读取最后成功用量失败：%s", exc)
        return CodexUsage()

    if not usage_has_any_quota(usage):
        return CodexUsage()
    usage.stale = usage_has_quota(usage)
    usage.last_attempt = ""
    usage.consecutive_failures = 0
    usage.zai_usage.stale = zai_has_quota(usage.zai_usage)
    usage.zai_usage.last_attempt = ""
    usage.zai_usage.consecutive_failures = 0
    return usage


def merge_zai_usage(
    previous: ZaiUsage,
    candidate: ZaiUsage,
    attempted_at: str,
) -> ZaiUsage:
    """Keep the last valid z.ai snapshot across transient provider failures."""
    candidate.last_attempt = attempted_at
    if candidate.source == "disabled":
        candidate.stale = False
        candidate.consecutive_failures = 0
        return candidate
    if zai_fetch_succeeded(candidate):
        candidate.stale = False
        candidate.consecutive_failures = 0
        return candidate
    if zai_has_quota(previous):
        retained = deepcopy(previous)
        retained.error = candidate.error or "z.ai 数据刷新失败"
        retained.stale = True
        retained.last_attempt = attempted_at
        retained.consecutive_failures = previous.consecutive_failures + 1
        return retained
    candidate.stale = True
    candidate.consecutive_failures = previous.consecutive_failures + 1
    return candidate


def publish_usage(candidate: CodexUsage) -> CodexUsage:
    """Publish a fetch result without replacing valid data with a transient failure."""
    global usage_cache, last_fetch_time, fetch_count

    attempted_at = now_display()
    candidate.last_attempt = attempted_at
    persist = False
    with cache_lock:
        previous = usage_cache
        fetch_count += 1
        last_fetch_time = time.time()
        candidate.zai_usage = merge_zai_usage(
            previous.zai_usage,
            candidate.zai_usage,
            attempted_at,
        )

        if candidate.source == "disabled":
            candidate.stale = False
            candidate.consecutive_failures = 0
            usage_cache = candidate
        elif usage_fetch_succeeded(candidate):
            candidate.stale = False
            candidate.consecutive_failures = 0
            usage_cache = candidate
            persist = True
        elif usage_has_quota(previous):
            retained = deepcopy(previous)
            retained.error = candidate.error or "数据刷新失败"
            retained.stale = True
            retained.last_attempt = attempted_at
            retained.consecutive_failures = previous.consecutive_failures + 1
            retained.local_token_usage = candidate.local_token_usage
            retained.zai_usage = candidate.zai_usage
            usage_cache = retained
        else:
            candidate.stale = True
            candidate.consecutive_failures = previous.consecutive_failures + 1
            usage_cache = candidate
        published = usage_cache
        persist = persist or zai_fetch_succeeded(candidate.zai_usage)

    if persist:
        save_last_good_usage(published)
    return published


def save_config(new_config: Dict[str, Any]) -> None:
    global config
    normalized = normalize_config(new_config)
    tracked_config = deepcopy(normalized)
    tracked_config["z_ai"].pop("api_key", None)
    write_json_atomic(CONFIG_FILE, tracked_config)
    api_key = normalized["z_ai"]["api_key"]
    if api_key or LOCAL_CONFIG_FILE.exists():
        write_json_atomic(LOCAL_CONFIG_FILE, {"z_ai": {"api_key": api_key}})
    with config_lock:
        config = normalized


def config_section(name: str) -> Dict[str, Any]:
    with config_lock:
        section = config.get(name, {})
    return section if isinstance(section, dict) else {}


def finite_number(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number):
        return None
    return number


def int_range(value: Any, default: int, minimum: int, maximum: int) -> int:
    number = finite_number(value)
    if number is None:
        return default
    return max(minimum, min(maximum, int(number)))


def bool_value(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"1", "true", "yes", "on"}:
            return True
        if text in {"0", "false", "no", "off"}:
            return False
    return default


def normalize_config(raw: Dict[str, Any]) -> Dict[str, Any]:
    merged = merge_config(DEFAULT_CONFIG, raw)
    merged["server"]["host"] = str(merged["server"].get("host") or "0.0.0.0")
    merged["server"]["port"] = int_range(merged["server"].get("port"), 8080, 1, 65535)

    merged["refresh"]["interval_seconds"] = int_range(
        merged["refresh"].get("interval_seconds"), 300, 30, 3600
    )
    merged["refresh"]["auto_refresh_page_ms"] = int_range(
        merged["refresh"].get("auto_refresh_page_ms"), 300000, 30000, 3600000
    )

    merged["codex"]["enabled"] = bool_value(merged["codex"].get("enabled"), True)
    source = str(merged["codex"].get("source", "auto"))
    merged["codex"]["source"] = source if source in {"auto", "cli", "session"} else "auto"
    merged["codex"]["session_file_limit"] = int_range(
        merged["codex"].get("session_file_limit"), 10, 1, 200
    )

    merged["z_ai"]["enabled"] = bool_value(merged["z_ai"].get("enabled"), False)
    region = str(merged["z_ai"].get("region", "bigmodel-cn"))
    merged["z_ai"]["region"] = (
        region if region in ZAI_QUOTA_URLS else "bigmodel-cn"
    )
    merged["z_ai"]["api_key"] = str(merged["z_ai"].get("api_key") or "").strip()

    for name in (
        "show_codex_five_hour_quota",
        "show_plan_type",
        "show_data_source",
        "show_last_updated",
    ):
        merged["display"][name] = bool_value(
            merged["display"].get(name),
            DEFAULT_CONFIG["display"][name],
        )
    merged["display"]["text_scale_percent"] = int_range(
        merged["display"].get("text_scale_percent"), 125, 80, 500
    )
    return merged


def private_config() -> Dict[str, Any]:
    with config_lock:
        return json.loads(json.dumps(config))


def public_config() -> Dict[str, Any]:
    snapshot = private_config()
    z_ai = snapshot.get("z_ai")
    if isinstance(z_ai, dict):
        z_ai["api_key_configured"] = bool(
            str(z_ai.get("api_key") or "").strip()
            or str(os.environ.get("Z_AI_API_KEY") or "").strip()
        )
        z_ai["api_key"] = ""
    return snapshot


def server_host() -> str:
    return str(config_section("server").get("host") or "0.0.0.0")


def server_port() -> int:
    return int_range(config_section("server").get("port"), 8080, 1, 65535)


def refresh_interval_seconds() -> int:
    return int_range(config_section("refresh").get("interval_seconds"), 300, 30, 3600)


def auto_refresh_page_ms() -> int:
    return int_range(
        config_section("refresh").get("auto_refresh_page_ms"), 300000, 30000, 3600000
    )


def codex_session_file_limit(limit: Optional[int] = None) -> int:
    value = config_section("codex").get("session_file_limit") if limit is None else limit
    return int_range(value, 10, 1, 200)


def codex_enabled() -> bool:
    return bool_value(config_section("codex").get("enabled"), True)


def zai_enabled() -> bool:
    return bool_value(config_section("z_ai").get("enabled"), False)


def zai_region() -> str:
    region = str(config_section("z_ai").get("region") or "bigmodel-cn")
    return region if region in ZAI_QUOTA_URLS else "bigmodel-cn"


def zai_api_key() -> str:
    configured = str(config_section("z_ai").get("api_key") or "").strip()
    return configured or str(os.environ.get("Z_AI_API_KEY") or "").strip()


def now_display() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def percent_left_from_used(value: Any) -> Optional[int]:
    number = finite_number(value)
    if number is None:
        return None
    return max(0, min(100, 100 - int(number)))


def format_reset_timestamp(value: Any, fmt: str) -> str:
    number = finite_number(value)
    if number is None:
        return ""
    try:
        return datetime.fromtimestamp(number).strftime(fmt)
    except (ValueError, OSError, OverflowError):
        return ""


def first_present(mapping: Dict[str, Any], *names: str) -> Any:
    for name in names:
        if mapping.get(name) is not None:
            return mapping.get(name)
    return None


def apply_codex_rate_windows(
    usage: CodexUsage,
    primary: Dict[str, Any],
    secondary: Dict[str, Any],
) -> None:
    """Classify Codex windows by duration, not by their primary/secondary slot."""
    for index, window in enumerate((primary, secondary)):
        if not window:
            continue
        used = first_present(window, "usedPercent", "used_percent")
        percent_left = percent_left_from_used(used)
        if percent_left is None:
            continue
        minutes_number = finite_number(
            first_present(window, "windowDurationMins", "window_minutes")
        )
        minutes = int(minutes_number) if minutes_number is not None else 0
        reset = first_present(window, "resetsAt", "resets_at")

        if minutes >= 7 * 24 * 60 or (minutes == 0 and index == 1):
            usage.weekly_percent_left = percent_left
            usage.weekly_reset = format_reset_timestamp(reset, "%m-%d %H:%M")
        else:
            # Retained for cache/API compatibility and optional dashboard display.
            usage.five_hour_percent_left = percent_left
            usage.five_hour_reset = format_reset_timestamp(reset, "%H:%M")


def dict_or_empty(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def token_count_value(value: Any) -> int:
    number = finite_number(value)
    if number is None:
        return 0
    return max(0, int(number))


def empty_token_window(hours: int) -> Dict[str, Any]:
    return {
        "window_hours": hours,
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "output_tokens": 0,
        "reasoning_output_tokens": 0,
        "total_tokens": 0,
        "cache_hit_percent": -1,
        "event_count": 0,
        "session_count": 0,
        "first_seen": "",
        "last_seen": "",
    }


def default_local_token_usage() -> Dict[str, Any]:
    return {
        "source": "codex-session-files",
        "note": "本机 Codex 会话文件统计，不代表跨设备账号总量",
        "last_scanned_at": "",
        "windows": {
            "24h": empty_token_window(24),
            "7d": empty_token_window(24 * 7),
        },
    }


def parse_codex_timestamp(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def add_token_usage(window: Dict[str, Any], usage: Dict[str, Any], event_time: datetime, session_id: str) -> None:
    for field in TOKEN_USAGE_FIELDS:
        window[field] += token_count_value(usage.get(field, 0))
    window["event_count"] += 1
    window.setdefault("_sessions", set()).add(session_id)

    display_time = event_time.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    if not window["first_seen"] or display_time < window["first_seen"]:
        window["first_seen"] = display_time
    if not window["last_seen"] or display_time > window["last_seen"]:
        window["last_seen"] = display_time


def finalize_token_window(window: Dict[str, Any]) -> None:
    sessions = window.pop("_sessions", set())
    window["session_count"] = len(sessions)
    input_tokens = window.get("input_tokens", 0)
    cached_tokens = window.get("cached_input_tokens", 0)
    if input_tokens > 0:
        window["cache_hit_percent"] = round(max(0, min(100, cached_tokens * 100 / input_tokens)), 1)


def recent_session_files(session_dirs: list, limit: int) -> list:
    candidates = []
    for session_dir in session_dirs:
        if not session_dir.exists():
            continue
        for session_file in session_dir.rglob("*.jsonl"):
            try:
                candidates.append((session_file.stat().st_mtime, session_file))
            except OSError as exc:
                logger.warning("跳过不可读会话文件 %s：%s", session_file, exc)
    candidates.sort(key=lambda item: item[0], reverse=True)
    return [session_file for _, session_file in candidates[:codex_session_file_limit(limit)]]


def compute_local_token_usage(
    codex_home: Optional[Path] = None,
    now: Optional[datetime] = None,
    session_file_limit: Optional[int] = None,
) -> Dict[str, Any]:
    result = default_local_token_usage()
    now_utc = now or datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    now_utc = now_utc.astimezone(timezone.utc)
    result["last_scanned_at"] = now_utc.astimezone().strftime("%Y-%m-%d %H:%M:%S")

    home = codex_home or (Path.home() / ".codex")
    cutoffs = {
        "24h": now_utc - timedelta(hours=24),
        "7d": now_utc - timedelta(days=7),
    }
    session_dirs = [home / "sessions", home / "archived_sessions"]

    for session_file in recent_session_files(session_dirs, codex_session_file_limit(session_file_limit)):
        try:
            if datetime.fromtimestamp(session_file.stat().st_mtime, tz=timezone.utc) < cutoffs["7d"]:
                continue
            with session_file.open("r", encoding="utf-8") as f:
                for line in f:
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(event, dict) or event.get("type") != "event_msg":
                        continue
                    payload = dict_or_empty(event.get("payload"))
                    if payload.get("type") != "token_count":
                        continue
                    event_time = parse_codex_timestamp(event.get("timestamp"))
                    if not event_time:
                        continue
                    info = dict_or_empty(payload.get("info"))
                    last_usage = dict_or_empty(info.get("last_token_usage"))
                    for key, cutoff in cutoffs.items():
                        if event_time >= cutoff:
                            add_token_usage(result["windows"][key], last_usage, event_time, str(session_file))
        except Exception as exc:
            logger.warning("读取 token 用量失败 %s：%s", session_file, exc)

    for window in result["windows"].values():
        finalize_token_window(window)
    return result


def attach_local_token_usage(usage: CodexUsage) -> CodexUsage:
    try:
        usage.local_token_usage = compute_local_token_usage()
    except Exception as exc:
        usage.local_token_usage = default_local_token_usage()
        usage.local_token_usage["error"] = str(exc)
    return usage


def find_codex_binary() -> Optional[str]:
    return shutil.which("codex")


def terminate_process(process: subprocess.Popen, timeout: float = 2.0) -> None:
    try:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=timeout)
    except Exception as exc:
        logger.warning("回收 Codex 子进程失败：%s", exc)


def _fetch_codex_status_cli_once() -> CodexUsage:
    usage = CodexUsage()
    codex_path = find_codex_binary()
    if not codex_path:
        usage.error = "PATH 中找不到 codex"
        usage.last_updated = now_display()
        return usage

    process = None
    try:
        process = subprocess.Popen(
            [codex_path, "-s", "read-only", "-a", "untrusted", "app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        stdout_lines = deque(maxlen=200)
        stderr_lines = deque(maxlen=50)
        stdout_lock = threading.Lock()

        def read_stdout() -> None:
            assert process is not None and process.stdout is not None
            for line in iter(process.stdout.readline, b""):
                with stdout_lock:
                    stdout_lines.append(line)

        def read_stderr() -> None:
            assert process is not None and process.stderr is not None
            for line in iter(process.stderr.readline, b""):
                stderr_lines.append(line.decode("utf-8", errors="replace").strip())

        stdout_thread = threading.Thread(target=read_stdout, daemon=True)
        stderr_thread = threading.Thread(target=read_stderr, daemon=True)
        stdout_thread.start()
        stderr_thread.start()
        request_id = 0

        def send_request(
            method: str,
            params: Optional[Dict[str, Any]] = None,
            timeout: float = RPC_REQUEST_TIMEOUT_SECONDS,
        ) -> Optional[Dict[str, Any]]:
            nonlocal request_id
            assert process is not None and process.stdin is not None
            request_id += 1
            payload = {"id": request_id, "method": method, "params": params or {}}
            process.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
            process.stdin.flush()
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                with stdout_lock:
                    for line in stdout_lines:
                        try:
                            message = json.loads(line.decode("utf-8", errors="replace").strip())
                        except json.JSONDecodeError:
                            continue
                        if message.get("id") == request_id:
                            return message
                time.sleep(0.1)
            return None

        def send_notification(method: str, params: Optional[Dict[str, Any]] = None) -> None:
            assert process is not None and process.stdin is not None
            payload = {"method": method, "params": params or {}}
            process.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
            process.stdin.flush()

        init = send_request("initialize", {"clientInfo": {"name": "inkdash-lite", "version": "0.1.0"}})
        if not init or "error" in init:
            message = dict_or_empty(init.get("error") if init else {}).get("message", "No response")
            usage.error = f"初始化 Codex RPC 失败：{message}"
            usage.last_updated = now_display()
            return usage

        send_notification("initialized")
        limits = send_request("account/rateLimits/read")
        if not limits or "error" in limits:
            message = dict_or_empty(limits.get("error") if limits else {}).get("message", "No response")
            usage.error = f"读取 Codex 用量失败：{message}"
            usage.last_updated = now_display()
            if stderr_lines:
                logger.warning("Codex RPC stderr：%s", stderr_lines[-1])
            return usage

        result = dict_or_empty(limits.get("result"))
        rate_limits = dict_or_empty(result.get("rateLimits"))
        primary = dict_or_empty(rate_limits.get("primary"))
        secondary = dict_or_empty(rate_limits.get("secondary"))

        apply_codex_rate_windows(usage, primary, secondary)
        plan_type = rate_limits.get("planType")
        if plan_type:
            usage.plan_type = str(plan_type).capitalize()
        usage.source = "cli-rpc"
        usage.last_updated = now_display()
        return usage
    except Exception as exc:
        usage.error = f"Codex RPC 出错：{exc}"
        usage.last_updated = now_display()
        return usage
    finally:
        if process:
            terminate_process(process)


def fetch_codex_status_cli() -> CodexUsage:
    last_usage = CodexUsage()
    for attempt in range(1, RPC_MAX_ATTEMPTS + 1):
        started = time.monotonic()
        last_usage = _fetch_codex_status_cli_once()
        duration = time.monotonic() - started
        if usage_fetch_succeeded(last_usage) or "No response" not in last_usage.error:
            logger.info("Codex RPC 第 %s 次请求完成，耗时 %.2f 秒", attempt, duration)
            return last_usage
        logger.warning(
            "Codex RPC 第 %s 次请求超时，耗时 %.2f 秒",
            attempt,
            duration,
        )
        if attempt < RPC_MAX_ATTEMPTS:
            time.sleep(RPC_RETRY_DELAY_SECONDS)
    return last_usage


def fetch_codex_status_session(codex_home: Optional[Path] = None) -> CodexUsage:
    usage = CodexUsage()
    usage.source = "session"
    usage.last_updated = now_display()

    home = codex_home or (Path.home() / ".codex")
    session_files = recent_session_files(
        [home / "sessions", home / "archived_sessions"],
        codex_session_file_limit(),
    )
    if not session_files:
        usage.error = "没有找到 Codex 会话文件"
        return usage

    latest_event_time: Optional[datetime] = None
    latest_rate_limits: Dict[str, Any] = {}
    for session_file in session_files:
        try:
            file_time = datetime.fromtimestamp(session_file.stat().st_mtime, tz=timezone.utc)
            with session_file.open("r", encoding="utf-8") as f:
                for line in f:
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(event, dict) or event.get("type") != "event_msg":
                        continue
                    payload = dict_or_empty(event.get("payload"))
                    if payload.get("type") != "token_count":
                        continue
                    rate_limits = dict_or_empty(payload.get("rate_limits"))
                    primary = dict_or_empty(rate_limits.get("primary"))
                    secondary = dict_or_empty(rate_limits.get("secondary"))
                    if not primary.get("window_minutes") and not secondary.get("window_minutes"):
                        continue
                    event_time = parse_codex_timestamp(event.get("timestamp")) or file_time
                    if latest_event_time is None or event_time >= latest_event_time:
                        latest_event_time = event_time
                        latest_rate_limits = rate_limits
        except Exception as exc:
            logger.warning("读取会话文件失败 %s：%s", session_file, exc)

    if not latest_rate_limits:
        usage.error = "会话文件中没有可用的 Codex 用量数据"
        return usage

    primary = dict_or_empty(latest_rate_limits.get("primary"))
    secondary = dict_or_empty(latest_rate_limits.get("secondary"))
    apply_codex_rate_windows(usage, primary, secondary)
    plan_type = latest_rate_limits.get("plan_type")
    if plan_type:
        usage.plan_type = str(plan_type).capitalize()
    return usage


def zai_window_minutes(unit: Any, number: Any) -> int:
    unit_value = int_range(unit, 0, 0, 100)
    count = int_range(number, 0, 0, 100_000)
    multipliers = {
        1: 24 * 60,       # days
        3: 60,            # hours
        5: 1,             # minutes
        6: 7 * 24 * 60,   # weeks
    }
    return count * multipliers.get(unit_value, 0)


def zai_used_percent(raw: Dict[str, Any]) -> Optional[float]:
    quota = finite_number(raw.get("usage"))
    current = finite_number(raw.get("currentValue"))
    remaining = finite_number(raw.get("remaining"))
    used: Optional[float] = None
    if quota is not None and quota > 0:
        if remaining is not None:
            used = quota - remaining
            if current is not None:
                used = max(used, current)
        elif current is not None:
            used = current
        if used is not None:
            return max(0.0, min(100.0, used * 100.0 / quota))
    percentage = finite_number(raw.get("percentage"))
    if percentage is None:
        return None
    return max(0.0, min(100.0, percentage))


def format_reset_milliseconds(value: Any, window_minutes: int) -> str:
    number = finite_number(value)
    if number is None:
        return ""
    try:
        fmt = "%H:%M" if 0 < window_minutes < 24 * 60 else "%m-%d %H:%M"
        return datetime.fromtimestamp(number / 1000).strftime(fmt)
    except (ValueError, OSError, OverflowError):
        return ""


def zai_limit_label(limit_type: str, window_minutes: int) -> str:
    if limit_type == "TIME_LIMIT":
        return "MCP 月额度"
    if window_minutes == 5 * 60:
        return "5 小时额度"
    if window_minutes == 7 * 24 * 60:
        return "周 Token"
    if window_minutes and window_minutes % (7 * 24 * 60) == 0:
        return f"{window_minutes // (7 * 24 * 60)} 周 Token"
    if window_minutes and window_minutes % (24 * 60) == 0:
        return f"{window_minutes // (24 * 60)} 天 Token"
    if window_minutes and window_minutes % 60 == 0:
        return f"{window_minutes // 60} 小时 Token"
    return "Token 额度"


def parse_zai_usage_response(payload: Any, region: str) -> ZaiUsage:
    if not isinstance(payload, dict):
        raise ValueError("z.ai 返回的不是 JSON 对象")
    code = finite_number(payload.get("code"))
    if payload.get("success") is not True or code != 200:
        message = str(payload.get("msg") or "").strip()
        raise ValueError(message or f"z.ai API 返回 code {payload.get('code')}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ValueError("z.ai 响应缺少 data")

    normalized_limits = []
    raw_limits = data.get("limits")
    if isinstance(raw_limits, list):
        for raw in raw_limits:
            if not isinstance(raw, dict):
                continue
            limit_type = str(raw.get("type") or "")
            if limit_type not in {"TOKENS_LIMIT", "TIME_LIMIT"}:
                continue
            used_percent = zai_used_percent(raw)
            if used_percent is None:
                continue
            window_minutes = zai_window_minutes(raw.get("unit"), raw.get("number"))
            normalized_limits.append({
                "type": limit_type,
                "label": zai_limit_label(limit_type, window_minutes),
                "percent_left": percent_left_from_used(used_percent),
                "used_percent": round(used_percent, 1),
                "window_minutes": window_minutes,
                "reset": format_reset_milliseconds(
                    raw.get("nextResetTime"),
                    window_minutes,
                ),
            })

    normalized_limits.sort(
        key=lambda item: (
            0 if item["type"] == "TOKENS_LIMIT" else 1,
            item["window_minutes"] or 10_000_000,
        )
    )
    if not normalized_limits:
        raise ValueError("z.ai 响应中没有可用额度")

    usage = ZaiUsage()
    usage.limits = normalized_limits
    if zai_five_hour_limit(usage) is None:
        raise ValueError("z.ai 响应中没有 5 小时额度")
    for key in ("planName", "plan", "plan_type", "packageName", "level"):
        plan = str(data.get(key) or "").strip()
        if plan:
            usage.plan_type = plan
            break
    usage.last_updated = now_display()
    usage.source = f"zai-api-{region}"
    return usage


def fetch_zai_usage(opener: Any = None) -> ZaiUsage:
    usage = ZaiUsage()
    if not zai_enabled():
        return usage

    region = zai_region()
    usage.source = f"zai-api-{region}"
    token = zai_api_key()
    if not token:
        usage.error = "未配置 z.ai API Key（可使用 Z_AI_API_KEY）"
        usage.last_updated = now_display()
        return usage

    request = Request(
        ZAI_QUOTA_URLS[region],
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        },
        method="GET",
    )
    open_request = opener or urlopen
    try:
        with open_request(request, timeout=ZAI_REQUEST_TIMEOUT_SECONDS) as response:
            status = getattr(response, "status", None)
            if status is None:
                status = response.getcode()
            body = response.read()
        if status != 200:
            raise ValueError(f"HTTP {status}")
        payload = json.loads(body.decode("utf-8"))
        return parse_zai_usage_response(payload, region)
    except HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", errors="replace").strip()[:200]
        except Exception:
            detail = ""
        usage.error = f"读取 z.ai 用量失败：HTTP {exc.code}"
        if detail:
            usage.error += f"：{detail}"
    except (URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
        usage.error = f"读取 z.ai 用量失败：{exc}"
    except Exception as exc:
        usage.error = f"z.ai 请求出错：{exc}"
    usage.last_updated = now_display()
    return usage


def fetch_codex_usage() -> CodexUsage:
    if not codex_enabled():
        usage = CodexUsage()
        usage.source = "disabled"
        usage.error = "Codex 监控已关闭"
        usage.last_updated = now_display()
        return attach_local_token_usage(usage)

    source = str(config_section("codex").get("source", "auto"))
    if source == "cli":
        return attach_local_token_usage(fetch_codex_status_cli())
    if source == "session":
        return attach_local_token_usage(fetch_codex_status_session())

    usage = fetch_codex_status_cli()
    if usage_fetch_succeeded(usage):
        return attach_local_token_usage(usage)
    logger.info("Codex RPC 不可用，回退到会话文件")
    session_usage = fetch_codex_status_session()
    if usage_fetch_succeeded(session_usage):
        return attach_local_token_usage(session_usage)
    usage.error = f"{usage.error}；{session_usage.error}".strip("；")
    return attach_local_token_usage(usage)


def refresh_cache_once() -> CodexUsage:
    try:
        candidate = fetch_codex_usage()
    except Exception as exc:
        logger.exception("刷新 Codex 用量时遇到未预期错误")
        candidate = CodexUsage()
        candidate.error = f"刷新失败：{exc}"
        candidate.last_updated = now_display()
    try:
        candidate.zai_usage = fetch_zai_usage()
    except Exception as exc:
        logger.exception("刷新 z.ai 用量时遇到未预期错误")
        candidate.zai_usage = ZaiUsage()
        candidate.zai_usage.source = f"zai-api-{zai_region()}"
        candidate.zai_usage.error = f"刷新失败：{exc}"
        candidate.zai_usage.last_updated = now_display()
    published = publish_usage(candidate)
    if published.stale:
        logger.warning(
            "保留最后成功数据；连续刷新失败 %s 次：%s",
            published.consecutive_failures,
            published.error,
        )
    if published.zai_usage.stale:
        logger.warning(
            "保留最后成功的 z.ai 数据；连续刷新失败 %s 次：%s",
            published.zai_usage.consecutive_failures,
            published.zai_usage.error,
        )
    return published


def refresh_cache(sleep_before_first: bool = False) -> None:
    if sleep_before_first:
        time.sleep(refresh_interval_seconds())
    while True:
        refresh_cache_once()
        time.sleep(refresh_interval_seconds())


def percent(value: int) -> int:
    return max(0, min(100, value if value >= 0 else 0))


def token_count(value: Any) -> str:
    return f"{token_count_value(value):,}"


def render_bar(label: str, value: int, reset: str) -> str:
    value_text = "未知" if value < 0 else f"{percent(value)}%"
    reset_html = f'<span class="meta">重置 {escape(reset)}</span>' if reset else ""
    return f"""
    <section class="metric">
      <div class="metric-head">
        <span>{escape(label)}</span>
        <strong>{value_text}</strong>
      </div>
      <div class="bar"><div class="bar-fill" style="width: {percent(value)}%;"></div></div>
      {reset_html}
    </section>
    """


def render_zai_section(usage: ZaiUsage) -> str:
    if usage.source == "disabled":
        return ""
    meta = ""
    if usage.plan_type:
        meta += f"<span>套餐：{escape(usage.plan_type)}</span>"
    if usage.last_updated:
        meta += f"<span>更新：{escape(usage.last_updated)}</span>"
    if usage.stale:
        meta += '<span class="error">数据暂时无法更新，显示最后成功结果</span>'
    if usage.error:
        meta += f'<span class="error">错误：{escape(usage.error)}</span>'
    five_hour = zai_five_hour_limit(usage)
    if five_hour:
        bars = render_bar(
            "5 小时额度",
            int_range(five_hour.get("percent_left"), -1, -1, 100),
            str(five_hour.get("reset") or ""),
        )
    else:
        bars = '<p class="error">暂时没有可显示的 z.ai 5 小时额度。</p>'
    return f"""
  <div class="provider">
    <h2>z.ai 余量</h2>
    <div class="sub">{meta}</div>
    {bars}
  </div>
    """


def generate_main_html(usage: CodexUsage) -> str:
    display = config_section("display")
    scale = int_range(display.get("text_scale_percent"), 125, 80, 500)
    body_px = max(20, round(24 * scale / 125))
    title_px = max(32, round(42 * scale / 125))
    metric_px = max(28, round(38 * scale / 125))
    small_px = max(16, round(18 * scale / 125))
    refresh_seconds = max(1, auto_refresh_page_ms() // 1000)
    local = usage.local_token_usage if isinstance(usage.local_token_usage, dict) else default_local_token_usage()
    windows = dict_or_empty(local.get("windows"))
    day = dict_or_empty(windows.get("24h")) or empty_token_window(24)
    week = dict_or_empty(windows.get("7d")) or empty_token_window(24 * 7)

    plan_line = ""
    if bool_value(display.get("show_plan_type"), True) and usage.plan_type:
        plan_line += f'<span>套餐：{escape(usage.plan_type)}</span>'
    if bool_value(display.get("show_data_source"), False) and usage.source:
        plan_line += f'<span>来源：{escape(usage.source)}</span>'
    if bool_value(display.get("show_last_updated"), True) and usage.last_updated:
        plan_line += f'<span>更新：{escape(usage.last_updated)}</span>'
    if usage.stale:
        plan_line += '<span class="error">数据暂时无法更新，显示最后成功结果</span>'
    if usage.error:
        plan_line += f'<span class="error">错误：{escape(usage.error)}</span>'

    five_hour_bar = ""
    if bool_value(display.get("show_codex_five_hour_quota"), False):
        five_hour_bar = render_bar(
            "5 小时额度",
            usage.five_hour_percent_left,
            usage.five_hour_reset,
        )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="refresh" content="{refresh_seconds}">
  <title>InkDash Lite</title>
  <style>
    html, body {{
      margin: 0;
      padding: 0;
      background: #fff;
      color: #000;
      font-family: Arial, Helvetica, sans-serif;
      font-size: {body_px}px;
      line-height: 1.25;
    }}
    body {{ padding: 12px; }}
    header {{
      border-bottom: 3px solid #000;
      margin-bottom: 6px;
      padding-bottom: 4px;
    }}
    h1 {{
      font-size: {title_px}px;
      margin: 0 0 3px;
      letter-spacing: 0;
      line-height: 1.1;
    }}
    h2 {{
      font-size: {title_px}px;
      margin: 0 0 2px;
      border-bottom: 3px solid #000;
      padding-bottom: 4px;
      line-height: 1.1;
    }}
    .sub {{
      display: block;
      font-size: {small_px}px;
      color: #222;
      line-height: 1.2;
    }}
    .sub span {{
      display: inline-block;
      margin-right: 12px;
      margin-top: 2px;
    }}
    .error {{
      font-weight: bold;
    }}
    .metric {{
      border: 3px solid #000;
      margin: 6px 0;
      padding: 6px 10px;
    }}
    .metric-head {{
      overflow: hidden;
      font-size: {metric_px}px;
      font-weight: bold;
    }}
    .metric-head span {{ float: left; }}
    .metric-head strong {{ float: right; }}
    .bar {{
      clear: both;
      height: 18px;
      border: 3px solid #000;
      margin-top: 6px;
      background: #fff;
    }}
    .bar-fill {{
      height: 100%;
      background: #000;
    }}
    .meta {{
      display: block;
      margin-top: 2px;
      font-size: {small_px}px;
    }}
    .tokens {{
      margin-top: 8px;
      border-top: 3px solid #000;
      padding-top: 4px;
    }}
    .provider {{
      margin-top: 10px;
    }}
    .token-row {{
      display: block;
      padding: 2px 0;
      border-bottom: 1px solid #000;
    }}
    .token-row strong {{
      float: right;
    }}
    nav {{
      margin-top: 6px;
      font-size: {small_px}px;
    }}
    nav a {{
      color: #000;
      margin-right: 16px;
      text-decoration: underline;
    }}
  </style>
</head>
<body>
  <header>
    <h1>Codex 余量</h1>
    <div class="sub">{plan_line}</div>
  </header>
  {five_hour_bar}
  {render_bar("周额度", usage.weekly_percent_left, usage.weekly_reset)}
  {render_zai_section(usage.zai_usage)}
  <section class="tokens">
    <div class="token-row"><span>近 24 小时 Token</span><strong>{token_count(day.get("total_tokens"))}</strong></div>
    <div class="token-row"><span>近 7 天 Token</span><strong>{token_count(week.get("total_tokens"))}</strong></div>
    <div class="token-row"><span>近 24 小时缓存命中</span><strong>{escape(str(day.get("cache_hit_percent", -1)))}%</strong></div>
  </section>
  <nav>
    <a href="/settings">设置</a>
    <a href="/status.txt">纯文本</a>
    <a href="/api/usage">JSON</a>
  </nav>
</body>
</html>"""


def generate_status_text(usage: CodexUsage) -> str:
    display = config_section("display")
    local = usage.local_token_usage if isinstance(usage.local_token_usage, dict) else default_local_token_usage()
    windows = dict_or_empty(local.get("windows"))
    day = dict_or_empty(windows.get("24h")) or empty_token_window(24)
    week = dict_or_empty(windows.get("7d")) or empty_token_window(24 * 7)
    lines = [
        "InkDash Lite",
        f"周额度：{usage.weekly_percent_left if usage.weekly_percent_left >= 0 else '未知'}%",
        f"近 24 小时 Token：{token_count(day.get('total_tokens'))}",
        f"近 7 天 Token：{token_count(week.get('total_tokens'))}",
        f"数据来源：{usage.source or '未知'}",
        f"更新时间：{usage.last_updated or '未知'}",
    ]
    if bool_value(display.get("show_codex_five_hour_quota"), False):
        lines.insert(
            1,
            f"5 小时额度：{usage.five_hour_percent_left if usage.five_hour_percent_left >= 0 else '未知'}%",
        )
    if usage.error:
        lines.append(f"错误：{usage.error}")
    if usage.zai_usage.source != "disabled":
        lines.append("")
        lines.append(f"z.ai 套餐：{usage.zai_usage.plan_type or '未知'}")
        five_hour = zai_five_hour_limit(usage.zai_usage)
        if five_hour:
            value = int_range(five_hour.get("percent_left"), -1, -1, 100)
            lines.append(
                f"z.ai 5 小时额度：{value if value >= 0 else '未知'}%"
            )
        if usage.zai_usage.error:
            lines.append(f"z.ai 错误：{usage.zai_usage.error}")
    return "\n".join(lines) + "\n"


def generate_settings_html(message: str = "") -> str:
    cfg = private_config()
    server = cfg["server"]
    refresh = cfg["refresh"]
    codex = cfg["codex"]
    z_ai = cfg["z_ai"]
    display = cfg["display"]
    saved = f'<p class="saved">{escape(message)}</p>' if message else ""
    checked = lambda value: " checked" if value else ""
    selected = lambda current, value: " selected" if current == value else ""
    if z_ai.get("api_key"):
        zai_key_placeholder = "已保存到 config.local.json，留空保留"
    elif os.environ.get("Z_AI_API_KEY"):
        zai_key_placeholder = "已通过 Z_AI_API_KEY 配置"
    else:
        zai_key_placeholder = "也可使用 Z_AI_API_KEY"
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>InkDash Lite 设置</title>
  <style>
    body {{ font-family: Arial, Helvetica, sans-serif; font-size: 24px; line-height: 1.35; max-width: 820px; margin: 0 auto; padding: 24px; color: #000; background: #fff; }}
    h1 {{ font-size: 38px; margin: 0 0 20px; }}
    fieldset {{ border: 3px solid #000; margin: 18px 0; padding: 16px; }}
    legend {{ font-weight: bold; padding: 0 8px; }}
    label {{ display: block; margin: 12px 0; }}
    input, select, button {{ font-size: 24px; padding: 8px; border: 2px solid #000; background: #fff; color: #000; }}
    button {{ font-weight: bold; }}
    .saved {{ border: 2px solid #000; padding: 10px; }}
  </style>
</head>
<body>
  <h1>InkDash Lite 设置</h1>
  {saved}
  <form method="post" action="/settings">
    <fieldset>
      <legend>服务</legend>
      <label>Host <input name="host" value="{escape(str(server.get('host', '0.0.0.0')), quote=True)}"></label>
      <label>Port <input name="port" type="number" min="1" max="65535" value="{server.get('port', 8080)}"></label>
    </fieldset>
    <fieldset>
      <legend>刷新</legend>
      <label>数据刷新秒数 <input name="interval_seconds" type="number" min="30" max="3600" value="{refresh.get('interval_seconds', 300)}"></label>
      <label>页面刷新毫秒 <input name="auto_refresh_page_ms" type="number" min="30000" max="3600000" value="{refresh.get('auto_refresh_page_ms', 300000)}"></label>
    </fieldset>
    <fieldset>
      <legend>Codex</legend>
      <label><input name="codex_enabled" type="checkbox"{checked(codex.get('enabled'))}> 启用 Codex 监控</label>
      <label>来源
        <select name="codex_source">
          <option value="auto"{selected(codex.get('source'), 'auto')}>auto</option>
          <option value="cli"{selected(codex.get('source'), 'cli')}>cli</option>
          <option value="session"{selected(codex.get('source'), 'session')}>session</option>
        </select>
      </label>
      <label>会话文件扫描数量 <input name="session_file_limit" type="number" min="1" max="200" value="{codex.get('session_file_limit', 10)}"></label>
    </fieldset>
    <fieldset>
      <legend>z.ai（可选）</legend>
      <label><input name="z_ai_enabled" type="checkbox"{checked(z_ai.get('enabled'))}> 启用 z.ai 监控</label>
      <label>API 区域
        <select name="z_ai_region">
          <option value="bigmodel-cn"{selected(z_ai.get('region'), 'bigmodel-cn')}>BigModel CN</option>
          <option value="global"{selected(z_ai.get('region'), 'global')}>Global (api.z.ai)</option>
        </select>
      </label>
      <label>API Key <input name="z_ai_api_key" type="password" value="" placeholder="{escape(zai_key_placeholder, quote=True)}"></label>
      <label><input name="z_ai_clear_api_key" type="checkbox"> 清除 config.local.json 中保存的 z.ai API Key</label>
    </fieldset>
    <fieldset>
      <legend>显示</legend>
      <label><input name="show_codex_five_hour_quota" type="checkbox"{checked(display.get('show_codex_five_hour_quota'))}> 显示 Codex 5 小时额度</label>
      <label><input name="show_plan_type" type="checkbox"{checked(display.get('show_plan_type'))}> 显示套餐名</label>
      <label><input name="show_data_source" type="checkbox"{checked(display.get('show_data_source'))}> 显示数据来源</label>
      <label><input name="show_last_updated" type="checkbox"{checked(display.get('show_last_updated'))}> 显示更新时间</label>
      <label>字号比例 <input name="text_scale_percent" type="number" min="80" max="500" value="{display.get('text_scale_percent', 125)}">%</label>
    </fieldset>
    <button type="submit">保存</button>
    <a href="/">返回首页</a>
  </form>
</body>
</html>"""


def config_from_form(form: Dict[str, list]) -> Dict[str, Any]:
    def first(name: str, default: str = "") -> str:
        values = form.get(name)
        return values[0] if values else default

    current = private_config()
    current["server"]["host"] = first("host", current["server"]["host"])
    current["server"]["port"] = first("port", str(current["server"]["port"]))
    current["refresh"]["interval_seconds"] = first(
        "interval_seconds", str(current["refresh"]["interval_seconds"])
    )
    current["refresh"]["auto_refresh_page_ms"] = first(
        "auto_refresh_page_ms", str(current["refresh"]["auto_refresh_page_ms"])
    )
    current["codex"]["enabled"] = "codex_enabled" in form
    current["codex"]["source"] = first("codex_source", current["codex"]["source"])
    current["codex"]["session_file_limit"] = first(
        "session_file_limit", str(current["codex"]["session_file_limit"])
    )
    current["z_ai"]["enabled"] = "z_ai_enabled" in form
    current["z_ai"]["region"] = first(
        "z_ai_region", current["z_ai"]["region"]
    )
    submitted_zai_key = first("z_ai_api_key").strip()
    if submitted_zai_key:
        current["z_ai"]["api_key"] = submitted_zai_key
    if "z_ai_clear_api_key" in form:
        current["z_ai"]["api_key"] = ""
    current["display"]["show_codex_five_hour_quota"] = (
        "show_codex_five_hour_quota" in form
    )
    current["display"]["show_plan_type"] = "show_plan_type" in form
    current["display"]["show_data_source"] = "show_data_source" in form
    current["display"]["show_last_updated"] = "show_last_updated" in form
    current["display"]["text_scale_percent"] = first(
        "text_scale_percent", str(current["display"]["text_scale_percent"])
    )
    return normalize_config(current)


class InkDashLiteHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        logger.info("%s - %s", self.client_address[0], fmt % args)

    def send_body(self, status: int, body: str, content_type: str = "text/html; charset=utf-8") -> None:
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.end_headers()
        self.wfile.write(data)

    def usage_snapshot(self) -> CodexUsage:
        with cache_lock:
            return usage_cache

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/":
            self.send_body(200, generate_main_html(self.usage_snapshot()))
        elif path == "/settings":
            self.send_body(200, generate_settings_html())
        elif path == "/status.txt":
            self.send_body(200, generate_status_text(self.usage_snapshot()), "text/plain; charset=utf-8")
        elif path == "/api/usage":
            self.send_body(200, json.dumps(self.usage_snapshot().to_dict(), ensure_ascii=False, indent=2), "application/json; charset=utf-8")
        elif path == "/api/config":
            self.send_body(200, json.dumps(public_config(), ensure_ascii=False, indent=2), "application/json; charset=utf-8")
        elif path == "/api/health":
            with cache_lock:
                usage = usage_cache
                if usage.source == "disabled":
                    status = "disabled"
                elif usage.stale:
                    status = "degraded"
                elif usage_fetch_succeeded(usage):
                    status = "healthy"
                else:
                    status = "unavailable"
                zai = usage.zai_usage
                if zai.source == "disabled":
                    zai_status = "disabled"
                elif zai.stale:
                    zai_status = "degraded"
                elif zai_fetch_succeeded(zai):
                    zai_status = "healthy"
                else:
                    zai_status = "unavailable"
                payload = {
                    "ok": usage_fetch_succeeded(usage) and not usage.stale,
                    "status": status,
                    "checked_at": now_display(),
                    "last_success_at": usage.last_updated,
                    "last_attempt_at": usage.last_attempt,
                    "source": usage.source,
                    "stale": usage.stale,
                    "consecutive_failures": usage.consecutive_failures,
                    "error": usage.error,
                    "fetch_count": fetch_count,
                    "last_fetch_time": last_fetch_time,
                    "z_ai": {
                        "ok": zai_fetch_succeeded(zai) and not zai.stale,
                        "status": zai_status,
                        "last_success_at": zai.last_updated,
                        "last_attempt_at": zai.last_attempt,
                        "source": zai.source,
                        "stale": zai.stale,
                        "consecutive_failures": zai.consecutive_failures,
                        "error": zai.error,
                    },
                }
            self.send_body(200, json.dumps(payload, ensure_ascii=False, indent=2), "application/json; charset=utf-8")
        else:
            self.send_body(404, "404 Not Found\n", "text/plain; charset=utf-8")

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if path != "/settings":
            self.send_body(404, "404 Not Found\n", "text/plain; charset=utf-8")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_body(400, "Bad Request\n", "text/plain; charset=utf-8")
            return
        if length <= 0 or length > MAX_POST_BYTES:
            self.send_body(413, "Request body too large\n", "text/plain; charset=utf-8")
            return
        body = self.rfile.read(length).decode("utf-8", errors="replace")
        form = parse_qs(body, keep_blank_values=True)
        save_config(config_from_form(form))
        self.send_body(200, generate_settings_html("设置已保存；监听地址或端口需要重启后生效。"))


def run_server(host: str, port: int) -> None:
    server = ThreadingHTTPServer((host, port), InkDashLiteHandler)
    logger.info("%s listening on http://%s:%s", APP_NAME, host, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("收到退出信号，正在关闭 %s", APP_NAME)
    finally:
        server.server_close()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="InkDash Lite")
    parser.add_argument("--host", help="覆盖 config.json 中的监听地址")
    parser.add_argument("--port", type=int, help="覆盖 config.json 中的监听端口")
    return parser.parse_args()


def main() -> None:
    global config, usage_cache, last_fetch_time, fetch_count
    setup_logging()
    config = normalize_config(load_config())
    args = parse_args()
    if args.host:
        config["server"]["host"] = args.host
    if args.port:
        config["server"]["port"] = int_range(args.port, server_port(), 1, 65535)

    usage_cache = load_last_good_usage()
    refresh_cache_once()
    threading.Thread(target=refresh_cache, kwargs={"sleep_before_first": True}, daemon=True).start()
    run_server(server_host(), server_port())


config = normalize_config(load_config())
usage_cache = CodexUsage()


if __name__ == "__main__":
    main()
