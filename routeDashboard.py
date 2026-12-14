# SPDX-License-Identifier: MIT
"""Loopback dashboard and settings for RouteYard routing sessions.

Read-only view built from data this launcher already produces:

* ``.route.log`` beside the launcher: every routing decision the proxy made.
* Claude Code transcripts: per-turn token usage and which provider answered.
* OpenRouter ``/api/v1/key``: monthly limit, spend and reset date.

The server binds loopback only, never prints the provider key, never serves
prompt text and never modifies routing logs or transcripts. Authenticated settings
actions explicitly update the shared configuration file. Run it next to a routing session:

    python routeDashboard.py --port 8787
"""

import argparse
import atomicReplace
import manifestStore
import contextlib
import concurrent.futures
import gzip
import hashlib
import hmac
import http.client
import json
import math
import os
import re
import secrets
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import webbrowser
import concurrent.futures
import startupDiagnostics
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
from pathlib import Path

import autopilot
import brandNames
import routeConfig
import mcpRegistry
import scheduler
import skillRegistry
import skillUsage
import runLedger
import triggerRegistry
import webhookRegistry
import watchdog
from routeHttp import NoRedirect as _NoRedirect, request_json as _http_json, tls_context as _tls_context
import routeVersion
# Reuse the launcher's Windows process identity: a recorded pid is only a dashboard while
# its creation time matches. Without the primitive (non-Windows) nothing can be verified,
# so the identity helpers refuse every signal instead of falling back to a bare pid kill.
try:
    from localProcessTree import own_tree_pids, process_identity
except (ImportError, ValueError):
    def process_identity(pid):
        return None

    def own_tree_pids():
        return {os.getpid()}


ROOT = Path(__file__).resolve().parent
UPDATE_LOCK_PATH = ROOT / brandNames.lock_stem(ROOT, "routeyard-update")
UPDATE_INCOMPLETE = brandNames.data_path(ROOT, ".routeyard-update-incomplete")
ROUTE_LOG = ROOT / ".route.log"
METRICS_FILE = ROOT / ".proxy-metrics.json"
PROXY_FILE = ROOT / "claudeRouteProxy.mjs"
PID_FILE = ROOT / ".dashboard.pid"
SESSION_HANDOFF_FILE = ROOT / ".session-handoff.json"
SESSION_SELECTION_FILE = ROOT / ".dashboard.session"
ATTENTION_FILE = ROOT / ".dashboard-attention.json"
PROJECTS = Path.home() / ".claude" / "projects"
DEFAULT_PORT = 8787
ACCOUNT_TTL = 60
SESSION_SUFFIX = ".jsonl"
ROUTE_WINDOW = 60
ROUTING_EVENTS_CAP = 2000
SHORT_WINDOW = 10
TIMELINE_HOURS = 24
BYTES_CAP = 65536
# Endpoints users configure by hand; any other model-list path is treated as opaque (masked).
SAFE_URL_PATHS = {"/v1/messages", "/v1/models", "/api/tags"}
SOURCE_LABELS = {"external": "외부 서비스", "plan": "Plan(Anthropic)"}
# Writing settings is limited to the one settings file (routeyard.config.yaml) and these keys.
CONFIG_FILES = {
    "openrouter": {"path": routeConfig.CONFIG_PATH,
                   "secret": {"ANTHROPIC_AUTH_TOKEN"},
                   "required": ("ANTHROPIC_AUTH_TOKEN", "OPENROUTER_MODEL"),
                   "fields": ("OPENROUTER_MODEL", "OPENROUTER_UPSTREAM_PROVIDER", "OPENROUTER_REASONING", "ANTHROPIC_AUTH_TOKEN")},
    "local": {"path": routeConfig.CONFIG_PATH,
              # Server addresses can carry credentials (user:pass@, ?token=), so they are masked like keys.
              "secret": {"LOCAL_LLM_API_KEY", "LOCAL_LLM_URL", "LOCAL_LLM_HTTP_URL", "LOCAL_LLM_MODELS_URL"},
              # An empty masked value means "keep"; these optional ones can be cleared explicitly.
              "clearable": {"LOCAL_LLM_HTTP_URL", "LOCAL_LLM_MODELS_URL", "LOCAL_LLM_CONTEXT_WINDOW",
                            "LOCAL_LLM_CA_FILE", "LOCAL_LLM_ALT_MODEL"},
              "required": ("LOCAL_LLM_URL", "LOCAL_LLM_MODEL"),
              "fields": ("LOCAL_LLM_URL", "LOCAL_LLM_API_KEY", "LOCAL_LLM_MODEL",
                         "LOCAL_LLM_ALLOW_REMOTE", "LOCAL_LLM_HTTP_URL", "LOCAL_LLM_MODELS_URL",
                         "LOCAL_LLM_CONTEXT_WINDOW", "LOCAL_LLM_CA_FILE", "LOCAL_LLM_ALT_MODEL")},
    # Model backends called by the unchanged Claude Code host.
    "cli": {"path": routeConfig.CONFIG_PATH, "secret": set(),
            "required": ("CLI_KIND",),
            "fields": ("CLI_KIND", "CLI_MODEL", "CLI_BINARY", "CLI_TIMEOUT_S")},
}
# Configured services available for the next launch; runtime capability checks remain separate.
ROUTING_PROVIDERS = ("openrouter", "local", "cli")
# Remember the write token so a dashboard restart keeps the tabs that were already opened with
# the write_url working. The file sits inside the same-user boundary as the console write_url;
# delete it (or set DASHBOARD_TOKEN) to rotate the token on the next start.
TOKEN_PATH = ROOT / ".dashboard.token"
_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{16,128}")


def _load_or_create_token(path=None, narrow=None):
    # An existing, looser token file is narrowed to the current user once at load (Windows
    # ignores 0o600). The token is not rotated: tabs opened with the write_url depend on it.
    # The import-time call (path=None) leaves an existing file alone so merely importing
    # this module, as tests do, never changes a real file's ACL; main() narrows it instead.
    narrow = (path is not None) if narrow is None else narrow
    path = TOKEN_PATH if path is None else Path(path)
    env_token = os.environ.pop("DASHBOARD_TOKEN", "")
    if env_token and _TOKEN_PATTERN.fullmatch(env_token):
        return env_token
    if env_token:
        # An invalid env token becomes an HTTP header that `secrets.compare_digest`
        # rejects with TypeError on non-ASCII str — that killed every authorized
        # request until restart. Reject the value and fall through to the file/rotation
        # path so the dashboard still starts with a usable token (audit Info).
        pass

    def read():
        try:
            with open(path, "r", encoding="ascii") as handle:
                candidate = handle.read(160).strip()
        except (OSError, UnicodeError):
            return ""
        return candidate if _TOKEN_PATTERN.fullmatch(candidate) else ""

    existing = read()
    if existing:
        if narrow:
            manifestStore.restrict_to_owner(path)
        return existing
    fresh = secrets.token_urlsafe(24)
    try:
        fd = manifestStore.open_private(path, exclusive=True)
    except FileExistsError:
        # Another dashboard created it first; prefer its token when it becomes readable. A
        # corrupt file stays unreadable, so replace it instead of returning an unpersisted token.
        for _ in range(20):
            existing = read()
            if existing:
                return existing
            time.sleep(0.01)
        try:
            manifestStore.restrict_to_owner(path)
            fd = manifestStore.open_private(path, exclusive=False)
        except OSError:
            return fresh
    except OSError:
        return fresh
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(fresh + "\n")
    return fresh


TOKEN = _load_or_create_token()

_LOCK = threading.Lock()
_SESSIONS = {}
_ACCOUNT = {"at": 0.0, "data": None}
_PRICING = {"at": 0.0, "data": None}
_SNAPSHOT = {"at": 0.0, "data": None}
_SNAPSHOT_ETAG_CACHE = None
PRICING_TTL = 3600
# A failed lookup is retried soon: one DNS blip must not freeze cost estimates for an hour.
PRICING_ERROR_TTL = 60

# Why a request left the replacement route, in one line, plus what the reader can do about it.
REASON_HELP = {
    "native_feature:plan_model": ["Plan 전용 모델", "Opus·Haiku 등은 설계상 Plan으로 갑니다. Sonnet으로 요청하세요."],
    "native_feature:token_count": ["토큰 수 계산", "count_tokens 요청은 항상 Plan입니다. 정상 동작입니다."],
    "native_feature:unsupported_beta": ["모르는 beta", "CLI가 새 beta를 보냈습니다. 실행기를 최신으로 갱신하세요."],
    "native_feature:unsupported_content_field": ["모르는 콘텐츠 필드", "이력 블록에 라우터가 모르는 필드가 있습니다. 실행기를 갱신하세요."],
    "native_feature:unsupported_content_block": ["모르는 콘텐츠 블록", "서버 도구·inline 블록처럼 외부가 표현할 수 없는 내용입니다."],
    "native_feature:unsupported_content": ["콘텐츠 형식", "메시지 내용 형식이 예상과 다릅니다."],
    "native_feature:unsupported_tool_definition": ["서버 전용 도구", "외부 제공자가 실행할 수 없는 도구 정의입니다."],
    "native_feature:unsupported_tool_choice": ["tool_choice 구성", "tool_choice에 예상 밖 필드가 있습니다."],
    "native_feature:unsupported_output_config": ["지원하지 않는 출력 설정", "structured output 등 외부가 지원하지 않는 설정입니다."],
    "native_feature:unsupported_thinking_config": ["thinking 구성", "thinking 설정에 예상 밖 필드가 있습니다."],
    "native_feature:unsupported_context_management": ["서버 문맥 편집", "외부 제공자는 문맥 편집을 지원하지 않습니다."],
    "native_feature:unsupported_message_shape": ["메시지 형식", "역할이나 필드 구성이 예상과 다릅니다."],
    "fallback": ["외부 실패 후 Plan", "이 요청만 Plan으로 처리했습니다. 다음 요청은 다시 외부로 시도합니다."],
    "local_busy": ["Local 요청 대기 한도 초과", "이 프록시의 Local 실행 슬롯을 기다리다 한도를 넘었습니다. 일반 모드는 Plan으로 처리하며, 전용 모드는 잠시 후 재시도하세요. 공유 서버 전체 부하를 뜻하지 않습니다."],
    "circuit_open": ["외부 대기 중", "장애 후 30초 대기 또는 복구 확인 중입니다. 잠시 후 다시 시도하세요."],
}

HELP_SECTION = {
    "commands": [
        ["python routeDashboard.py --status", "한 줄 JSON + 종료 코드"],
        ["python routeDashboard.py --status --pretty", "읽기 좋게 들여쓰기"],
        ["python routeDashboard.py --status --usage", "토큰·비용까지 집계 (느림)"],
        ["python routeDashboard.py --status --offline", "OpenRouter 호출·로컬 프록시 생존 확인 생략"],
        ["powershell -File RouteYardDashboard.ps1", "고정 포트(8787)로 이 페이지 열기"],
        ["python routeDashboard.py --stop", "대시보드만 종료 (실행기 세션은 유지)"],
    ],
    "endpoints": [
        ["GET /api/status", "위와 같은 요약 JSON"],
        ["GET /api/diagnostics", "AI용 읽기 전용 진단 JSON; 외부 API·추론 호출 없음"],
        ["GET /api/snapshot", "이 페이지가 쓰는 전체 데이터"],
        ["GET /api/config", "세 서비스 설정(비밀값은 마스킹)"],
        ["GET /api/models", "모델 목록 (CLI는 ?kind=codex|grok|claude)"],
        ["GET /api/cli", "감지된 CLI 종류·버전·경로"],
        ["GET /api/usage-stats", "기간별 사용량 (?period=day|week|month)"],
        ["GET·POST /api/blackbox", "블랙박스 상태 조회와 시작·문제 표시·종료"],
        ["GET·POST /api/mcp", "MCP 커넥터 목록·검사·도구 호출·세션 전달"],
        ["GET·POST /api/skills", "로컬 SKILL.md 목록·본문 열람·고정·세션 전달"],
        ["GET·POST /api/triggers", "예약 목록·틱 실행·대기열·발화 기록"],
        ["GET·POST /api/autopilot", "오토파일럿 상태·계획·실행·승인·정책"],
        ["GET·POST /api/webhooks", "웹훅 수신기 상태·훅 정의(비밀 값 제외)"],
        ["POST /hooks/<id>", "서명된 외부 이벤트 하나를 대기열에 넣기"],
        ["POST /api/default-provider", "기본 실행 서비스 저장 (auto/openrouter/local/cli/sonnet)"],
        ["POST /api/config", "서비스 설정 저장·삭제(clear)"],
        ["POST /api/test", "연결 검사 (metadata·inference·tool_roundtrip)"],
        ["POST /api/config-reset", "OpenRouter·Local 인증 정보 삭제·초기화"],
        ["POST /api/attention", "대시보드 주의 항목 확인·미루기·해결"],
        ["GET /api/metrics (프록시)", "프록시 카운터. 같은 세션 토큰 필요, 127.0.0.1 전용"],
    ],
    "states": [["external", "외부 모델 사용 중 (Local·OpenRouter·CLI)"], ["plan", "Plan 우회 중"],
               ["idle", "유휴(5분 이상 결정 없음)"], ["unknown", "기록 없음"]],
    "exit_codes": [["0", "정상"], ["2", "현재 Plan 경로"], ["3", "심각 경고"], ["4", "라우팅 기록 없음"]],
    "sources": [["라우팅 결정", "실행기 폴더의 .route.log (프록시가 기록)"],
                ["토큰·모델", "Claude Code 세션 기록 (~/.claude/projects)"],
                ["크레딧·단가", "OpenRouter /api/v1/key, /api/v1/models"],
                ["상태 JSON", "GET /api/status 또는 python routeDashboard.py --status"]],
}
ROUTE_TAIL_BYTES = 4 * 1024 * 1024
# A cold read reads the head too: a long session's start marker can be many megabytes
# behind the tail, and without it stale-code detection silently disappears.
ROUTE_HEAD_BYTES = 64 * 1024
ROUTE_START = re.compile(r"^--- proxy start\b(.*?)---$")
# Tolerated clock disagreement before a timestamp is treated as unknown instead of "now".
CLOCK_SKEW_TOLERANCE = 5.0


SCAN_DAYS = 7
SCAN_FILES = 300


def _store(provider=None):
    # All sections share one file, including when only one service is available.
    spec = CONFIG_FILES[provider] if provider not in (None, "routing") else next(iter(CONFIG_FILES.values()))
    return routeConfig.Store(spec["path"])


def read_settings(provider):
    """One service's stored settings as {NAME: value}; empty when missing, unreadable or invalid."""
    try:
        return _store(provider).read_provider(provider)
    except (routeConfig.ConfigError, OSError):
        return {}


_ROUTE_TAIL = {"path": None, "events": [], "offset": 0, "digest": None}


def _parse_route_line(line):
    stamp, _, rest = line.partition(" ")
    rest = rest.strip()
    # Only an ISO-8601 stamp plus one space is accepted. A value whose parsing later
    # raises cannot come from the proxy: treating it as an event would let a planted
    # line steer session boundaries or staleness (audit Info: log parser spoofing).
    try:
        datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    start = ROUTE_START.match(rest)
    if start:
        attrs = dict(re.findall(r"([A-Za-z_]+)=([^\s]+)", start.group(1)))
        event = {"ts": stamp, "event": "proxy_start"}
        for name in ("code", "hash", "instance"):
            if attrs.get(name):
                event[name] = attrs[name]
        if attrs.get("continued") == "1":
            event["continued"] = True
        return event
    if not rest.startswith("{"):
        return None
    try:
        payload = json.loads(rest)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    return {"ts": stamp, **payload}


def _route_instance(event):
    """Which launcher instance wrote an event; None for logs from an older proxy."""
    value = event.get("instanceId") or event.get("instance")
    return value if isinstance(value, str) and value else None


def _read_route_head(handle, size):
    """Start markers from the first bytes of the file: only they identify a long session."""
    if size <= 0:
        return []
    handle.seek(0)
    head = handle.read(min(ROUTE_HEAD_BYTES, size))
    markers = []
    lines = head.split(b"\n")[:-1] if b"\n" in head else []
    for raw in lines:
        parsed = _parse_route_line(raw.decode("utf-8", errors="replace"))
        if parsed and parsed.get("event") == "proxy_start":
            markers.append(parsed)
    # Only the newest marker in the head is the session that owns this file so far.
    return markers[-1:]


def _parse_route_log_unlocked(path=None, limit=5000, incremental=True):
    """Return the tail of the route log as events with a UTC timestamp.

    The log only grows during a session, so a parked byte offset keeps each refresh to
    the lines appended since the previous one. A truncated or replaced file falls back
    to a full read, a trailing partial line waits for its newline, and
    `incremental=False` always reads everything. Cold reads re-read the head marker and
    carry over the previous session's marker, so rotation and long files keep the
    stale-code identity the dashboard depends on.
    """
    path = Path(path or ROUTE_LOG)
    try:
        info = path.stat()
    except OSError:
        _ROUTE_TAIL.update({"path": None, "events": [], "offset": 0, "digest": None})
        return []
    path_key = str(path.resolve())
    state = _ROUTE_TAIL
    cold_markers = []
    try:
        with path.open("rb") as handle:
            info = os.fstat(handle.fileno())
            identity = (info.st_dev, info.st_ino) if info.st_ino else None
            prefix = handle.read(256)
            digest = hashlib.sha256(prefix).hexdigest()
            # A rewritten or rotated file keeps its byte length often enough that size
            # alone cannot tell it apart from an append; the leading bytes can.
            if (incremental and state["path"] == path_key and state["digest"] == digest
                    and (identity is None or state.get("identity") is None or state["identity"] == identity)
                    and state["offset"] <= info.st_size):
                start = state["offset"]
                skip_partial = False
            else:
                # A cold read only needs the tail: a log that grew for weeks must not be
                # parsed in full on every dashboard start. The head is read separately so
                # a start marker megabytes behind the tail survives.
                start = max(0, info.st_size - ROUTE_TAIL_BYTES) if info.st_size > ROUTE_TAIL_BYTES else 0
                cold_markers = _read_route_head(handle, start) if start > 0 else []
                # A replaced log keeps no identity unless its own head says it continues
                # the rotated file; otherwise an unrelated older session would leak in.
                continuation = any(event.get("continued") for event in cold_markers)
                carried = ([e for e in state["events"] if e.get("event") == "proxy_start"][-1:]
                           if continuation else [])
                markers = []
                # The carried marker belongs to the file that was rotated away; a
                # continuation marker in the new file is newer and must stay last.
                for event in carried + cold_markers:
                    if event not in markers:
                        markers.append(event)
                skip_partial = start > 0
                if skip_partial:
                    handle.seek(start - 1)
                    skip_partial = handle.read(1) != b"\n"
                state["events"] = markers
                state["offset"] = start
            handle.seek(start)
            chunk = handle.read()
            if skip_partial and chunk:
                # The tail almost certainly starts mid-line; drop that fragment but keep the
                # offset absolute so the next refresh stays incremental.
                newline = chunk.find(b"\n")
                if newline >= 0:
                    start += newline + 1
                    chunk = chunk[newline + 1:]
                else:
                    chunk = b""
    except OSError:
        return list(state["events"])
    if chunk:
        end = chunk.rfind(b"\n")
        if end < 0:
            state.update({"path": path_key, "digest": digest, "identity": identity})
            return list(state["events"])
        complete = chunk[: end + 1]
        for raw in complete.splitlines():
            parsed = _parse_route_line(raw.decode("utf-8", errors="replace"))
            if parsed:
                state["events"].append(parsed)
        if len(state["events"]) > limit:
            dropped = state["events"][:-limit]
            kept = state["events"][-limit:]
            # The session's identity marker must survive the event cap; without it
            # stale-code detection disappears exactly for long, busy sessions.
            marker = next((event for event in reversed(dropped)
                           if event.get("event") == "proxy_start"), None)
            state["events"] = ([marker] + kept) if marker else kept
        start += len(complete)
    state.update({"path": path_key, "digest": digest, "identity": identity, "offset": start})
    return list(state["events"])


_TAIL_LOCK = threading.Lock()


def parse_route_log(path=None, limit=5000, incremental=True):
    """Thread-safe wrapper: the parked offset is shared by request handlers and the refresher."""
    with _TAIL_LOCK:
        return _parse_route_log_unlocked(path, limit, incremental)


def _age_seconds(stamp, now):
    try:
        then = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    delta = (now - then).total_seconds()
    # A future timestamp means the clocks disagree (VM resume, NTP step). It is not
    # "0 seconds ago": treat it as unknown so a dead proxy cannot look freshly active.
    if delta < -CLOCK_SKEW_TOLERANCE:
        return None
    return max(0.0, delta)


def _local_hour(stamp):
    """Bucket key in local time so daily totals match the user's clock."""
    try:
        then = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    local = then.astimezone()
    # Formatting by hand avoids strftime, which dominated the cold transcript scan.
    return f"{local.year:04d}-{local.month:02d}-{local.day:02d}T{local.hour:02d}"


def route_transitions(events, limit=12):
    """Collapse consecutive identical decisions into state changes with their duration."""
    selected = [event for event in events if event.get("event") == "route_selected"]
    entries = []
    for event in selected:
        provider = "external" if event.get("provider") in ROUTING_PROVIDERS else "plan"
        key = (provider, event.get("reason"), event.get("detail"))
        if entries and entries[-1]["key"] == key:
            entries[-1]["count"] += 1
            entries[-1]["last_ts"] = event["ts"]
            if event.get("model"):
                entries[-1]["model"] = event["model"]
            continue
        entries.append({"key": key, "state": provider, "reason": event.get("reason"),
                        "detail": event.get("detail"), "model": event.get("model"),
                        "first_ts": event["ts"], "last_ts": event["ts"], "count": 1})
    for index, entry in enumerate(entries):
        following = entries[index + 1]["first_ts"] if index + 1 < len(entries) else None
        entry["seconds"] = _seconds_between(entry["first_ts"], following)
        entry["ongoing"] = following is None
        entry.pop("key", None)
    return entries[-limit:]


def _signed_seconds_between(first, second):
    try:
        start = datetime.fromisoformat(str(first).replace("Z", "+00:00"))
        end = datetime.fromisoformat(str(second).replace("Z", "+00:00")) if second else None
    except ValueError:
        return None
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if end is None:
        return None
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    return (end - start).total_seconds()


def _seconds_between(first, second):
    elapsed = _signed_seconds_between(first, second)
    return max(0.0, elapsed) if elapsed is not None else None


def _in_session(stamp, started, now):
    elapsed = _signed_seconds_between(started, stamp)
    age = _signed_seconds_between(stamp, now.isoformat())
    return elapsed is not None and elapsed >= 0 and age is not None and age >= 0


SHAPE_FAMILIES = ("sonnet", "opus", "haiku", "fable", "other")


def _count_shape(shapes, event):
    """Tally one content-free ``request_shape`` event; only literal booleans count as true."""
    family = event.get("family") if event.get("family") in SHAPE_FAMILIES else "other"
    tools = event.get("tools") is True
    text_only = not tools and event.get("tool_blocks") is not True and event.get("media") is not True
    shapes["total"] += 1
    row = shapes["by_family"].setdefault(family, {"no_tools": 0, "tools": 0})
    row["tools" if tools else "no_tools"] += 1
    if text_only:
        shapes["text_only"][family] = shapes["text_only"].get(family, 0) + 1


def _scope_events(events, instance):
    """Keep one launcher instance's events; a log from an older proxy has no ids."""
    if not instance:
        return events
    tagged = [event for event in events if _route_instance(event)]
    if not tagged:
        return events
    return [event for event in events if _route_instance(event) == instance]


def _instance_summary(events):
    """Per-launcher totals so two concurrent sessions are visible instead of merged."""
    found = {}
    for event in events:
        name = _route_instance(event)
        if not name:
            continue
        row = found.setdefault(name, {"instance": name, "requests": 0, "failures": 0,
                                      "last_ts": None, "provider": None})
        if event.get("event") == "route_selected":
            row["requests"] += 1
            row["provider"] = event.get("provider") if event.get("provider") in ROUTING_PROVIDERS else "plan"
        elif event.get("event") in ("external_attempt_failed", "stream_broken"):
            row["failures"] += 1
        if event.get("ts"):
            row["last_ts"] = event["ts"]
    return sorted(found.values(), key=lambda row: row["last_ts"] or "", reverse=True)


# Only these fixed bridge codes may appear in public dashboard snapshots. Routing logs
# can contain user-controlled or stale data, so never echo an arbitrary backend string.
_CLI_PUBLIC_DIAGNOSTICS = frozenset({
    "invalid_request", "unsupported_request", "wrong_model", "not_logged_in", "cli_failed",
    "cli_process_failed", "cli_turn_failed", "cli_empty_output", "cli_reported_rate_limit", "cli_reported_context_limit",
    "backend_version_unverified", "invalid_response", "invalid_tool_call", "invalid_tool_choice",
    "invalid_usage", "incomplete_response", "native_tool_execution_detected", "spawn_failed",
    "process_tracking_unavailable", "timeout", "cancelled", "request_too_large", "output_too_large",
    "backend_busy", "cli_storage_failed",
})


def _public_cli_backend_code(event):
    code = event.get("backend_code")
    return code if (event.get("event") == "cli_mode_rejected" and event.get("provider") == "cli"
                    and isinstance(code, str) and code in _CLI_PUBLIC_DIAGNOSTICS) else None


def routing_state(events, now=None, idle_after=300, instance=None):
    """Summarise the newest decisions: what is serving traffic right now."""
    now = now or datetime.now(timezone.utc)
    instances = _instance_summary(events)
    # A shared log holds every session; default to the instance that started most recently.
    if instance is None:
        for event in reversed(events):
            if event.get("event") == "proxy_start" and _route_instance(event):
                instance = _route_instance(event)
                break
    events = _scope_events(events, instance)
    # Bound the per-refresh work: one CLI session keeps far fewer events in a 60 minute
    # window, while a pathological log still renders in a few milliseconds.
    truncated = len(events) > ROUTING_EVENTS_CAP or len(events) >= 5000
    if len(events) > ROUTING_EVENTS_CAP:
        events = events[-ROUTING_EVENTS_CAP:]
        truncated = True
    start_index = next((i for i in range(len(events) - 1, -1, -1)
                        if events[i].get("event") == "proxy_start"), -1)
    selected = [e for e in events[start_index + 1:] if e.get("event") == "route_selected"]
    last = selected[-1] if selected else None
    age = _age_seconds(last["ts"], now) if last else None
    if last is None:
        state = "unknown"
    elif age is None:
        # A future timestamp (clock skew) is not evidence of a current route.
        state = "unknown"
    elif age > idle_after:
        state = "idle"
    elif last.get("provider") in ROUTING_PROVIDERS:
        state = "external"
    else:
        state = "plan"

    # Both windows use the same timestamp parse, keeping independent aggregates.
    aged_events = [(event, _age_seconds(event["ts"], now)) for event in events]

    def aggregate(minutes):
        counts = {"external": 0, "plan": 0}
        providers = {}
        plan_reasons = {}
        failures = {}
        models = {}
        circuits = 0
        shapes = {"total": 0, "by_family": {}, "text_only": {}}
        kept = []

        def provider_row(name):
            return providers.setdefault(name, {"requests": 0, "failures": 0,
                                               "last_ts": None, "last_model": None})

        for event, age_sec in aged_events:
            if age_sec is None or age_sec > minutes * 60:
                continue
            name = event.get("event")
            if name == "route_selected":
                provider = event.get("provider") if event.get("provider") in ROUTING_PROVIDERS else "plan"
                key = "external" if event.get("provider") in ROUTING_PROVIDERS else "plan"
                counts[key] += 1
                row = provider_row(provider)
                row["requests"] += 1
                row["last_ts"] = event.get("ts")
                served = event.get("model")
                if isinstance(served, str) and served and len(served) <= 200:
                    row["last_model"] = served
                if key == "plan":
                    reason = event.get("reason") or "unknown"
                    detail = event.get("detail")
                    label = f"{reason}:{detail}" if detail and reason != "fallback" else reason
                    plan_reasons[label] = plan_reasons.get(label, 0) + 1
                if isinstance(served, str) and served and len(served) <= 200:
                    models[f"{key}:{served}"] = models.get(f"{key}:{served}", 0) + 1
            elif name in ("external_attempt_failed", "stream_broken"):
                status = event.get("status")
                label = str(status) if isinstance(status, int) else (event.get("category") or "unknown")
                if event.get("validation"):
                    label = f"{label}:{event['validation']}"
                failures[label] = failures.get(label, 0) + 1
                row = provider_row(event.get("provider") if event.get("provider") in ROUTING_PROVIDERS
                                   else "external")
                row["failures"] += 1
                row["last_ts"] = event.get("ts")
            elif name == "circuit_open":
                circuits += 1
            elif name == "request_shape":
                # One line per request: counted here, kept out of the "recent events" list.
                _count_shape(shapes, event)
                continue
            kept.append(event)
        return {"counts": counts,
                "providers": {name: row for name, row in sorted(providers.items())},
                "plan_reasons": sorted(plan_reasons.items(), key=lambda item: -item[1])[:6],
                "failures": sorted(failures.items(), key=lambda item: -item[1])[:6],
                "models": sorted(models.items(), key=lambda item: -item[1])[:6],
                "circuit_opens": circuits, "shapes": shapes, "events": kept}

    wide, short = aggregate(ROUTE_WINDOW), aggregate(SHORT_WINDOW)
    starts = [e for e in events if e.get("event") == "proxy_start"]
    last_model = last.get("model") if last and isinstance(last.get("model"), str) and 0 < len(last["model"]) <= 200 else None
    return {
        "state": state,
        "instance": instance,
        "instances": instances,
        "truncated": truncated,
        "last": {"ts": last["ts"], "provider": last.get("provider"), "reason": last.get("reason"),
                 "detail": last.get("detail"), "model": last_model,
                 "age_seconds": round(age, 1) if age is not None else None} if last else None,
        "window_minutes": ROUTE_WINDOW,
        "counts": wide["counts"],
        "providers": wide["providers"],
        "plan_reasons": wide["plan_reasons"],
        "failures": wide["failures"],
        "models": wide["models"],
        "circuit_opens": wide["circuit_opens"],
        "shapes": wide["shapes"],
        "short": {"minutes": SHORT_WINDOW, "counts": short["counts"], "providers": short["providers"],
                  "plan_reasons": short["plan_reasons"],
                  "failures": short["failures"], "models": short["models"],
                  "circuit_opens": short["circuit_opens"]},
        "proxy_started_at": starts[-1]["ts"] if starts else None,
        "proxy_code": starts[-1].get("code") if starts else None,
        "proxy_hash": starts[-1].get("hash") if starts else None,
        "proxy_instance": _route_instance(starts[-1]) if starts else None,
        "transitions": route_transitions(events),
        "recent": [{"ts": e["ts"], "event": e.get("event"), "provider": e.get("provider"),
                    "reason": e.get("reason"), "detail": e.get("detail"),
                    "status": e.get("status"), "category": e.get("category"),
                    **({"backend_code": _public_cli_backend_code(e)} if _public_cli_backend_code(e) else {})}
                   for e in wide["events"][-15:]],
    }


def _classify(message_id):
    # Anthropic message ids start with msg_01; replacement providers use other shapes.
    return "plan" if str(message_id or "").startswith("msg_01") else "external"


def _new_session_state():
    # The identity fields describe the bytes up to ``offset``; a transcript rewritten in
    # place keeps the offset but not the fingerprints, so both must be persisted together.
    # ``claims`` owns the turns this file was the first to see, so a message copied by
    # /resume or a fork is counted once across the whole scan window. ``tokens_1h`` is
    # the 1-hour-TTL share of cache writes, kept off the four compatible token axes.
    # ``deferred`` counts committed rows here that were skipped because another file owns
    # them: if that owner later disappears, this file must be re-read to count them.
    return {"offset": 0, "size": None, "mtime_ns": None, "head_sha": None, "tail_sha": None,
            "turns": 0, "external": 0, "plan": 0, "last_ts": None,
            "cwd": None, "git_branch": None,
            "tokens": {"external": [0, 0, 0, 0], "plan": [0, 0, 0, 0]},
            "tokens_1h": {"external": 0, "plan": 0},
            "models": {}, "hours": {}, "claims": {}, "deferred": 0}


USAGE_CACHE_FILE = ROOT / ".usage-cache.json"
USAGE_CACHE_VERSION = 8
USAGE_IDENTITY_BYTES = 4096
# The claim ledger is a cross-file exactly-once index, so it must not grow without a
# bound. Above this many claims the oldest transcripts' claims are dropped whole.
USAGE_CLAIM_CAP = 200_000
USAGE_CLAIM_KEY_CHARS = 20
_USAGE_CACHE_META = {"saved_at": 0.0}
_USAGE_DIRTY = {"flag": False, "at": 0.0}

# Hash of the turn's dedupe key -> path of the transcript that counted it first.
_CLAIM_OWNER = {}


def _load_usage_states():
    """Per-file aggregates from the last run, so a restart does not re-read every transcript."""
    try:
        data = json.loads(USAGE_CACHE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("version") != USAGE_CACHE_VERSION:
        return {}
    files = data.get("files")
    return files if isinstance(files, dict) else {}


def _is_sha256_hex(value):
    return (isinstance(value, str) and len(value) == 64
            and all(character in "0123456789abcdef" for character in value))


def _valid_hour_bucket(bucket):
    """A cached hour bucket is merged into totals, so a wrong shape would crash the scan."""
    if not isinstance(bucket, dict):
        return False
    for source in ("external", "plan"):
        part = bucket.get(source)
        if not isinstance(part, dict):
            return False
        if not isinstance(part.get("turns"), int) or part["turns"] < 0:
            return False
        values = part.get("tokens")
        if not isinstance(values, list) or len(values) != 4 or any(
                not isinstance(value, int) or value < 0 for value in values):
            return False
        sample = part.get("cache_sample")
        if not isinstance(sample, list) or len(sample) != 2 or any(
                type(value) is not int or value < 0 for value in sample):
            return False
        if "tokens_1h" in part and (
                not isinstance(part["tokens_1h"], int) or part["tokens_1h"] < 0):
            return False
    return True


def _claim_hash(claim_key):
    """Compact fixed-size ledger key; the raw message id never needs to be persisted."""
    return hashlib.sha256(claim_key.encode("utf-8")).hexdigest()[:USAGE_CLAIM_KEY_CHARS]


def _usage_claim_key(message, record):
    """Identity of one assistant API message, or None for a row that carries none.

    Claude Code writes one row per streamed update of the same message and /resume or
    fork copies repeat rows in another transcript. The fallback order matches orca's
    transcript-record-parser: ``message.id``+``requestId``, then ``message.id``, then
    the row ``uuid``; a row without any of them is counted the old way (no dedupe).
    """
    message_id = message.get("id")
    if isinstance(message_id, str) and message_id.strip():
        message_id = message_id.strip()
        request_id = record.get("requestId")
        if isinstance(request_id, str) and request_id.strip():
            return f"{message_id}:{request_id.strip()}"
        return f"msg:{message_id}"
    row_uuid = record.get("uuid")
    if isinstance(row_uuid, str) and row_uuid.strip():
        return f"uuid:{row_uuid.strip()}"
    return None


def _valid_claim_key(value):
    return (isinstance(value, str) and len(value) == USAGE_CLAIM_KEY_CHARS
            and all(character in "0123456789abcdef" for character in value))


def _valid_claims(value):
    """A malformed ledger would silently drop or duplicate turns, so it is rejected."""
    if not isinstance(value, dict):
        return False
    for claim_key, tokens in value.items():
        if not _valid_claim_key(claim_key):
            return False
        if not isinstance(tokens, list) or len(tokens) != 6:
            return False
        if any(not isinstance(token, int) or token < 0 for token in tokens):
            return False
    return True


def _state_from_cache(entry):
    """Accept a cached state only when every field has the shape the scanner expects.

    A cached offset is only reusable together with the identity of the bytes it counted;
    an older (v2) entry or a hand-edited one is rejected so the file is rescanned.
    """
    if not isinstance(entry, dict):
        return None
    if not isinstance(entry.get("offset"), int) or entry["offset"] < 0:
        return None
    size, mtime_ns = entry.get("size"), entry.get("mtime_ns")
    if not isinstance(size, int) or size < entry["offset"]:
        return None
    if not isinstance(mtime_ns, int) or mtime_ns < 0:
        return None
    if not _is_sha256_hex(entry.get("head_sha")) or not _is_sha256_hex(entry.get("tail_sha")):
        return None
    for name in ("turns", "external", "plan"):
        if not isinstance(entry.get(name), int) or entry[name] < 0:
            return None
    tokens = entry.get("tokens")
    if not isinstance(tokens, dict):
        return None
    for source in ("external", "plan"):
        values = tokens.get(source)
        if not isinstance(values, list) or len(values) != 4 or any(
                not isinstance(value, int) or value < 0 for value in values):
            return None
    tokens_1h = entry.get("tokens_1h")
    if not isinstance(tokens_1h, dict):
        return None
    for source in ("external", "plan"):
        value = tokens_1h.get(source)
        if not isinstance(value, int) or value < 0:
            return None
    models = entry.get("models", {})
    if not isinstance(models, dict) or any(
            not isinstance(count, int) or count < 0 for count in models.values()):
        return None
    hours = entry.get("hours", {})
    if not isinstance(hours, dict):
        return None
    for hour, bucket in hours.items():
        if not isinstance(hour, str) or not _valid_hour_bucket(bucket):
            return None
    claims = entry.get("claims", {})
    if not _valid_claims(claims):
        return None
    deferred = entry.get("deferred")
    if not isinstance(deferred, int) or isinstance(deferred, bool) or deferred < 0:
        return None
    return {"offset": entry["offset"], "size": size, "mtime_ns": mtime_ns,
            "head_sha": entry["head_sha"], "tail_sha": entry["tail_sha"],
            "turns": entry["turns"], "external": entry["external"],
            "plan": entry["plan"], "last_ts": entry.get("last_ts"),
            "tokens": {source: list(tokens[source]) for source in ("external", "plan")},
            "tokens_1h": {source: tokens_1h[source] for source in ("external", "plan")},
            "models": dict(models),
            "hours": dict(hours), "cwd": entry.get("cwd") if isinstance(entry.get("cwd"), str) else None,
            "git_branch": (entry.get("git_branch") if isinstance(entry.get("git_branch"), str) else None),
            "claims": {claim_key: list(values) for claim_key, values in claims.items()},
            "deferred": deferred}


def _restore_claims(cached_states, allowed):
    """Rebuild the in-memory claim index from the persisted per-file ledger.

    Returns ``(states, released)``: the validated states to restore and how many claims
    the cache held that this scan cannot own any more (their file is out of the window,
    was removed, or its entry is no longer valid). ``released > 0`` is the signal that
    files holding deferred copies of those turns must be re-read. ``states`` is None
    when the ledger itself is corrupt (one turn owned by two files, over the cap), so
    the caller rescans everything.
    """
    _CLAIM_OWNER.clear()
    states, index = {}, {}
    released = 0
    for path, entry in cached_states.items():
        state = _state_from_cache(entry)
        if state is None:
            raw_claims = entry.get("claims") if isinstance(entry, dict) else None
            if isinstance(raw_claims, dict):
                released += len(raw_claims)
            elif raw_claims is not None:
                released += 1
            continue
        states[path] = state
    for path, state in states.items():
        if path not in allowed:
            released += len(state["claims"])
            state["claims"] = {}
            continue
        for claim_key in state["claims"]:
            if claim_key in index:
                return None, 0
            index[claim_key] = path
    if len(index) > USAGE_CLAIM_CAP:
        return None, 0
    _CLAIM_OWNER.update(index)
    return states, released


def _save_usage_states(states, now=None):
    """Write the aggregates atomically; a failed save only costs a rescan next time.

    The claim ledger stays bounded: above USAGE_CLAIM_CAP the claims of the transcript
    files touched longest ago are dropped whole (never mid-file) and the number dropped
    is recorded in the payload as ``claims_evicted``.
    """
    now = now or datetime.now()
    horizon = (now - timedelta(days=SCAN_DAYS + 2)).strftime("%Y-%m-%dT%H")
    claimed = sum(len(state["claims"]) for state in states.values())
    evicted = 0
    if claimed > USAGE_CLAIM_CAP:
        oldest = sorted(states.items(), key=lambda item: (item[1].get("mtime_ns") or 0, item[0]))
        for path, state in oldest:
            if claimed <= USAGE_CLAIM_CAP:
                break
            dropped = len(state["claims"])
            for claim_key in state["claims"]:
                if _CLAIM_OWNER.get(claim_key) == path:
                    del _CLAIM_OWNER[claim_key]
            state["claims"] = {}
            claimed -= dropped
            evicted += dropped
    files = {}
    for key, state in list(states.items()):
        hours = {hour: bucket for hour, bucket in state["hours"].items() if hour >= horizon}
        files[key] = {"offset": state["offset"], "size": state["size"],
                      "mtime_ns": state["mtime_ns"], "head_sha": state["head_sha"],
                      "tail_sha": state["tail_sha"], "turns": state["turns"],
                      "external": state["external"], "plan": state["plan"],
                      "last_ts": state["last_ts"], "tokens": state["tokens"],
                      "tokens_1h": state["tokens_1h"],
                      "models": state["models"], "hours": hours,
                      "cwd": state.get("cwd"), "git_branch": state.get("git_branch"),
                      "claims": state["claims"], "deferred": state["deferred"]}
    payload = {"version": USAGE_CACHE_VERSION, "claims_evicted": evicted,
               "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "files": files}
    try:
        # Unique temp sibling (pid + random suffix), so two writing processes can never
        # collide on a fixed ".tmp" name before os.replace.
        temporary = USAGE_CACHE_FILE.with_name(
            f".{USAGE_CACHE_FILE.name}.{os.getpid()}.{secrets.token_hex(3)}.tmp")
        temporary.write_text(json.dumps(payload), encoding="utf-8")
        atomicReplace.replace(temporary, USAGE_CACHE_FILE)
        _USAGE_CACHE_META["saved_at"] = time.monotonic()
    except OSError:
        pass


def _source_identity(handle, offset):
    """Fingerprint the counted bytes with at most two bounded reads.

    The first and last few KB catch an in-place rewrite, a truncation or a compaction.
    An edit strictly between those windows of a large transcript is out of scope: the
    checks must stay cheaper than re-reading the file.
    """
    offset = max(0, offset)
    if offset <= 0:
        empty = hashlib.sha256(b"").hexdigest()
        return empty, empty
    start = max(0, offset - USAGE_IDENTITY_BYTES)
    handle.seek(start)
    window = handle.read(offset - start)
    tail = hashlib.sha256(window).hexdigest()
    if start == 0:
        return tail, tail
    handle.seek(0)
    return hashlib.sha256(handle.read(USAGE_IDENTITY_BYTES)).hexdigest(), tail


def _reset_session_state(state):
    """Forget a rewritten transcript's totals and return the claims it must release."""
    stale = list(state.get("claims") or ())
    state.clear()
    state.update(_new_session_state())
    return stale


def _read_appended(path, state):
    """Return new JSONL lines, the offset to commit, the source identity and stale claims.

    A transcript can be rewritten in place (compaction, retry, an editor save), which
    keeps the byte offset but changes the bytes before it. The identity saved with the
    offset is checked before that offset is trusted, so a rewrite is rescanned from 0
    instead of being silently under- or over-counted. A reset also releases the file's
    claims, so the rows read again are counted (and re-owned) instead of being skipped.
    """
    stat = path.stat()
    size, mtime_ns = stat.st_size, stat.st_mtime_ns
    offset = state.get("offset", 0)
    stale = []
    if size < offset:
        stale = _reset_session_state(state)
        offset = 0
    elif size == offset and state.get("mtime_ns") == mtime_ns:
        return [], offset, None, stale  # unchanged: not even a fingerprint read
    with path.open("rb") as handle:
        saved = (state.get("head_sha"), state.get("tail_sha"))
        if offset and (saved[0] is None or saved[1] is None
                       or _source_identity(handle, offset) != saved):
            stale = _reset_session_state(state)
            offset = 0
        if size == offset:
            # Only the metadata changed; the bytes already counted are still there.
            state["size"], state["mtime_ns"] = size, mtime_ns
            return [], offset, None, stale
        handle.seek(offset)
        chunk = handle.read(size - offset)
        head, sep, _tail = chunk.rpartition(b"\n")
        if not sep:
            return [], offset, None, stale
        # The caller commits the offset only after every line was parsed, so one bad
        # record cannot swallow the lines after it.
        next_offset = offset + len(head) + 1
        identity = (size, mtime_ns) + _source_identity(handle, next_offset)
    return head.split(b"\n"), next_offset, identity, stale


def _new_hour_bucket():
    return {"external": {"turns": 0, "tokens": [0, 0, 0, 0], "tokens_1h": 0, "cache_sample": [0, 0]},
            "plan": {"turns": 0, "tokens": [0, 0, 0, 0], "tokens_1h": 0, "cache_sample": [0, 0]}}


def _new_cost_bucket():
    return {"turns": 0, "tokens": [0, 0, 0, 0], "cache_write_1h": 0}


def _empty_cost():
    """Cost provenance for "nothing billable yet"; never claims a dollar estimate."""
    return {"status": "included", "estimated_usd": None, "today_estimated_usd": None,
            "pricing_version": None, "fetched_at": None, "normalized_model": None,
            "cache_write_1h_rate": None,
            "buckets": {name: _new_cost_bucket()
                        for name in ("estimated", "included", "unknown")}}


def _empty_usage(now=None):
    now = now or datetime.now()
    zero = {"external": [0, 0, 0, 0], "plan": [0, 0, 0, 0]}
    zero_1h = {"external": 0, "plan": 0}
    return {"totals": {k: list(v) for k, v in zero.items()},
            "today": {k: list(v) for k, v in zero.items()},
            "cache_write_1h": dict(zero_1h), "today_cache_write_1h": dict(zero_1h),
            "today_external_cache_hit_percent": None,
            "timeline": [], "cost_usd": None, "today_cost_usd": None, "cost": _empty_cost(),
            "current_hour": now.strftime("%Y-%m-%dT%H"), "sessions": [], "session_count": 0}


def _cache_write_1h_tokens(tokens, cache_write_1h):
    """The 1h share cannot exceed the cache-write total it is a subset of."""
    try:
        share = int(cache_write_1h or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, min(share, max(int(tokens[3] or 0), 0)))


def _cache_write_1h_rate(pricing):
    """The 1h cache-write rate when the card has one, else the standard write rate."""
    rate = pricing.get("cache_write_1h") if isinstance(pricing, dict) else None
    if isinstance(rate, (int, float)) and not isinstance(rate, bool) and rate >= 0:
        return float(rate), "explicit"
    fallback = (pricing or {}).get("cache_write")
    return float(fallback or 0.0), "fallback"


def _session_cost(tokens, pricing, cache_write_1h=0):
    if not pricing or not pricing.get("ok"):
        return None
    write_1h = _cache_write_1h_tokens(tokens, cache_write_1h)
    rate_1h, _source = _cache_write_1h_rate(pricing)
    # A rate axis absent from the card is None in the record (never faked as $0);
    # estimation treats it as 0.0 so a partial card still prices the axes it reports.
    def rate(name):
        value = pricing.get(name)
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0
    return (tokens[0] * rate("prompt") + tokens[1] * rate("completion") +
            tokens[2] * rate("cache_read") +
            (tokens[3] - write_1h) * rate("cache_write") + write_1h * rate_1h)


def _cost_status(state, pricing):
    """estimated = priced OpenRouter usage; included = Plan only; unknown = unpriced usage."""
    external = state["tokens"]["external"]
    if any(external) or state["tokens_1h"]["external"]:
        return "estimated" if pricing and pricing.get("ok") else "unknown"
    return "included"


def _apply_lines(key, state, lines):
    """Fold one committed chunk of transcript rows into ``state`` exactly once.

    Parse the whole chunk first: applying a line and only then failing would re-read
    (and double count) every line applied before the failure.
    """
    if not lines:
        return
    parsed = []
    for line in lines:
        if b'"assistant"' not in line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict) or record.get("type") != "assistant":
            continue
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        usage = message.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        try:
            delta = [int(usage.get(name) or 0) for name in
                     ("input_tokens", "output_tokens", "cache_read_input_tokens",
                      "cache_creation_input_tokens")]
        except (TypeError, ValueError):
            continue  # one bad record must not stop the file
        # Claude Code records the 1h/5m TTL split beside the cache-write total
        # (usage.cache_creation.ephemeral_1h_input_tokens); older rows omit it.
        creation = usage.get("cache_creation")
        write_1h = 0
        if isinstance(creation, dict):
            try:
                write_1h = int(creation.get("ephemeral_1h_input_tokens") or 0)
            except (TypeError, ValueError):
                write_1h = 0
        write_1h = min(max(write_1h, 0), max(delta[3], 0))
        # Only a complete, provider-reported input breakdown can weight this token rate.
        measured = all(type(usage.get(field)) is int and usage[field] >= 0 for field in
                       ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        delta.extend((delta[2], delta[0] + delta[3]) if measured else (0, 0))
        claim = _usage_claim_key(message, record)
        parsed.append((_classify(message.get("id")), delta, write_1h, message.get("model"),
                       record.get("timestamp"),
                       _claim_hash(claim) if claim else None,
                       record.get("cwd"), record.get("gitBranch")))
    for source, delta, write_1h, model, stamp, claim_key, cwd, git_branch in parsed:
        if isinstance(cwd, str) and cwd:
            state["cwd"] = cwd[:1024]
        if isinstance(git_branch, str) and git_branch:
            state["git_branch"] = git_branch[:200]
        full_turn = True
        if claim_key is not None:
            owner = _CLAIM_OWNER.get(claim_key)
            if owner is None:
                state["claims"][claim_key] = list(delta)
                _CLAIM_OWNER[claim_key] = key
            else:
                if owner != key:
                    # A copy lives here but another file's row owns the turn; if that
                    # owner later disappears this file must be re-read to count it.
                    state["deferred"] += 1
                full_turn = False
                owner_state = _SESSIONS.get(owner)
                claimed = owner_state["claims"].get(claim_key) if owner_state else None
                if claimed is None:
                    # The owning file's state is gone; take the claim back.
                    state["claims"][claim_key] = list(delta)
                    _CLAIM_OWNER[claim_key] = key
                    full_turn = True
                else:
                    # Later streaming rows can carry more complete usage for the same
                    # turn: add only the per-field increase, never a negative, to the
                    # owning file's bucket for that turn (orca applies its token
                    # corrections to the claimed projection too). The 1h TTL split is
                    # fixed when the request is made, so a duplicate never adds it again
                    # The last two claim axes deduplicate complete cache measurements.
                    raised = [max(old, new) for old, new in zip(claimed, delta)]
                    delta = [new - old for old, new in zip(claimed, raised)]
                    claimed[:] = raised
                    if not any(delta):
                        if stamp:
                            owner_state["last_ts"] = stamp
                        continue
                    for index in range(4):
                        owner_state["tokens"][source][index] += delta[index]
                    if stamp:
                        owner_state["last_ts"] = stamp
                        hour = _local_hour(stamp)
                        if hour:
                            bucket = owner_state["hours"].setdefault(hour, _new_hour_bucket())
                            for index in range(4):
                                bucket[source]["tokens"][index] += delta[index]
                            for index, value in enumerate(delta[4:]):
                                bucket[source]["cache_sample"][index] += value
                    continue
        if full_turn:
            state["turns"] += 1
            state[source] += 1
            if model:
                state["models"][model] = state["models"].get(model, 0) + 1
        for index in range(4):
            state["tokens"][source][index] += delta[index]
        state["tokens_1h"][source] += write_1h
        if stamp:
            state["last_ts"] = stamp
            hour = _local_hour(stamp)
            if hour:
                bucket = state["hours"].setdefault(hour, _new_hour_bucket())
                if full_turn:
                    bucket[source]["turns"] += 1
                for index in range(4):
                    bucket[source]["tokens"][index] += delta[index]
                bucket[source]["tokens_1h"] += write_1h
                for index, value in enumerate(delta[4:]):
                    bucket[source]["cache_sample"][index] += value


def _promote_deferred(released_owners):
    """Re-read the candidate files that skipped turns whose owner just disappeared.

    One bounded pass: the reset/re-read path is the same one used for a rewritten
    transcript, so identity, claims and deferred flags are rebuilt consistently. A file
    that is still waiting on a live owner is left alone; only deferred files are read.
    """
    changed = False
    for state_key in [item for item, state in _SESSIONS.items() if state.get("deferred")]:
        if state_key in released_owners:
            continue
        state = _SESSIONS.get(state_key)
        if state is None:
            continue
        stale = _reset_session_state(state)
        for claim_key in stale:
            if _CLAIM_OWNER.get(claim_key) == state_key:
                del _CLAIM_OWNER[claim_key]
        try:
            lines, next_offset, identity, _stale = _read_appended(Path(state_key), state)
        except OSError:
            continue
        # The rewrite that forced this reset may have dropped claims of its own.
        for claim_key in _stale:
            if _CLAIM_OWNER.get(claim_key) == state_key:
                del _CLAIM_OWNER[claim_key]
        if lines:
            changed = True
        _apply_lines(state_key, state, lines)
        state["offset"] = next_offset
        if identity is not None:
            state["size"], state["mtime_ns"], state["head_sha"], state["tail_sha"] = identity
    return changed


def _transcript_files(root):
    """Yield (path, mtime, size) for transcript files.

    Walks with ``os.scandir`` so Windows reuses the metadata already returned by the
    directory read: a ``Path.rglob`` plus ``stat`` pays for a second syscall per file.
    """
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        yield from _transcript_files(entry.path)
                    elif entry.name.endswith(SESSION_SUFFIX):
                        info = entry.stat()
                        yield Path(entry.path), info.st_mtime, info.st_size
                except OSError:
                    continue
    except OSError:
        return


_USAGE_CACHE = {"key": None, "data": None}


def scan_sessions(projects=None, max_files=SCAN_FILES, now=None, pricing=None):
    """Incrementally total token usage per provider from Claude Code transcripts."""
    projects = Path(projects or PROJECTS)
    now = now or datetime.now()
    if not projects.is_dir():
        return _empty_usage(now)
    cutoff = (now - timedelta(days=SCAN_DAYS)).timestamp()
    candidates = []
    total_size, newest = 0, 0.0
    for path, modified, size in _transcript_files(projects):
        total_size += size
        newest = max(newest, modified)
        if modified >= cutoff:
            candidates.append((modified, path))
    # Nothing was appended, removed or touched since the previous scan: reuse the result.
    price_key = None if not pricing else (pricing.get("prompt"), pricing.get("completion"),
                                          pricing.get("cache_read"), pricing.get("cache_write"),
                                          pricing.get("cache_write_1h"), pricing.get("ok"),
                                          pricing.get("normalized_model"), pricing.get("pricing_version"),
                                          pricing.get("fetched_at"))
    cache_key = (str(projects), len(candidates), newest, total_size, now.strftime("%Y%m%d%H"),
                 price_key, max_files)
    if _USAGE_CACHE["key"] == cache_key and _USAGE_CACHE["data"] is not None:
        return _USAGE_CACHE["data"]
    candidates.sort(reverse=True)
    if max_files:
        candidates = candidates[:max_files]

    with _LOCK:
        # Only a cold start needs the file: afterwards _SESSIONS and _CLAIM_OWNER are
        # the source of truth and re-parsing 80KB on every refresh would be waste.
        cached_states, released_claims = {}, 0
        if not _SESSIONS:
            restored, released_claims = _restore_claims(
                _load_usage_states(), {str(path) for _mtime, path in candidates})
            # None means the ledger itself is corrupt (duplicate owners / over the cap):
            # dropping every state and claim forces the full rescan that repairs it.
            cached_states = restored or {}
        released = bool(released_claims)
        released_owners = set()
        cached_hit = False
        for _mtime, path in candidates:
            # Restore every candidate up front: a claim's owner must already be live
            # when a copy in another file is parsed, even if that file sorts later.
            key = str(path)
            if key not in _SESSIONS and key in cached_states:
                _SESSIONS[key] = cached_states.pop(key)
                cached_hit = True
        changed = False
        seen = set()
        for _mtime, path in candidates:
            key = str(path)
            seen.add(key)
            state = _SESSIONS.get(key)
            if state is None:
                state = _new_session_state()
                _SESSIONS[key] = state
                cached_hit = True
            try:
                lines, next_offset, identity, stale_claims = _read_appended(path, state)
            except OSError:
                continue
            if stale_claims:
                # Its rewrite dropped claims: other files may now own a deferred copy.
                released = True
                released_owners.add(key)
                for claim_key in stale_claims:
                    if _CLAIM_OWNER.get(claim_key) == key:
                        del _CLAIM_OWNER[claim_key]
            if lines:
                changed = True
            _apply_lines(key, state, lines)
            state["offset"] = next_offset
            if identity is not None:
                state["size"], state["mtime_ns"], state["head_sha"], state["tail_sha"] = identity
        for key in list(_SESSIONS):
            if key not in seen:
                dropped = _SESSIONS[key]["claims"]
                for claim_key in dropped:
                    if _CLAIM_OWNER.get(claim_key) == key:
                        del _CLAIM_OWNER[claim_key]
                if dropped:
                    released = True
                del _SESSIONS[key]
        if released:
            # An owner left the window or released its claims, so the copies skipped
            # while it owned them can be counted exactly once now.
            changed = _promote_deferred(released_owners) or changed
        if changed or (cached_hit and time.monotonic() - _USAGE_CACHE_META["saved_at"] > 300):
            # Throttled: the scan runs every few seconds, the cache only needs to survive a restart.
            if time.monotonic() - _USAGE_CACHE_META["saved_at"] > 5:
                _save_usage_states(_SESSIONS, now)

        sessions, totals = [], {"external": [0, 0, 0, 0], "plan": [0, 0, 0, 0]}
        totals_1h = {"external": 0, "plan": 0}
        hour_totals = {"external": [0, 0, 0, 0], "plan": [0, 0, 0, 0]}
        hour_totals_1h = {"external": 0, "plan": 0}
        measured_read = measured_uncached = 0
        buckets = {}
        today = now.strftime("%Y-%m-%d")
        current_hour = now.strftime("%Y-%m-%dT%H")
        total_cost = 0.0
        priced = bool(pricing and pricing.get("ok"))
        cost_buckets = {name: _new_cost_bucket()
                        for name in ("estimated", "included", "unknown")}
        for path, state in _SESSIONS.items():
            if not state["turns"]:
                continue
            cost = _session_cost(state["tokens"]["external"], pricing,
                                 state["tokens_1h"]["external"])
            total_cost += cost or 0.0
            session_cwd = state.get("cwd") if isinstance(state.get("cwd"), str) else None
            sessions.append({
                "project": (Path(session_cwd).name if session_cwd
                            else Path(path).parent.name.replace("D--", "").replace("--", "/")),
                "cwd": session_cwd,
                "git_branch": state.get("git_branch"),
                "session": Path(path).name[:8],
                "last": state["last_ts"],
                "turns": state["turns"],
                "external": state["external"],
                "plan": state["plan"],
                "tokens": {name: list(value) for name, value in state["tokens"].items()},
                "cache_write_1h": dict(state["tokens_1h"]),
                "cost_usd": round(cost, 6) if cost is not None else None,
                "cost_status": _cost_status(state, pricing),
                "models": sorted(state["models"].items(), key=lambda item: -item[1])[:3],
            })
            for name in ("external", "plan"):
                for index in range(4):
                    totals[name][index] += state["tokens"][name][index]
                totals_1h[name] += state["tokens_1h"][name]
            # Provenance buckets partition the same totals: priced OpenRouter tokens are
            # estimated, Plan tokens are subscription-included, and unpriced OpenRouter
            # tokens are unknown instead of being presented as $0.
            external_bucket = cost_buckets["estimated" if priced else "unknown"]
            external_bucket["turns"] += state["external"]
            external_bucket["cache_write_1h"] += state["tokens_1h"]["external"]
            included_bucket = cost_buckets["included"]
            included_bucket["turns"] += state["plan"]
            included_bucket["cache_write_1h"] += state["tokens_1h"]["plan"]
            for index in range(4):
                external_bucket["tokens"][index] += state["tokens"]["external"][index]
                included_bucket["tokens"][index] += state["tokens"]["plan"][index]
            for hour, bucket in state["hours"].items():
                merged = buckets.setdefault(hour, _new_hour_bucket())
                for name in ("external", "plan"):
                    merged[name]["turns"] += bucket[name]["turns"]
                    merged[name]["tokens_1h"] += bucket[name].get("tokens_1h", 0)
                    for index in range(4):
                        merged[name]["tokens"][index] += bucket[name]["tokens"][index]
                if hour.startswith(today):
                    read, uncached = bucket["external"]["cache_sample"]
                    measured_read += read
                    measured_uncached += uncached
                    for name in ("external", "plan"):
                        hour_totals_1h[name] += bucket[name].get("tokens_1h", 0)
                        for index in range(4):
                            hour_totals[name][index] += bucket[name]["tokens"][index]

        timeline = []
        for offset in range(TIMELINE_HOURS - 1, -1, -1):
            hour = (now - timedelta(hours=offset)).strftime("%Y-%m-%dT%H")
            bucket = buckets.get(hour) or _new_hour_bucket()
            timeline.append({"hour": hour,
                             "external": {"turns": bucket["external"]["turns"],
                                          "tokens": bucket["external"]["tokens"]},
                             "plan": {"turns": bucket["plan"]["turns"],
                                      "tokens": bucket["plan"]["tokens"]}})
        sessions.sort(key=lambda item: item["last"] or "", reverse=True)
        today_cost = (_session_cost(hour_totals["external"], pricing,
                                    hour_totals_1h["external"]) if priced else None)
        if cost_buckets["estimated"]["turns"]:
            cost_status = "estimated"
        elif cost_buckets["unknown"]["turns"]:
            cost_status = "unknown"
        else:
            cost_status = "included"
        usage = {"totals": totals, "today": hour_totals, "current_hour": current_hour,
                 "cache_write_1h": totals_1h, "today_cache_write_1h": hour_totals_1h,
                 "today_external_cache_hit_percent": (100 * measured_read / (measured_read + measured_uncached)
                                                      if measured_read + measured_uncached else None),
                 "timeline": timeline,
                 # cost_usd aggregates every turn in the session files still inside the
                 # retention folder, so an old turn inside a recently modified file is
                 # included; today_cost_usd is filtered by each row's own timestamp.
                 "cost_usd": round(total_cost, 6) if priced else None,
                 "today_cost_usd": round(today_cost, 6) if today_cost is not None else None,
                 "cost": {"status": cost_status,
                          "estimated_usd": round(total_cost, 6) if priced else None,
                          "today_estimated_usd":
                              round(today_cost, 6) if today_cost is not None else None,
                          "pricing_version": pricing.get("pricing_version") if pricing else None,
                          "fetched_at": pricing.get("fetched_at") if pricing else None,
                          "normalized_model": pricing.get("normalized_model") if pricing else None,
                          "cache_write_1h_rate": _cache_write_1h_rate(pricing)[1] if priced else None,
                          "buckets": cost_buckets},
                 "sessions": sessions[:8], "session_count": len(sessions)}
        _USAGE_CACHE["key"] = cache_key
        _USAGE_CACHE["data"] = usage
        return usage


_USAGE_SNAP = {"signature": None, "at": 0.0, "data": None}


def routing_signature(routing):
    """Cheap change signal: a new routing decision means new assistant tokens exist."""
    last = routing.get("last") or {}
    recent = routing.get("recent") or []
    return (last.get("ts"), len(recent), last.get("status"))


def usage_snapshot(pricing=None, signature=None, ttl=60):
    """Skip the transcript walk while nothing new was routed.

    A new assistant turn always produces a ``route_selected`` event, so an unchanged
    signature cannot hide new tokens; a periodic rescan still refreshes clock-derived
    fields such as the 24-hour timeline.
    """
    now = time.monotonic()
    cached = _USAGE_SNAP["data"]
    if (cached is not None and signature is not None
            and _USAGE_SNAP["signature"] == signature
            and now - _USAGE_SNAP["at"] < ttl):
        return cached
    data = scan_sessions(pricing=pricing)
    _USAGE_SNAP.update({"signature": signature, "at": now, "data": data})
    return data


def account_state(key, cache=None, now=None):
    """Monthly key limit and spend from OpenRouter, cached for a minute."""
    now = time.monotonic() if now is None else now
    cache = _ACCOUNT if cache is None else cache
    cached = cache.get("data")
    # A saved key change must not keep serving the previous key's limits for a minute.
    if cached and cache.get("key") == key and now - cache.get("at", 0) < ACCOUNT_TTL:
        return cached
    result = {"ok": False, "error": None}
    if not key:
        result["error"] = "configuration_missing"
    else:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        try:
            request = urllib.request.Request("https://openrouter.ai/api/v1/key",
                                             headers={"authorization": "Bearer " + key})
            with opener.open(request, timeout=8) as response:
                data = json.loads(response.read(65536 + 1))
            row = data.get("data") if isinstance(data, dict) else None
            if not isinstance(row, dict):
                result["error"] = "invalid_response"
            else:
                result = {"ok": True, "error": None,
                          "limit_usd": row.get("limit"),
                          "spent_usd": None,
                          "remaining_usd": row.get("limit_remaining"),
                          "reset": row.get("limit_reset"),
                          "is_free_tier": row.get("is_free_tier")}
                for budget in row.get("budgets") or []:
                    if isinstance(budget, dict) and budget.get("scope") == "key_limit":
                        result["spent_usd"] = budget.get("spend_usd")
                        result["resets_at"] = budget.get("resets_at")
                        break
        except urllib.error.HTTPError as error:
            result["error"] = f"http_{error.code}"
            error.close()
        except (urllib.error.URLError, TimeoutError, OSError):
            result["error"] = "connection_failed"
        except ValueError:
            result["error"] = "invalid_response"
    cache["data"], cache["at"], cache["key"] = result, now, key
    return result


_MODEL_ALIASES = {"model_placeholder_m26": "claude-opus-4-6",
                  "model_placeholder_m35": "claude-sonnet-4-6"}
_MODEL_FAMILIES = "fable|mythos|opus|sonnet|haiku"
# Date stamps and context suffixes (-1m) are not part of the minor version.
_MODEL_FAMILY_FIRST = re.compile(
    rf"(?:^|[^a-z])({_MODEL_FAMILIES})-(\d{{1,2}})(?:-(\d{{1,2}})(?![0-9a-z]))?(?![0-9])")
# Legacy version-first ids from historical logs, e.g. claude-3-5-sonnet-20241022.
_MODEL_VERSION_FIRST = re.compile(
    rf"(?:^|[^0-9a-z])(\d{{1,2}})(?:-(\d{{1,2}}))?-({_MODEL_FAMILIES})(?![a-z])")
_DATE_SUFFIX = re.compile(r"(?:-|@)(\d{4}-\d{2}-\d{2}|\d{8})$")
_BUILD_SUFFIX = re.compile(r"-(latest|preview|beta|exp)$")


def normalize_model_id(model):
    """Canonical model id used for the pricing lookup; None when nothing is parseable.

    Mirrors orca's claude-model-pricing normalizer: lowercase, ``.`` -> ``-``, then a
    small alias map for opaque placeholders, the family-first form
    (``claude-sonnet-4-5-20250929`` -> ``claude-sonnet-4-5``) and the legacy version-first
    form (``claude-3-5-sonnet-20241022`` -> ``claude-sonnet-3-5``). Other provider ids keep
    their vendor prefix and lose only a trailing date/build suffix, so two vendors'
    ``model`` ids never collide.
    """
    if not isinstance(model, str) or not model.strip():
        return None
    lowered = model.strip().lower().replace(".", "-")
    alias = _MODEL_ALIASES.get(lowered)
    if alias:
        return alias
    match = _MODEL_FAMILY_FIRST.search(lowered)
    if match:
        family, major, minor = match.groups()
        return f"claude-{family}-{major}-{minor}" if minor else f"claude-{family}-{major}"
    match = _MODEL_VERSION_FIRST.search(lowered)
    if match:
        major, minor, family = match.groups()
        return f"claude-{family}-{major}-{minor}" if minor else f"claude-{family}-{major}"
    stripped = _DATE_SUFFIX.sub("", lowered)
    stripped = _BUILD_SUFFIX.sub("", stripped)
    return stripped or None


def _pricing_version(rates):
    """Stable short id for the fetched rate card; a changed price invalidates estimates."""
    fingerprint = "|".join(repr(rates.get(name)) for name in
                           ("prompt", "completion", "cache_read", "cache_write",
                            "cache_write_1h"))
    return hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:12]


def _optional_rate(pricing, names):
    """The first available per-token rate among ``names``, else None (never fake $0)."""
    for name in names:
        if pricing.get(name) is None:
            continue
        try:
            value = float(pricing[name])
        except (TypeError, ValueError):
            return None
        return value if value >= 0 else None
    return None


def model_pricing(key, model, cache=None, now=None):
    """USD per token for the configured model, cached for an hour.

    The catalog row is matched by normalizing both sides, so a transcript id with a date
    suffix still finds the configured rate card. The result carries provenance
    (``normalized_model``, ``pricing_version``, ``fetched_at``) and the optional 1h
    cache-write rate; an unknown model stays ``ok: False`` rather than looking like $0.
    """
    now = time.monotonic() if now is None else float(now)
    cache = _PRICING if cache is None else cache
    cached = cache.get("data")
    # Switching OPENROUTER_MODEL must not reuse the previous model's rates.
    if cached and cache.get("model") == model:
        ttl = PRICING_TTL if cached.get("ok") else PRICING_ERROR_TTL
        if now - cache.get("at", 0) < ttl:
            return cached
    result = {"ok": False, "error": None}
    if not key or not model:
        result["error"] = "configuration_missing"
    else:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        try:
            request = urllib.request.Request("https://openrouter.ai/api/v1/models",
                                             headers={"authorization": "Bearer " + key})
            with opener.open(request, timeout=8) as response:
                data = json.loads(response.read(4 * 1024 * 1024 + 1))
            rows = data.get("data") if isinstance(data, dict) else None
            row = next((entry for entry in rows or [] if isinstance(entry, dict) and entry.get("id") == model), None)
            if row is None:
                # A transcript/alias id ("...-20250929", "anthropic/...4.5") still finds
                # the configured catalog row once both sides are normalized.
                wanted = normalize_model_id(model)
                row = next((entry for entry in rows or [] if isinstance(entry, dict)
                            and wanted is not None
                            and normalize_model_id(entry.get("id")) == wanted), None)
            pricing = (row or {}).get("pricing") or {}
            if not pricing:
                result["error"] = "model_not_found"
            else:
                def rate(*names):
                    # Every per-token field is optional: an absent or unparsable
                    # rate stays None instead of being faked as $0.
                    return _optional_rate(pricing, names)
                prompt, completion = rate("prompt"), rate("completion")
                cache_read, cache_write = rate("input_cache_read"), rate("input_cache_write")
                if (prompt is None and completion is None
                        and cache_read is None and cache_write is None):
                    # No usable rate on any token axis: unknown model, never $0.
                    result["error"] = "model_not_found"
                else:
                    result = {"ok": True, "error": None, "prompt": prompt,
                              "completion": completion,
                              "cache_read": cache_read,
                              "cache_write": cache_write,
                              # Optional TTL tier; absent means the standard write rate is used.
                              "cache_write_1h": _optional_rate(
                                  pricing, ("input_cache_write_1h", "cache_write_1h")),
                              "normalized_model": normalize_model_id(model),
                              "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
                    result["pricing_version"] = _pricing_version(result)
        except urllib.error.HTTPError as error:
            result["error"] = f"http_{error.code}"
            error.close()
        except (urllib.error.URLError, TimeoutError, OSError):
            result["error"] = "connection_failed"
        except ValueError:
            result["error"] = "invalid_response"
    cache["data"], cache["at"], cache["model"] = result, now, model
    return result


def code_modified_at(path=None):
    """When the proxy source last changed; a running proxy older than this uses stale filters."""
    try:
        return datetime.fromtimestamp(Path(path or PROXY_FILE).stat().st_mtime, tz=timezone.utc)
    except OSError:
        return None


def code_digest(path=None):
    """First 12 hex characters of the proxy source, so mtime-only changes are not "stale"."""
    try:
        return hashlib.sha256(Path(path or PROXY_FILE).read_bytes()).hexdigest()[:12]
    except OSError:
        return None


def proxy_stale(routing, path=None):
    """True when the running proxy loaded an older revision than the current source."""
    recorded = routing.get("proxy_hash")
    if recorded:
        # Content comparison: a checkout that only touched the file must not warn.
        current = code_digest(path)
        return None if current is None else current != recorded
    modified = code_modified_at(path)
    if modified is None:
        return None
    started_code = routing.get("proxy_code")
    if started_code:
        age = _seconds_between(started_code, modified.isoformat())
        return age is not None and abs(age) > 1
    started = routing.get("proxy_started_at")
    if not started:
        return None
    age = _seconds_between(started, modified.isoformat())
    return age is not None and age > 0


def build_alerts(routing, usage, account, pricing):
    """Actionable warnings; the page shows them in severity order."""
    alerts = []
    short = routing.get("short") or {}
    counts = short.get("counts") or {}
    total = (counts.get("external") or 0) + (counts.get("plan") or 0)
    minutes = short.get("minutes") or SHORT_WINDOW
    if short.get("circuit_opens"):
        opened = short["circuit_opens"]
        current_plan = routing.get("state") == "plan"
        alerts.append({"level": "critical" if current_plan else "warn",
                       "title": "외부 회로 차단",
                       "detail": (f"최근 {minutes}분에 회로가 {opened}회 열렸습니다. 지금은 Plan으로 우회 중입니다."
                                  if current_plan else
                                  f"최근 {minutes}분에 회로가 {opened}회 열렸습니다. 현재 경로는 {routing.get('state') or 'unknown'}이며, 이는 지난 발생 기록입니다.")})
    if total and (counts.get("plan") or 0) / total >= 0.5:
        plan_count = counts.get("plan") or 0
        top = (short.get("plan_reasons") or [[None, 0]])[0]
        detail = f"최근 {minutes}분 결정 {total}건 중 {plan_count}건이 Plan입니다."
        detail += " 결정은 요청과 다를 수 있습니다(재시도·우회 시 한 요청이 여러 결정을 만듭니다)."
        if top[0]:
            detail += f" 주요 사유: {top[0]}"
        alerts.append({"level": "warn" if plan_count >= 2 else "info",
                       "title": "Plan 우회 급증" if plan_count >= 2 else "Plan 우회 발생",
                       "detail": detail})
    rejected = [(label, count) for label, count in short.get("failures") or []
                if str(label).startswith(("400", "413", "422"))]
    if rejected:
        label, count = rejected[0]
        alerts.append({"level": "warn", "title": "외부 요청 거부",
                       "detail": f"{label} 응답 {count}건. 요청 형식이나 모델 한도 문제일 수 있습니다."})
    if routing.get("state") == "plan":
        last = routing.get("last") or {}
        reason = last.get("reason") or "-"
        if last.get("detail"):
            reason = f"{reason} / {last['detail']}"
        alerts.append({"level": "info", "title": "현재 Plan 경로", "detail": f"마지막 결정 사유: {reason}"})
    if proxy_stale(routing):
        alerts.append({"level": "warn", "title": "실행기 재시작 필요",
                       "detail": "마지막 실행 기록의 코드와 현재 소스가 다릅니다. 새로 실행하면 현재 코드가 적용됩니다. 실행 중인 세션이 있다면 재시작하세요.",
                       "command": ".\\RouteYard.ps1"})
    if account.get("ok"):
        limit, remaining = account.get("limit_usd"), account.get("remaining_usd")
        if all(isinstance(value, (int, float)) for value in (limit, remaining)) and limit > 0:
            if remaining / limit <= 0.1:
                alerts.append({"level": "critical", "title": "OpenRouter 잔액 부족",
                               "detail": f"한도 ${limit:.2f} 중 남은 금액 ${remaining:.2f}입니다."})
    elif account.get("error") and account["error"] not in ("configuration_missing", "not_applicable"):
        alerts.append({"level": "info", "title": "크레딧 확인 실패", "detail": str(account["error"])})
    if pricing and not pricing.get("ok") and pricing.get("error") not in (None, "configuration_missing", "not_applicable"):
        alerts.append({"level": "info", "title": "단가 조회 실패",
                       "detail": "비용 추정을 표시할 수 없습니다: " + str(pricing.get("error"))})
    for alert in alerts:
        alert["code"] = ALERT_CODES.get(alert["title"])
    order = {"critical": 0, "warn": 1, "info": 2}
    alerts.sort(key=lambda item: order.get(item["level"], 3))
    return alerts


ALERT_CODES = {
    "외부 회로 차단": "circuit_open", "Plan 우회 급증": "plan_spike", "Plan 우회 발생": "plan_incident",
    "외부 요청 거부": "rejected",
    "현재 Plan 경로": "plan_state", "실행기 재시작 필요": "proxy_stale",
    "OpenRouter 잔액 부족": "low_balance", "크레딧 확인 실패": "account_error",
    "단가 조회 실패": "pricing_error",
    "스냅샷 갱신 실패": "snapshot_refresh_failed", "스냅샷 오래됨": "snapshot_stale",
}
INSIGHT_CODES = {
    "실행기 코드가 오래됨": "proxy_stale", "외부 회로 차단": "circuit_open",
    "Plan 우회 급증": "plan_spike", "Plan 비중 상승": "plan_share", "외부 요청 거부": "rejected",
    "한도 소진 예상": "burn", "사용 속도": "burn_rate", "캐시 재사용 저하": "cache",
    "응답 지연": "latency", "실패 응답 누적": "failed_requests", "세션 유휴": "idle",
}

PLAN_SHARE_WARN = 0.5
CACHE_LOW_RATIO = 0.15
CACHE_MIN_PROMPT = 200_000
LATENCY_WARN_MS = 20_000
IDLE_AFTER_SECONDS = 1800


def _share(part, total):
    return round((part or 0) / total * 100) if total else 0


def build_insights(routing, usage, account, pricing, metrics=None, now=None):
    """Ranked observations: what changed, why it happened, and what to do next.

    Deterministic — every sentence is derived from a measured value, and each entry
    carries the evidence it was built from so the page can show the numbers.
    """
    now = now or datetime.now()
    insights = []

    def add(level, title, detail, action=None, evidence=None, score=0):
        insights.append({"level": level, "title": title, "detail": detail, "action": action,
                         "evidence": [item for item in (evidence or []) if item], "score": score})

    short = routing.get("short") or {}
    counts = short.get("counts") or {}
    minutes = short.get("minutes") or SHORT_WINDOW
    external, plan = counts.get("external") or 0, counts.get("plan") or 0
    total = external + plan
    state = routing.get("state") or "unknown"

    if proxy_stale(routing):
        add("warn", "실행기 코드가 오래됨",
            "마지막 실행 기록의 코드가 현재 소스와 다릅니다. "
            "새로 실행하면 현재 코드가 적용됩니다. 실행 중인 세션이 있다면 재시작하세요.",
            ".\\RouteYard.ps1", ["재시작 후 proxy_stale 해제"], score=90)

    opens = short.get("circuit_opens") or 0
    if opens:
        add("critical", "외부 회로 차단",
            f"최근 {minutes}분에 외부 시도가 연속 실패해 회로가 {opens}회 열렸습니다. "
            "열려 있는 동안의 요청은 Plan으로 처리됩니다.",
            "네트워크·키·모델 ID 확인 후 재시도",
            [f"회로 개방 {opens}회"], score=85)

    if total and plan / total >= PLAN_SHARE_WARN:
        top = (short.get("plan_reasons") or [[None, 0]])[0]
        detail = f"최근 {minutes}분 결정 {total}건 중 {plan}건이 Plan입니다"
        if top[0]:
            detail += f" (최다 사유 {top[0]}, {top[1]}건)"
            explanation = REASON_HELP.get(top[0])
            if explanation:
                detail += f". {explanation[0]} — {explanation[1]}"
        add("warn", "Plan 우회 급증", detail,
            evidence=[f"{code}: {count}" for code, count in (short.get("plan_reasons") or [])[:3]], score=80)
    elif total and plan / total >= 0.2:
        add("info", "Plan 비중 상승",
            f"최근 {minutes}분 Plan 비중이 {_share(plan, total)}%입니다. 추세가 오르면 원인 코드를 확인하세요.",
            evidence=[f"외부 {external} / Plan {plan}"], score=45)

    rejected = [(label, count) for label, count in short.get("failures") or []
                if str(label).startswith(("400", "413", "422"))]
    if rejected:
        label, count = rejected[0]
        add("warn", "외부 요청 거부",
            f"{label} 응답이 {count}건 발생했습니다. 요청 형식이나 모델 한도가 원인일 수 있어 실행기 갱신이 필요합니다.",
            ".\\RouteYard.ps1", [f"{label}: {count}건"], score=70)

    today = usage.get("today") or {}
    prompt_tokens = (today.get("external") or [0, 0, 0, 0])[0]
    cached_tokens = (today.get("external") or [0, 0, 0, 0])[2]
    spent_today = usage.get("today_cost_usd")
    remaining = account.get("remaining_usd") if account.get("ok") else None
    hours = now.hour + now.minute / 60
    if isinstance(spent_today, (int, float)) and spent_today > 0 and hours >= 0.5:
        per_day = spent_today / hours * 24
        if isinstance(remaining, (int, float)) and per_day > 0:
            days = remaining / per_day
            if days < 7:
                add("critical" if days < 2 else "warn", "한도 소진 예상",
                    f"오늘 속도(${spent_today:.2f} / {hours:.1f}시간)가 이어지면 하루 약 ${per_day:.2f}, "
                    f"남은 ${remaining:.2f}는 약 {days:.1f}일 뒤 소진됩니다.",
                    "모델 단가나 사용량 조정", [f"하루 약 ${per_day:.2f}"], score=75)
            else:
                add("info", "사용 속도",
                    f"현재 속도라면 남은 한도(${remaining:.2f})는 {'1년 이상' if days >= 365 else f'약 {days:.0f}일'} 유지됩니다.",
                    evidence=[f"하루 약 ${per_day:.2f}"], score=30)
        elif account.get("ok") is False:
            add("info", "사용 속도", f"오늘 ${spent_today:.2f}를 사용했습니다(한도 정보 없음).",
                evidence=[f"{hours:.1f}시간 경과"], score=20)

    if prompt_tokens >= CACHE_MIN_PROMPT:
        ratio = cached_tokens / max(prompt_tokens, 1)
        if ratio < CACHE_LOW_RATIO:
            add("warn", "캐시 재사용 저하",
                f"오늘 입력 {prompt_tokens:,}토큰 중 캐시 재사용은 {_share(cached_tokens, prompt_tokens)}%입니다. "
                "캐시가 끊기면 같은 작업의 단가가 크게 오릅니다.",
                "프롬프트 앞부분 고정·세션 재시작 간격 단축",
                [f"캐시 {cached_tokens:,}토큰"], score=55)

    if metrics and not metrics.get("stale"):
        raw_latency = metrics.get("latencyMs")
        latency = raw_latency if isinstance(raw_latency, dict) else {}
        p95 = (latency.get("external") or {}).get("p95")
        ttfb95 = (latency.get("ttfb") or {}).get("p95")
        if isinstance(p95, (int, float)) and p95 >= LATENCY_WARN_MS:
            if isinstance(ttfb95, (int, float)) and ttfb95 < p95 * 0.5:
                add("warn", "응답 지연",
                    f"전체 응답 p95는 {p95 / 1000:.1f}초, 첫 바이트 p95는 {ttfb95 / 1000:.1f}초입니다. "
                    "각 백분위는 서로 다른 요청에서 나올 수 있으며 네트워크·대기·버퍼링을 포함합니다.",
                    evidence=[f"p95 {p95 / 1000:.1f}s", f"첫 바이트 {ttfb95 / 1000:.1f}s"], score=60)
            else:
                add("warn", "응답 지연",
                    f"이 세션 외부 응답 p95가 {p95 / 1000:.1f}초입니다. 회로 차단·재시도가 늘기 전에 확인하세요.",
                    evidence=[f"p95 {p95 / 1000:.1f}s"], score=60)
        failed = metrics.get("failed")
        aborted = metrics.get("aborted")
        failed = (max(0, failed - aborted) if isinstance(failed, int) and isinstance(aborted, int)
                  else failed)
        if isinstance(failed, int) and failed > 0:
            add("info", "실패 응답 누적",
                f"이 세션에서 실패로 끝난 요청이 {failed}건 있습니다. 사용자가 취소한 요청은 제외했습니다.",
                evidence=[f"실패 {failed} / 요청 {metrics.get('requests')}"], score=40)

    last = routing.get("last") or {}
    age = last.get("age_seconds")
    if state == "idle" and isinstance(age, (int, float)) and age >= IDLE_AFTER_SECONDS:
        add("info", "세션 유휴",
            f"마지막 라우팅 결정이 {age / 60:.0f}분 전입니다. 새 세션이 실행 중이면 이 화면은 갱신만 하고 있습니다.",
            evidence=[f"{age / 60:.0f}분 경과"], score=15)

    insights.sort(key=lambda item: item["score"], reverse=True)
    insights = insights[:5]
    for item in insights:
        item["code"] = INSIGHT_CODES.get(item["title"])
    return insights


def provider_configured(provider):
    """True when every required field of a provider is stored."""
    values = _effective_values(provider)
    if provider == "local" and not values.get("LOCAL_LLM_URL"):
        values = {**values, "LOCAL_LLM_URL": "http://127.0.0.1:11434/v1/messages"}
    if not all(bool(values.get(name)) for name in CONFIG_FILES[provider]["required"]):
        return False
    try:
        _validate_config(provider, values)
    except ValueError:
        return False
    return True


def any_provider_configured():
    return any(provider_configured(name) for name in ROUTING_PROVIDERS if name in CONFIG_FILES)


def provider_states():
    """Which routing services are fully configured, for the settings page and status APIs."""
    return {name: provider_configured(name) for name in ROUTING_PROVIDERS if name in CONFIG_FILES}


MAX_LIVE_SESSIONS = 12
_INSTANCE_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_SHOWN_INSTANCE = None
_SHOWN_INSTANCE_LOADED = False


def _read_shown_instance():
    try:
        value = SESSION_SELECTION_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value if _INSTANCE_RE.fullmatch(value) else None


def _write_shown_instance(instance_id):
    if not _INSTANCE_RE.fullmatch(instance_id):
        return
    try:
        temporary = SESSION_SELECTION_FILE.with_name(SESSION_SELECTION_FILE.name + ".tmp")
        temporary.write_text(instance_id, encoding="utf-8")
        atomicReplace.replace(temporary, SESSION_SELECTION_FILE)
    except OSError:
        pass


def _session_from_record(record):
    """Authenticate one recorded loopback proxy and read its current counters once."""
    if not isinstance(record, dict) or record.get("provider") not in ROUTING_PROVIDERS:
        return None, None
    port, nonce = record.get("port"), record.get("nonce")
    if (type(port) is not int or not 1 <= port <= 65535 or not isinstance(nonce, str)
            or not 1 <= len(nonce) <= 256 or not nonce.isascii()
            or any(ord(char) < 33 or ord(char) == 127 for char in nonce)):
        return None, None
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
    deadline_timer = None
    try:
        connection.request("GET", "/api/metrics", headers={"x-local-route-token": nonce})
        sock = connection.sock
        def expire():
            try:
                if sock:
                    sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        deadline_timer = threading.Timer(0.75, expire)
        deadline_timer.daemon = True
        deadline_timer.start()
        response = connection.getresponse()
        if response.status != 200:
            return None, None
        body = response.read(256 * 1024 + 1)
        if len(body) > 256 * 1024:
            return None, None
        metrics = json.loads(body)
        if not isinstance(metrics, dict) or not isinstance(metrics.get("startedAt"), str):
            return None, None
    except (OSError, ValueError, http.client.HTTPException):
        return None, None
    finally:
        if deadline_timer:
            deadline_timer.cancel()
        connection.close()
    started = record.get("started")
    instance = record.get("instance_id")
    instance = instance if isinstance(instance, str) and _INSTANCE_RE.fullmatch(instance) else None
    proxy_pid = record.get("proxy_pid")
    proxy_pid = proxy_pid if type(proxy_pid) is int and proxy_pid > 0 else None
    reported = metrics.get("instanceId")
    if instance and isinstance(reported, str) and reported != instance:
        return None, None
    identity = process_identity(proxy_pid) if proxy_pid is not None else None
    session = {"provider": record["provider"],
               "started": started if isinstance(started, str) else None,
               "instance_id": instance,
               "port": port,
               "pid_verified": bool(identity is not None and identity[0] == proxy_pid)}
    for key in ("cwd", "project", "repo", "branch"):
        value = record.get(key)
        session[key] = value[:512] if isinstance(value, str) and value else None
    return session, {**metrics, "age_seconds": 0, "stale": False}


def _live_session(offline=False):
    """Authenticate the singleton handoff's loopback proxy (kept for status/takeover)."""
    if offline:
        return None, None
    try:
        record = json.loads(SESSION_HANDOFF_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None
    return _session_from_record(record)


def _session_summary(saved):
    """Compact per-session view of usage and proxy load; never exposes the session token."""
    session, metrics = saved["session"], saved["metrics"]
    configuration = metrics.get("configuration") if isinstance(metrics.get("configuration"), dict) else {}
    provider = session.get("provider")
    routes = metrics.get("routes") if isinstance(metrics.get("routes"), dict) else {}
    performance = (metrics.get("modelPerformance") or {}).get(provider) or {}
    flow = (metrics.get("tokenFlow") or {}).get(provider) or {}
    latency = (metrics.get("latencyMs") or {}).get("external") or {}
    ttfb = (metrics.get("latencyMs") or {}).get("ttfb") or {}
    process = metrics.get("process") if isinstance(metrics.get("process"), dict) else {}
    lag = process.get("eventLoopLagMs") if isinstance(process.get("eventLoopLagMs"), dict) else {}
    admission = metrics.get("requestAdmission") if isinstance(metrics.get("requestAdmission"), dict) else {}
    local_admission = metrics.get("localAdmission") if isinstance(metrics.get("localAdmission"), dict) else {}
    last = metrics.get("last") if isinstance(metrics.get("last"), dict) else {}
    rate_limit = metrics.get("rateLimit") if isinstance(metrics.get("rateLimit"), dict) else {}

    def number(value):
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    requests = number(metrics.get("requests"))
    uptime = number(metrics.get("uptimeMs"))
    samples = number(performance.get("samples"))
    output_tokens = number(performance.get("outputTokens"))
    elapsed_ms = number(performance.get("elapsedMs"))
    rate = round(requests * 60000 / uptime, 2) if requests is not None and uptime else None
    retries = number(metrics.get("retries"))
    attempts = number(metrics.get("attempts"))
    circuit_opens = number(metrics.get("circuitOpens"))
    rate_limit_at = rate_limit.get("at") if isinstance(rate_limit.get("at"), str) else None
    retry_after_ms = number(rate_limit.get("retryAfterMs"))
    retry_state = None
    if rate_limit_at:
        try:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(rate_limit_at.replace("Z", "+00:00"))).total_seconds()
        except ValueError:
            age = None
        window = max(300, (retry_after_ms or 0) / 1000 + 60)
        if age is not None and 0 <= age <= window:
            retry_state = "rate_limited"
    if retry_state is None and retries:
        retry_state = "failing" if retries >= RETRY_FAILURE_THRESHOLD else "retried"
    output_rate = (round(output_tokens * 1000 / elapsed_ms, 2)
                   if samples and output_tokens is not None and elapsed_ms else None)
    return {"instance_id": session.get("instance_id"),
            "port": session.get("port"),
            "provider": provider,
            "started": session.get("started"),
            "model": configuration.get("model"),
            "cwd": session.get("cwd"),
            "project": session.get("project"),
            "repo": session.get("repo"),
            "branch": session.get("branch"),
            "project_source": "launcher" if session.get("project") else None,
            "requests": requests,
            "ok": number(metrics.get("ok")),
            "failed": number(metrics.get("failed")),
            "aborted": number(metrics.get("aborted")),
            "inflight": number(metrics.get("inflightRequests")),
            "admission_active": number(admission.get("active")),
            "admission_queued": number(local_admission.get("queued")) if "queued" in local_admission else number(admission.get("queued")),
            "local_queued": number(local_admission.get("queued")),
            "local_active": number(local_admission.get("active")),
            "local_concurrency": number(local_admission.get("concurrency")),
            "shared_admission": metrics.get("sharedAdmission"),
            "stale": metrics.get("stale", False),
            "collected_at": metrics.get("collected_at"),
            "age_seconds": metrics.get("age_seconds", 0),
            "routes": routes,
            "rate_per_min": rate,
            "latency_p95_ms": number(latency.get("p95")),
            "ttfb_p95_ms": number(ttfb.get("p95")),
            "input_tokens": number(flow.get("inputTokens")),
            "output_tokens": number(flow.get("outputTokens")),
            "output_tokens_per_second": output_rate,
            "rss_bytes": number(process.get("rssBytes")),
            "loop_p95_ms": number(lag.get("p95Ms")),
            "last_ts": last.get("ts") if isinstance(last.get("ts"), str) else None,
            "retry_health": {"state": retry_state or "ok", "retries": retries, "attempts": attempts,
                             "circuit_opens": circuit_opens, "rate_limit_at": rate_limit_at,
                             "retry_after_ms": retry_after_ms},
            "selected": False}


_SESSION_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="session-metrics")
_SESSION_COLLECT_LOCK = threading.Lock()
_SESSION_PENDING = {}
_SESSION_LAST = {}

def _collect_sessions(records, budget=1.0):
    """Bound the whole refresh and keep one outstanding probe per identity."""
    deadline = time.monotonic() + max(0, budget)
    if not _SESSION_COLLECT_LOCK.acquire(timeout=max(0, deadline - time.monotonic())):
        return []
    try:
        probes = {}
        for record in records:
            if (not isinstance(record, dict) or
                    not all(isinstance(record.get(field), str) for field in ("instance_id", "nonce")) or
                    type(record.get("port")) is not int or
                    (record.get("proxy_pid") is not None and type(record.get("proxy_pid")) is not int)):
                continue
            key = (record.get("instance_id"), record.get("port"), record.get("nonce"), record.get("proxy_pid"))
            if key not in _SESSION_PENDING:
                _SESSION_PENDING[key] = _SESSION_POOL.submit(_session_from_record, record)
            probes[key] = _SESSION_PENDING[key]
        cached = {key: _SESSION_LAST[key] for key in probes if key in _SESSION_LAST}
        for key in list(_SESSION_LAST):
            if key not in probes:
                del _SESSION_LAST[key]
        for key, future in list(_SESSION_PENDING.items()):
            if key not in probes and (future.done() or future.cancel()):
                del _SESSION_PENDING[key]
    finally:
        _SESSION_COLLECT_LOCK.release()
    # Every caller waits on the same captured futures, without serializing other tabs.
    concurrent.futures.wait(probes.values(), timeout=max(0, deadline - time.monotonic()))
    acquired = _SESSION_COLLECT_LOCK.acquire(timeout=max(0, deadline - time.monotonic()))
    try:
        now = time.monotonic()
        rows = []
        for key, future in probes.items():
            session = None
            if future.done():
                try:
                    session, metrics = future.result()
                except Exception:
                    session, metrics = None, None
                if session and session.get("instance_id") and metrics:
                    metrics = {**metrics, "collected_at": datetime.now(timezone.utc).isoformat()}
                    cached[key] = (session, metrics, now)
                else:
                    session = None
                # Another caller may already have consumed this probe and started a
                # newer one. Never delete or overwrite that newer generation.
                if acquired and _SESSION_PENDING.get(key) is future:
                    del _SESSION_PENDING[key]
                    if session:
                        _SESSION_LAST[key] = cached[key]
            saved = _SESSION_LAST.get(key, cached.get(key)) if acquired else cached.get(key)
            if saved and now - saved[2] <= 60:
                old_session, old_metrics, at = saved
                rows.append({"session": old_session, "metrics": {**old_metrics, "stale": session is None, "age_seconds": round(now - at, 2)}})
        return rows
    finally:
        if acquired:
            _SESSION_COLLECT_LOCK.release()


def live_sessions(limit=MAX_LIVE_SESSIONS):
    """Every live routed session, newest handoff first; a dead or unrelated port is skipped."""
    base = ROOT / ".usage-stats" / "instances"
    try:
        # Only genuine instance directories count; symlink/junction subdirectories are
        # never descended (Path.glob("*/handoff.json") would follow them into foreign trees).
        candidates = []
        with os.scandir(base) as scan:
            for entry in scan:
                if (entry.is_symlink() or not entry.is_dir(follow_symlinks=False)
                        or getattr(Path(entry.path), "is_junction", lambda: False)()):
                    continue
                handoff = Path(entry.path) / "handoff.json"
                if handoff.is_symlink() or not handoff.is_file():
                    continue
                candidates.append(handoff)
        paths = sorted(candidates, key=lambda item: item.stat().st_mtime, reverse=True)[:limit]
    except OSError:
        return []
    records = []
    seen = set()
    for handoff in paths:
        try:
            record = json.loads(handoff.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        port = record.get("port") if isinstance(record, dict) else None
        if type(port) is not int or not 1 <= port <= 65535 or port in seen:
            continue
        started = record.get("started") if isinstance(record, dict) else None
        if isinstance(started, str):
            try:
                ts = datetime.fromisoformat(started.replace("Z", "+00:00"))
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                if datetime.now(timezone.utc) - ts > timedelta(days=7):
                    continue  # orphan nonce from a long-dead session: never an attach candidate (audit C3)
            except ValueError:
                pass
        seen.add(port)
        records.append(record)
    return _collect_sessions(records)


def _attach_inferred_projects(summaries, sessions):
    """Fallback for sessions launched before launcher context: match the newest transcript.

    The proxy's last-response time and a Claude transcript's last-write time come from the
    same conversation, so a unique match inside two minutes is a useful label. It is always
    marked as inferred; a new launcher session supplies the exact cwd/repo/branch.
    """
    candidates = []
    for row in sessions:
        project = row.get("project") if isinstance(row, dict) else None
        stamp = row.get("last") if isinstance(row, dict) else None
        if not isinstance(project, str) or not isinstance(stamp, str):
            continue
        try:
            when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            continue
        candidates.append((when, project))
    used = set()
    for summary in summaries:
        if summary.get("project"):
            continue
        stamp = summary.get("last_ts")
        try:
            when = datetime.fromisoformat(stamp.replace("Z", "+00:00")) if isinstance(stamp, str) else None
        except ValueError:
            when = None
        best = None
        if when is not None:
            for candidate, project in candidates:
                delta = abs((candidate - when).total_seconds())
                if delta <= 300 and (best is None or delta < best[0]):
                    best = (delta, project)
        if best and best[1] not in used:
            matched = next((row for row in sessions if row.get("project") == best[1]), None)
            matched = matched if isinstance(matched, dict) else {}
            cwd = matched.get("cwd") if isinstance(matched.get("cwd"), str) else None
            summary["project"] = Path(cwd).name if cwd else best[1]
            summary["cwd"] = cwd
            summary["branch"] = matched.get("git_branch")
            repo = Path(cwd).name if cwd else None
            if cwd:
                for parent in (Path(cwd), *Path(cwd).parents):
                    if (parent / ".git").exists():
                        repo = parent.name
                        break
            summary["repo"] = repo
            summary["project_source"] = "inferred"
            used.add(best[1])
    return summaries


def _display_session():
    """Pick a stable live session: keep the shown one, else the previous choice, else the busiest."""
    global _SHOWN_INSTANCE, _SHOWN_INSTANCE_LOADED
    rows = live_sessions()
    if not rows:
        # Older launchers (or a test fixture) may have only the singleton handoff.
        session, metrics = _live_session()
        if session is None:
            return None, None, []
        if not _SHOWN_INSTANCE_LOADED:
            _SHOWN_INSTANCE = _read_shown_instance()
            _SHOWN_INSTANCE_LOADED = True
        _SHOWN_INSTANCE = session.get("instance_id")
        summary = _session_summary({"session": session, "metrics": metrics or {}})
        summary.update(selected=True, status="active" if metrics and not metrics.get("stale") else "unknown")
        return session, metrics, [summary]
    if not _SHOWN_INSTANCE_LOADED:
        _SHOWN_INSTANCE = _read_shown_instance()
        _SHOWN_INSTANCE_LOADED = True
    by_id = {row["session"]["instance_id"]: row for row in rows}
    chosen = by_id.get(_SHOWN_INSTANCE)
    if chosen is None:
        chosen = max(rows, key=lambda row: (row["metrics"].get("requests") or 0,
                                            row["session"].get("started") or ""))
        _SHOWN_INSTANCE = chosen["session"]["instance_id"]
        _write_shown_instance(_SHOWN_INSTANCE)
    summaries = [_session_summary(row) for row in rows]
    for summary in summaries:
        summary["selected"] = summary["instance_id"] == _SHOWN_INSTANCE
    return chosen["session"], chosen["metrics"], summaries


def select_live_session(instance_id):
    """Remember an explicit session choice; return whether the instance is currently live."""
    global _SHOWN_INSTANCE, _SHOWN_INSTANCE_LOADED
    if not isinstance(instance_id, str) or not _INSTANCE_RE.fullmatch(instance_id):
        return False
    live_ids = {row["session"]["instance_id"] for row in live_sessions()}
    if instance_id not in live_ids:
        return False
    _SHOWN_INSTANCE = instance_id
    _SHOWN_INSTANCE_LOADED = True
    _write_shown_instance(instance_id)
    return True


def active_session():
    """Provider of the live routed session from .session-handoff.json.

    The handoff file also holds the session token, so only the provider and start time are
    exposed; an unreadable, missing or malformed record simply means "no live session".
    """
    return _live_session()[0]


def _display_service(routing, session):
    """Keep account/model context aligned with the live session, then the next launch."""
    provider = session.get("provider") if session else None
    if provider not in ROUTING_PROVIDERS:
        provider = read_settings("routing").get("ROUTE_DEFAULT_PROVIDER")
    if provider == "sonnet":
        # Direct sessions have no authenticated proxy metrics; never substitute old route data.
        return None, {}, None
    if provider not in ROUTING_PROVIDERS:
        provider = (routing.get("last") or {}).get("provider")
    if provider not in ROUTING_PROVIDERS:
        ready = [name for name in ROUTING_PROVIDERS if provider_configured(name)]
        provider = ready[0] if len(ready) == 1 else None
    if provider is None:
        return None, {}, None
    values = read_settings(provider)
    model = values.get({"local": "LOCAL_LLM_MODEL", "openrouter": "OPENROUTER_MODEL", "cli": "CLI_MODEL"}.get(provider)) or None
    return provider, values, model


def _service_finances(provider, values, model, offline=False, include_pricing=True):
    if provider != "openrouter":
        return {"ok": False, "error": "not_applicable"}, None
    key = values.get("ANTHROPIC_AUTH_TOKEN")
    account = {"ok": False, "error": "offline"} if offline else account_state(key)
    pricing = model_pricing(key, model) if include_pricing and not offline else None
    return account, pricing


def summary_line(routing, usage, account, insights, live=None):
    """One sentence a person can read before looking at the cards."""
    state = routing.get("state") or "unknown"
    last = routing.get("last") or {}
    label = {"local": "Local LLM", "openrouter": "OpenRouter", "cli": "CLI"}.get(last.get("provider"), "외부 서비스")
    head = {"external": f"{label}로 정상 처리 중", "plan": "Plan으로 우회 중",
            "idle": "세션 대기 중", "unknown": "라우팅 기록 없음"}.get(state, "상태 확인 필요")
    if live is True and state in ("idle", "unknown"):
        head = "세션 연결됨 · " + ("유휴" if state == "idle" else "요청 대기 중")
    elif state in ("external", "plan") and (last.get("outcome") == "failed"
                                            or type(last.get("status")) is int and last["status"] >= 400):
        head = ("Plan" if state == "plan" else label) + " 경로의 최근 요청 실패"
    parts = [head] if live is not False else ["현재 실행 중인 세션 없음", "마지막 기록: " + head]
    today = usage.get("today") or {}
    tokens = sum(today.get("external") or [])
    cost = usage.get("today_cost_usd")
    if tokens:
        parts.append(f"오늘 {tokens:,}토큰" + (f" · ${cost:.3f}" if isinstance(cost, (int, float)) else ""))
    short = routing.get("short") or {}
    counts = short.get("counts") or {}
    total = (counts.get("external") or 0) + (counts.get("plan") or 0)
    if total:
        parts.append(f"최근 {short.get('minutes') or SHORT_WINDOW}분 Plan {_share(counts.get('plan'), total)}%")
    if account.get("ok") and isinstance(account.get("remaining_usd"), (int, float)):
        parts.append(f"남은 한도 ${account['remaining_usd']:.2f}")
    if insights:
        parts.append("우선 확인: " + insights[0]["title"])
    return " · ".join(parts)


def summary_segments(routing, usage, account, insights, live=None):
    """The same facts as summary_line, split on the separator for tidy topbar rendering."""
    return [segment for segment in summary_line(routing, usage, account, insights, live=live).split(" · ") if segment]


def refresh_interval_ms(routing):
    """Active sessions refresh quickly; an idle session does not need two seconds."""
    return 2000 if (routing.get("state") or "unknown") in ("external", "plan") else 10000


def _config_path(provider):
    return Path(CONFIG_FILES[provider]["path"])


def _mask(value):
    if not value:
        return ""
    return f"{value[:6]}…{value[-4:]}" if len(value) > 12 else "•" * len(value)


def _mask_url(value):
    """Show where a URL points without credentials, query strings or the whole host name."""
    if not value:
        return ""
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
    except ValueError:
        return "•" * 8
    if parts.scheme not in ("http", "https") or not host:
        return "•" * 8
    shown = f"{host[:2]}{'•' * (len(host) - 4)}{host[-2:]}" if len(host) >= 8 else f"{host[:1]}•••"
    if ":" in host:
        shown = f"[{shown}]"
    userinfo = "•••@" if parts.username is not None or parts.password is not None else ""
    suffix = f":{port}" if port is not None else ""
    query = "?•••" if parts.query or parts.fragment else ""
    # A custom path can be a credential carrier (same-origin model lists allow any path),
    # so only the documented endpoints stay readable; everything else is hidden.
    path = parts.path if parts.path in SAFE_URL_PATHS else ("/•••" if parts.path else "")
    return f"{parts.scheme}://{userinfo}{shown}{suffix}{path}{query}"


def _settings_state(provider):
    """Where a service's settings come from and what is wrong with them, never a value."""
    store = _store(provider)
    try:
        source = store.source(provider)
        store.read_provider(provider)
        return source, None
    except routeConfig.ConfigError as error:
        return "invalid", {"code": error.code, "line": error.line}
    except OSError:
        return "unreadable", {"code": "unreadable", "line": None}


def config_snapshot():
    """Current settings with secrets masked; the browser never receives a stored key."""
    result = {}
    for provider, spec in CONFIG_FILES.items():
        path = _config_path(provider)
        values = read_settings(provider)
        fields = {}
        for name in spec["fields"]:
            raw = values.get(name, "")
            if name in spec["secret"]:
                mask = _mask_url if name.endswith("_URL") else _mask
                fields[name] = {"secret": True, "set": bool(raw), "preview": mask(raw), "value": "",
                                "clearable": name in spec.get("clearable", ())}
            else:
                fields[name] = {"secret": False, "set": bool(raw), "value": raw}
        source, problem = _settings_state(provider)
        result[provider] = {"path": str(path), "exists": path.is_file(), "source": source,
                            "error": problem, "fields": fields}
    try:
        result["default_provider"] = _store().default_provider()
        result["default_provider_error"] = None
    except (OSError, routeConfig.ConfigError) as error:
        result["default_provider"] = None
        result["default_provider_error"] = getattr(error, "code", "config_unreadable")
    try:
        result["dual_provider"] = (read_settings("routing").get("ROUTE_DUAL_PROVIDER") or "").strip().lower() in ("true", "1", "yes")
    except OSError:
        result["dual_provider"] = False
    return result


def save_default_provider(provider):
    if not isinstance(provider, str) or provider not in ("auto", "sonnet", *ROUTING_PROVIDERS):
        raise ValueError("invalid_default_provider")
    store = _store()

    def validate_candidate(candidate):
        # Validate the selected service while holding the same lock as the preference write.
        if provider not in ("auto", "sonnet"):
            if provider not in CONFIG_FILES:
                raise ValueError("default_provider_not_configured")
            values = store.read_provider(provider)
            for name in CONFIG_FILES[provider]["required"]:
                if not values.get(name):
                    raise ValueError("default_provider_not_configured")
            _validate_config(provider, values)

    store.write_provider("routing", {"ROUTE_DEFAULT_PROVIDER": provider}, validate=validate_candidate,
                         record_history=True)
    return provider


def save_dual_provider(enabled):
    """Toggle the dual-provider alias so a session can switch backends at runtime.

    The alias is granted when a session starts, so this changes the next session; the
    running session keeps what it launched with (the settings page states this).
    """
    store = _store()
    truthy = bool(enabled)
    def validate_candidate(candidate):
        value = (candidate.get("ROUTE_DUAL_PROVIDER") or "").strip().lower()
        if value not in ("", "true", "false", "1", "0", "yes", "no"):
            raise ValueError("invalid_dual_provider")
        if truthy and value not in ("true", "1", "yes"):
            # Enabling needs two configured services; the proxy also refuses an alias
            # for a broken other provider at launch, so this is only a courtesy check.
            ready = 0
            for name in ROUTING_PROVIDERS:
                if name == "cli":
                    continue
                try:
                    values = store.read_provider(name)
                    candidate_ok = dict(values)
                    if name == "local" and not candidate_ok.get("LOCAL_LLM_URL"):
                        candidate_ok["LOCAL_LLM_URL"] = "http://127.0.0.1:11434/v1/messages"
                    if all(candidate_ok.get(key) for key in CONFIG_FILES[name]["required"]):
                        _validate_config(name, candidate_ok)
                        ready += 1
                except (OSError, ValueError):
                    continue
            if ready < 2:
                raise ValueError("dual_provider_needs_two_services")
    store.write_provider("routing", {"ROUTE_DUAL_PROVIDER": "true" if truthy else ""},
                          validate=validate_candidate, record_history=True)
    return truthy


def normalize_local_url(value):
    """Canonicalize a posted Local endpoint: a bare host:port or …/v1 becomes …/v1/messages.

    Operators think in terms of "the server address", so the settings page accepts the base
    form and the storage boundary appends the Anthropic messages path. Anything else (a
    mounted sub-path, …/v1/chat/completions, credentials, a query string) is returned
    unchanged so the strict save-time rules still make the decision. The stored shape stays
    the canonical …/v1/messages that every consumer (launcher, proxy) already expects.
    """
    from urllib.parse import urlsplit, urlunsplit

    text = (value or "").strip()
    if not text:
        return text
    try:
        parsed = urlsplit(text)
    except ValueError:
        return text
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return text
    path = parsed.path.rstrip("/")
    if path in ("", "/v1"):
        path = "/v1/messages"
    elif path != "/v1/messages":
        return text
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def _local_tls(provider, values):
    """The request option that trusts the Local private CA; nothing for any other service."""
    ca_file = (values.get("LOCAL_LLM_CA_FILE") or "").strip() if provider == "local" else ""
    return {"ca_file": ca_file} if ca_file else {}


def _untrusted_certificate(error):
    """A refused server certificate, which the user fixes with ``ca_file`` rather than by retrying."""
    return isinstance(getattr(error, "reason", None), ssl.SSLCertVerificationError)


def _validate_local(values):
    from urllib.parse import urlsplit

    url = (values.get("LOCAL_LLM_URL") or "").strip()
    remote = (values.get("LOCAL_LLM_ALLOW_REMOTE") or "false").strip().lower()
    http_url = (values.get("LOCAL_LLM_HTTP_URL") or "").strip()
    if remote not in ("true", "false"):
        raise ValueError("invalid_allow_remote")
    if not url or any(ord(char) < 33 or ord(char) == 127 for char in url):
        raise ValueError("invalid_local_url")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise ValueError("invalid_local_url") from None
    loopback = parsed.hostname in ("127.0.0.1", "::1")
    internal = parsed.scheme == "http" and http_url and url == http_url
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or port == 0
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or parsed.path != "/v1/messages"
            or (not loopback and not internal and (remote != "true" or parsed.scheme != "https"))):
        raise ValueError("invalid_local_url")
    model = (values.get("LOCAL_LLM_MODEL") or "").strip()
    if not model or len(model) > routeConfig.HISTORY_MAX_VALUE_LENGTH or any(ord(char) < 32 for char in model):
        raise ValueError("invalid_local_model")
    key = values.get("LOCAL_LLM_API_KEY") or ""
    if any(ord(char) < 32 or ord(char) == 127 for char in key):
        raise ValueError("invalid_local_key")
    window = (values.get("LOCAL_LLM_CONTEXT_WINDOW") or "").strip()
    if window and not (window.isascii() and window.isdigit() and 1 <= int(window) <= 10_000_000):
        raise ValueError("invalid_local_context_window")
    ca_file = (values.get("LOCAL_LLM_CA_FILE") or "").strip()
    if ca_file:
        try:
            _tls_context(ca_file)
        except ValueError:
            raise ValueError("invalid_local_ca_file") from None
    models_url = (values.get("LOCAL_LLM_MODELS_URL") or "").strip()
    if models_url:
        if any(ord(char) < 33 or ord(char) == 127 for char in models_url):
            raise ValueError("invalid_models_url")
        try:
            other = urlsplit(models_url)
            other_port = other.port
        except ValueError:
            raise ValueError("invalid_models_url") from None
        origin = (parsed.scheme, parsed.hostname, port if port is not None else (443 if parsed.scheme == "https" else 80))
        other_origin = (other.scheme, other.hostname, other_port if other_port is not None else (443 if other.scheme == "https" else 80))
        if (other_origin != origin or other.username is not None or other.password is not None
                or other.query or other.fragment or not other.path.startswith("/")):
            raise ValueError("invalid_models_url")


def _cli():
    """The CLI helper module, imported on demand so the dashboard still starts without it."""
    import routeCli

    return routeCli


def _validate_cli(values):
    cli = _cli()
    kind = (values.get("CLI_KIND") or "").strip()
    if kind not in cli.KINDS:
        raise ValueError("invalid_cli_kind")
    model = (values.get("CLI_MODEL") or "").strip()
    if model and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}", model):
        raise ValueError("invalid_cli_model")
    binary = (values.get("CLI_BINARY") or "").strip()
    if binary:
        try:
            cli.validate_binary(kind, binary)
        except cli.CliError:
            raise ValueError("invalid_cli_binary") from None
    seconds = (values.get("CLI_TIMEOUT_S") or "").strip()
    if seconds and not (re.fullmatch(r"[0-9]{1,3}", seconds) and 10 <= int(seconds) <= 120):
        raise ValueError("invalid_cli_timeout")


def _cli_detection(values=None):
    """Detected CLIs for the settings page; a pinned path for the selected kind is honoured."""
    cli = _cli()
    values = values if values is not None else read_settings("cli")
    kind, binary = (values.get("CLI_KIND") or "").strip(), (values.get("CLI_BINARY") or "").strip()
    return cli.detect_all({kind: binary} if kind in cli.KINDS and binary else None)


def _cli_test(mode, values):
    """Installed-client detection or a fixed request through the actual model backend."""
    base = {"provider": "cli", "mode": mode, "ok": False}
    try:
        _validate_cli(values)
        cli = _cli()
    except ImportError:
        return {**base, "reason": "cli_module_missing"}
    except ValueError:
        return {**base, "reason": "invalid_configuration"}
    kind = values["CLI_KIND"].strip()
    binary = (values.get("CLI_BINARY") or "").strip() or None
    if mode == "metadata":
        entry = next((row for row in _cli_detection(values) if row.get("kind") == kind), None) or {}
        found = bool(entry.get("found"))
        try:
            from cliBackend import VERIFIED_VERSIONS
            supported = entry.get("version") in VERIFIED_VERSIONS.get(kind, set())
        except ImportError:
            supported = False
        return {**base, "ok": found, "reason": "detected" if found else (entry.get("reason") or "not_found"),
                "kind": kind, "version": entry.get("version"), "backend_supported": supported,
                "backend_reason": "verified_version" if supported else "backend_version_unverified"}
    try:
        import cliBackend
        backend = cliBackend.Backend(values)
        message, metadata = backend.generate({"model": backend.protocol_model, "max_tokens": 512,
            "messages": [{"role": "user", "content": "Reply with exactly OK"}]})
        text = _connection_reply_text(message)
        ok = text.strip() == "OK" and message.get("stop_reason") == "end_turn"
        reported, reported_status = _diagnostic_model(metadata.get("reported_model"), [])
        return {**base, "ok": ok, "reason": "ok" if ok else "unexpected_response", "kind": kind,
                "version": backend.version, "inference_checked": True, "model": reported,
                "model_status": reported_status, "usage_measured": metadata.get("usage_measured") is True}
    except ImportError:
        return {**base, "reason": "cli_backend_missing", "kind": kind}
    except Exception as error:
        # Backend codes are fixed public identifiers; never expose process output or paths.
        code = getattr(error, "code", None)
        allowed = {"backend_version_unverified", "backend_protocol_error", "backend_failed", "backend_timeout",
                   "backend_cancelled", "backend_not_found", "invalid_cli_kind", "invalid_cli_model",
                   "invalid_cli_binary", "invalid_cli_timeout", "cli_not_found", "cli_timeout", "not_found", "not_logged_in", "cli_failed", "timeout", "cancelled",
                   "invalid_response", "incomplete_response", "invalid_tool_call", "invalid_tool_choice",
                   "invalid_usage", "unsupported_request", "spawn_failed", "process_tracking_unavailable", "cli_storage_failed",
                   "output_too_large", "request_too_large", "native_tool_execution_detected", "wrong_model"}
        return {**base, "reason": code if code in allowed else "cli_backend_failed", "kind": kind}


def _validate_config(provider, values):
    if provider == "openrouter":
        model = (values.get("OPENROUTER_MODEL") or "").strip()
        if (not re.fullmatch(r"[A-Za-z0-9~@][A-Za-z0-9._:/@+~-]{0,255}", model)
                or model.startswith(("REPLACE_WITH_", "YOUR_"))):
            raise ValueError("invalid_model")
        upstream = values.get("OPENROUTER_UPSTREAM_PROVIDER") or ""
        if (len(upstream) > 128 or (upstream and (not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", upstream)
                or any(part in (".", "..") for part in upstream.split("/"))))):
            raise ValueError("invalid_openrouter_provider")
        token = values.get("ANTHROPIC_AUTH_TOKEN")
        if token and not re.fullmatch(r"sk-or-[A-Za-z0-9_-]+", token):
            raise ValueError("invalid_key")
        return
    if provider == "cli":
        _validate_cli(values)
        return
    _validate_local(values)


def _openrouter_provider_policy(values):
    upstream = values.get("OPENROUTER_UPSTREAM_PROVIDER") or ""
    return {"only": [upstream], "allow_fallbacks": False} if upstream else {"allow_fallbacks": False}


def _effective_values(provider, values=None, clear=(), strict=False):
    """Posted values win over stored ones; an empty secret keeps the stored value unless cleared."""
    # A save must fail on an unreadable file instead of treating it as empty and overwriting it.
    stored = _store(provider).read_provider(provider) if strict else read_settings(provider)
    spec = CONFIG_FILES[provider]
    if not isinstance(values, dict):
        return stored
    merged = dict(stored)
    for name in spec["fields"]:
        if name not in values or not isinstance(values[name], str):
            continue
        value = values[name].strip()
        if name in spec["secret"] and not value:
            continue
        merged[name] = value
    for name in clear:
        merged[name] = ""
    return merged


# /api/test may check an unsaved form field, but only fields that cannot change where the
# request goes or which executable runs. Addresses, binaries and stored secrets stay saved-only:
# combining a posted address with a stored key is exactly how a key leaves the machine.
_TEST_POST_FIELDS = {
    "openrouter": {"OPENROUTER_MODEL", "OPENROUTER_UPSTREAM_PROVIDER", "ANTHROPIC_AUTH_TOKEN"},
    "local": {"LOCAL_LLM_MODEL"},
    "cli": {"CLI_MODEL", "CLI_TIMEOUT_S"},
}


def _posted_test_values(provider, values):
    """Posted values are filtered to model/timing fields; destination and binaries stay saved."""
    if not isinstance(values, dict):
        return None
    allowed = _TEST_POST_FIELDS.get(provider, set())
    return {name: value for name, value in values.items()
            if name in allowed and isinstance(value, str)}


def _local_search_values(url, key, allow_remote, http_url=None, ca_file=None):
    """Probe values for an unsaved Local model list, built only from posted fields.

    /api/test deliberately keeps addresses and stored secrets saved-only: combining a posted
    address with a stored key is exactly how a key leaves the machine. The model search is the
    one place the settings page must run *before* saving, so the endpoint and the key must both
    be posted and neither falls back to a stored value. A placeholder model id keeps the exact
    save-time URL/key rules without demanding an id the user is still choosing. A LAN http
    endpoint (non-loopback http) needs the internal-HTTP exception to pass those rules; since
    the operator is typing both the URL and the key, the probe applies the exception itself
    when none was posted. Saving still records it explicitly.
    """
    url = normalize_local_url(url)
    key = key if isinstance(key, str) else ""
    http_url = normalize_local_url(http_url) if http_url else ""
    if not url:
        raise ValueError("invalid_local_url")
    if not key:
        raise ValueError("invalid_local_key")
    if not http_url:
        from urllib.parse import urlsplit

        try:
            parsed = urlsplit(url)
        except ValueError:
            parsed = None
        if (parsed is not None and parsed.scheme == "http" and parsed.hostname
                and parsed.hostname not in ("127.0.0.1", "::1")):
            http_url = url
    return {"LOCAL_LLM_URL": url, "LOCAL_LLM_API_KEY": key,
            "LOCAL_LLM_ALLOW_REMOTE": "true" if allow_remote else "false",
            "LOCAL_LLM_MODEL": "model-search-probe",
            "LOCAL_LLM_HTTP_URL": http_url, "LOCAL_LLM_MODELS_URL": "",
            "LOCAL_LLM_CA_FILE": ca_file.strip() if isinstance(ca_file, str) else ""}


def save_config(provider, values, clear=()):
    """Validate and persist one provider's settings; an empty secret keeps the stored value.

    ``clear`` names optional masked fields to erase (an empty masked value otherwise means keep).
    """
    spec = CONFIG_FILES.get(provider)
    if spec is None:
        raise ValueError("unknown_provider")
    if (not isinstance(clear, (list, tuple)) or len(clear) > 16
            or any(not isinstance(name, str) or name not in spec.get("clearable", ()) for name in clear)):
        raise ValueError("invalid_clear")
    clear = tuple(dict.fromkeys(clear))
    clean = {}
    for name in spec["fields"]:
        if name not in values or name in clear:
            continue
        value = values[name]
        if not isinstance(value, str) or routeConfig.FORBIDDEN.search(value):
            raise ValueError("invalid_value")
        clean[name] = value.strip()
    # The Local endpoint is stored in canonical form: the settings page accepts a bare
    # host:port or …/v1, and this boundary appends /v1/messages. The internal-HTTP exception
    # is normalized the same way so the save-time "exception equals URL" rule still holds.
    if provider == "local":
        for name in ("LOCAL_LLM_URL", "LOCAL_LLM_HTTP_URL"):
            if clean.get(name):
                clean[name] = normalize_local_url(clean[name])
    # Merge stored settings first: posting only one field must not look like a missing one,
    # and a stored value must be validated together with the new one.
    merged = _effective_values(provider, clean, clear, strict=True)
    for name in spec["required"]:
        if not merged.get(name):
            raise ValueError(f"missing_{name.lower()}")
    _validate_config(provider, merged)
    updates = {}
    for name in spec["fields"]:
        if name in clear:
            updates[name] = ""
        elif name in spec["secret"]:
            updates[name] = clean.get(name) or None
        elif name in clean:
            updates[name] = clean[name]
    def validate_candidate(candidate):
        for name in spec["required"]:
            if not candidate.get(name):
                raise ValueError(f"missing_{name.lower()}")
        _validate_config(provider, candidate)

    # Revalidate the exact candidate under the store lock: another save may have
    # changed complementary fields since preflight. Failure must precede backup/write.
    _store(provider).write_provider(provider, updates, validate=validate_candidate, record_history=True)
    return config_snapshot()


MODELS_TTL = 600
PROVIDER_ENDPOINTS_TTL = 600
PROVIDER_ENDPOINTS_CACHE_MAX = 128
PROVIDER_ENDPOINTS_MAX_ROWS = 512
_MODELS_CACHE = {}
_PROVIDER_ENDPOINTS_CACHE = {}


def _models_endpoint(provider, values):
    """Where the provider publishes its model list; Local reuses the configured origin."""
    from urllib.parse import urlsplit

    if provider == "openrouter":
        return "https://openrouter.ai/api/v1/models", {}
    explicit = (values.get("LOCAL_LLM_MODELS_URL") or "").strip()
    if explicit:
        target = urlsplit(explicit)
        if (target.scheme not in ("http", "https") or not target.hostname
                or target.username is not None or target.password is not None
                or target.query or target.fragment):
            raise ValueError("invalid_models_url")
        base = urlsplit((values.get("LOCAL_LLM_URL") or "").strip())
        if base.scheme not in ("http", "https") or not base.hostname:
            raise ValueError("invalid_local_url")

        def origin(parsed, error_code):
            try:
                port = parsed.port
            except ValueError:
                raise ValueError(error_code) from None
            return (parsed.scheme, (parsed.hostname or "").lower(),
                    port if port is not None else (443 if parsed.scheme == "https" else 80))

        # The local key may only go to the configured inference origin: a hand-edited
        # MODELS_URL must not be able to exfiltrate it from the authenticated models API.
        if origin(target, "invalid_models_url") != origin(base, "invalid_local_url"):
            raise ValueError("models_url_origin_mismatch")
        return explicit, {}
    base = urlsplit((values.get("LOCAL_LLM_URL") or "").strip())
    if base.scheme not in ("http", "https") or not base.hostname:
        raise ValueError("invalid_local_url")
    path = base.path.rstrip("/")
    if path.endswith("/messages"):
        path = path[: -len("/messages")]
    return base._replace(path=path + "/models", query="", fragment="").geturl(), {}


def _parse_models(payload):
    """Accept both OpenAI-style {data: [...]} and Ollama-style {models: [...]} lists."""
    rows = None
    if isinstance(payload, dict):
        for key in ("data", "models"):
            if isinstance(payload.get(key), list):
                rows = payload[key]
                break
    rows = rows if isinstance(rows, list) else []
    models, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        identifier = row.get("id") or row.get("name") or row.get("model")
        if not isinstance(identifier, str) or not identifier.strip():
            continue
        identifier = identifier.strip()
        if identifier in seen:
            continue
        seen.add(identifier)
        pricing = row.get("pricing") if isinstance(row.get("pricing"), dict) else {}
        models.append({
            "id": identifier,
            "name": row.get("name") if isinstance(row.get("name"), str) else identifier,
            "context_length": row.get("context_length") if isinstance(row.get("context_length"), int) else None,
            "prompt_usd_per_m": _price_per_million(pricing.get("prompt")),
            "completion_usd_per_m": _price_per_million(pricing.get("completion")),
        })
    models.sort(key=lambda entry: entry["id"])
    return models


def _price_per_million(value):
    try:
        price = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(price) or price < 0:
        return None
    return round(price * 1_000_000, 4)


def _cli_model_catalog(kind):
    """Model ids for the settings picker, per installed CLI; never exposes credentials.

    codex reads its bounded local models cache. claude and grok run their native list
    command through the same sandboxed, env-allowlisted runner the connection test uses
    (no tools, no prompt in argv beyond the fixed subcommand, bounded output).
    """
    base = {"provider": "cli", "kind": kind, "ok": False, "models": []}
    if kind not in ("codex", "claude", "grok"):
        return {**base, "error": "invalid_cli_kind"}
    import time as _time
    if kind == "codex":
        path = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")) / "models_cache.json"
        try:
            with path.open("rb") as stream:
                raw = stream.read(2 * 1024 * 1024 + 1)
                modified = os.fstat(stream.fileno()).st_mtime
            if len(raw) > 2 * 1024 * 1024:
                return {**base, "error": "cache_invalid"}
            data = json.loads(raw)
        except OSError:
            return {**base, "error": "cache_unavailable"}
        except (ValueError, UnicodeDecodeError, RecursionError):
            return {**base, "error": "cache_invalid"}
        rows = data.get("models") if isinstance(data, dict) else None
        if not isinstance(rows, list) or len(rows) > 1000:
            return {**base, "error": "cache_invalid"}
        seen, models = set(), []
        for row in rows:
            if not isinstance(row, dict) or row.get("visibility") != "list":
                continue
            slug = row.get("slug")
            if not isinstance(slug, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}", slug) or slug in seen:
                continue
            seen.add(slug)
            models.append({"id": slug, "name": slug})
        return {**base, "ok": bool(models), "error": None if models else "empty_catalog", "models": models,
                "source": "codex_local_cache", "cached": True,
                "age_seconds": max(0, round(_time.time() - modified, 1))}
    # claude/grok: one native list command in an isolated temp cwd.
    import routeCli
    found = routeCli.find_binary(kind)
    if not found:
        return {**base, "error": "not_found"}
    try:
        prefix = routeCli.resolve_command(found["path"])
    except routeCli.CliError:
        return {**base, "error": "unsupported_shim"}
    env = routeCli.child_env(kind)
    cwd = tempfile.mkdtemp(prefix='cli-models-')
    args = ['models'] if kind == 'claude' else ['models']
    try:
        # Claude's models command includes a cold CLI boot (~25s on this machine).
        timeout = 45 if kind == "claude" else 20
        result = routeCli.run_safely(prefix + args, stdin_text="", cwd=cwd, env=env, timeout=timeout)
    finally:
        with contextlib.suppress(OSError):
            shutil.rmtree(cwd, ignore_errors=True)
    if result["timed_out"]:
        return {**base, "error": "timeout"}
    if result["exit_code"] != 0:
        return {**base, "error": "version_failed"}
    text = result["stdout"].decode("utf-8", errors="replace")
    # Claude prints a markdown table with the display name before the backticked id;
    # Grok prints `- id` lines. Use format-specific extraction to avoid treating headings,
    # display names (Fable/Sonnet), or the scratch cwd basename as model ids.
    if kind == "claude":
        # Claude annotates its recommended row after the backticked id, before the pipe.
        ids = re.findall(r"\|[^|]*\|\s*`([A-Za-z0-9][A-Za-z0-9._:/-]{0,99})`[^|]*\|", text)
    else:
        ids = re.findall(r"(?:\*|-)\s+([A-Za-z0-9][A-Za-z0-9._:/-]{0,99})", text)
    seen, models = set(), []
    for slug in ids:
        if slug in seen:
            continue
        seen.add(slug)
        models.append({"id": slug, "name": slug})
        if len(models) >= 200:
            break
    return {**base, "ok": bool(models), "error": None if models else "empty_catalog", "models": models,
            "source": f"{kind}_cli_models", "cached": False}


def model_catalog(provider="openrouter", values=None, refresh=False, now=None, kind=None):
    """Model ids and metadata for the settings picker; never returns credentials."""
    if provider not in CONFIG_FILES:
        raise ValueError("unknown_provider")
    if provider == "cli":
        return _cli_model_catalog(kind or _effective_values("cli", values).get("CLI_KIND"))
    import time as _time

    values = _effective_values(provider, values)
    key = values.get("ANTHROPIC_AUTH_TOKEN") if provider == "openrouter" else values.get("LOCAL_LLM_API_KEY")
    try:
        url, _ = _models_endpoint(provider, values)
    except ValueError as error:
        return {"provider": provider, "ok": False, "error": str(error), "models": []}
    cache_key = (provider, url)
    cached = _MODELS_CACHE.get(cache_key)
    stamp = now if isinstance(now, (int, float)) else _time.time()
    if cached and not refresh and stamp - cached["at"] < MODELS_TTL:
        return {**cached["data"], "cached": True, "age_seconds": round(stamp - cached["at"], 1)}
    headers = {"accept": "application/json"}
    if key:
        headers["authorization"] = "Bearer " + key
    try:
        status, payload = _http_json(url, headers, **_local_tls(provider, values))
    except Exception as error:  # network, timeout, HTTP status or JSON errors
        import urllib.error
        reason = "tls_untrusted" if _untrusted_certificate(error) else "connection_failed"
        code = None
        if isinstance(error, urllib.error.HTTPError):
            code = error.code
            reason = "authentication_failed" if code in (401, 403) else "http_error"
            error.close()
        data = {"provider": provider, "ok": False, "error": reason, "status": code, "models": []}
        return data
    models = _parse_models(payload)
    data = {"provider": provider, "ok": bool(models), "error": None if models else "empty_catalog",
            "status": status, "models": models}
    if models:
        _MODELS_CACHE[cache_key] = {"at": stamp, "data": data}
    return data


def _safe_endpoint_label(value, fallback, limit=128):
    """Strip Unicode control/format characters from untrusted provider display metadata."""
    if not isinstance(value, str):
        return fallback
    cleaned = "".join(char for char in value if unicodedata.category(char)[0] not in ("C", "Z"))
    cleaned = " ".join(cleaned.split())[:limit].strip()
    return cleaned or fallback


def provider_endpoint_catalog(model, refresh=False, now=None):
    """Cached, credential-free OpenRouter endpoint list for one validated model id."""
    import time as _time
    model = model.strip() if isinstance(model, str) else ""
    if (not re.fullmatch(r"[A-Za-z0-9~@][A-Za-z0-9._:/@+~-]{0,255}", model)
            or model.startswith(("REPLACE_WITH_", "YOUR_"))
            or any(part in ("", ".", "..") for part in model.split("/"))):
        return {"ok": False, "error": "invalid_model", "model": None, "endpoints": []}
    stamp = now if isinstance(now, (int, float)) else _time.time()
    cached = _PROVIDER_ENDPOINTS_CACHE.get(model)
    if cached and not refresh and stamp - cached["at"] < PROVIDER_ENDPOINTS_TTL:
        cached["used"] = stamp
        return {**cached["data"], "cached": True, "age_seconds": round(stamp - cached["at"], 1)}
    from urllib.parse import quote
    model_path = "/".join(quote(part, safe="") for part in model.split("/"))
    url = "https://openrouter.ai/api/v1/models/" + model_path + "/endpoints"
    try:
        status, payload = _http_json(url, {"accept": "application/json"}, timeout=8)
    except Exception as error:
        import urllib.error
        reason, code = "connection_failed", None
        if isinstance(error, urllib.error.HTTPError):
            code = error.code
            reason = "authentication_failed" if code in (401, 403) else "http_error"
            error.close()
        return {"ok": False, "error": reason, "status": code, "model": model, "endpoints": []}
    data = payload.get("data") if isinstance(payload, dict) else None
    rows = data.get("endpoints") if isinstance(data, dict) else None
    endpoints, seen = [], set()
    truncated = False
    for row in rows if isinstance(rows, list) else []:
        if len(endpoints) >= PROVIDER_ENDPOINTS_MAX_ROWS:
            truncated = True
            break
        if not isinstance(row, dict):
            continue
        slug = row.get("tag")
        if (not isinstance(slug, str) or len(slug) > 128
                or not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", slug)
                or any(part in (".", "..") for part in slug.split("/")) or slug in seen):
            continue
        seen.add(slug)
        name = _safe_endpoint_label(row.get("provider_name"), slug)
        raw_variant = row.get("quantization")
        variant = _safe_endpoint_label(raw_variant, "", 64) if isinstance(raw_variant, str) else None
        pricing = row.get("pricing") if isinstance(row.get("pricing"), dict) else {}
        context = row.get("context_length")
        endpoints.append({"slug": slug, "name": name, "variant": variant or None,
                          "context_length": context if type(context) is int and 0 <= context <= 2**53-1 else None,
                          "prompt_usd_per_m": _price_per_million(pricing.get("prompt")),
                          "completion_usd_per_m": _price_per_million(pricing.get("completion"))})
    result = {"ok": bool(endpoints), "error": None if endpoints else "empty_catalog",
              "status": status, "model": model, "endpoints": endpoints, "truncated": truncated}
    if endpoints:
        _PROVIDER_ENDPOINTS_CACHE[model] = {"at": stamp, "used": stamp, "data": result}
        while len(_PROVIDER_ENDPOINTS_CACHE) > PROVIDER_ENDPOINTS_CACHE_MAX:
            oldest = min(_PROVIDER_ENDPOINTS_CACHE, key=lambda cached_model: _PROVIDER_ENDPOINTS_CACHE[cached_model].get("used", _PROVIDER_ENDPOINTS_CACHE[cached_model]["at"]))
            _PROVIDER_ENDPOINTS_CACHE.pop(oldest, None)
    return result


def _connection_reply_text(data):
    if not isinstance(data, dict) or not isinstance(data.get("content"), list):
        raise ValueError("invalid_response")
    content = data["content"]
    if any(not isinstance(block, dict) or (block.get("type") == "text" and not isinstance(block.get("text"), str)) for block in content):
        raise ValueError("invalid_response")
    return "".join(block["text"] for block in content if block.get("type") == "text").strip()


_TOOL_PROBE_LOCK = threading.BoundedSemaphore(1)
_TOOL_EVIDENCE_LOCK = threading.Lock()
_TOOL_EVIDENCE_KEY = secrets.token_bytes(32)
_TOOL_EVIDENCE = {}
_TOOL_EVIDENCE_MAX_AGE = 24 * 60 * 60


def _tool_config_identity(provider, values):
    payload = json.dumps([provider, values], sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    return hmac.digest(_TOOL_EVIDENCE_KEY, payload, "sha256")


def _tool_probe_evidence(provider, values):
    empty = {"status": "not_checked", "scope": "backend_only", "thinking": None}
    if provider not in ROUTING_PROVIDERS or not isinstance(values, dict):
        return empty
    with _TOOL_EVIDENCE_LOCK:
        entry = _TOOL_EVIDENCE.get(provider)
        entry = dict(entry) if entry else None
    if not entry:
        return empty
    if not hmac.compare_digest(entry["identity"], _tool_config_identity(provider, values)):
        return {**empty, "status": "configuration_changed", "thinking": None}
    age = time.monotonic() - entry["monotonic"]
    if age < 0 or age > _TOOL_EVIDENCE_MAX_AGE:
        return {**empty, "status": "stale", "thinking": None}
    return {"status": entry["status"], "scope": "backend_only", "source": "explicit_probe",
            "timestamp": entry["timestamp"], "model_match": entry["model_match"],
            "thinking": entry.get("thinking")}


def run_tool_roundtrip(provider):
    """Opt-in saved-config backend probe, serialized across the dashboard process."""
    import modelQualityProbe

    base = {"provider": provider, "mode": "tool_roundtrip", "scope": "backend_only", "ok": False}
    if provider not in ("local", "openrouter", "cli"):
        return {**base, "reason": "invalid_provider"}
    if not _TOOL_PROBE_LOCK.acquire(blocking=False):
        return {**base, "reason": "probe_busy"}
    with _TOOL_EVIDENCE_LOCK:
        _TOOL_EVIDENCE.pop(provider, None)
    deadline = time.monotonic() + modelQualityProbe.PROBE_TIMEOUT_SECONDS
    identity = None
    evidence = {"status": "failed", "model_match": None}
    try:
        from types import SimpleNamespace
        values = dict(read_settings(provider))
        identity = _tool_config_identity(provider, values)
        dashboard = SimpleNamespace(read_settings=read_settings, _validate_config=_validate_config, _http_json=_http_json)
        call, model = modelQualityProbe.configured_call(provider, dashboard=dashboard, deadline=deadline, values=values)
        result = modelQualityProbe.evaluate(call, model, deadline=deadline)
        allowed = {"ok", "reason", "tool_proposal_valid", "tool_result_understood", "first_usage_reported",
                   "second_usage_reported", "first_model_reported", "second_model_reported",
                   "first_model_matches_requested", "second_model_matches_requested", "elapsed_ms"}
        if not isinstance(result, dict) or result.get("reason") not in ("passed", "invalid_tool_proposal", "continuation_failed"):
            return {**base, "reason": "probe_failed"}
        safe = {key: value for key, value in result.items() if key in allowed and
                (key == "reason" or value is None or type(value) is bool or
                 key == "elapsed_ms" and type(value) is int and 0 <= value <= 86400000)}
        matches = (safe.get("first_model_matches_requested"), safe.get("second_model_matches_requested"))
        match = False if False in matches else True if matches == (True, True) else None
        evidence = {"status": "passed" if safe.get("ok") is True and safe.get("reason") == "passed" else "failed",
                    "model_match": match}
        response = {**base, **safe}
        if evidence["status"] == "passed":
            # One extra call: does this backend emit thinking blocks at all? A slow or
            # non-reasoning backend must not fail the probe, only report 'absent'/'error'.
            try:
                thinking = modelQualityProbe.evaluate_thinking(call, model, deadline=deadline)
            except modelQualityProbe.ProbeDeadline:
                evidence = {"status": "failed", "model_match": match}
                raise
            except Exception:
                thinking = None
            if isinstance(thinking, dict) and thinking.get("thinking_status") in ("present", "absent", "invalid", "error", "unknown"):
                evidence["thinking"] = thinking["thinking_status"]
                response["thinking"] = thinking["thinking_status"]
                if type(thinking.get("elapsed_ms")) is int and 0 <= thinking["elapsed_ms"] <= 86400000:
                    response["thinking_elapsed_ms"] = thinking["elapsed_ms"]
        return response
    except TimeoutError:
        return {**base, "reason": "probe_timeout"}
    except Exception:
        # Provider errors can contain credentials or raw model output.
        return {**base, "reason": "probe_timeout" if time.monotonic() >= deadline else "probe_failed"}
    finally:
        if identity is not None:
            with _TOOL_EVIDENCE_LOCK:
                _TOOL_EVIDENCE[provider] = {**evidence, "identity": identity, "monotonic": time.monotonic(),
                                             "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        _TOOL_PROBE_LOCK.release()


def run_connection_test(provider, mode="metadata", values=None):
    """One safe connectivity check; unsaved form values may be supplied, nothing secret is returned."""
    import urllib.error
    from urllib.parse import urlsplit

    base = {"provider": provider, "mode": mode, "ok": False}
    values = _effective_values(provider, values)
    if provider == "cli":
        return _cli_test(mode, values)
    headers = {"content-type": "application/json", "anthropic-version": "2023-06-01"}
    try:
        if provider == "openrouter":
            key = values.get("ANTHROPIC_AUTH_TOKEN", "")
            model = values.get("OPENROUTER_MODEL", "")
            if not key:
                return {**base, "reason": "configuration_missing"}
            if not re.fullmatch(r"sk-or-[A-Za-z0-9_-]+", key):
                return {**base, "reason": "invalid_configuration"}
            try:
                _validate_config(provider, {**values, "OPENROUTER_MODEL": model or "vendor/model"})
            except ValueError:
                return {**base, "reason": "invalid_configuration"}
            if mode == "metadata":
                status, data = _http_json("https://openrouter.ai/api/v1/models",
                                          {"authorization": "Bearer " + key})
                rows = data.get("data") if isinstance(data, dict) else None
                ids = [row.get("id") for row in rows or [] if isinstance(row, dict)]
                if not model:
                    return {**base, "ok": False, "reason": "model_not_selected",
                            "model": "", "model_count": len(ids)}
                found = model in ids
                return {**base, "ok": found, "reason": "model_found" if found else "model_not_found",
                        "model": model, "model_count": len(ids)}
            if not model:
                return {**base, "reason": "model_not_selected"}
            headers["authorization"] = "Bearer " + key
            status, data = _http_json("https://openrouter.ai/api/v1/messages", headers,
                                      {"model": model, "max_tokens": 16, "stream": False,
                                       "provider": _openrouter_provider_policy(values),
                                       "messages": [{"role": "user", "content": "Reply with exactly OK"}]})
            text = _connection_reply_text(data)
            if data.get("model") != model:
                return {**base, "reason": "wrong_model", "model": model, "status": status}
            if not text:
                return {**base, "reason": "empty_reply", "model": model, "status": status}
            return {**base, "ok": True, "reason": "ready", "model": model, "status": status}

        url = values.get("LOCAL_LLM_URL", "")
        model = values.get("LOCAL_LLM_MODEL", "")
        if not url or not model:
            return {**base, "reason": "configuration_missing"}
        try:
            _validate_local(values)
        except ValueError:
            return {**base, "reason": "invalid_configuration"}
        key = values.get("LOCAL_LLM_API_KEY", "")
        if key:
            headers["authorization"] = "Bearer " + key
        if mode == "metadata":
            models_url = values.get("LOCAL_LLM_MODELS_URL", "")
            if not models_url:
                parsed = urlsplit(url)
                models_url = f"{parsed.scheme}://{parsed.netloc}/v1/models"
            status, data = _http_json(models_url, headers, **_local_tls(provider, values))
            entries = data.get("data", data.get("models")) if isinstance(data, dict) else None
            ids = [entry.get("id", entry.get("name", entry.get("model"))) for entry in entries or []
                   if isinstance(entry, dict)]
            found = model in ids
            return {**base, "ok": found, "reason": "model_found" if found else "model_not_found",
                    "model": model, "model_count": len(ids)}
        status, data = _http_json(url, headers,
                                  {"model": model, "max_tokens": 512, "stream": False,
                                   "messages": [{"role": "user", "content": "Reply with exactly OK"}]},
                                  **_local_tls(provider, values))
        text = _connection_reply_text(data)
        if data.get("model") != model:
            return {**base, "reason": "wrong_model", "model": model, "status": status}
        if not text:
            return {**base, "reason": "empty_reply", "model": model, "status": status}
        if data.get("stop_reason") != "end_turn" or text != "OK":
            return {**base, "reason": "invalid_response", "model": model, "status": status}
        return {**base, "ok": True, "reason": "ready", "model": model, "status": status}
    except urllib.error.HTTPError as error:
        error.close()
        return {**base, "reason": "http_error", "status": error.code}
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        return {**base, "reason": "tls_untrusted" if _untrusted_certificate(error) else "connection_failed"}
    except ValueError:
        return {**base, "reason": "invalid_response"}


def _current_routing(events, session, metrics, now=None, idle_after=300):
    """Use live routing evidence without turning cumulative counters into windowed logs."""
    now = now or datetime.now(timezone.utc)
    if not session or not metrics:
        return routing_state(events, now=now, idle_after=idle_after)
    instance = session.get("instance_id")
    started = metrics.get("startedAt") or session.get("started")
    current_events = []
    for event in events:
        in_current = _in_session(event.get("ts"), started, now)
        # The startup log precedes metrics creation by a few milliseconds.
        startup_gap = _signed_seconds_between(event.get("ts"), started)
        current_start = (session.get("provider") in ROUTING_PROVIDERS and event.get("event") == "proxy_start"
                         and startup_gap is not None and 0 <= startup_gap <= 2
                         and _in_session(started, started, now))
        if in_current or current_start:
            current_events.append(event)
    routing = routing_state(current_events, now=now, idle_after=idle_after, instance=instance)
    routing["proxy_started_at"] = started if _in_session(started, started, now) else None
    last = metrics.get("last")
    if not isinstance(last, dict) or last.get("route") not in ("external", "plan"):
        return routing
    if not _in_session(last.get("ts"), started, now):
        return routing
    logged = routing.get("last") or {}
    newer = _signed_seconds_between(logged.get("ts"), last["ts"])
    if logged and (newer is None or newer <= 0):
        return routing
    config = metrics.get("configuration")
    config = config if isinstance(config, dict) else {}
    provider, model = "plan", None
    if last["route"] == "external":
        single_provider = config.get("provider") == session.get("provider") and config.get("alternate") is None
        provider = config.get("provider") if single_provider else None
        model = config.get("model") if single_provider else None
    detail = last.get("detail")
    if last.get("reason") == "fallback":
        candidate = last.get("fallbackFailure")
        detail = candidate if candidate in ("request", "provider", "rate_limit", "transient") else None
    else:
        detail = detail if "native_feature:" + str(detail) in REASON_HELP else None
    # metrics.last carries neither the route log's detail nor the Plan/dual-provider model,
    # so fall back to the authoritative decision line for the same request.
    if logged and logged.get("reason") == last.get("reason"):
        if detail is None:
            detail = logged.get("detail")
        if provider is None and logged.get("provider") in ROUTING_PROVIDERS:
            provider = logged.get("provider")
        if model is None:
            logged_model = logged.get("model")
            model = logged_model if isinstance(logged_model, str) and 0 < len(logged_model) <= 200 else None
    age = _age_seconds(last["ts"], now)
    routing["last"] = {"ts": last["ts"], "provider": provider, "model": model,
                       "reason": last.get("reason"), "detail": detail, "age_seconds": age,
                       "status": last.get("status"), "outcome": last.get("outcome")}
    routing["state"] = ("unknown" if age is None else
                        "idle" if age > idle_after else
                        "external" if last["route"] == "external" else "plan")
    return routing


def proxy_metrics():
    """Counters the routing proxy writes for this session, or None when it never ran."""
    try:
        info = METRICS_FILE.stat()
        data = json.loads(METRICS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    age = max(0.0, round(time.time() - info.st_mtime, 1))
    data["age_seconds"] = age
    data["stale"] = age > 20
    return data


ATTENTION_LOCK = threading.Lock()
ATTENTION_STATES = {"open", "acknowledged", "snoozed", "resolved"}
ATTENTION_HISTORY_LIMIT = 100
ATTENTION_HISTORY_SHOWN = 6
ATTENTION_RESOLVE_MUTE_SECONDS = 3600
# Consecutive-failure threshold for session RetryHealth. Under it a session is "retried";
# meeting it promotes the session to "failing" so the monitor surfaces sustained trouble.
RETRY_FAILURE_THRESHOLD = 3


def _attention_iso(now=None):
    return (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")


def _attention_time(value):
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _attention_read():
    try:
        data = json.loads(ATTENTION_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"schema": 1, "items": {}, "updated_at": None}
    if not isinstance(data, dict) or not isinstance(data.get("items"), dict):
        return {"schema": 1, "items": {}, "updated_at": None}
    return data


def _attention_write(state):
    temporary = ATTENTION_FILE.with_name(f".{ATTENTION_FILE.name}.{os.getpid()}.{secrets.token_hex(3)}.tmp")
    try:
        temporary.write_text(json.dumps(state, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        atomicReplace.replace(temporary, ATTENTION_FILE)
    except OSError:
        try:
            temporary.unlink()
        except OSError:
            pass


# The dashboard reconciles this file on every snapshot (2s while a route is active), so an
# unconditional write would replace the file ~40k times a day even when nothing changed.
# Only the content is compared: ``updated_at`` moves on every reconcile by construction.
_ATTENTION_LAST_CONTENT = {"path": None, "value": None}


def _attention_content(state):
    return json.dumps({key: value for key, value in state.items() if key != "updated_at"},
                      ensure_ascii=False, sort_keys=True)


def _attention_write_if_changed(state):
    """Persist only when the reconciled state differs; return whether a write happened."""
    content = _attention_content(state)
    path = str(ATTENTION_FILE)
    if _ATTENTION_LAST_CONTENT["path"] == path and content == _ATTENTION_LAST_CONTENT["value"]:
        return False
    _attention_write(state)
    _ATTENTION_LAST_CONTENT.update({"path": path, "value": content})
    return True


def attention_id(alert):
    """Stable identity for one alert, independent of changing detail values."""
    code = str(alert.get("code") or "")
    title = str(alert.get("title") or "")
    return hashlib.sha1(f"{code}\0{title}".encode("utf-8")).hexdigest()[:12]


def _attention_public(item, now):
    age = None
    created = _attention_time(item.get("created_at"))
    if created is not None:
        age = max(0, round((now - created).total_seconds()))
    return {"id": item.get("id"), "code": item.get("code"), "level": item.get("level"),
            "title": item.get("title"), "detail": item.get("detail"), "command": item.get("command"),
            "state": item.get("state", "open"), "created_at": item.get("created_at"),
            "updated_at": item.get("updated_at"), "last_seen_at": item.get("last_seen_at"),
            "acknowledged_at": item.get("acknowledged_at"), "snooze_until": item.get("snooze_until"),
            "resolved_at": item.get("resolved_at"), "resolution": item.get("resolution"),
            "project": item.get("project"), "instance_id": item.get("instance_id"), "age_seconds": age}


ATTENTION_SESSION_HISTORY = 20
ATTENTION_SESSION_CODES = ("session_", "request_admission_")


def _attention_new_occurrence(item, session_scoped, instance_id, now):
    """Whether a stored item now reports something its age and decisions do not describe."""
    if item.get("state") == "resolved":
        muted = _attention_time(item.get("muted_until"))
        if muted is None or muted <= now:
            return True
    # A session alert also starts over for a session it has not covered yet. Covered sessions
    # are remembered so that switching between them does not ask again, and an item stored
    # before that list existed cannot be dated, so it starts over once.
    return bool(session_scoped and instance_id and instance_id not in (item.get("instances") or []))


def _attention_reconcile(state, alerts, session, now):
    items = state.setdefault("items", {})
    if not isinstance(items, dict):
        items = state["items"] = {}
    seen = set()
    session = session if isinstance(session, dict) else {}
    for alert in alerts if isinstance(alerts, list) else []:
        if not isinstance(alert, dict) or alert.get("level") not in ("critical", "warn"):
            continue
        item_id = attention_id(alert)
        item = items.get(item_id)
        session_scoped = str(alert.get("code") or "").startswith(ATTENTION_SESSION_CODES)
        instance_id = session.get("instance_id")
        if not isinstance(item, dict) or _attention_new_occurrence(item, session_scoped, instance_id, now):
            covered = item.get("instances") if isinstance(item, dict) else None
            item = {"id": item_id, "created_at": _attention_iso(now), "state": "open"}
            if covered:
                item["instances"] = covered
        if session_scoped and instance_id and instance_id not in item.get("instances", []):
            item["instances"] = [*item.get("instances", []), instance_id][-ATTENTION_SESSION_HISTORY:]
        previous = item.get("state") if item.get("state") in ATTENTION_STATES else "open"
        if previous == "snoozed":
            until = _attention_time(item.get("snooze_until"))
            if until is not None and until <= now:
                item["state"] = "open"
                item["snooze_until"] = None
        item.update({"code": alert.get("code"), "title": alert.get("title"), "detail": alert.get("detail"),
                     "level": alert.get("level"), "command": alert.get("command"),
                     "last_seen_at": _attention_iso(now), "updated_at": _attention_iso(now)})
        if session.get("project"):
            item["project"] = session.get("project")
        if session.get("instance_id"):
            item["instance_id"] = session.get("instance_id")
        items[item_id] = item
        seen.add(item_id)
    for item_id, item in items.items():
        if not isinstance(item, dict) or item_id in seen:
            continue
        if item.get("state") in ("open", "acknowledged", "snoozed"):
            # The condition cleared: keep it in history, but stop asking for attention.
            item.update({"state": "resolved", "resolution": "auto", "resolved_at": _attention_iso(now),
                         "updated_at": _attention_iso(now)})
    resolved = [item for item in items.values() if isinstance(item, dict) and item.get("state") == "resolved"]
    resolved.sort(key=lambda item: item.get("resolved_at") or "", reverse=True)
    for item in resolved[ATTENTION_HISTORY_LIMIT:]:
        items.pop(item.get("id"), None)
    state["updated_at"] = _attention_iso(now)
    return state


def attention_snapshot(alerts=None, session=None, now=None, reconcile=True):
    """Attention-first view derived from alerts, with persisted human state.

    Open alerts are the only items that ask for a person. Acknowledged/snoozed items stay
    visible but out of the count; cleared conditions move to history instead of vanishing.
    """
    now = now or datetime.now(timezone.utc)
    with ATTENTION_LOCK:
        state = _attention_read()
        if reconcile:
            state = _attention_reconcile(state, alerts or [], session, now)
            _attention_write_if_changed(state)
        items = [item for item in (state.get("items") or {}).values() if isinstance(item, dict)]
    public = [_attention_public(item, now) for item in items]
    public.sort(key=lambda item: ({"critical": 0, "warn": 1}.get(item.get("level"), 2),
                                  item.get("created_at") or ""))
    open_items = [item for item in public if item.get("state") == "open"]
    acknowledged = [item for item in public if item.get("state") == "acknowledged"]
    snoozed = [item for item in public if item.get("state") == "snoozed"]
    history = [item for item in public if item.get("state") == "resolved"][:ATTENTION_HISTORY_SHOWN]
    counts = {"open": len(open_items),
              "critical": sum(1 for item in open_items if item.get("level") == "critical"),
              "warn": sum(1 for item in open_items if item.get("level") == "warn"),
              "acknowledged": len(acknowledged), "snoozed": len(snoozed),
              "history": len(history)}
    return {"schema": 1, "generated_at": _attention_iso(now), "counts": counts,
            "items": open_items, "acknowledged": acknowledged, "snoozed": snoozed,
            "history": history, "updated_at": state.get("updated_at")}


def attention_action(item_id, action, minutes=None, now=None):
    """Apply one human decision to an attention item and return its new public state."""
    if action not in ("ack", "snooze", "resolve", "reopen"):
        raise ValueError("invalid_attention_action")
    if not isinstance(item_id, str) or not re.fullmatch(r"[0-9a-f]{12}", item_id):
        raise ValueError("invalid_attention_id")
    if action == "snooze" and (type(minutes) is not int or not 5 <= minutes <= 1440):
        raise ValueError("invalid_attention_minutes")
    now = now or datetime.now(timezone.utc)
    with ATTENTION_LOCK:
        state = _attention_read()
        item = (state.get("items") or {}).get(item_id)
        if not isinstance(item, dict):
            return None
        if action == "ack":
            item.update({"state": "acknowledged", "acknowledged_at": _attention_iso(now),
                         "updated_at": _attention_iso(now)})
        elif action == "snooze":
            if not isinstance(minutes, int) or isinstance(minutes, bool) or not 5 <= minutes <= 1440:
                raise ValueError("invalid_attention_minutes")
            item.update({"state": "snoozed", "snooze_until": _attention_iso(now + timedelta(minutes=minutes)),
                         "updated_at": _attention_iso(now)})
        elif action == "resolve":
            item.update({"state": "resolved", "resolution": "manual", "resolved_at": _attention_iso(now),
                         "muted_until": _attention_iso(now + timedelta(seconds=ATTENTION_RESOLVE_MUTE_SECONDS)),
                         "updated_at": _attention_iso(now)})
        else:
            item.update({"state": "open", "resolution": None, "resolved_at": None, "snooze_until": None,
                         "muted_until": None, "updated_at": _attention_iso(now)})
        _attention_write_if_changed(state)
        return _attention_public(item, now)


def snapshot():
    """Everything the page renders, in one JSON document."""
    now = datetime.now(timezone.utc)
    session, live_metrics, live_session_rows = _display_session()
    routing = _current_routing(parse_route_log(), session, live_metrics, now=now)
    provider, config, model = _display_service(routing, session)
    next_model = model
    if session:
        model = ((live_metrics or {}).get("configuration") or {}).get("model")
    account, pricing = _service_finances(provider, config, model)
    signature = (provider, model, (pricing or {}).get("pricing_version"), routing_signature(routing))
    # Tokens are counted from session records for every connection, not only OpenRouter:
    # a CLI display provider must not hide an earlier Local/OpenRouter session's usage.
    usage = usage_snapshot(pricing=pricing, signature=signature)
    live_session_rows = _attach_inferred_projects(live_session_rows, usage.get("sessions") or [])
    historical_metrics = proxy_metrics() if live_metrics is None else None
    metrics = live_metrics or ({**historical_metrics, "stale": True} if historical_metrics else None)
    insights = build_insights(routing, usage, account, pricing, metrics=metrics)
    providers = provider_states()
    proactive = proactive_alerts(providers, session, metrics)
    alerts = build_alerts(routing, usage, account, pricing) + proactive
    attention = attention_snapshot(alerts, session, now=now)
    return {
        "generated_at": now.isoformat(timespec="seconds"),
        "routing": routing,
        "usage": usage,
        "account": account,
        "pricing": pricing,
        "alerts": alerts,
        "attention": attention,
        "proactive": proactive,
        "insights": insights,
        "summary": summary_line(routing, usage, account, insights, live=bool(session)),
        "summary_parts": summary_segments(routing, usage, account, insights, live=bool(session)),
        "configured": any_provider_configured(),
        "providers": providers,
        "active_session": session,
        "sessions": live_session_rows,
        "selected_instance": (session or {}).get("instance_id"),
        "host_resources": dict(_USAGE_STATS.get("host_resources") or _HOST_METRICS),
        "aggregate_sessions": dict(_USAGE_STATS.get("aggregate_sessions") or _aggregate_live_metrics(live_session_rows)),
        "provider": provider,
        "refresh_ms": refresh_interval_ms(routing),
        "proxy_stale": proxy_stale(routing),
        "proxy_metrics": metrics,
        "proxy_modified_at": (stamp.isoformat(timespec="seconds") if (stamp := code_modified_at()) else None),
        "help": {"reasons": REASON_HELP, **HELP_SECTION},
        "model": model,
        "next_model": next_model,
        "configuration_pending": bool(session and model != next_model),
        "startup_history": startupDiagnostics.recent(ROOT),
        # Never blocks: the first render shows a pending state, then the background
        # checkout read and remote comparison fill it in on later polls.
        "version": {**routeVersion.version_report(include_update=False), "update": {"state": "disabled"}},
    }


SNAPSHOT_STALE_SECONDS = 30


def _snapshot_health_alerts(age, error):
    """Surface a stalled or failed refresher; the page used to show empty codes for this."""
    if error:
        return [{"level": "critical", "title": "스냅샷 갱신 실패",
                 "detail": "서버가 상태를 새로 계산하지 못했습니다. 마지막으로 성공한 스냅샷을 표시하고 있으므로 실시간 상태가 아닙니다.",
                 "code": "snapshot_refresh_failed"}]
    if age is not None and age > SNAPSHOT_STALE_SECONDS:
        return [{"level": "warn", "title": "스냅샷 오래됨",
                 "detail": f"마지막 성공 갱신이 {round(age)}초 전입니다. 표시된 상태가 지연됐을 수 있습니다.",
                 "code": "snapshot_stale"}]
    return []


_SNAPSHOT_VOLATILE_KEYS = {
    "generated_at", "snapshot_age_seconds", "refresh_ms", "age_seconds", "uptimeMs",
    "eventLoopLagMs", "eventLoopSpikes", "pid", "rssBytes", "heapUsedBytes", "heapTotalBytes",
    "queuedBytes", "maxQueuedBytes", "writeMsMax", "writeMsAvg",
    "last_seen_at", "updated_at",
}


def _stable_snapshot(value):
    """Strip clocks and sampling noise so an unchanged dashboard keeps one ETag."""
    if isinstance(value, dict):
        return {key: _stable_snapshot(item) for key, item in value.items()
                if key not in _SNAPSHOT_VOLATILE_KEYS}
    if isinstance(value, list):
        return [_stable_snapshot(item) for item in value]
    return value


def snapshot_etag(payload):
    """Content digest used by the dashboard's conditional GET."""
    stable = _stable_snapshot(payload)
    process = stable.get("proxy_metrics", {}).get("process") if isinstance(stable.get("proxy_metrics"), dict) else None
    if isinstance(process, dict):
        # Keep health visible without letting every sample invalidate the ETag.
        process["rssRoundedMb"] = round((payload.get("proxy_metrics", {}).get("process") or {}).get("rssBytes", 0) / 1048576)
        lag = (payload.get("proxy_metrics", {}).get("process") or {}).get("eventLoopLagMs") or {}
        if isinstance(lag.get("p95Ms"), (int, float)):
            process["loopP95RoundedMs"] = round(lag["p95Ms"])
    encoded = json.dumps(stable, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:32]


def cached_snapshot():
    """Serve the last completed snapshot so a slow first scan never blocks the page."""
    global _SNAPSHOT_ETAG_CACHE
    data = _SNAPSHOT.get("data")
    error = _SNAPSHOT.get("error")
    at = _SNAPSHOT.get("at")
    age = max(0.0, round(time.monotonic() - at, 1)) if data is not None and at else None
    health = _snapshot_health_alerts(age, error)
    if data is not None:
        alerts = [alert for alert in data.get("alerts") or []
                  if alert.get("code") not in ("snapshot_stale", "snapshot_refresh_failed")]
        payload = {**data, "snapshot_age_seconds": age, "alerts": health + alerts}
        if error:
            payload["snapshot_error"] = error
        # Published snapshots are replaced on refresh; only freshness alerts vary per request.
        cached = _SNAPSHOT_ETAG_CACHE
        if not health and not error and cached is not None and cached[0] is data:
            payload["etag"] = cached[1]
        else:
            payload["etag"] = snapshot_etag(payload)
            if not health and not error:
                _SNAPSHOT_ETAG_CACHE = (data, payload["etag"])
        return payload
    now = datetime.now(timezone.utc)
    session, metrics = _live_session()
    routing = _current_routing(parse_route_log(), session, metrics, now=now)
    provider, config, model = _display_service(routing, session)
    # A cold page must not block on OpenRouter or reuse another service's priced usage.
    account = {"ok": False, "error": "not_applicable" if provider != "openrouter" else None}
    usage = _empty_usage()
    providers = provider_states()
    proactive = proactive_alerts(providers, session, metrics)
    return {
        "generated_at": now.isoformat(timespec="seconds"),
        "building": True,
        "attention": attention_snapshot([], session, now=now, reconcile=False),
        "routing": routing,
        "usage": usage,
        "account": account,
        "pricing": None,
        "alerts": health + build_alerts(routing, usage, account, None) + proactive,
        "proactive": proactive,
        "insights": [],
        "summary": summary_line(routing, usage, account, [], live=bool(session)),
        "summary_parts": summary_segments(routing, usage, account, [], live=bool(session)),
        "configured": any_provider_configured(),
        "providers": providers,
        "active_session": session,
        "provider": provider,
        "snapshot_age_seconds": None,
        "refresh_ms": refresh_interval_ms(routing),
        "proxy_stale": proxy_stale(routing),
        "help": {"reasons": REASON_HELP, **HELP_SECTION},
        "model": model,
    }


_USAGE_STATS = {"at": 0.0, "reports": {}, "sessions": [], "error": None,
                "collection": None, "sessions_partial": False}
_USAGE_REFRESH_SECONDS = 10
MAX_USAGE_INSTANCES = 1024
MAX_USAGE_CANDIDATES = 4096
_USAGE_PROBE_WORKERS = 32
_USAGE_SCAN_OFFSET = 0
_HOST_METRICS = {"sampled_at": None, "cpu_percent": None, "memory_total_bytes": None,
                 "memory_available_bytes": None, "memory_used_bytes": None, "memory_percent": None,
                 "cpu_high_streak": 0, "memory_high_streak": 0,
                 "source": None, "error": "not_sampled"}
_HOST_CPU_PREVIOUS = None


def _usage_live_sessions(root=ROOT, limit=MAX_USAGE_INSTANCES):
    """Read bounded per-instance records and authenticate each loopback proxy.

    A record's nonce and filesystem location never leave this function. Inaccessible
    instances stay unknown: neither an old PID nor an unauthenticated port proves liveness.
    """
    global _USAGE_SCAN_OFFSET
    instances = Path(root) / ".usage-stats" / "instances"
    result, partial = [], False
    try:
        store = instances.parent
        if (store.is_symlink() or getattr(store, "is_junction", lambda: False)()
                or instances.is_symlink() or getattr(instances, "is_junction", lambda: False)()):
            return [], True
        if not instances.is_dir():
            return [], False
        with os.scandir(instances) as scan:
            entries = []
            for scanned, entry in enumerate(scan):
                if scanned >= MAX_USAGE_CANDIDATES:
                    partial = True
                    break
                if re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", entry.name):
                    if entry.is_symlink() or not entry.is_dir(follow_symlinks=False) or getattr(Path(entry.path), "is_junction", lambda: False)():
                        partial = True
                        continue
                    handoff = Path(entry.path) / "handoff.json"
                    if handoff.exists() or handoff.is_symlink():
                        if len(entries) >= MAX_USAGE_CANDIDATES:
                            partial = True
                            break
                        entries.append(entry)
        entries.sort(key=lambda entry: entry.name)
        if entries:
            offset = _USAGE_SCAN_OFFSET % len(entries)
            chosen = (entries + entries)[offset:offset + min(limit, len(entries))]
            _USAGE_SCAN_OFFSET = (offset + len(chosen)) % len(entries)
            partial = partial or len(entries) > limit
        else:
            chosen = []
        def inspect_entry(entry):
            unknown = {"instance_id": entry.name, "provider": None, "status": "unknown"}
            try:
                if entry.is_symlink() or not entry.is_dir(follow_symlinks=False) or getattr(Path(entry.path), "is_junction", lambda: False)():
                    return None, True
                handoff = Path(entry.path) / "handoff.json"
                if handoff.is_symlink() or not handoff.is_file() or handoff.stat().st_nlink != 1:
                    return None, True
                before = handoff.stat()
                fd = os.open(handoff, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
                with os.fdopen(fd, "rb") as f:
                    actual = os.fstat(f.fileno())
                    if actual.st_nlink != 1 or (actual.st_dev, actual.st_ino) != (before.st_dev, before.st_ino):
                        return None, True
                    raw = f.read(16385)
                if len(raw) > 16384:
                    return None, True
                record = json.loads(raw)
                if not isinstance(record, dict):
                    return None, True
                port, nonce = record.get("port"), record.get("nonce")
                provider = record.get("provider")
                if (record.get("instance_id") != entry.name or provider not in ("local", "openrouter", "cli")
                        or type(port) is not int or not 1 <= port <= 65535
                        or not isinstance(nonce, str) or not nonce.isascii() or not 1 <= len(nonce) <= 256
                        or any(ord(c) < 33 or ord(c) == 127 for c in nonce)):
                    return None, True
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=0.15)
                try:
                    connection.request("GET", "/api/metrics", headers={"x-local-route-token": nonce})
                    response = connection.getresponse()
                    raw_metrics = response.read(BYTES_CAP + 1)
                    metrics = json.loads(raw_metrics) if response.status == 200 and len(raw_metrics) <= BYTES_CAP else None
                finally:
                    connection.close()
                if not isinstance(metrics, dict) or metrics.get("instanceId") != entry.name:
                    return {**unknown, "provider": provider}, True
                config = metrics.get("configuration") if isinstance(metrics.get("configuration"), dict) else {}
                if config.get("provider") != provider:
                    return {**unknown, "provider": provider}, True
                def count(value):
                    return value if type(value) is int and 0 <= value <= 2**53 - 1 else None
                timing = metrics.get("routingTimingMs") if isinstance(metrics.get("routingTimingMs"), dict) else {}
                total = timing.get("total") if isinstance(timing.get("total"), dict) else {}
                p95 = total.get("p95")
                p95 = p95 if type(p95) in (int, float) and math.isfinite(p95) and 0 <= p95 <= 2**53 - 1 else None
                admission = metrics.get("localAdmission") if provider == "local" else metrics.get("cliActivity") if provider == "cli" else None
                recording = metrics.get("usageRecording") if isinstance(metrics.get("usageRecording"), dict) else {}
                process = metrics.get("process") if isinstance(metrics.get("process"), dict) else {}
                routes = metrics.get("routes") if isinstance(metrics.get("routes"), dict) else {}
                efficiency = metrics.get("efficiency") if isinstance(metrics.get("efficiency"), dict) else {}
                enabled = recording.get("enabled") if type(recording.get("enabled")) is bool else None
                return ({"instance_id": entry.name, "provider": provider, "status": "active",
                         "recording": {"enabled": enabled, "dropped": count(recording.get("dropped")),
                                       "errors": count(recording.get("errors")), "pending": count(recording.get("pending"))},
                         "started": _diagnostic_stamp(record.get("started")),
                         "requested_model": _diagnostic_model(config.get("requestedModel") if provider == "cli" else config.get("model"), [nonce])[0],
                         "reported_model": _diagnostic_model(config.get("model"), [nonce])[0] if provider == "cli" else None,
                         "requests": count(metrics.get("requests")), "failed": count(metrics.get("failed")),
                         **_plan_comparison(metrics),
                         **{key: (None if key in ("eligible_after_plan", "local_returns") and
                                  "instance_followups" not in efficiency else count(efficiency.get(key)))
                            for key in EFFICIENCY_FIELDS},
                         "route_external": count(routes.get("external")), "route_plan": count(routes.get("plan")),
                         "inflight": count(metrics.get("inflightRequests")), "rss_bytes": count(process.get("rssBytes")),
                          "admission_active": count((metrics.get("requestAdmission") or {}).get("active") if isinstance(metrics.get("requestAdmission"), dict) else None),
                          "admission_max": count((metrics.get("requestAdmission") or {}).get("max") if isinstance(metrics.get("requestAdmission"), dict) else None),
                          "admission_inflight_bytes": count((metrics.get("requestAdmission") or {}).get("inflightBytes") if isinstance(metrics.get("requestAdmission"), dict) else None),
                          "admission_max_bytes": count((metrics.get("requestAdmission") or {}).get("maxInflightBytes") if isinstance(metrics.get("requestAdmission"), dict) else None),
                          "admission_rejected_concurrency": count((metrics.get("requestAdmission") or {}).get("rejectedConcurrency") if isinstance(metrics.get("requestAdmission"), dict) else None),
                          "admission_rejected_bytes": count((metrics.get("requestAdmission") or {}).get("rejectedBytes") if isinstance(metrics.get("requestAdmission"), dict) else None),
                          "local_rejected": count((metrics.get("localAdmission") or {}).get("rejected") if provider == "local" and isinstance(metrics.get("localAdmission"), dict) else None),
                          "cli_rejected": count((metrics.get("cliActivity") or {}).get("rejected") if provider == "cli" and isinstance(metrics.get("cliActivity"), dict) else None),
                         "queued": count(admission.get("queued")) if isinstance(admission, dict) else None,
                         "p95_ms": p95}, False)
            except (OSError, ValueError, TypeError, http.client.HTTPException):
                return unknown, True

        if chosen:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(_USAGE_PROBE_WORKERS, len(chosen))) as pool:
                for row, incomplete in pool.map(inspect_entry, chosen):
                    partial = partial or incomplete
                    if row is not None:
                        result.append(row)
    except OSError:
        return result, True
    return result, partial


def _host_cpu_counters():
    """Return cumulative (idle, total) CPU ticks from OS APIs; no third-party dependency."""
    if os.name == "nt":
        import ctypes
        import ctypes.wintypes

        class FILETIME(ctypes.Structure):
            _fields_ = [("low", ctypes.wintypes.DWORD), ("high", ctypes.wintypes.DWORD)]

        idle, kernel, user = FILETIME(), FILETIME(), FILETIME()
        if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
            raise OSError("GetSystemTimes failed")
        def ticks(ft):
            return (int(ft.high) << 32) | int(ft.low)
        idle_ticks, kernel_ticks, user_ticks = ticks(idle), ticks(kernel), ticks(user)
        return idle_ticks, kernel_ticks + user_ticks
    if sys.platform.startswith("linux"):
        with open("/proc/stat", "r", encoding="ascii") as stream:
            fields = stream.readline().split()
        if not fields or fields[0] != "cpu" or len(fields) < 5:
            raise OSError("invalid /proc/stat CPU row")
        ticks = [int(value) for value in fields[1:]]
        # Linux guest/guest_nice are already included in user/nice; summing all fields
        # double-counts guest CPU and biases usage downward. Include only the base eight.
        ticks = ticks[:8]
        idle = ticks[3] + (ticks[4] if len(ticks) > 4 else 0)
        return idle, sum(ticks)
    return None


def _host_memory():
    """Return host total/available memory bytes where stdlib OS APIs expose them."""
    if os.name == "nt":
        import ctypes
        import ctypes.wintypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.wintypes.DWORD), ("dwMemoryLoad", ctypes.wintypes.DWORD),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        status = MEMORYSTATUSEX()
        status.dwLength = ctypes.sizeof(status)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            raise OSError("GlobalMemoryStatusEx failed")
        return int(status.ullTotalPhys), int(status.ullAvailPhys)
    if sys.platform.startswith("linux"):
        values = {}
        with open("/proc/meminfo", "r", encoding="ascii") as stream:
            for line in stream:
                key, _, rest = line.partition(":")
                if key in ("MemTotal", "MemAvailable"):
                    fields = rest.split()
                    if fields:
                        values[key] = int(fields[0]) * 1024
        total, available = values.get("MemTotal"), values.get("MemAvailable")
        if total is None or available is None:
            raise OSError("host memory counters unavailable")
        return total, available
    return None


def _sample_host_resources(now=None):
    """Sample host CPU/memory independently; one failed OS counter must not hide the other."""
    global _HOST_CPU_PREVIOUS, _HOST_METRICS
    stamp = datetime.now(timezone.utc) if now is None else now
    previous = _HOST_METRICS
    cpu, cpu_error = None, None
    try:
        counters = _host_cpu_counters()
        if counters is None:
            raise NotImplementedError("host CPU counters unsupported")
        if _HOST_CPU_PREVIOUS is not None:
            idle_delta = counters[0] - _HOST_CPU_PREVIOUS[0]
            total_delta = counters[1] - _HOST_CPU_PREVIOUS[1]
            if idle_delta >= 0 and total_delta > 0:
                cpu = round(max(0.0, min(100.0, 100.0 * (1 - idle_delta / total_delta))), 1)
        _HOST_CPU_PREVIOUS = counters
    except (OSError, ValueError, NotImplementedError, AttributeError):
        cpu_error = "host_cpu_unavailable"
    memory_values, memory_error = None, None
    try:
        memory_values = _host_memory()
        if memory_values is None:
            raise NotImplementedError("host memory counters unsupported")
    except (OSError, ValueError, NotImplementedError, AttributeError):
        memory_error = "host_memory_unavailable"
    total_memory, available_memory = memory_values if memory_values else (None, None)
    used_memory = max(0, total_memory - available_memory) if total_memory is not None and available_memory is not None else None
    memory_percent = round(100.0 * used_memory / total_memory, 1) if total_memory and used_memory is not None else None
    cpu_streak = (previous.get("cpu_high_streak", 0) + 1 if cpu is not None and cpu >= 90 else 0)
    memory_streak = (previous.get("memory_high_streak", 0) + 1 if memory_percent is not None and memory_percent >= 90 else 0)
    _HOST_METRICS = {"sampled_at": stamp.isoformat(timespec="seconds"), "cpu_percent": cpu,
                     "memory_total_bytes": total_memory, "memory_available_bytes": available_memory,
                     "memory_used_bytes": used_memory, "memory_percent": memory_percent,
                     "cpu_high_streak": cpu_streak, "memory_high_streak": memory_streak,
                     "source": "windows_api" if os.name == "nt" else "procfs" if sys.platform.startswith("linux") else None,
                     "cpu_error": cpu_error, "memory_error": memory_error,
                     "error": cpu_error or memory_error or ("cpu_warming_up" if cpu is None else None)}
    return dict(_HOST_METRICS)


def _plan_comparison(metrics):
    build = metrics.get("proxyBuild")
    build = build if isinstance(build, dict) else {}
    version, digest = build.get("version"), build.get("hash")
    blockers = metrics.get("planBlockers")
    allowed = {"unknown_beta", "native_advisor_declared", "unconverted_request", "mid_history_tool_change",
               "unresolved_tool_reference", "incomplete_tool_history", "cache_conflict", "plan_model", "token_count",
               "unsupported_beta", "unsupported_context_management", "unsupported_message_shape", "unsupported_output_config",
               "unsupported_request_field", "unsupported_thinking_config", "unsupported_tool_choice", "unsupported_tool_definition",
               "unsupported_content", "unsupported_content_field", "unsupported_content_block", "unsupported_tool_caller"}
    counts = None
    if isinstance(blockers, dict) and all(type(n) is int and 0 <= n <= 2**53-1 for n in blockers.values()):
        counts = {}
        for key, value in blockers.items():
            label = key if key in allowed else "other"
            counts[label] = counts.get(label, 0) + value
        if sum(counts.values()) > 2**53-1:
            counts = None
    details = metrics.get("planBlockerDetails")
    labels = {"declaration_conflict", "cache_boundary", "new_deferred_tool", "new_schema", "multiple_changes", "previous_use"}
    if isinstance(details, dict) and all(type(n) is int and n >= 0 for n in details.values()) and sum(details.values()) <= 2**53-1:
        buckets = {}
        for key, n in details.items():
            label = key if key in labels else "other"
            buckets[label] = buckets.get(label, 0) + n
        details = buckets
    else:
        details = None
    return {"proxy_version": version if isinstance(version, str) and re.fullmatch(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}", version) else None,
            "proxy_hash": digest if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{12}", digest) else None,
            "plan_blockers": counts, "plan_blocker_details": details}


EFFICIENCY_FIELDS = ("logical_messages", "upstream_calls", "repeat_calls", "measured_calls",
                     "observed_input", "observed_output", "cache_read", "cache_write", "repeat_tokens", "first_call_success", "eligible_after_plan", "first_local_returns", "local_returns", "instance_followups")


def _aggregate_live_metrics(sessions, sessions_partial=None):
    """Aggregate authenticated live instances; never present incomplete sums as totals."""
    active = [row for row in sessions if row.get("status") == "active"]
    metric_keys = ("requests", "failed", "inflight", "rss_bytes", "route_external", "route_plan",
                   "admission_active", "admission_max", "admission_inflight_bytes", "admission_max_bytes",
                   "admission_rejected_concurrency", "admission_rejected_bytes", "local_rejected", "cli_rejected", *EFFICIENCY_FIELDS)

    def checked_values(rows, key):
        return [row[key] for row in rows if type(row.get(key)) is int and 0 <= row[key] <= 2**53 - 1]

    def safe_sum(values, expected):
        if not expected or len(values) != expected:
            return None
        total = sum(values)
        return total if total <= 2**53 - 1 else None

    partial = bool(_USAGE_STATS.get("sessions_partial") if sessions_partial is None else sessions_partial) or any(row.get("status") != "active" for row in sessions)
    totals = {key: safe_sum(checked_values(active, key), len(active)) if not partial else None
              for key in metric_keys}
    coverage = {key: len(checked_values(active, key)) for key in metric_keys}
    by_provider = {}
    for provider in ROUTING_PROVIDERS:
        provider_rows = [row for row in active if row.get("provider") == provider]
        by_provider[provider] = {key: safe_sum(checked_values(provider_rows, key), len(provider_rows))
                                 if not partial else None for key in metric_keys}
    return {"active_instances": len(active), "observed_instances": len(sessions),
            "partial": partial, **totals,
            "metric_coverage": {key: {"reported": coverage[key], "active": len(active), "observed": len(sessions)}
                                for key in metric_keys},
            "by_provider": by_provider}


def _refresh_usage_stats(now=None, ledger=None):
    """One bounded background collector; page requests only read its cached results."""
    stamp = time.monotonic() if now is None else now
    if _USAGE_STATS["at"] and stamp - _USAGE_STATS["at"] < _USAGE_REFRESH_SECONDS:
        return
    _USAGE_STATS["at"] = stamp
    try:
        if ledger is None:
            from usage_ledger import UsageLedger
            ledger = UsageLedger(ROOT)
        collection = ledger.collect()
        reports = {period: ledger.report(period) for period in ("day", "week", "month")}
        _USAGE_STATS.update(reports=reports, collection=collection, error=None)
    except Exception:
        # A broken usage ledger must not stop host and session-resource collection.
        _USAGE_STATS["error"] = "collection_failed"
    try:
        sessions, partial = _usage_live_sessions(ROOT)
        _USAGE_STATS.update(sessions=sessions, sessions_partial=partial,
                            aggregate_sessions=_aggregate_live_metrics(sessions, sessions_partial=partial),
                            sessions_error=None)
    except Exception:
        _USAGE_STATS["sessions_partial"] = True
        _USAGE_STATS["sessions_error"] = "session_collection_failed"
        _USAGE_STATS["aggregate_sessions"] = {**_aggregate_live_metrics(_USAGE_STATS.get("sessions", [])),
                                               "partial": True}
    _USAGE_STATS["host_resources"] = _sample_host_resources()


def _refresh_loop(interval):
    while True:
        try:
            _SNAPSHOT["data"] = snapshot()
            _SNAPSHOT["at"] = time.monotonic()
            _SNAPSHOT["error"] = None
        except Exception as error:  # a broken snapshot must never freeze the page silently
            # Exception text can contain credentials, paths or provider response bodies.
            _SNAPSHOT["error"] = {"message": "Snapshot refresh failed",
                                  "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            if _SNAPSHOT.get("reported") != type(error).__name__:
                _SNAPSHOT["reported"] = type(error).__name__
                print("Snapshot refresh failed (" + type(error).__name__ + ")", file=sys.stderr)
        time.sleep(interval)


def _sweep_orphan_instances():
    """Remove instance directories whose whole session is long dead (audit D5).

    A dir is a removal candidate only when its newest handoff is older than 30 days and its
    recorded port no longer answers, so a live takeover surface is never touched.
    """
    from usage_ledger import UsageLedger
    ledger = UsageLedger(ROOT)
    base = ROOT / ".usage-stats" / "instances"
    if any(p.is_symlink() or getattr(p, "is_junction", lambda: False)() for p in (base.parent, base)):
        return
    cutoff = time.time() - 30 * 86400
    try:
        with os.scandir(base) as entries:
            directories = [Path(entry.path) for entry in entries
                           if not entry.is_symlink() and entry.is_dir(follow_symlinks=False)
                           and not getattr(Path(entry.path), "is_junction", lambda: False)()]
    except OSError:
        return
    for directory in directories:
        try:
            if directory.stat().st_mtime >= cutoff:
                continue
            handoff = directory / "handoff.json"
            record = json.loads(handoff.read_text(encoding="utf-8")) if not handoff.is_symlink() and handoff.is_file() else None
            port = record.get("port") if isinstance(record, dict) else None
            if isinstance(port, int) and _port_open(port):
                continue
            if isinstance(record, dict) and any(type(pid) is int and pid > 0 and _process_alive(pid)
                                                for pid in (record.get("launcher_pid"), record.get("proxy_pid"))):
                continue
            if ledger.source_ready_for_cleanup(directory, cutoff):
                shutil.rmtree(directory, ignore_errors=True)
        except (OSError, ValueError):
            continue




def _sweep_dead_handoffs():
    """Remove handoff.json files whose launcher is verifiably gone (usage data is kept).

    A launcher writes its handoff on start and clears it in a ``finally`` block, but a
    hard kill (or the takeover keeper outliving its client) can leave one behind. A stale
    handoff makes the session monitor show an ended session until the 30-day orphan sweep,
    so this removes the pointer as soon as the recorded launcher pid is provably dead —
    and only then: a pid that cannot be verified stays untouched rather than guessed.
    """
    base = ROOT / ".usage-stats" / "instances"
    handoffs = []
    try:
        # Scan without descending through symlink/junction subdirectories, so a
        # junction named like an instance can never lead the sweep into a foreign tree.
        with os.scandir(base) as scan:
            for entry in scan:
                if (entry.is_symlink() or not entry.is_dir(follow_symlinks=False)
                        or getattr(Path(entry.path), "is_junction", lambda: False)()):
                    continue
                candidate = Path(entry.path) / "handoff.json"
                if not candidate.is_symlink() and candidate.is_file():
                    handoffs.append(candidate)
    except OSError:
        return
    removed = 0
    for handoff in handoffs:
        try:
            record = json.loads(handoff.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        pid = record.get("launcher_pid") if isinstance(record, dict) else None
        if type(pid) is not int or pid <= 0:
            continue
        if _process_alive(pid):
            continue
        try:
            with routeConfig.Store(handoff)._cross_process_lock():
                if not handoff.is_symlink() and json.loads(handoff.read_text(encoding="utf-8")) == record:
                    handoff.unlink()
                    removed += 1
        except (OSError, ValueError):
            continue
    if removed:
        _record_auto_update(f"removed {removed} dead-session handoff files")


def _process_alive(pid):
    """True only when the pid names a live process; unverifiable means alive (fail closed)."""
    from localProcessTree import process_alive
    return process_alive(pid)


def _usage_refresh_loop():
    from usage_ledger import UsageLedger
    ledger = UsageLedger(ROOT)
    try:
        while True:
            _refresh_usage_stats(ledger=ledger)
            _sweep_dead_handoffs()
            _sweep_orphan_instances()
            time.sleep(_USAGE_REFRESH_SECONDS)
    finally:
        ledger.close_scan()


# The browser code lives in ``dashboard/`` as ordinary CSS, JavaScript and HTML.
# It used to be assembled here from roughly 1,700 lines of escaped Python literals, so a
# one-character UI fix arrived as a diff of backslash-n text that editors could not
# highlight and reviewers could not read. Loading the files keeps the served page
# byte-identical while making the UI reviewable.
_ASSET_ROOT = ROOT / "dashboard"


def _asset(name):
    return (_ASSET_ROOT / name).read_text(encoding="utf-8")


PAGE_CSS = _asset("page.css")
JS_SHARED = _asset("shared.js")
# The monitoring panel is shared with the launcher's other surfaces, so it stays a
# top-level file and is appended here instead of being copied into the asset.
JS_DASHBOARD = _asset("dashboard.js") + (ROOT / "monitoringPanel.js").read_text(encoding="utf-8")
JS_SETTINGS = _asset("settings.js")
JS_USAGE = _asset("usage.js")
JS_BLACKBOX = _asset("blackbox.js")
JS_CONNECTORS = _asset("connectors.js")
JS_SKILLS = _asset("skills.js")
JS_TRIGGERS = _asset("triggers.js")
JS_AUTOPILOT = _asset("autopilot.js")
JS_WEBHOOKS = _asset("webhooks.js")
DASHBOARD_BODY = _asset("dashboard.html")
SETTINGS_BODY = _asset("settings.html")
USAGE_BODY = _asset("usage.html")
BLACKBOX_BODY = _asset("blackbox.html")
CONNECTORS_BODY = _asset("connectors.html")
SKILLS_BODY = _asset("skills.html")
TRIGGERS_BODY = _asset("triggers.html")
AUTOPILOT_BODY = _asset("autopilot.html")
WEBHOOKS_BODY = _asset("webhooks.html")

_PAGE_TITLES = {"dashboard": "RouteYard 라우팅 콘솔", "settings": "RouteYard 서비스 설정",
                "blackbox": "RouteYard 블랙박스", "usage": "RouteYard 사용량",
                "connectors": "RouteYard MCP 커넥터", "skills": "RouteYard 스킬",
                "triggers": "RouteYard 트리거", "autopilot": "RouteYard 오토파일럿",
                "webhooks": "RouteYard 웹훅"}
_PAGE_NAV = (("dashboard", "/", "대시보드"), ("settings", "/settings", "설정"),
             ("usage", "/usage", "사용량"), ("blackbox", "/blackbox", "블랙박스"),
             ("connectors", "/connectors", "커넥터"), ("skills", "/skills", "스킬"), ("triggers", "/triggers", "트리거"),
             ("autopilot", "/autopilot", "오토파일럿"), ("webhooks", "/webhooks", "웹훅"))
_PAGE_BODIES = {"dashboard": DASHBOARD_BODY, "settings": SETTINGS_BODY, "usage": USAGE_BODY,
                "blackbox": BLACKBOX_BODY, "connectors": CONNECTORS_BODY, "skills": SKILLS_BODY,
                "triggers": TRIGGERS_BODY, "autopilot": AUTOPILOT_BODY, "webhooks": WEBHOOKS_BODY}
_PAGE_SCRIPTS = {"dashboard": JS_DASHBOARD, "settings": JS_SETTINGS, "usage": JS_USAGE,
                 "blackbox": JS_BLACKBOX, "connectors": JS_CONNECTORS, "skills": JS_SKILLS,
                 "triggers": JS_TRIGGERS, "autopilot": JS_AUTOPILOT, "webhooks": JS_WEBHOOKS}




















def _page(kind="dashboard"):
    dashboard = kind == "dashboard"
    title = _PAGE_TITLES[kind]
    nav = ''.join('<a class="nav-link{}" href="{}"{}>{}</a>'.format(
                      ' active' if kind == name else '', href,
                      ' aria-current="page"' if kind == name else '', label)
                  for name, href, label in _PAGE_NAV)
    # Present on every page: the badge answers "which build am I looking at".
    version_pill = ('<button class="pill pill-mute" id="version-pill" type="button"'
                    ' aria-label="버전 확인 중" title="버전 확인 중" onclick="checkVersionNow()">v…</button>')
    if dashboard:
        actions = ('<span class="pill signal-neutral" id="live-pill" role="status" aria-label="라우팅 상태: 확인 중">'
                   '<span class="signal-lamps" aria-hidden="true"><i class="signal-red-lamp"></i>'
                   '<i class="signal-warn-lamp"></i><i class="signal-green-lamp"></i></span>'
                   '<span id="live-text">확인 중</span></span>'
                   '<select id="session-picker" title="모니터링할 세션" aria-label="모니터링할 세션 선택"'
                   ' onchange="selectSession(this.value)" hidden></select>'
                   '<span class="pill signal-warn" id="attention-pill" role="status" hidden></span>'
                   '<button class="btn btn-sm btn-ghost" id="notify-toggle" type="button"'
                   ' onclick="toggleNotify()" aria-pressed="false" hidden>알림</button>'
                   '<button class="btn btn-sm" onclick="tick(true)">새로고침</button>'
                   '<a class="btn btn-sm btn-ghost" href="#help">도움말</a>')
    elif kind == "settings":
        actions = '<button class="btn btn-sm" onclick="loadConfig(true)">다시 불러오기</button>'
    elif kind == "connectors":
        actions = '<button class="btn btn-sm" onclick="loadConnectors(true)">다시 불러오기</button>'
    elif kind == "skills":
        actions = '<button class="btn btn-sm" onclick="loadSkills(true)">다시 불러오기</button>'
    elif kind == "triggers":
        actions = '<button class="btn btn-sm" onclick="loadTriggers(true)">다시 불러오기</button>'
    elif kind == "autopilot":
        actions = '<button class="btn btn-sm" onclick="loadAutopilot(true)">다시 불러오기</button>'
    elif kind == "webhooks":
        actions = '<button class="btn btn-sm" onclick="loadWebhooks(true)">다시 불러오기</button>'
    else:
        actions = ''
    body = _PAGE_BODIES[kind]
    script = JS_SHARED + _PAGE_SCRIPTS[kind]
    script += (ROOT / "browserPresence.js").read_text(encoding="utf-8")
    return ('<!doctype html>\n<html lang="ko"><head><meta charset="utf-8">'
            '<title>' + title + '</title>\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            '<style>' + PAGE_CSS + '</style></head><body>\n'
            '<header class="topbar"><div class="wrap topbar-in">\n'
            '  <div class="brand"><span class="logo"></span><div style="min-width:0">\n'
            '    <h1>' + title + '</h1><p id="stamp">불러오는 중…</p></div>' + version_pill + '</div>\n'
            '  <nav class="top-nav" aria-label="주 메뉴">' + nav + '</nav>\n'
            '  <div class="top-actions">' + actions + '</div>\n'
            '</div></header>\n'
            '<main class="wrap">' + body + '</main>\n'
            '<div class="toasts" id="toasts"></div>\n'
            '<script>' + script + '</script></body></html>')

























PAGE = _page("dashboard")
SETTINGS_PAGE = _page("settings")
BLACKBOX_PAGE = _page("blackbox")
USAGE_PAGE = _page("usage")
CONNECTORS_PAGE = _page("connectors")
SKILLS_PAGE = _page("skills")
TRIGGERS_PAGE = _page("triggers")
AUTOPILOT_PAGE = _page("autopilot")
WEBHOOKS_PAGE = _page("webhooks")





_BROWSER_TABS = {}
_BROWSER_ACKS = {}
_BROWSER_PRESENCE_LOCK = threading.Lock()
# Heartbeats arrive in the same monotonic tick on Windows, so two tabs can share one
# timestamp. Ordering by timestamp alone then depends on dict insertion order and a command
# lands on the older tab; the sequence makes "most recent" exact.
_BROWSER_SEQUENCE = 0
BROWSER_COMMAND_TIMEOUT_SECONDS = 3.0

def browser_command(payload):
    global _BROWSER_SEQUENCE
    now = time.monotonic()
    with _BROWSER_PRESENCE_LOCK:
        for request_id, at in list(_BROWSER_ACKS.items()):
            if now - at > 30:
                del _BROWSER_ACKS[request_id]
        for key, value in list(_BROWSER_TABS.items()):
            if now - value["at"] > 120:
                del _BROWSER_TABS[key]
            elif value.get("command") and now >= value.get("command_deadline", 0):
                value["command"] = None
        if payload.get("action") in ("result", "cancel"):
            request_id = payload.get("request_id")
            if not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{24}", request_id):
                return {"error": "invalid_browser_request"}
            if request_id in _BROWSER_ACKS:
                return {"acknowledged": True, "pending": False}
            for state in _BROWSER_TABS.values():
                if state.get("command") and state["command"]["id"] == request_id:
                    if payload["action"] == "cancel":
                        state["command"] = None
                        break
                    return {"acknowledged": False, "pending": True}
            return {"acknowledged": False, "pending": False}
        if payload.get("action") == "open":
            tabs = list(_BROWSER_TABS.values())
            if not tabs:
                return {"present": False}
            chosen = max(tabs, key=lambda item: (payload.get("setup") is True and item.get("page") == "/settings", item.get("focused", False), item["visible"], item.get("seen", 0)))
            chosen["command"] = {"id": secrets.token_hex(12), "page": "settings" if payload.get("setup") else "refresh"}
            chosen["command_deadline"] = now + BROWSER_COMMAND_TIMEOUT_SECONDS
            return {"present": True, "request_id": chosen["command"]["id"]}
        tab = payload.get("tab")
        if payload.get("action") == "close" and isinstance(tab, str):
            _BROWSER_TABS.pop(tab, None)
            return {"closed": True}
        if payload.get("action") != "heartbeat" or not isinstance(tab, str) or not re.fullmatch(r"[A-Za-z0-9-]{8,80}", tab):
            return {"error": "invalid_browser_request"}
        if tab not in _BROWSER_TABS and len(_BROWSER_TABS) >= 64:
            return {"error": "too_many_tabs"}
        state = _BROWSER_TABS.setdefault(tab, {"command": None})
        _BROWSER_SEQUENCE += 1
        state.update(at=now, seen=_BROWSER_SEQUENCE, visible=payload.get("visible") is True, focused=payload.get("focused") is True,
                     page=payload.get("page") if payload.get("page") in {"/", "/settings", "/usage", "/blackbox", "/connectors", "/skills", "/triggers", "/autopilot", "/webhooks"} else None)
        if state["command"] and state["command"]["id"] == payload.get("ack"):
            _BROWSER_ACKS[state["command"]["id"]] = now
            while len(_BROWSER_ACKS) > 128:
                del _BROWSER_ACKS[next(iter(_BROWSER_ACKS))]
            state["command"] = None
        ack = payload.get("ack")
        return {"command": state["command"], "acknowledged": isinstance(ack, str) and ack in _BROWSER_ACKS}


# Connector edits are cheap; a probe starts a third-party process, so the two budgets are
# separate: a page that reloads its list must not be able to spawn children in a loop.
MCP_PROBE_LIMIT = 6
# A budget starts empty but with its window fields present: `_rate_ok` reads ``window`` on
# the very first call, and an empty dict raised there, inside the request handler, where a
# browser sees a dropped connection instead of a code.
_MCP_PROBE_RATE = {"window": -1, "counts": {}}


def mcp_view(document, target):
    """The page payload: definitions without environment values or argument text."""
    return {"servers": mcpRegistry.snapshot(document["servers"]), "manifest": target.name,
            "example": mcpRegistry.EXAMPLE_NAME, "apply_to_sessions": document["apply_to_sessions"]}


def mcp_action(payload, *, path=None):
    """One authenticated connector action; never raises for a connector problem.

    The page posts everything here, so a broken manifest, a missing executable and a
    server that speaks no MCP all come back as a code the UI can show.
    """
    if not isinstance(payload, dict):
        return {"error": "invalid_payload"}
    action = payload.get("action")
    if action not in ("list", "add", "update", "remove", "toggle", "probe", "call", "session"):
        return {"error": "unknown_action"}
    target = mcpRegistry.manifest_path(path)
    try:
        if action == "list":
            return {"ok": True, **mcp_view(mcpRegistry.load_document(target), target)}
        if action == "probe":
            server = mcpRegistry.find_server(mcpRegistry.load_servers(target), payload.get("name"))
            result = mcpRegistry.probe_cached(server, refresh=payload.get("refresh") is True)
            return {"ok": result.get("ok") is True, "probe": result}
        if action == "call":
            server = mcpRegistry.find_server(mcpRegistry.load_servers(target), payload.get("name"))
            if not server["enabled"]:
                # A disabled connector stays disabled: probing it is fine, acting on it is not.
                return {"ok": False, "error": "server_disabled"}
            arguments = payload.get("arguments", {})
            with mcpRegistry.Client(server) as client:
                client.initialize()
                result = client.call_tool(payload.get("tool"), arguments)
            return {"ok": True, "call": result}
        with mcpRegistry.exclusive(target):
            document = mcpRegistry.load_document(target)
            if action == "add":
                document["servers"] = mcpRegistry.add_server(document["servers"], payload.get("entry"))
            elif action == "update":
                document["servers"] = mcpRegistry.update_server(document["servers"], payload.get("name"),
                                                                payload.get("entry"))
            elif action == "remove":
                document["servers"] = mcpRegistry.remove_server(document["servers"], payload.get("name"))
            elif action == "toggle":
                document["servers"] = mcpRegistry.set_enabled(document["servers"], payload.get("name"),
                                                              payload.get("enabled"))
            else:
                enabled = payload.get("enabled")
                if not isinstance(enabled, bool):
                    raise mcpRegistry.ManifestError("manifest_invalid", "apply_to_sessions")
                document["apply_to_sessions"] = enabled
            mcpRegistry.save_document(document, target)
        return {"ok": True, **mcp_view(document, target)}
    except mcpRegistry.ManifestError as error:
        return {"ok": False, "error": error.code, "detail": error.detail}
    except mcpRegistry.McpError as error:
        return {"ok": False, "error": error.code, "detail": error.detail}
    except (OSError, ValueError):
        return {"ok": False, "error": "mcp_failed"}


def skill_action(payload, *, path=None, roots=None, usage_root=None):
    """One authenticated skill action; a broken skill comes back as a code, not an exception.

    The body viewer takes a *name*, never a path: the file that is read is the one
    discovery found, so a request cannot turn this into an arbitrary file read.
    """
    if not isinstance(payload, dict):
        return {"error": "invalid_payload"}
    action = payload.get("action")
    if action not in ("list", "body", "pin", "unpin", "session", "usage"):
        return {"error": "unknown_action"}
    target = skillRegistry.manifest_path(path)
    try:
        document = skillRegistry.load_document(target)
        installed = skillRegistry.discover(roots)
        if action == "list":
            return skillRegistry.view(target, skills=installed)
        if action == "usage":
            # Evidence is a separate read because it scans the proxy's instance folders: a
            # page render must not pay for it, and a test can inject its own root.
            names = [skill["name"] for skill in installed if not skill.get("error")]
            return skillUsage.summary(root=usage_root, known=names)
        if action == "body":
            skill = skillRegistry.find_skill(installed, payload.get("name"))
            if skill is None:
                return {"ok": False, "error": "skill_not_found"}
            if skill.get("error"):
                return {"ok": False, "error": skill["error"], "detail": skill.get("detail")}
            body = skillRegistry.read_body(skill)
            return {"ok": True, "name": skill["name"], "body": body,
                    "path": skill["path"], "tokens": skill["tokens"],
                    "injection": skillRegistry.audit_text(body)}
        with skillRegistry.exclusive(target):
            document = skillRegistry.load_document(target)
            if action == "session":
                enabled = payload.get("enabled")
                if not isinstance(enabled, bool):
                    raise skillRegistry.SkillError("manifest_invalid", "apply_to_sessions")
                document = skillRegistry.set_apply_to_sessions(document, enabled)
            else:
                document = skillRegistry.set_pinned(document, payload.get("name"),
                                                    action == "pin")
            skillRegistry.save_document(document, target)
        return {**skillRegistry.view(target, skills=installed), "pinned": document["pinned"],
                "apply_to_sessions": document["apply_to_sessions"]}
    except skillRegistry.SkillError as error:
        return {"ok": False, "error": error.code, "detail": error.detail}
    except (OSError, ValueError):
        return {"ok": False, "error": "skills_failed"}


TRIGGER_TICK_LIMIT = 6
_TRIGGER_TICK_RATE = {"window": -1, "counts": {}}


def trigger_view(path=None, *, ledger_path=None, inbox=None, now=None):
    # The watchdog state rides along: a schedule that never ticks looks identical to one
    # whose slots are simply not due yet, and only this counter tells them apart.
    return {**scheduler.status(now, path=path, ledger_path=ledger_path, inbox=inbox),
            "watchdog": watchdog.status(now=now)}


def trigger_action(payload, *, path=None, ledger_path=None, inbox=None, now=None):
    """One authenticated trigger action; the scheduler's problems come back as codes.

    A tick is the only action that writes a run row and a queue entry, so it is the only one
    behind its own budget: a page that reloads must not be able to fill the queue. ``now``
    exists so a test can pin the clock instead of patching the schedule arithmetic.
    """
    if not isinstance(payload, dict):
        return {"error": "invalid_payload"}
    action = payload.get("action")
    if action not in ("list", "tick", "add", "update", "remove", "toggle"):
        return {"error": "unknown_action"}
    target = triggerRegistry.manifest_path(path)
    try:
        if action == "list":
            return trigger_view(target, ledger_path=ledger_path, inbox=inbox, now=now)
        if action == "tick":
            result = scheduler.tick(now, path=target, ledger_path=ledger_path, inbox=inbox)
            return {**trigger_view(target, ledger_path=ledger_path, inbox=inbox),
                    "tick": result}
        with triggerRegistry.exclusive(target):
            document = triggerRegistry.load_document(target)
            if action == "add":
                document["triggers"] = triggerRegistry.add_trigger(document["triggers"],
                                                                   payload.get("entry"))
            elif action == "update":
                document["triggers"] = triggerRegistry.update_trigger(
                    document["triggers"], payload.get("name"), payload.get("entry"))
            elif action == "remove":
                document["triggers"] = triggerRegistry.remove_trigger(document["triggers"],
                                                                      payload.get("name"))
            else:
                document["triggers"] = triggerRegistry.set_enabled(
                    document["triggers"], payload.get("name"), payload.get("enabled"))
            triggerRegistry.save_document(document, target)
        return trigger_view(target, ledger_path=ledger_path, inbox=inbox, now=now)
    except triggerRegistry.TriggerError as error:
        return {"ok": False, "error": error.code, "detail": error.detail}
    except scheduler.SchedulerError as error:
        return {"ok": False, "error": error.code, "detail": error.detail}
    except runLedger.LedgerError as error:
        return {"ok": False, "error": error.code, "detail": error.detail}
    except OSError:
        return {"ok": False, "error": "scheduler_failed"}


# A run starts a paid CLI, so it gets a much tighter budget than the generic POST limit.
# Only accepted runs spend it: a refusal is refunded below, because nothing ran.
AUTOPILOT_RUN_LIMIT = 3
_AUTOPILOT_RUN_RATE = {"window": -1, "counts": {}}
# Paid runs in flight in this process. The source-change restart waits for it to reach zero:
# exiting mid-run would orphan the child and leave a run row nothing ever closes.
_AUTOPILOT_INFLIGHT = {"count": 0}
_AUTOPILOT_INFLIGHT_LOCK = threading.Lock()


@contextlib.contextmanager
def _autopilot_in_flight():
    with _AUTOPILOT_INFLIGHT_LOCK:
        _AUTOPILOT_INFLIGHT["count"] += 1
    try:
        yield
    finally:
        with _AUTOPILOT_INFLIGHT_LOCK:
            _AUTOPILOT_INFLIGHT["count"] -= 1


def _autopilot_busy():
    with _AUTOPILOT_INFLIGHT_LOCK:
        return _AUTOPILOT_INFLIGHT["count"] > 0
# A queued prompt can carry private text, so the page only ever receives this preview.
AUTOPILOT_PROMPT_PREVIEW = 160


def _autopilot_inbox(inbox):
    """The queue file: the caller's path, or the one ``scheduler`` writes by default."""
    return Path(inbox) if inbox is not None else scheduler.inbox_path()


def _autopilot_queue(entries):
    """Queued tasks reduced to what a page may draw: the prompt is truncated, not shipped."""
    rows = []
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        # An id that cannot be used by ``run_task`` is not a queued task, and it must never
        # reach the page, which writes ids into inline handlers.
        if not (isinstance(entry["id"], str) and autopilot.TASK_ID_PATTERN.match(entry["id"])):
            continue
        prompt = entry.get("prompt")
        prompt = " ".join(prompt.split()) if isinstance(prompt, str) else ""
        truncated = len(prompt) > AUTOPILOT_PROMPT_PREVIEW
        preview = prompt[:AUTOPILOT_PROMPT_PREVIEW - 1].rstrip() + "…" if truncated else prompt
        rows.append({"id": entry.get("id"), "trigger": entry.get("trigger"),
                     "title": entry.get("title") or entry.get("trigger"),
                     "slot": entry.get("slot"), "created_at": entry.get("created_at"),
                     "delivered_at": entry.get("delivered_at"), "prompt": preview,
                     "prompt_chars": len(prompt), "prompt_truncated": truncated})
    return rows


def _autopilot_default_policy():
    """The document a page sees before the first save: every limit at its safest value."""
    return autopilot.normalize_policy({"version": autopilot.POLICY_VERSION})


def autopilot_view(*, path=None, ledger_path=None, inbox=None, approval_path=None, now=None):
    """One JSON-safe snapshot: status, the queue, the policy and the pending approvals.

    Only the policy document crosses the boundary. The environment is represented by the
    boolean ``armed`` that ``autopilot.status`` already computes, never by a value.
    """
    policy = autopilot.load_policy(path)
    view = autopilot.status(policy=policy, ledger_path=ledger_path,
                            approval_path=approval_path, now=now)
    entries = scheduler.pending(path=_autopilot_inbox(inbox))
    approvals = autopilot.pending_approvals(approval_path, now)
    return {**view,
            "policy": policy if policy is not None else _autopilot_default_policy(),
            "queue": _autopilot_queue(entries),
            # ``status`` counts the approvals; the page draws the records themselves.
            "pending_approvals": approvals,
            "pending_approval_count": len(approvals)}


def autopilot_action(payload, *, path=None, ledger_path=None, inbox=None, approval_path=None,
                     now=None, runner=None):
    """One authenticated autopilot action; expected faults come back as codes.

    ``runner`` is an internal seam for tests. It is deliberately not read from the payload:
    a browser body that could name a runner would be able to start an arbitrary program.
    """
    if not isinstance(payload, dict):
        return {"ok": False, "error": "invalid_payload"}
    action = payload.get("action")
    if action not in ("list", "plan", "run", "approve", "revoke", "policy"):
        return {"ok": False, "error": "unknown_action"}
    target_inbox = _autopilot_inbox(inbox)
    try:
        if action == "list":
            return autopilot_view(path=path, ledger_path=ledger_path, inbox=target_inbox,
                                  approval_path=approval_path, now=now)
        if action == "plan":
            tasks = scheduler.pending(path=target_inbox)
            planned = autopilot.plan(tasks, policy=autopilot.load_policy(path),
                                     ledger_path=ledger_path, approval_path=approval_path,
                                     now=now)
            return {**planned, "queue": _autopilot_queue(tasks)}
        if action == "run":
            task_id = payload.get("task_id")
            if not isinstance(task_id, str) or not task_id:
                return {"ok": False, "error": "invalid_payload", "detail": "task_id"}
            tasks = scheduler.pending(path=target_inbox)
            task = next((entry for entry in tasks if entry.get("id") == task_id), None)
            if task is None:
                return {"ok": False, "error": "task_not_found", "detail": task_id}
            result = autopilot.run_task(task, policy=autopilot.load_policy(path),
                                        ledger_path=ledger_path, inbox=target_inbox,
                                        approval_path=approval_path, runner=runner, now=now)
            # The page needs the queue and approvals after a run: both were consumed.
            approvals = autopilot.pending_approvals(approval_path, now)
            return {**result,
                    "queue": _autopilot_queue(scheduler.pending(path=target_inbox)),
                    "pending_approvals": approvals,
                    "pending_approval_count": len(approvals)}
        if action == "approve":
            if not isinstance(payload.get("task_id"), str):
                return {"ok": False, "error": "invalid_payload", "detail": "task_id"}
            approval = autopilot.approve(
                payload["task_id"], by=payload.get("by"), path=approval_path, now=now,
                minutes=payload.get("minutes", autopilot.DEFAULT_APPROVAL_MINUTES))
            return {**autopilot_view(path=path, ledger_path=ledger_path, inbox=target_inbox,
                                     approval_path=approval_path, now=now),
                    "approval": approval}
        if action == "revoke":
            if not isinstance(payload.get("task_id"), str):
                return {"ok": False, "error": "invalid_payload", "detail": "task_id"}
            revoked = autopilot.revoke(payload["task_id"], path=approval_path)
            return {**autopilot_view(path=path, ledger_path=ledger_path, inbox=target_inbox,
                                     approval_path=approval_path, now=now),
                    "revoked": revoked}
        # A policy edit is a read-modify-write under the file lock: sending one field must
        # not silently reset the limits that were not sent.
        raw = payload.get("policy")
        if raw is None:
            raw = {key: payload[key] for key in autopilot.POLICY_KEYS if key in payload}
        if not isinstance(raw, dict):
            return {"ok": False, "error": "invalid_payload", "detail": "policy"}
        with autopilot.exclusive(path):
            current = autopilot.load_policy(path)
            merged = {**(current if current is not None else _autopilot_default_policy()), **raw}
            autopilot.save_policy(merged, path)
        return autopilot_view(path=path, ledger_path=ledger_path, inbox=target_inbox,
                              approval_path=approval_path, now=now)
    except autopilot.AutopilotError as error:
        return {"ok": False, "error": error.code, "detail": error.detail}
    except scheduler.SchedulerError as error:
        return {"ok": False, "error": error.code, "detail": error.detail}
    except runLedger.LedgerError as error:
        return {"ok": False, "error": error.code, "detail": error.detail}
    except OSError:
        return {"ok": False, "error": "autopilot_failed"}


# A webhook sender is a script, not a browser, and the receiver only listens on loopback:
# the per-client budget here stops a runaway sender before it reaches the per-hook window.
WEBHOOK_REQUEST_LIMIT = 60
_WEBHOOK_REQUEST_RATE = {"window": -1, "counts": {}}
# Refusal to HTTP status. A sender has to be able to tell "wrong secret" from "slow down",
# and none of these bodies echoes the hook id, the secret or the payload.
#
# An unauthenticated caller must not learn which hook ids exist, so every refusal that is
# decided *about the hook or its signature* (unknown id, stopped hook, bad or stale or
# replayed or malformed signature) is one and the same reply: 401 webhook_unauthorized.
# The detailed code stays in the registry's counters for the dashboard. 429 is only ever
# produced after a valid signature, and a disabled receiver (404) is not hook-specific.
_WEBHOOK_PUBLIC_UNAUTHORIZED = frozenset({
    "webhook_unauthorized", "webhook_stale", "webhook_invalid", "webhook_replayed",
    "webhook_hook_disabled", "webhook_unknown_hook"})
_WEBHOOK_STATUS = {"accepted": 202, "webhook_unauthorized": 401, "webhook_stale": 401,
                   "webhook_invalid": 401, "webhook_replayed": 401,
                   "webhook_too_large": 413,
                   "webhook_rate_limited": 429, "webhook_disabled": 404,
                   "webhook_hook_disabled": 401, "webhook_unknown_hook": 401,
                   "manifest_missing": 404, "manifest_invalid": 503,
                   "manifest_too_large": 503, "storage_unavailable": 503}


def webhook_public_code(code):
    """The code an HTTP caller sees: hook- and signature-level refusals are indistinguishable."""
    return "webhook_unauthorized" if code in _WEBHOOK_PUBLIC_UNAUTHORIZED else code


def webhook_view(*, path=None, now=None):
    """The redacted status snapshot: counters and last use, never a secret."""
    return webhookRegistry.status(path=path, now=now)


def webhook_action(payload, *, path=None, now=None):
    """One authenticated webhook administration action; faults come back as codes."""
    if not isinstance(payload, dict):
        return {"ok": False, "error": "invalid_payload"}
    action = payload.get("action")
    if action not in ("list", "add", "update", "remove", "enable"):
        return {"ok": False, "error": "unknown_action"}
    try:
        if action == "list":
            return webhook_view(path=path, now=now)
        if action == "add":
            webhookRegistry.add_hook(payload.get("entry"), path=path, now=now)
        elif action == "update":
            webhookRegistry.update_hook(payload.get("id"), payload.get("entry"), path=path)
        elif action == "remove":
            webhookRegistry.remove_hook(payload.get("id"), path=path)
        else:
            webhookRegistry.set_enabled(payload.get("enabled"), path=path)
        return webhook_view(path=path, now=now)
    except webhookRegistry.WebhookError as error:
        return {"ok": False, "error": error.code, "detail": error.detail}
    except OSError:
        return {"ok": False, "error": "storage_unavailable"}


def receive_webhook(hook_id, body, headers, *, path=None, inbox=None, now=None):
    """The unauthenticated-by-token endpoint's whole decision, in one testable call.

    Only the sender's HMAC proves who is calling, so the endpoint never reads the dashboard
    token and the reply says nothing about which hook ids exist beyond the code.
    """
    return webhookRegistry.accept(hook_id, body, headers, path=path, inbox=inbox, now=now)


class Handler(BaseHTTPRequestHandler):
    # A local client that opens a socket and trickles headers must not hold a thread forever.
    timeout = 15

    # A rejection that never reads the request body leaves those bytes in the receive queue,
    # and Windows resets a socket that is closed with data still queued: the reset can reach
    # the client before it reads the reply, which is how a 403 turned into a lost connection.
    # Every reply therefore drains what the handler did not consume.
    _body_consumed = False
    _drain_chunk = 8192

    def _drain_request_body(self):
        if self._body_consumed:
            return
        self._body_consumed = True
        try:
            length = int(self.headers.get("content-length") or 0)
        except (TypeError, ValueError):
            return
        if length <= 0:
            return
        # A body over the cap is refused unread; reading it in full would be the denial of
        # service it was rejected for, so only the bytes already owed are taken back.
        remaining = min(length, BYTES_CAP)
        try:
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, self._drain_chunk))
                if not chunk:
                    break
                remaining -= len(chunk)
        except (OSError, ValueError):
            # A client that vanished mid-body has no reply left to protect.
            self.close_connection = True

    def _send(self, status, content_type, payload, headers=None):
        self._drain_request_body()
        body = payload.encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", content_type)
        # The page is ~40KB of inline CSS/JS; gzip turns that into a few KB on every load.
        if len(body) > 1024 and "gzip" in (self.headers.get("accept-encoding") or "").lower():
            compressed = gzip.compress(body, 6)
            if len(compressed) < len(body):
                body = compressed
                self.send_header("content-encoding", "gzip")
        self.send_header("content-length", str(len(body)))
        self.send_header("vary", "accept-encoding")
        self.send_header("cache-control", "no-store")
        self.send_header("x-content-type-options", "nosniff")
        self.send_header("referrer-policy", "no-referrer")
        self.send_header("x-frame-options", "DENY")
        # The pages are fully inline (no external CSS/JS/img), so a strict default-src
        # costs nothing and caps the blast radius of any future injection sink.
        self.send_header("content-security-policy",
                         "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                         "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'self'")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        try:
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            # A disconnected client cannot receive a fallback error response.
            self.close_connection = True

    def do_GET(self):
        if not _host_allowed(self.headers.get("host")):
            return self._send(403, "application/json; charset=utf-8", json.dumps({"error": "host_rejected"}))
        path = self.path.split("?")[0]
        if path in ("/", "/index.html", "/dashboard"):
            self._send(200, "text/html; charset=utf-8", PAGE)
        elif path == "/settings":
            self._send(200, "text/html; charset=utf-8", SETTINGS_PAGE)
        elif path == "/blackbox":
            self._send(200, "text/html; charset=utf-8", BLACKBOX_PAGE)
        elif path == "/usage":
            self._send(200, "text/html; charset=utf-8", USAGE_PAGE)
        elif path == "/connectors":
            self._send(200, "text/html; charset=utf-8", CONNECTORS_PAGE)
        elif path == "/skills":
            self._send(200, "text/html; charset=utf-8", SKILLS_PAGE)
        elif path == "/triggers":
            self._send(200, "text/html; charset=utf-8", TRIGGERS_PAGE)
        elif path == "/autopilot":
            self._send(200, "text/html; charset=utf-8", AUTOPILOT_PAGE)
        elif path == "/webhooks":
            self._send(200, "text/html; charset=utf-8", WEBHOOKS_PAGE)
        elif path == "/api/config-history":
            if not self._authorized():
                return self._send(403, "application/json; charset=utf-8", json.dumps({"error": "token_required"}))
            try:
                result = _store().history(TOKEN)
            except (OSError, routeConfig.ConfigError):
                return self._send(500, "application/json; charset=utf-8", json.dumps({"error": "history_unavailable"}))
            return self._send(200, "application/json; charset=utf-8", json.dumps(result, ensure_ascii=False))
        elif path == "/api/config":
            if not self._authorized():
                # Settings (even masked) belong to the session, exactly like /api/cli.
                return self._send(403, "application/json; charset=utf-8",
                                  json.dumps({"error": "token_required"}))
            try:
                # The settings page needs both services' state and which one a live session
                # uses; the handoff token itself is never exposed.
                payload = {**config_snapshot(), "providers": provider_states(),
                           "active_session": active_session()}
                self._send(200, "application/json; charset=utf-8",
                           json.dumps(payload, ensure_ascii=False))
            except Exception:
                self._send(500, "application/json; charset=utf-8", json.dumps({"error": "config_failed"}))
        elif path == "/api/models":
            if not self._authorized():
                return self._send(403, "application/json; charset=utf-8",
                                  json.dumps({"error": "token_required"}))
            query = parse_qs(urlsplit(self.path).query)
            provider = (query.get("provider") or ["openrouter"])[0]
            refresh = (query.get("refresh") or ["0"])[0] in ("1", "true", "yes")
            if provider not in CONFIG_FILES:
                return self._send(400, "application/json; charset=utf-8",
                                  json.dumps({"error": "unknown_provider"}))
            # A refresh bypasses the catalog cache and fetches upstream; keep that from becoming
            # an unthrottled, token-gated way to burn bandwidth and threads.
            if refresh and not _rate_ok(self.client_address[0], limit=6, state=_MODEL_RATE):
                return self._send(429, "application/json; charset=utf-8",
                                  json.dumps({"error": "rate_limited", "limit_per_minute": 6}))
            try:
                kind = (query.get("kind") or [None])[0] if provider == "cli" else None
                catalog = model_catalog(provider, refresh=refresh, kind=kind) if provider == "cli" else model_catalog(provider, refresh=refresh)
            except Exception:
                return self._send(500, "application/json; charset=utf-8",
                                  json.dumps({"error": "models_failed"}))
            return self._send(200, "application/json; charset=utf-8",
                              json.dumps(catalog, ensure_ascii=False))
        elif path == "/api/provider-endpoints":
            if not self._authorized():
                return self._send(403, "application/json; charset=utf-8",
                                  json.dumps({"error": "token_required"}))
            if not _rate_ok(self.client_address[0], limit=6, state=_MODEL_RATE):
                return self._send(429, "application/json; charset=utf-8",
                                  json.dumps({"error": "rate_limited", "limit_per_minute": 6}))
            model = (parse_qs(urlsplit(self.path).query).get("model") or [""])[0]
            try:
                catalog = provider_endpoint_catalog(model)
            except Exception:
                return self._send(500, "application/json; charset=utf-8",
                                  json.dumps({"error": "provider_endpoints_failed"}))
            return self._send(200, "application/json; charset=utf-8",
                              json.dumps(catalog, ensure_ascii=False))
        elif path == "/api/cli":
            # Install locations are local information, so this needs the session token like /api/models.
            if not self._authorized():
                return self._send(403, "application/json; charset=utf-8", json.dumps({"error": "token_required"}))
            try:
                kinds = _cli_detection()
            except ImportError:
                return self._send(200, "application/json; charset=utf-8", json.dumps({"kinds": [], "error": "cli_module_missing"}))
            except Exception:
                return self._send(500, "application/json; charset=utf-8", json.dumps({"error": "cli_detect_failed"}))
            return self._send(200, "application/json; charset=utf-8", json.dumps({"kinds": kinds}, ensure_ascii=False))
        elif path == "/api/usage-stats":
            if not self._authorized():
                return self._send(403, "application/json; charset=utf-8", json.dumps({"error": "token_required"}))
            query = parse_qs(urlsplit(self.path).query)
            period = (query.get("period") or ["day"])[0]
            if period not in ("day", "week", "month"):
                return self._send(400, "application/json; charset=utf-8", json.dumps({"error": "invalid_period"}))
            report = _USAGE_STATS.get("reports", {}).get(period)
            payload = {"status": "ready" if report is not None else "building", "report": report,
                       "sessions": _USAGE_STATS.get("sessions", []), "sessions_partial": _USAGE_STATS.get("sessions_partial", False),
                        "aggregate_sessions": _USAGE_STATS.get("aggregate_sessions"), "host_resources": _USAGE_STATS.get("host_resources", _HOST_METRICS),
                       "collection": _USAGE_STATS.get("collection"), "error": _USAGE_STATS.get("error")}
            return self._send(200, "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False))
        elif path == "/api/blackbox":
            if not self._authorized():
                return self._send(403, "application/json; charset=utf-8", json.dumps({"error": "token_required"}))
            try:
                import blackbox
                status = blackbox.Blackbox(root=ROOT).status()
            except (OSError, ValueError):
                return self._send(500, "application/json; charset=utf-8", json.dumps({"error": "blackbox_unavailable"}))
            return self._send(200, "application/json; charset=utf-8", json.dumps(status, ensure_ascii=False))
        elif path == "/api/mcp":
            # The manifest names local executables and may carry forwarded secrets, so the
            # list is session data exactly like /api/config.
            if not self._authorized():
                return self._send(403, "application/json; charset=utf-8", json.dumps({"error": "token_required"}))
            return self._send(200, "application/json; charset=utf-8",
                              json.dumps(mcp_action({"action": "list"}), ensure_ascii=False))
        elif path == "/api/triggers":
            # Schedules and run history are machine state, so the list is gated too.
            if not self._authorized():
                return self._send(403, "application/json; charset=utf-8", json.dumps({"error": "token_required"}))
            return self._send(200, "application/json; charset=utf-8",
                              json.dumps(trigger_action({"action": "list"}), ensure_ascii=False))
        elif path == "/api/autopilot":
            # The queue carries task previews and the policy names local limits, so the
            # snapshot is session data exactly like the trigger list.
            if not self._authorized():
                return self._send(403, "application/json; charset=utf-8", json.dumps({"error": "token_required"}))
            return self._send(200, "application/json; charset=utf-8",
                              json.dumps(autopilot_action({"action": "list"}), ensure_ascii=False))
        elif path == "/api/skills":
            # Skill descriptions and local paths are machine state, so the list is gated too.
            if not self._authorized():
                return self._send(403, "application/json; charset=utf-8", json.dumps({"error": "token_required"}))
            return self._send(200, "application/json; charset=utf-8",
                              json.dumps(skill_action({"action": "list"}), ensure_ascii=False))
        elif path == "/api/webhooks":
            # The hook list is redacted, but the ids and counters still describe this
            # machine, so it is gated like the other registries.
            if not self._authorized():
                return self._send(403, "application/json; charset=utf-8", json.dumps({"error": "token_required"}))
            return self._send(200, "application/json; charset=utf-8",
                              json.dumps(webhook_action({"action": "list"}), ensure_ascii=False))
        elif path == "/api/snapshot":
            try:
                snapshot = cached_snapshot()
                etag = snapshot.get("etag")
                if etag:
                    if self.headers.get("if-none-match") == etag:
                        return self._send(304, "application/json; charset=utf-8", "",
                                          {"etag": etag, "x-dashboard-cache": "HIT"})
                    self._send(200, "application/json; charset=utf-8",
                               json.dumps(snapshot, ensure_ascii=False),
                               {"etag": etag, "x-dashboard-cache": "MISS"})
                else:
                    self._send(200, "application/json; charset=utf-8", json.dumps(snapshot, ensure_ascii=False))
            except Exception:
                self._send(500, "application/json; charset=utf-8",
                           json.dumps({"error": "snapshot_failed"}))
        elif path == "/api/diagnostics":
            try:
                self._send(200, "application/json; charset=utf-8",
                           json.dumps(diagnostics_report(), ensure_ascii=False))
            except Exception:
                self._send(500, "application/json; charset=utf-8", json.dumps({"error": "diagnostics_failed"}))
        elif path == "/api/version":
            # Cheap by construction: the first call answers "checking" while the checkout
            # read and the remote comparison run in the background; ?refresh=1 re-arms them.
            refresh = parse_qs(urlsplit(self.path).query).get("refresh", ["0"])[0] in ("1", "true", "yes")
            if refresh and not self._authorized():
                # Re-arming the background read is a state change: a page the operator never
                # opened must not be able to schedule local work through a drive-by GET.
                return self._send(403, "application/json; charset=utf-8",
                                  json.dumps({"error": "token_required"}))
            try:
                payload = {**routeVersion.version_report(refresh=refresh, include_update=False),
                           "update": {"state": "disabled"}}
            except Exception:
                return self._send(500, "application/json; charset=utf-8",
                                  json.dumps({"error": "version_failed"}))
            return self._send(200, "application/json; charset=utf-8",
                              json.dumps(payload, ensure_ascii=False))
        elif self.path.split("?")[0] == "/api/status":
            try:
                self._send(200, "application/json; charset=utf-8",
                           json.dumps(status_report(), ensure_ascii=False))
            except Exception:
                self._send(500, "application/json; charset=utf-8", json.dumps({"error": "status_failed"}))
        else:
            self._send(404, "application/json; charset=utf-8", json.dumps({"error": "not_found"}))

    def _authorized(self):
        token = self.headers.get("x-dashboard-token") or ""
        # compare_digest raises TypeError on non-ASCII str; a header is bytes-decoded latin-1,
        # so refuse it rather than letting the handler die without a 403.
        if not token.isascii():
            return False
        return bool(token) and secrets.compare_digest(token, TOKEN)

    def _method_not_allowed(self):
        # The stdlib would answer 501 with an HTML page; keep every API reply JSON.
        self._send(405, "application/json; charset=utf-8",
                   json.dumps({"error": "method_not_allowed"}))

    def _receive_hook(self, hook_id):
        """The HMAC-authenticated receiver: read the body raw, decide once, answer once.

        The signature covers the body byte for byte, so it is never parsed as JSON first.
        A request that carries an ``Origin`` header is refused: a webhook sender is a script
        and never sends one, while a page on this machine always does, so accepting it would
        let a browser drive the receiver with a stolen signature.
        """
        if self.headers.get("origin"):
            return self._send(403, "application/json; charset=utf-8",
                              json.dumps({"error": "origin_rejected"}))
        if not _rate_ok(self.client_address[0], limit=WEBHOOK_REQUEST_LIMIT,
                        state=_WEBHOOK_REQUEST_RATE):
            return self._send(429, "application/json; charset=utf-8",
                              json.dumps({"error": "rate_limited",
                                          "limit_per_minute": WEBHOOK_REQUEST_LIMIT}))
        try:
            length = int(self.headers.get("content-length") or 0)
        except (TypeError, ValueError):
            return self._send(400, "application/json; charset=utf-8",
                              json.dumps({"error": "invalid_length"}))
        if length < 0:
            return self._send(400, "application/json; charset=utf-8",
                              json.dumps({"error": "invalid_length"}))
        if length > webhookRegistry.MAX_BODY_BYTES:
            # The declared length already exceeds the cap, so the body is refused unread.
            return self._send(413, "application/json; charset=utf-8",
                              json.dumps({"error": "webhook_too_large"}))
        # From here the body belongs to this handler; a later rejection must not drain it.
        self._body_consumed = True
        try:
            body = self.rfile.read(length) if length else b""
        except OSError:
            self.close_connection = True
            return None
        try:
            result = receive_webhook(hook_id, body, self.headers)
        except webhookRegistry.WebhookError:
            return self._send(503, "application/json; charset=utf-8",
                              json.dumps({"error": "storage_unavailable"}))
        except (OSError, scheduler.SchedulerError):
            return self._send(503, "application/json; charset=utf-8",
                              json.dumps({"error": "storage_unavailable"}))
        code = webhook_public_code(result.get("code") or "webhook_invalid")
        status = _WEBHOOK_STATUS.get(code, 200 if result.get("ok") else 400)
        reply = {"ok": bool(result.get("ok")), "code": code}
        if result.get("ok"):
            # The sender gets the task id it queued; nothing about the hook or the body.
            reply["task_id"] = result.get("task_id")
        return self._send(status, "application/json; charset=utf-8",
                          json.dumps(reply, ensure_ascii=False))

    do_PUT = _method_not_allowed
    do_PATCH = _method_not_allowed
    do_DELETE = _method_not_allowed
    do_OPTIONS = _method_not_allowed

    def do_POST(self):
        if not _host_allowed(self.headers.get("host")):
            return self._send(403, "application/json; charset=utf-8", json.dumps({"error": "host_rejected"}))
        path = self.path.split("?")[0]
        # A webhook sender proves itself with an HMAC, not with the dashboard token, and its
        # body is signed verbatim, so this branch runs before the JSON body is parsed.
        if path.startswith("/hooks/"):
            return self._receive_hook(path[len("/hooks/"):])
        if path not in ("/api/browser", "/api/config", "/api/config-history-restore", "/api/test", "/api/default-provider", "/api/config-reset", "/api/blackbox", "/api/select-session", "/api/attention", "/api/models-search", "/api/mcp", "/api/skills", "/api/triggers", "/api/autopilot", "/api/webhooks"):
            return self._send(404, "application/json; charset=utf-8", json.dumps({"error": "not_found"}))
        if not self._authorized():
            return self._send(403, "application/json; charset=utf-8", json.dumps({"error": "token_required"}))
        if path != "/api/browser" and not _rate_ok(self.client_address[0]):
            return self._send(429, "application/json; charset=utf-8",
                              json.dumps({"error": "rate_limited", "limit_per_minute": RATE_LIMIT_PER_MINUTE}))
        origin = self.headers.get("origin")
        port = self.server.server_address[1]
        bound = self.server.server_address[0]
        allowed_origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}",
                           f"http://{_display_host(bound)}:{port}"}
        if origin and origin not in allowed_origins:
            return self._send(403, "application/json; charset=utf-8", json.dumps({"error": "origin_rejected"}))
        try:
            length = int(self.headers.get("content-length") or 0)
        except ValueError:
            return self._send(400, "application/json; charset=utf-8", json.dumps({"error": "invalid_length"}))
        if length < 0:
            # A negative length would make read() wait for EOF and hang the handler.
            return self._send(400, "application/json; charset=utf-8", json.dumps({"error": "invalid_length"}))
        if length > BYTES_CAP:
            return self._send(413, "application/json; charset=utf-8", json.dumps({"error": "request_too_large"}))
        # From here the body belongs to this handler: a later rejection must not try to
        # drain it again, because a read of bytes already taken would wait for an EOF.
        self._body_consumed = True
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._send(400, "application/json; charset=utf-8", json.dumps({"error": "invalid_json"}))
        if not isinstance(payload, dict):
            return self._send(400, "application/json; charset=utf-8", json.dumps({"error": "invalid_payload"}))
        if path == "/api/browser":
            result = browser_command(payload)
            return self._send(400 if "error" in result else 200, "application/json; charset=utf-8", json.dumps(result))
        if path == "/api/mcp":
            # A probe starts a third-party process, so it has its own tighter budget than
            # the edits that share the generic POST limit.
            if payload.get("action") == "probe" and not _rate_ok(
                    self.client_address[0], limit=MCP_PROBE_LIMIT, state=_MCP_PROBE_RATE):
                return self._send(429, "application/json; charset=utf-8",
                                  json.dumps({"error": "rate_limited", "limit_per_minute": MCP_PROBE_LIMIT}))
            result = mcp_action(payload)
            return self._send(400 if "error" in result else 200, "application/json; charset=utf-8",
                              json.dumps(result, ensure_ascii=False))
        if path == "/api/triggers":
            # Only the tick writes a run row and a queue entry, so it has its own budget.
            if payload.get("action") == "tick" and not _rate_ok(
                    self.client_address[0], limit=TRIGGER_TICK_LIMIT, state=_TRIGGER_TICK_RATE):
                return self._send(429, "application/json; charset=utf-8",
                                  json.dumps({"error": "rate_limited", "limit_per_minute": TRIGGER_TICK_LIMIT}))
            result = trigger_action(payload)
            return self._send(400 if "error" in result else 200, "application/json; charset=utf-8",
                              json.dumps(result, ensure_ascii=False))
        if path == "/api/autopilot":
            # A run starts a paid CLI. The budget is refunded when the decision refuses the
            # run, so a page that explains a closed gate cannot spend the real-run allowance.
            if payload.get("action") == "run":
                if not _rate_ok(self.client_address[0], limit=AUTOPILOT_RUN_LIMIT,
                                state=_AUTOPILOT_RUN_RATE):
                    return self._send(429, "application/json; charset=utf-8",
                                      json.dumps({"error": "rate_limited",
                                                  "limit_per_minute": AUTOPILOT_RUN_LIMIT}))
                # The request is authenticated and fully read; a run may legitimately take
                # minutes, longer than the slow-client deadline that guards the header phase.
                # Without this the page saw a network error while the paid run went on, and a
                # second click started the next attempt.
                self.server._forget_connection(self.connection)
                with _autopilot_in_flight():
                    result = autopilot_action(payload)
                if result.get("allowed") is not True:
                    _rate_refund(self.client_address[0], state=_AUTOPILOT_RUN_RATE)
            else:
                result = autopilot_action(payload)
            return self._send(400 if "error" in result else 200, "application/json; charset=utf-8",
                              json.dumps(result, ensure_ascii=False))
        if path == "/api/webhooks":
            result = webhook_action(payload)
            return self._send(400 if "error" in result else 200, "application/json; charset=utf-8",
                              json.dumps(result, ensure_ascii=False))
        if path == "/api/skills":
            result = skill_action(payload)
            return self._send(400 if "error" in result else 200, "application/json; charset=utf-8",
                              json.dumps(result, ensure_ascii=False))
        if path == "/api/attention":
            action = payload.get("action")
            minutes = payload.get("minutes")
            if action not in ("ack", "snooze", "resolve", "reopen"):
                return self._send(400, "application/json; charset=utf-8",
                                  json.dumps({"error": "invalid_attention_action"}))
            if action == "snooze" and (type(minutes) is not int or not 5 <= minutes <= 1440):
                return self._send(400, "application/json; charset=utf-8",
                                  json.dumps({"error": "invalid_attention_minutes"}))
            try:
                updated = attention_action(payload.get("id"), action, minutes=minutes)
            except ValueError as error:
                return self._send(400, "application/json; charset=utf-8",
                                  json.dumps({"error": str(error)}))
            if updated is None:
                return self._send(404, "application/json; charset=utf-8",
                                  json.dumps({"error": "attention_not_found"}))
            try:
                _SNAPSHOT["data"] = snapshot()
                _SNAPSHOT["at"] = time.monotonic()
                _SNAPSHOT["error"] = None
            except Exception:
                pass
            attention = (_SNAPSHOT.get("data") or {}).get("attention")
            return self._send(200, "application/json; charset=utf-8",
                              json.dumps({"updated": True, "item": updated, "attention": attention},
                                         ensure_ascii=False))
        if path == "/api/select-session":
            if not select_live_session(payload.get("instance_id")):
                return self._send(409, "application/json; charset=utf-8", json.dumps({"error": "session_not_live"}))
            try:
                _SNAPSHOT["data"] = snapshot()
                _SNAPSHOT["at"] = time.monotonic()
                _SNAPSHOT["error"] = None
            except Exception:
                pass
            return self._send(200, "application/json; charset=utf-8",
                              json.dumps({"selected": _SHOWN_INSTANCE}, ensure_ascii=False))
        if path == "/api/blackbox":
            action = payload.get("action")
            mode = payload.get("mode")
            if action not in ("start", "mark", "stop") or (action == "start" and mode not in ("metadata", "detailed")):
                return self._send(400, "application/json; charset=utf-8", json.dumps({"error": "invalid_blackbox_action"}))
            try:
                import blackbox
                recorder = blackbox.Blackbox(root=ROOT)
                if action == "start":
                    result = recorder.start(mode, diagnostics_report())
                elif action == "mark":
                    result = recorder.mark(diagnostics_report())
                else:
                    result = recorder.stop()
            except (OSError, ValueError):
                return self._send(409, "application/json; charset=utf-8", json.dumps({"error": "blackbox_failed"}))
            return self._send(200, "application/json; charset=utf-8", json.dumps(result, ensure_ascii=False))
        provider = payload.get("provider")
        if path == "/api/models-search":
            if provider != "local":
                return self._send(400, "application/json; charset=utf-8", json.dumps({"error": "unknown_provider"}))
            if not _rate_ok(self.client_address[0], limit=6, state=_MODEL_RATE):
                return self._send(429, "application/json; charset=utf-8",
                                  json.dumps({"error": "rate_limited", "limit_per_minute": 6}))
            try:
                values = _local_search_values(payload.get("url"), payload.get("key"),
                                             bool(payload.get("allow_remote")), payload.get("http_url"), payload.get("ca_file"))
                _validate_local(values)
            except ValueError as error:
                return self._send(400, "application/json; charset=utf-8",
                                  json.dumps({"error": str(error) or "invalid_local_url"}))
            try:
                search = model_catalog("local", values=values, refresh=True)
            except Exception:
                return self._send(500, "application/json; charset=utf-8",
                                  json.dumps({"error": "models_failed"}))
            return self._send(200, "application/json; charset=utf-8",
                              json.dumps(search, ensure_ascii=False))
        if path == "/api/config-history-restore":
            revision = payload.get("revision")
            token = payload.get("token")
            if (provider not in (*CONFIG_FILES, "routing") or type(revision) is not int or revision < 1
                    or not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{64}", token)):
                return self._send(400, "application/json; charset=utf-8", json.dumps({"error": "invalid_restore"}))
            store = _store(provider)
            def validate_restore(candidate):
                if provider == "routing":
                    selected = candidate.get("ROUTE_DEFAULT_PROVIDER", "auto")
                    if selected not in ("auto", "sonnet", *ROUTING_PROVIDERS):
                        raise ValueError("invalid_default_provider")
                    if selected in CONFIG_FILES:
                        selected_values = store.read_provider(selected)
                        if any(not selected_values.get(name) for name in CONFIG_FILES[selected]["required"]):
                            raise ValueError("default_provider_not_configured")
                        _validate_config(selected, selected_values)
                else:
                    if any(not candidate.get(name) for name in CONFIG_FILES[provider]["required"]):
                        raise ValueError("missing_required_value")
                    _validate_config(provider, candidate)
            try:
                store.write_provider(provider, {}, validate=validate_restore, restore_id=revision,
                                     expected_token=token, history_key=TOKEN)
            except routeConfig.ConfigError as error:
                code = error.code if error.code in ("history_conflict", "history_not_found", "invalid_history") else "config_invalid"
                return self._send(409, "application/json; charset=utf-8", json.dumps({"error": code}))
            except ValueError as error:
                return self._send(400, "application/json; charset=utf-8", json.dumps({"error": str(error)}))
            except OSError:
                return self._send(500, "application/json; charset=utf-8", json.dumps({"error": "write_failed"}))
            return self._send(200, "application/json; charset=utf-8", json.dumps({"restored": True}))
        if path == "/api/default-provider":
            try:
                saved = save_default_provider(provider)
                # An optional same-call toggle: the browser sends dual_provider only when
                # the user touched the switch, so an absent field keeps the stored value.
                if isinstance(payload.get("dual_provider"), bool):
                    save_dual_provider(payload["dual_provider"])
            except routeConfig.ConfigError as error:
                return self._send(400, "application/json; charset=utf-8",
                                  json.dumps({"error": "config_invalid", "detail": error.code, "line": error.line}))
            except ValueError as error:
                return self._send(400, "application/json; charset=utf-8", json.dumps({"error": str(error)}))
            except OSError:
                return self._send(500, "application/json; charset=utf-8", json.dumps({"error": "write_failed"}))
            return self._send(200, "application/json; charset=utf-8",
                              json.dumps({"saved": True, "default_provider": saved}))
        if provider not in CONFIG_FILES:
            return self._send(400, "application/json; charset=utf-8", json.dumps({"error": "unknown_provider"}))
        if path == "/api/config-reset":
            scope = payload.get("scope")
            if provider not in ("openrouter", "local") or scope not in ("credential", "service"):
                return self._send(400, "application/json; charset=utf-8", json.dumps({"error": "invalid_reset"}))
            try:
                _store(provider).reset_provider(provider, scope)
            except routeConfig.ConfigError as error:
                safe_codes = {"invalid_reset", "reset_unsafe_path", "reset_invalid_file", "reset_incomplete", "config_busy"}
                return self._send(409, "application/json; charset=utf-8",
                                  json.dumps({"error": error.code if error.code in safe_codes else "reset_failed"}))
            except OSError:
                return self._send(500, "application/json; charset=utf-8", json.dumps({"error": "reset_incomplete"}))
            return self._send(200, "application/json; charset=utf-8", json.dumps({"reset": True}))
        if path == "/api/config":
            values = payload.get("values")
            if not isinstance(values, dict):
                return self._send(400, "application/json; charset=utf-8", json.dumps({"error": "invalid_values"}))
            clear = payload.get("clear", [])
            if not isinstance(clear, list):
                return self._send(400, "application/json; charset=utf-8", json.dumps({"error": "invalid_clear"}))
            try:
                saved = save_config(provider, values, clear)
            except routeConfig.ConfigError as error:
                return self._send(400, "application/json; charset=utf-8",
                                  json.dumps({"error": "config_invalid", "detail": error.code, "line": error.line}))
            except ValueError as error:
                return self._send(400, "application/json; charset=utf-8",
                                  json.dumps({"error": str(error)}))
            except OSError:
                return self._send(500, "application/json; charset=utf-8", json.dumps({"error": "write_failed"}))
            return self._send(200, "application/json; charset=utf-8",
                              json.dumps({"saved": True, "provider": provider, "config": saved},
                                         ensure_ascii=False))
        mode = payload.get("mode") or "metadata"
        if mode not in ("metadata", "inference", "tool_roundtrip"):
            return self._send(400, "application/json; charset=utf-8", json.dumps({"error": "invalid_mode"}))
        if mode == "tool_roundtrip":
            if set(payload) != {"provider", "mode"}:
                return self._send(400, "application/json; charset=utf-8", json.dumps({"error": "saved_settings_only"}))
            return self._send(200, "application/json; charset=utf-8",
                              json.dumps(run_tool_roundtrip(provider), ensure_ascii=False))
        test_values = _posted_test_values(provider, payload.get("values"))
        if not _TEST_RUN_LOCK.acquire(blocking=False):
            return self._send(429, "application/json; charset=utf-8",
                              json.dumps({"error": "test_busy", "retry_after_seconds": 1}))
        try:
            result = run_connection_test(provider, mode, test_values)
        finally:
            _TEST_RUN_LOCK.release()
        return self._send(200, "application/json; charset=utf-8",
                          json.dumps(result, ensure_ascii=False))

    def log_message(self, *args):
        pass


class DashboardServer(ThreadingHTTPServer):
    """Exclusive loopback listener: a stale instance must never share the port on Windows."""

    allow_reuse_address = False
    daemon_threads = True
    block_on_close = False
    request_queue_size = 64
    # Each accepted socket owns a thread until the handler finishes. The 15s socket timeout
    # bounds a single read, so a client that trickles one byte just below that limit could
    # hold a slot forever; this total lifetime is enforced by a watchdog instead.
    max_connections = 64
    # Long enough for the slowest legitimate handler (an 8s provider fetch plus retries),
    # short enough that a trickle of half-open sockets cannot deny the dashboard.
    connection_deadline = 60.0

    def __init__(self, server_address, *args, **kwargs):
        if server_address[0] == "::1":
            self.address_family = socket.AF_INET6
        self._connection_slots = threading.BoundedSemaphore(self.max_connections)
        self._live_connections = {}
        self._live_lock = threading.Lock()
        self._reaper_stop = threading.Event()
        self._reaper_started = False
        super().__init__(server_address, *args, **kwargs)

    def serve_forever(self, poll_interval=0.5):
        # Start the watchdog only once the server is accepting: construction happens before
        # the PID record is published, and the reaper must never be mistaken for a worker.
        self._start_connection_reaper()
        return super().serve_forever(poll_interval)

    def _start_connection_reaper(self):
        if self._reaper_started or not self.connection_deadline or self.connection_deadline <= 0:
            return
        self._reaper_started = True
        interval = max(0.2, min(1.0, self.connection_deadline / 4))

        def reap(stop=self._reaper_stop, interval=interval):
            while not stop.wait(interval):
                self._expire_connections()

        threading.Thread(target=reap, name="dashboard-connection-reaper", daemon=True).start()

    def _track_connection(self, connection):
        with self._live_lock:
            self._live_connections[connection] = time.monotonic()

    def _forget_connection(self, connection):
        with self._live_lock:
            self._live_connections.pop(connection, None)

    def _expire_connections(self, now=None):
        """Close sockets that outlived the total deadline; return how many were closed."""
        if not self.connection_deadline or self.connection_deadline <= 0:
            return 0
        now = time.monotonic() if now is None else now
        with self._live_lock:
            expired = [connection for connection, started in self._live_connections.items()
                       if now - started >= self.connection_deadline]
            for connection in expired:
                self._live_connections.pop(connection, None)
        for connection in expired:
            # shutdown() wakes a handler blocked in recv(); close() then releases the slot.
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                connection.close()
            except OSError:
                pass
        return len(expired)

    def process_request(self, connection, address):
        if not self._connection_slots.acquire(blocking=False):
            # Over the cap: drop the socket instead of queueing it in a new thread.
            try:
                self.shutdown_request(connection)
            except OSError:
                pass
            return
        self._track_connection(connection)
        try:
            super().process_request(connection, address)
        except BaseException:
            self._forget_connection(connection)
            self._connection_slots.release()
            raise

    def process_request_thread(self, connection, address):
        try:
            super().process_request_thread(connection, address)
        finally:
            self._forget_connection(connection)
            self._connection_slots.release()

    def server_close(self):
        self._reaper_stop.set()
        super().server_close()

    def handle_error(self, request, client_address):
        # A monitor is polled by browsers that close tabs and by the watchdog above, so a
        # reset pipe is normal operation and must not print a traceback on every poll.
        error = sys.exc_info()[1]
        if isinstance(error, (ConnectionError, TimeoutError, socket.timeout)):
            return
        super().handle_error(request, client_address)

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


RATE_LIMIT_PER_MINUTE = 30
# Only one connectivity/probe run at a time: an authenticated page can otherwise fan out
# thirty concurrent CLI probes or provider inference tests.
_TEST_RUN_LOCK = threading.Lock()
_RATE = {"window": -1, "counts": {}}
_MODEL_RATE = {"window": -1, "counts": {}}
# ThreadingHTTPServer handles requests concurrently, so the minute window update is serialized;
# without the lock two handlers could both read the same count and let the limit drift.
_RATE_LOCK = threading.Lock()


def _rate_ok(client, now=None, limit=RATE_LIMIT_PER_MINUTE, state=None):
    """Sliding minute window per client; a local user never needs a burst above this.

    The window fields are filled in rather than assumed: a budget that starts as a bare
    ``{}`` used to raise ``KeyError`` inside the request handler on its very first use,
    which reached the browser as a dropped connection instead of a refusal code.
    """
    state = _RATE if state is None else state
    now = time.monotonic() if now is None else now
    with _RATE_LOCK:
        window = int(now // 60)
        if state.setdefault("window", -1) != window:
            state["window"] = window
            state.setdefault("counts", {}).clear()
        counts = state.setdefault("counts", {})
        count = counts.get(client, 0) + 1
        counts[client] = count
    return count <= limit


def _rate_refund(client, now=None, state=None):
    """Give a reservation back when the guarded action was refused before doing any work."""
    state = _RATE if state is None else state
    with _RATE_LOCK:
        counts = state.setdefault("counts", {})
        count = counts.get(client, 0)
        if count > 0:
            counts[client] = count - 1


ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _host_allowed(header):
    """Reject a Host that does not name this loopback server (DNS rebinding)."""
    if not header:
        return True  # HTTP/1.0 clients may omit it; they are not browsers
    host = header.strip().lower()
    if host.startswith("["):
        host = host.split("]")[0] + "]"
        host = host.strip("[]")
    else:
        host = host.split(":")[0]
    return host in ALLOWED_HOSTS


def _display_host(host):
    """Bracket IPv6 literals so a URL or an Origin comparison stays valid."""
    host = str(host or "")
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def _read_pid_record(path=None):
    """Previous instance record, so a redeploy can take the same port instead of moving.

    Records written by older versions carry only pid/port: they stay readable, but the
    identity of that pid cannot be proven, so they never authorize a signal.
    """
    try:
        data = json.loads(Path(path or PID_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(data, dict) and isinstance(data.get("pid"), int) and isinstance(data.get("port"), int):
        return data
    return None


def _write_pid_record(port, path=None, *, host="127.0.0.1"):
    """Persist this instance with the identity a later stop must prove before signalling."""
    path = Path(path or PID_FILE)
    record = {"pid": os.getpid(), "port": port, "host": host,
              "started": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    identity = process_identity(os.getpid())
    if identity is not None:
        record["process_created"] = identity[1]
    with routeConfig.Store(path)._cross_process_lock():
        fd, name = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + ".", suffix=".tmp")
        temp = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(record, stream)
            atomicReplace.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
    return record


def _remove_pid_record(expected):
    """Remove only the generation observed by this caller, serialized with writers."""
    with routeConfig.Store(PID_FILE)._cross_process_lock():
        if expected is not None and _read_pid_record() == expected:
            PID_FILE.unlink(missing_ok=True)


def _verify_pid_record(record):
    """Classify a recorded pid: "verified", "mismatch", "own_tree" or "unverifiable".

    Only "verified" may authorize a signal. A pid in our own tree would take the
    dashboard (or a shell it depends on) down with it; a changed creation time means the
    pid was recycled; a record without an identity is a legacy file, and a process whose
    identity cannot be read is unknown, so neither is ever signalled. That also covers
    platforms without a creation-time primitive (process_identity returns None there):
    stop stays refused there until a platform primitive exists.
    """
    pid = record.get("pid")
    if not isinstance(pid, int):
        return "unverifiable"
    if pid in own_tree_pids():
        return "own_tree"
    created = record.get("process_created")
    if not isinstance(created, int):
        return "unverifiable"
    identity = process_identity(pid)
    if identity is None:
        return "unverifiable"
    return "verified" if tuple(identity) == (pid, created) else "mismatch"


def _refusal_report(record, verdict):
    """One clear line for a refused stop, so the cause is visible without a debugger."""
    reason = {"mismatch": "identity_mismatch", "own_tree": "own_tree_pid",
              "unverifiable": "identity_unverifiable"}[verdict]
    return {"pid": record.get("pid"), "port": record.get("port"), "reason": reason}


def _port_open(port, host="127.0.0.1"):
    family = socket.AF_INET6 if host == "::1" else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.25)
        return probe.connect_ex((host, port)) == 0


def _stop_previous(port, path=None, timeout=5.0, *, host="127.0.0.1"):
    """Terminate a dashboard this launcher started before, keeping the requested port stable.

    A signal is only sent when the record's pid still carries the recorded creation time.
    A legacy, recycled, unreadable or own-tree pid is reported on stderr and left
    untouched; the caller then proceeds and overwrites the stale record when it binds.
    """
    # The old dashboard exits itself after spawning us. A reload marker (including
    # one inherited from an older version) only permits waiting, never signalling.
    reloading = os.environ.pop("ROUTE_DASHBOARD_REEXEC", None)
    host = "::1" if host == "::1" else "127.0.0.1"
    if reloading:
        deadline = time.monotonic() + timeout
        while _port_open(port, host):
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)
        return True
    record = _read_pid_record(path)
    if (not record or record.get("port") != port or record.get("host", "127.0.0.1") != host
            or not _port_open(port, host)):
        return False
    verdict = _verify_pid_record(record)
    if verdict != "verified":
        print(json.dumps({"event": "dashboard_previous_instance_refused",
                          **_refusal_report(record, verdict)}), file=sys.stderr, flush=True)
        return False
    try:
        os.kill(record["pid"], signal.SIGTERM)
    except OSError:
        pass  # A concurrent exit can race the signal. Observe the listener below.
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _port_open(port, host):
            return True
        time.sleep(0.15)
    return not _port_open(port, host)


AUTO_UPDATE_LOG = ROOT / ".auto-update.log"
AUTO_UPDATE_INTERVAL_SECONDS = 60.0
AUTO_UPDATE_POLL_SECONDS = 5.0
DASHBOARD_SOURCE_FILES = (Path(__file__).resolve(), ROOT / "browserPresence.js", ROOT / "monitoringPanel.js", ROOT / "startupDiagnostics.py", ROOT / "routeConfig.py", ROOT / "localProcessTree.py",
                          ROOT / "routeHttp.py", ROOT / "modelQualityProbe.py", ROOT / "routeVersion.py", ROOT / "mcpRegistry.py", ROOT / "skillRegistry.py", ROOT / "skillUsage.py", ROOT / "triggerRegistry.py", ROOT / "scheduler.py", ROOT / "runLedger.py", ROOT / "manifestStore.py", ROOT / "autopilot.py", ROOT / "webhookRegistry.py", ROOT / "watchdog.py", ROOT / "VERSION",
                          # Listed explicitly as well as through the glob below, so the
                          # autopilot page cannot drop out of the fingerprint unnoticed.
                          ROOT / "dashboard" / "autopilot.html", ROOT / "dashboard" / "autopilot.js",
                          ROOT / "dashboard" / "webhooks.html", ROOT / "dashboard" / "webhooks.js",
                          # The UI is loaded from these files, so editing one has to move the
                          # fingerprint the same way editing this module does.
                          *sorted((ROOT / "dashboard").glob("*.*")))
_AUTO_TAKEOVER_LAST = 0.0
_AUTO_TAKEOVER_LOCK = threading.Lock()


def source_fingerprint(paths=DASHBOARD_SOURCE_FILES):
    """mtime/size signature of the dashboard sources; a change triggers a self-restart."""
    fingerprint = []
    for path in paths:
        try:
            stat = Path(path).stat()
        except OSError:
            fingerprint.append((str(path), None, None))
        else:
            fingerprint.append((str(path), stat.st_mtime_ns, stat.st_size))
    return tuple(fingerprint)


def auto_update_action(session, metrics, routing, last_attempt, now, interval=AUTO_UPDATE_INTERVAL_SECONDS):
    """Return "takeover" when a live ordinary session runs stale proxy code and is idle."""
    if not session or not isinstance(metrics, dict):
        return None
    if metrics.get("inflightRequests") != 0:
        return None
    if proxy_stale(routing) is not True:
        return None
    if last_attempt and now - last_attempt < interval:
        return None
    return "takeover"


def _record_auto_update(message):
    try:
        with AUTO_UPDATE_LOG.open("a", encoding="utf-8") as stream:
            stream.write(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} {message}\n")
    except OSError:
        pass


def _auto_takeover_loop():
    """Apply newer proxy code to a live session without asking the user to restart it."""
    global _AUTO_TAKEOVER_LAST
    while True:
        time.sleep(AUTO_UPDATE_POLL_SECONDS)
        try:
            with routeConfig.Store(UPDATE_LOCK_PATH)._cross_process_lock(timeout=0.05):
                if UPDATE_INCOMPLETE.exists():
                    continue
                session, metrics = _live_session()
                if not session or not session.get("instance_id") or session["instance_id"] != (metrics or {}).get("instanceId"):
                    continue
                routing = _current_routing(parse_route_log(), session, metrics)
                if auto_update_action(session, metrics, routing, _AUTO_TAKEOVER_LAST, time.monotonic()) != "takeover":
                    continue
                with _AUTO_TAKEOVER_LOCK:
                    if auto_update_action(session, metrics, routing, _AUTO_TAKEOVER_LAST, time.monotonic()) != "takeover":
                        continue
                    _AUTO_TAKEOVER_LAST = time.monotonic()
                _record_auto_update(f"proxy source is newer than the live proxy; requesting takeover on port {session.get('port')}")
                flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                with AUTO_UPDATE_LOG.open("a", encoding="utf-8") as log:
                    subprocess.Popen(
                        [sys.executable, str(ROOT / "openrouterAdvisor.py"), "--takeover",
                         "--expect-instance", session["instance_id"]],
                        cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                        creationflags=flags, close_fds=True)
        except routeConfig.ConfigError:
            continue
        except Exception as error:  # A watcher must never kill the dashboard.
            _record_auto_update(f"auto-update check failed: {type(error).__name__}: {error}")


def _auto_reload_loop(initial, bound_port=None):
    """Spawn the replacement, then exit so it can bind the same listener."""
    if os.environ.get("ROUTE_DASHBOARD_AUTO_RELOAD", "1").strip().lower() in {"0", "off", "false", "no", "disabled"}:
        return
    while True:
        time.sleep(3)
        if _autopilot_busy():
            continue
        try:
            with routeConfig.Store(UPDATE_LOCK_PATH)._cross_process_lock(timeout=0.05):
                if UPDATE_INCOMPLETE.exists():
                    continue
                current = source_fingerprint()
                if current != initial:
                    _record_auto_update("dashboard source changed; restarting the dashboard")
                    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                    args = list(sys.argv[1:])
                    if "--open" in args:
                        index = args.index("--open")
                        del args[index]
                        if index < len(args) and not args[index].startswith("-"):
                            del args[index]
                    args = [arg for arg in args if arg != "--no-takeover" and not arg.startswith("--open=")]
                    if bound_port is not None and args[-2:] != ["--port", str(bound_port)]:
                        args.extend(["--port", str(bound_port)])
                    with AUTO_UPDATE_LOG.open("a", encoding="utf-8") as log:
                        subprocess.Popen(
                            [sys.executable, str(Path(__file__).resolve()), *args],
                            cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
                            creationflags=flags, close_fds=True,
                            env={**os.environ, "DASHBOARD_TOKEN": TOKEN, "ROUTE_DASHBOARD_REEXEC": "1"})
                    os._exit(0)
        except (OSError, routeConfig.ConfigError):
            continue


def serve(host="127.0.0.1", port=DEFAULT_PORT, refresh=3, allow_fallback=False, open_page=None, no_takeover=False, watchdog_seconds=0):
    # A previous dashboard keeps its port between restarts; take it over instead of moving.
    reloading = bool(os.environ.get("ROUTE_DASHBOARD_REEXEC"))
    if not no_takeover:
        _stop_previous(port, host=host)
    fallback = None
    try:
        server = DashboardServer((host, port), Handler)
    except OSError as error:
        if not allow_fallback:
            raise SystemExit(
                f"port {port} is unavailable ({error}). Stop the other listener or start with "
                f"--port <port>, or pass --allow-port-fallback to pick a free port.") from None
        server = DashboardServer((host, 0), Handler)
        fallback = "requested_port_unavailable"
    try:
        record = _write_pid_record(server.server_address[1], host=server.server_address[0])
    except (OSError, routeConfig.ConfigError):
        server.server_close()
        raise
    threading.Thread(target=_refresh_loop, args=(max(1, refresh),), daemon=True).start()
    threading.Thread(target=_auto_reload_loop, args=(source_fingerprint(), server.server_address[1]), daemon=True).start()
    threading.Thread(target=_auto_takeover_loop, daemon=True).start()
    threading.Thread(target=_usage_refresh_loop, daemon=True).start()
    # Schedules only fire while something ticks them. The dashboard is the process that
    # stays up, so it owns the clock when ``main`` asks for it. The default here is off and
    # an explicit argument starts it: a caller that embeds ``serve`` (a test, a supervisor)
    # must not acquire a background loop that outlives the call it made. A bad interval must
    # not take the dashboard down either.
    try:
        if watchdog_seconds:
            watchdog.start(interval_seconds=watchdog_seconds)
    except watchdog.WatchdogError:
        pass
    url = f"http://{_display_host(host)}:{server.server_address[1]}/"
    from urllib.parse import quote
    # Older supervisors redirect our stdout to their update log during an upgrade.
    write_access = {} if reloading else {"write_url": f"{url}#token={quote(TOKEN, safe='')}"}
    print(json.dumps({"dashboard": url, **write_access, "route_log": str(ROUTE_LOG),
                      "config_writes": True, "mode": "local_operator",
                      **({"port_fallback": fallback} if fallback else {})}), flush=True)
    if open_page:
        # The socket is already listening, so the browser request waits for serve_forever().
        try:
            webbrowser.open(f"{url}{open_page.lstrip('/')}#token={quote(TOKEN, safe='')}")
        except webbrowser.Error:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            watchdog.stop()
        except watchdog.WatchdogError:
            pass
        server.server_close()
        _remove_pid_record(record)


def _diagnostic_model(value, sensitive):
    if value is None:
        return None, "unreported"
    if (not isinstance(value, str)
            or not re.fullmatch(r"[A-Za-z0-9~@][A-Za-z0-9._:/@+~-]{0,255}", value)
            or re.search(r"^[A-Za-z]:|://|\\", value)
            or value.startswith("~") or "~/" in value or "~\\" in value
            or re.search(r"^[A-Za-z][A-Za-z0-9+.-]*:(?!//)", value)
            or value.startswith(("sk-", "ghp_", "github_pat_"))
            or any(secret and secret in value for secret in sensitive)):
        return None, "redacted"
    return value, "reported"


def _diagnostic_stamp(value):
    if isinstance(value, str) and len(value) <= 40:
        try:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
            return value
        except ValueError:
            pass
    return None


def _diagnostic_timing(metrics):
    """Copy only bounded numeric timing/attempt fields from the live proxy."""
    def count(value):
        return value if type(value) is int and 0 <= value <= 2**53 - 1 else None

    def duration(value):
        return value if type(value) in (int, float) and 0 <= value <= 2**53 - 1 and math.isfinite(value) else None

    timing = metrics.get("routingTimingMs") if isinstance(metrics, dict) else None
    timing = timing if isinstance(timing, dict) else {}
    clean_timing = {}
    for name in ("queueWait", "externalAttempt", "externalHeaders", "externalFirstBody", "externalTimeout", "retryWait", "plan", "total"):
        row = timing.get(name)
        if not isinstance(row, dict):
            clean_timing[name] = None
            continue
        n = count(row.get("count"))
        values = {key: duration(row.get(key)) for key in ("p50", "p95", "max")}
        clean_timing[name] = {"count": n, **values} if n is not None and n <= 512 and (n == 0 or all(v is not None for v in values.values())) else None
        if clean_timing[name] and n == 0:
            clean_timing[name] = {"count": 0, "p50": None, "p95": None, "max": None}
    attempts = metrics.get("attemptCounts") if isinstance(metrics, dict) else None
    attempts = attempts if isinstance(attempts, dict) else {}
    timeouts = metrics.get("externalTimeouts") if isinstance(metrics, dict) else None
    timeouts = timeouts if isinstance(timeouts, dict) else {}
    def timeout_fields(group, names):
        row = timeouts.get(group)
        return {name: count(row.get(name)) for name in names} if isinstance(row, dict) else None
    buckets = timeouts.get("localAttempts")
    bucket_names = ("small_solo", "small_shared", "medium_solo", "medium_shared", "large_solo", "large_shared")
    local_attempts = ({name: {key: count(buckets[name].get(key)) for key in ("attempts", "timeouts")}
                       if isinstance(buckets.get(name), dict) else None for name in bucket_names}
                      if isinstance(buckets, dict) else None)
    return clean_timing, {name: count(attempts.get(name)) for name in ("external", "plan")}, {
        "kinds": timeout_fields("kinds", ("deadline", "ceiling")),
        "stages": timeout_fields("stages", ("headers", "body", "stream")),
        "localAttempts": local_attempts,
    }


def _diagnostic_cli_metrics(metrics):
    """Expose only fixed numeric CLI counters; unavailable fields stay null."""
    source = metrics if isinstance(metrics, dict) else {}
    def fields(name, keys):
        row = source.get(name)
        if not isinstance(row, dict):
            return None
        return {key: value if type(value := row.get(key)) is int and 0 <= value <= 2**53 - 1 else None
                for key in keys}
    process = source.get("cliProcessMs")
    process_report = None
    if isinstance(process, dict):
        count = process.get("count")
        if type(count) is int and 0 <= count <= 512:
            values = {key: process.get(key) for key in ("p50", "p95", "max")}
            if count == 0:
                process_report = {"count": 0, "p50": None, "p95": None, "max": None}
            elif all(type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 180000
                     for value in values.values()):
                process_report = {"count": count, **values}
    return {
        "cliActivity": fields("cliActivity", ("active", "limit", "queued", "rejected")),
        "cliFailures": fields("cliFailures", ("timeout", "status429", "status4xx", "status5xx", "validation", "connection")),
        "cliUsage": fields("cliUsage", ("responses", "inputSamples", "inputTokens", "outputSamples", "outputTokens")),
        "cliProcessMs": process_report,
    }


def diagnostics_report():
    """Versioned, redacted diagnostics; never call provider APIs, infer, scan transcripts or write settings."""
    checks, values, providers = [], {}, {}

    def check(component, status, code, action=None):
        checks.append({"component": component, "status": status, "code": code, "action": action})

    check("dashboard", "ok", "dashboard_responding")
    preferred, dual, routing_error = None, False, False
    try:
        routing_values = _store().read_provider("routing")
        preferred = routing_values.get("ROUTE_DEFAULT_PROVIDER", "auto")
        if preferred not in ("auto", "sonnet", *ROUTING_PROVIDERS):
            raise ValueError("invalid_default_provider")
        dual = (routing_values.get("ROUTE_DUAL_PROVIDER") or "").strip().lower() in ("true", "1", "yes")
    except (OSError, ValueError):
        preferred, routing_error = None, True
        check("configuration", "error", "routing_configuration_invalid", "review_settings")
    for name in ROUTING_PROVIDERS:
        if name not in CONFIG_FILES:
            providers[name] = False
            continue
        try:
            stored = _store(name).read_provider(name)
            values[name] = stored
            candidate = dict(stored)
            if name == "local" and not candidate.get("LOCAL_LLM_URL"):
                candidate["LOCAL_LLM_URL"] = "http://127.0.0.1:11434/v1/messages"
            complete = all(candidate.get(key) for key in CONFIG_FILES[name]["required"])
            if complete:
                _validate_config(name, candidate)
            providers[name] = bool(complete)
        except (OSError, ValueError):
            providers[name] = False
    ready = [name for name in ROUTING_PROVIDERS if providers[name]]
    next_provider = preferred if preferred in ("sonnet", *ROUTING_PROVIDERS) else ready[0] if len(ready) == 1 and not routing_error else None
    if not routing_error:
        if next_provider == "sonnet" or (next_provider and providers[next_provider]):
            check("configuration", "ok", "configuration_valid")
        elif next_provider or not ready:
            check("configuration", "error", "configuration_incomplete", "review_settings")
        else:
            check("configuration", "warning", "provider_choice_required", "save_default_provider")
    sensitive = [value for name, stored in values.items() for key, value in stored.items()
                 if key in CONFIG_FILES[name]["secret"]]
    model_key = lambda name: {"local": "LOCAL_LLM_MODEL", "openrouter": "OPENROUTER_MODEL", "cli": "CLI_MODEL"}.get(name)
    configured_model, configured_status = _diagnostic_model(values.get(next_provider, {}).get(model_key(next_provider)), sensitive)
    session, metrics = _live_session()
    proxy_config = metrics.get("configuration") if metrics else None
    proxy_config = proxy_config if isinstance(proxy_config, dict) else {}
    loaded_model, loaded_status = _diagnostic_model(proxy_config.get("model"), sensitive)
    if proxy_config.get("modelRedacted") is True:
        loaded_model, loaded_status = None, "redacted"
    alternate = proxy_config.get("alternate")
    alternate_report = None
    if isinstance(alternate, dict) and alternate.get("provider") in ROUTING_PROVIDERS:
        alt_model, alt_status = _diagnostic_model(alternate.get("model"), sensitive)
        if alternate.get("modelRedacted") is True:
            alt_model, alt_status = None, "redacted"
        alternate_report = {"provider": alternate["provider"], "model": alt_model, "model_status": alt_status}
    if not session:
        loaded_model, loaded_status, alternate_report = None, "unreported", None
        check("proxy", "warning", "session_not_running", "start_session")
    else:
        check("proxy", "ok", "proxy_authenticated")
        if proxy_config.get("provider") not in (None, session["provider"]):
            loaded_model, loaded_status = None, "unreported"
            check("model", "error", "proxy_provider_mismatch", "restart_session_with_current_mode")
        elif session["provider"] == "cli":
            saved = values.get("cli", {})
            requested, _ = _diagnostic_model(proxy_config.get("requestedModel"), sensitive)
            saved_model, _ = _diagnostic_model(saved.get("CLI_MODEL"), sensitive)
            if saved.get("CLI_KIND") != proxy_config.get("cliKind") or saved_model != requested:
                check("model", "warning", "model_settings_changed", "restart_session_with_current_mode")
            elif loaded_status != "reported":
                check("model", "unknown", "cli_model_" + loaded_status, "check_provider_metadata")
            else:
                check("model", "ok", "cli_model_reported")
        elif loaded_status != "reported":
            check("model", "unknown", "proxy_model_" + loaded_status, "restart_session_with_current_mode")
        else:
            current_model, _ = _diagnostic_model(values.get(session["provider"], {}).get(model_key(session["provider"])), sensitive)
            if current_model != loaded_model:
                check("model", "warning", "model_settings_changed", "restart_session_with_current_mode")
            else:
                check("model", "ok", "proxy_model_matches_settings")
    check("upstream", "unknown", "upstream_not_checked", "check_provider_metadata")
    now = datetime.now(timezone.utc)
    routing = _current_routing(parse_route_log(), session, metrics, now=now)
    last = routing.get("last") or {}
    last_model, last_status = _diagnostic_model(last.get("model"), sensitive)
    last_stamp, started = _diagnostic_stamp(last.get("ts")), _diagnostic_stamp((session or {}).get("started"))
    session_start = _diagnostic_stamp((metrics or {}).get("startedAt")) or started
    current_session = bool(session and _in_session(last_stamp, session_start, now))
    available = _SNAPSHOT.get("data") is not None
    age = max(0, round(time.monotonic() - _SNAPSHOT["at"], 1)) if available and _SNAPSHOT.get("at") else None
    refresh_failed = bool(_SNAPSHOT.get("error"))
    if refresh_failed:
        check("snapshot", "warning", "snapshot_refresh_failed", "restart_dashboard")
    elif not available:
        check("snapshot", "unknown", "snapshot_building", "retry_later")
    elif age is not None and age > 30:
        check("snapshot", "warning", "snapshot_stale", "retry_later")
    else:
        check("snapshot", "ok", "snapshot_available")
    counters = {key: metrics.get(key) if metrics and type(metrics.get(key)) is int and 0 <= metrics[key] <= 2**53 - 1 else None
                for key in ("requests", "failed", "aborted", "externalAttempts", "retries", "circuitOpens")}
    if counters["failed"] and counters["failed"] - (counters["aborted"] or 0) > 0:
        check("requests", "warning", "request_failures_recorded", "inspect_last_route")
    timing_report, attempt_report, timeout_report = _diagnostic_timing(metrics)
    status = "error" if any(item["status"] == "error" for item in checks) else "degraded" if any(item["status"] == "warning" for item in checks) else "ok"
    probe_evidence = _tool_probe_evidence(next_provider, values.get(next_provider))
    thinking_capability = (probe_evidence.get("thinking") if probe_evidence.get("status") == "passed"
                           and probe_evidence.get("thinking") in ("present", "absent", "invalid") else "unknown")
    # Agent Teams speaks the plain Messages tools API (Agent/SendMessage/Task*), which every
    # routed provider passes through; verified by tests/simulate_agent_teams_thinking.mjs.
    agent_teams_capability = "supported" if next_provider in ROUTING_PROVIDERS else "unknown"
    return {
        "schema_version": 1, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "status": status, "read_only": True, "inference_performed": False, "checks": checks,
        "capabilities": {"scope": "configured_model", "source": "not_checked",
                         "tools": "unknown", "vision": "unknown", "thinking": thinking_capability,
                         "streaming": "unknown", "context_limit": "unknown",
                         "agent_teams": agent_teams_capability,
                         "tool_roundtrip_evidence": probe_evidence},
        "configuration": {"default_provider": preferred, "next_provider": next_provider,
                          "configured_model": configured_model, "model_status": configured_status,
                          "dual_provider": dual, "providers": providers,
                          **({"cli_kind": values.get("cli", {}).get("CLI_KIND") if values.get("cli", {}).get("CLI_KIND") in ("claude", "codex", "grok") else None} if next_provider == "cli" else {})},
        "session": {"active": session is not None, "provider": (session or {}).get("provider"),
                    "started": started, "loaded_model": loaded_model, "model_status": loaded_status,
                    "alternate": alternate_report,
                    **({"cli_kind": proxy_config.get("cliKind") if proxy_config.get("cliKind") in ("claude", "codex", "grok") else None,
                        "requested_model": _diagnostic_model(proxy_config.get("requestedModel"), sensitive)[0],
                        "usage_measured": proxy_config.get("usageMeasured") is True} if (session or {}).get("provider") == "cli" else {}),
                    "plan_fallback": proxy_config.get("planFallback") if type(proxy_config.get("planFallback")) is bool else None},
        "last_route": {"provider": last.get("provider") if last.get("provider") in (*ROUTING_PROVIDERS, "plan") else None,
                       "model": last_model, "model_status": last_status, "timestamp": last_stamp,
                       "age_seconds": last.get("age_seconds"), "current_session": current_session,
                       "fallback_failure": last.get("detail") if current_session and last.get("reason") == "fallback"
                       and last.get("detail") in ("request", "provider", "rate_limit", "transient") else None},
        "metrics": {"source": "live_proxy" if metrics else "unavailable", **counters,
                    "routingTimingMs": timing_report, "attemptCounts": attempt_report, "externalTimeouts": timeout_report,
                    **_diagnostic_cli_metrics(metrics if (session or {}).get("provider") == "cli" else None)},
        "snapshot": {"available": available, "age_seconds": age, "refresh_failed": refresh_failed},
        "next_check": {"method": "POST", "path": "/api/test", "provider": (session or {}).get("provider") or next_provider,
                       "mode": "metadata", "requires_token": True},
    }


PROACTIVE_SERVICE_LABEL = {"openrouter": "OpenRouter", "local": "Local LLM", "cli": "CLI"}


def proactive_alerts(providers, session, metrics, routing_values=None, cli_values=None):
    """Actionable warnings computed from state the dashboard already has.

    These are safe, read-only reactions: they never restart a session, write settings or call a
    provider. Each one names the next step so a page can surface it without the user opening
    diagnostics first.
    """
    alerts = []

    def add(level, title, detail, code, command=None):
        alert = {"level": level, "title": title, "detail": detail, "code": code}
        if command:
            alert["command"] = command
        alerts.append(alert)

    try:
        routing_values = routing_values if routing_values is not None else _store().read_provider("routing")
    except (OSError, ValueError):
        routing_values = None
    preferred = "auto" if routing_values is None else (routing_values.get("ROUTE_DEFAULT_PROVIDER") or "auto").strip()
    ready = [name for name in ROUTING_PROVIDERS if (providers or {}).get(name)]
    if routing_values is None or preferred not in ("auto", "sonnet", *ROUTING_PROVIDERS):
        add("critical", "기본 서비스 설정 오류",
            "routing 설정을 읽지 못해 다음 실행 서비스를 결정할 수 없습니다. 설정 파일을 확인하세요.",
            "routing_configuration_invalid")
    elif not ready:
        add("critical", "설정된 서비스 없음",
            "OpenRouter·Local LLM·CLI 중 하나를 설정하고 저장해야 세션을 시작할 수 있습니다.",
            "no_configured_service")
    elif preferred == "auto" and len(ready) > 1:
        add("warn", "실행 서비스 선택 필요",
            "설정된 서비스가 여러 개인데 기본 실행 서비스가 auto입니다. 기본값을 저장하면 매번 고르지 않아도 됩니다.",
            "provider_choice_required")
    elif preferred in ROUTING_PROVIDERS and not providers.get(preferred):
        label = PROACTIVE_SERVICE_LABEL.get(preferred, preferred)
        add("critical", "저장된 기본 서비스 미설정",
            f"기본 실행 서비스({label})의 필수 설정이 비어 있습니다. 설정을 저장하거나 기본값을 바꾸세요.",
            "default_provider_not_configured", ".\\RouteYard.ps1 -Setup")

    configuration = (metrics or {}).get("configuration") if isinstance(metrics, dict) else None
    configuration = configuration if isinstance(configuration, dict) else {}
    if session:
        running = session.get("provider")
        if preferred in ROUTING_PROVIDERS and configuration.get("provider") not in (None, running):
            add("warn", "세션 서비스 불일치",
                "실행 중인 세션의 서비스가 저장된 기본값과 다릅니다. 진행 중 작업을 마치고 재시작하면 반영됩니다.",
                "session_provider_mismatch", ".\\RouteYard.ps1")
        elif running == "cli":
            try:
                cli = cli_values if cli_values is not None else read_settings("cli")
            except (OSError, ValueError):
                cli = {}
            live_kind = configuration.get("cliKind")
            live_model = configuration.get("requestedModel")
            saved_kind = (cli.get("CLI_KIND") or "").strip()
            saved_model = (cli.get("CLI_MODEL") or "").strip()
            if (live_kind and saved_kind and live_kind != saved_kind) or \
                    (live_model and saved_model and live_model != saved_model):
                add("warn", "CLI 설정 변경됨",
                    "저장된 CLI 종류/모델과 실행 중 프록시의 값이 다릅니다. 진행 중 작업을 마치고 재시작하면 반영됩니다.",
                    "cli_settings_changed", ".\\RouteYard.ps1")
    rate_limit = (metrics or {}).get("rateLimit") if isinstance(metrics, dict) else None
    if session and isinstance(rate_limit, dict) and isinstance(rate_limit.get("at"), str):
        at = _attention_time(rate_limit["at"])
        retry_ms = rate_limit.get("retryAfterMs")
        if at is not None:
            age = (datetime.now(timezone.utc) - at).total_seconds()
            window = max(300, (retry_ms if isinstance(retry_ms, (int, float)) else 0) / 1000 + 60)
            if 0 <= age <= window:
                wait = round((retry_ms if isinstance(retry_ms, (int, float)) else 1000) / 1000)
                add("warn", "외부 서비스 속도 제한",
                    f"최근 요청이 HTTP {rate_limit.get('status', 429)}로 제한되었습니다. 약 {wait}초 뒤 재시도하며, "
                    "계속되면 공급자 사용량과 모델을 확인하세요.",
                    "session_rate_limited")
    # Admission rejection reasons are separate: the request semaphore returns 429;
    # the shared in-flight body-byte budget returns 503; Local and CLI have their own limits.
    admission = (metrics or {}).get("requestAdmission") if isinstance(metrics, dict) else None
    concurrency_rejected = admission.get("rejectedConcurrency") if isinstance(admission, dict) else None
    bytes_rejected = admission.get("rejectedBytes") if isinstance(admission, dict) else None
    if session and isinstance(concurrency_rejected, int) and not isinstance(concurrency_rejected, bool) and concurrency_rejected > 0:
        add("warn", "프록시 동시 요청 한도 초과",
            f"동시 요청 상한 포화로 누적 {concurrency_rejected}건이 HTTP 429로 거부됐습니다. burst뿐 아니라 느린 요청이 슬롯을 오래 점유해도 발생합니다.",
            "request_admission_concurrency")
    if session and isinstance(bytes_rejected, int) and not isinstance(bytes_rejected, bool) and bytes_rejected > 0:
        add("warn", "프록시 본문 메모리 예산 초과",
            f"진행 중 요청 본문 합계가 설정된 바이트 예산을 넘어 {bytes_rejected}건이 HTTP 503으로 거부됐습니다. 큰 본문·동시 업로드와 proxy RSS를 확인하세요.",
            "request_admission_bytes")

    # RetryHealth threshold: a session that has exhausted the retry budget is a person's
    # problem, not a health row. rate_limited above is the sharper signal for 429; the
    # count-based threshold catches repeated non-429 failures, so a one-off retry never warns.
    retries = (metrics or {}).get("retries") if isinstance(metrics, dict) else None
    if (isinstance(retries, int) and retries >= RETRY_FAILURE_THRESHOLD
            and not any(alert.get("code") == "session_rate_limited" for alert in alerts)):
        add("warn", "세션 연속 실패",
            f"이 세션에서 공급자 재시도가 {retries}회 쌓였습니다. 실패가 이어지면 회로가 열려 요청이 거부되거나 "
            "Plan으로 내려갑니다. 모델·키·한도를 확인하세요.",
            "session_repeated_failures")
    # Host pressure is sampled in the background; require two consecutive high samples to
    # avoid alerting on brief scheduler spikes. These signals distinguish host pressure from
    # request-count/payload-size admission rejections; they do not claim which resource caused
    # a particular rejected request.
    host = _USAGE_STATS.get("host_resources") if isinstance(_USAGE_STATS.get("host_resources"), dict) else {}
    if session:
        cpu = host.get("cpu_percent")
        memory = host.get("memory_percent")
        if host.get("cpu_error") is None and type(cpu) in (int, float) and host.get("cpu_high_streak", 0) >= 2:
            add("warn", "호스트 CPU 사용률 높음",
                f"호스트 CPU가 최근 표본에서 {cpu:.1f}%로 높게 지속됐습니다. 요청 거부의 원인이라고 단정할 수는 없지만 동시 요청·프로세스별 RSS를 함께 확인하세요.",
                "host_cpu_pressure")
        if host.get("memory_error") is None and type(memory) in (int, float) and host.get("memory_high_streak", 0) >= 2:
            add("warn", "호스트 메모리 사용률 높음",
                f"호스트 메모리가 최근 표본에서 {memory:.1f}%로 높게 지속됐습니다. 프록시 RSS와 다른 앱의 사용량을 비교하세요.",
                "host_memory_pressure")

    # A configured external service whose session never attempted it is easy to misread as a
    # routing fault; native-only features keep such requests on Plan by design.
    routes = (metrics or {}).get("routes") if isinstance(metrics, dict) else None
    reasons = (metrics or {}).get("reasons") if isinstance(metrics, dict) else None
    if session and session.get("provider") in ("openrouter", "local", "cli") and isinstance(routes, dict):
        plan_routes = routes.get("plan") if type(routes.get("plan")) is int else 0
        external_routes = routes.get("external") if type(routes.get("external")) is int else 0
        native = reasons.get("native_feature") if isinstance(reasons, dict) and type(reasons.get("native_feature")) is int else 0
        if plan_routes >= 5 and external_routes == 0 and native >= plan_routes:
            add("warn", "Plan 전용 기능으로 우회 중",
                f"이 세션에서 외부 시도 없이 {plan_routes}건이 모두 Plan으로 처리됐습니다. "
                "요청 모델과 native_feature 세부 사유를 확인하세요. Opus·Haiku·Fable과 미지원 네이티브 요청은 Plan을 사용할 수 있습니다. "
                "Local·OpenRouter 호환 모드는 네이티브 예외의 Plan 전환도 차단합니다.",
                "session_plan_only")
    process_health = (metrics or {}).get("process") if isinstance(metrics, dict) else None
    if session and isinstance(process_health, dict):
        lag = process_health.get("eventLoopLagMs")
        lag = lag if isinstance(lag, dict) else {}
        p95 = lag.get("p95Ms")
        if isinstance(p95, (int, float)) and p95 >= 250:
            add("warn", "프록시 이벤트 루프 지연",
                f"이벤트 루프 지연 p95가 {p95:.0f}ms입니다. 본문 파싱·검증·로그 같은 프록시 자체 작업이 "
                "요청 처리를 막고 있을 수 있습니다(업스트림 지연과 별개).",
                "proxy_event_loop_lag")
        rss = process_health.get("rssBytes")
        if isinstance(rss, (int, float)) and rss >= 1536 * 1024 * 1024:
            add("warn", "프록시 메모리 사용량",
                f"프록시 RSS가 {rss / (1024 * 1024):.0f}MB입니다. 긴 세션·큰 요청으로 메모리가 증가했는지 확인하세요.",
                "proxy_memory_high")
    return alerts


def status_report(include_usage=False, offline=False, block_version=False):
    """Compact machine-readable status for scripts and agents.

    Routing state comes from ``.route.log``. Online checks also authenticate the
    loopback proxy and fetch the OpenRouter key limit when applicable; offline
    checks do neither. Token totals are opt-in because they scan transcripts.
    ``block_version`` is for the CLI: git startup costs about a second on Windows,
    so the HTTP handler leaves the version read on its background path.
    """
    now = datetime.now(timezone.utc)
    session, metrics = _live_session(offline=offline)
    routing = _current_routing(parse_route_log(), session, metrics, now=now)
    provider, config, model = _display_service(routing, session)
    account, pricing = _service_finances(provider, config, model, offline=offline,
                                       include_pricing=include_usage)
    usage = _empty_usage()
    if provider == "cli":
        model = ((metrics or {}).get("configuration") or {}).get("model")
    if include_usage:
        # Every connection's tokens come from session records; cost provenance stays per model.
        usage = scan_sessions(pricing=pricing)
    alerts = build_alerts(routing, usage, account, pricing)
    insights = build_insights(routing, usage, account, pricing, metrics=metrics)
    last = routing.get("last") or {}
    critical = any(alert["level"] == "critical" for alert in alerts)
    stale = proxy_stale(routing)
    report = {
        "ok": not critical and not stale and routing["state"] in ("external", "idle"),
        "state": routing["state"],
        "proxy_stale": stale,
        "provider": last.get("provider"),
        "provider_service": provider,
        "reason": last.get("reason"),
        "detail": last.get("detail"),
        "model": last.get("model"),
        "last_event_age_seconds": last.get("age_seconds"),
        "proxy_started_at": routing.get("proxy_started_at"),
        "window_minutes": routing.get("window_minutes"),
        "window_counts": routing.get("counts"),
        "connection_counts": routing.get("providers"),
        "window_truncated": routing.get("truncated"),
        "plan_reasons": routing.get("plan_reasons"),
        "failures": routing.get("failures"),
        "models": routing.get("models"),
        "request_shapes": routing.get("shapes"),
        "alerts": alerts,
        "insights": insights,
        "summary": summary_line(routing, usage, account, insights, live=None if offline else bool(session)),
        "summary_parts": summary_segments(routing, usage, account, insights, live=None if offline else bool(session)),
        "account": {name: account.get(name) for name in
                    ("ok", "error", "limit_usd", "spent_usd", "remaining_usd", "resets_at")},
        "config": {"model": model, "route_log_exists": ROUTE_LOG.is_file(),
                   "route_log": str(ROUTE_LOG), "proxy_stale": proxy_stale(routing),
                   "proxy_code": routing.get("proxy_code"),
                   "code_modified_at": (code_modified_at().isoformat(timespec="seconds")
                                        if code_modified_at() else None)},
        "providers": provider_states(),
        "active_session": session,
        # The HTTP path must never wait for git; an explicit CLI read passes block_version.
        "version": routeVersion.local_info(blocking=block_version),
        "generated_at": now.isoformat(timespec="seconds"),
    }
    if include_usage:
        report["usage"] = {"today": usage["today"], "cost_usd": usage["cost_usd"],
                           "cost": usage.get("cost"),
                           "cache_write_1h": usage.get("cache_write_1h"),
                           "today_cache_write_1h": usage.get("today_cache_write_1h"),
                           "today_external_cache_hit_percent": usage.get("today_external_cache_hit_percent"),
                           "session_count": usage["session_count"]}
    return report


def status_exit_code(report):
    """0 healthy, 2 currently on Plan, 3 critical alert, 4 no routing record yet."""
    if (any(alert["level"] == "critical" for alert in report.get("alerts") or [])
            or report.get("proxy_stale") is True or report.get("config", {}).get("proxy_stale") is True):
        return 3
    if report.get("state") == "plan":
        return 2
    if report.get("state") == "unknown":
        return 4
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Loopback dashboard and settings for RouteYard")
    parser.add_argument("--host", default="127.0.0.1", help="Loopback address to bind")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Port to listen on")
    parser.add_argument("--refresh", type=int, default=3, help="Seconds between background scans")
    parser.add_argument("--status", action="store_true", help="Print one JSON status report and exit")
    parser.add_argument("--version", action="store_true",
                        help="Print the running version and update state, then exit")
    parser.add_argument("--json", action="store_true",
                        help="With --version: print the full JSON document instead of a summary")
    parser.add_argument("--usage", action="store_true", help="Include token and cost totals (slower)")
    parser.add_argument("--offline", action="store_true", help="Skip OpenRouter calls and live proxy checks")
    parser.add_argument("--pretty", action="store_true", help="Indent the status report")
    parser.add_argument("--allow-port-fallback", action="store_true",
                        help="Pick a free port instead of failing when the requested port is busy")
    parser.add_argument("--no-takeover", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--watchdog-seconds", type=int, default=None, metavar="SECONDS",
                        help="Tick due triggers every SECONDS while the dashboard runs "
                             f"({watchdog.MIN_INTERVAL_SECONDS}..{watchdog.MAX_INTERVAL_SECONDS}, "
                             "0 disables; default 60)")
    parser.add_argument("--stop", action="store_true",
                        help="Stop only the dashboard recorded in .dashboard.pid")
    parser.add_argument("--open", dest="open_page", nargs="?", const="settings", default=None,
                        metavar="PAGE", help="Open this dashboard page in the browser (default: settings)")
    args = parser.parse_args(argv)
    if TOKEN_PATH.exists():
        manifestStore.restrict_to_owner(TOKEN_PATH)
    if args.stop:
        record = _read_pid_record()
        if not record:
            print(json.dumps({"stopped": False, "reason": "no_record"}))
            return 1
        host = "::1" if record.get("host") == "::1" else "127.0.0.1"
        if not _port_open(record["port"], host):
            # The recorded instance is gone (crash or reboot): drop the stale record instead
            # of signalling a PID that may now belong to an unrelated process.
            _remove_pid_record(record)
            print(json.dumps({"stopped": False, "reason": "stale_record", "pid": record.get("pid")}))
            return 1
        verdict = _verify_pid_record(record)
        if verdict != "verified":
            # Never signal a pid that is not provably the recorded dashboard. The record is
            # reported (not deleted) and the next start overwrites it.
            print(json.dumps({"stopped": False, **_refusal_report(record, verdict)}))
            return 1
        try:
            os.kill(record["pid"], signal.SIGTERM)
        except OSError as error:
            print(json.dumps({"stopped": False, "pid": record["pid"], "reason": str(error)}))
            return 1
        print(json.dumps({"stopped": True, "pid": record["pid"], "port": record["port"]}))
        return 0
    if args.version:
        # The explicit command may wait: a person asked for the answer, not for a badge.
        report = routeVersion.version_report(refresh=True, include_update=not args.offline,
                                             async_update=False, blocking=True)
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2 if args.pretty else None))
        else:
            print(routeVersion.summarize(report))
        return 0
    if args.status:
        report = status_report(include_usage=args.usage, offline=args.offline, block_version=True)
        print(json.dumps(report, ensure_ascii=False, indent=2 if args.pretty else None))
        return status_exit_code(report)
    if args.host not in ("127.0.0.1", "::1", "localhost"):
        raise SystemExit("Bind a loopback address only")
    serve(args.host, args.port, args.refresh, allow_fallback=args.allow_port_fallback,
          open_page=args.open_page, no_takeover=args.no_takeover,
          watchdog_seconds=(watchdog.DEFAULT_INTERVAL_SECONDS if args.watchdog_seconds is None
                            else args.watchdog_seconds))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
