# SPDX-License-Identifier: MIT
"""Inbound webhooks: let an external event hand the scheduler one task.

The scheduler already answers "which slot is due now". This module answers a different
question: a CI job, a chat message, or a cron on another machine just said *run this now*.
It is the receiving half of that bridge and nothing more:

* A local manifest (``openclaude.webhooks.json``) lists the hooks. Each hook carries a
  shared secret, the trigger name it feeds, the task text to queue, its own rate limit, and
  an ``enabled`` switch so one noisy hook can be stopped without touching the receiver.
  A hook may also carry a ``template`` that names a scalar from the JSON body, so an event
  can say *which* pull request to review instead of always queueing the same sentence.
* A request is authenticated with an HMAC-SHA256 over the **raw body** and, when the
  caller supplies one, a timestamp that must be close to now. Verification is constant
  time, and neither the secret nor the body is ever echoed in a refusal.
* A per-hook sliding-minute window lives in a small JSON state file written through
  ``manifestStore``, so the limit survives a restart and cannot grow without bound.
* A successful request is appended to the *existing* scheduler inbox with
  ``scheduler.append_inbox``; this module never invents a second queue.

The manifest is data, so the same two rules the other registries use apply here: unknown
keys are refused (a typo must not silently switch a control off) and every read path
redacts the secret. The secret is only ever read internally to verify a signature.

Refusal codes are returned by ``accept`` instead of raised, because an HTTP handler has to
render them. ``WebhookError`` is reserved for an edit that cannot be applied and for
unexpected storage faults in the read/write helpers.
"""
import hashlib
import hmac
import json
import math
import re
import secrets
from datetime import datetime
from pathlib import Path

import manifestStore
import scheduler

ROOT = Path(__file__).resolve().parent
MANIFEST_NAME = "openclaude.webhooks.json"
STATE_NAME = ".openclaude-webhook-state.json"
MANIFEST_VERSION = 1
STATE_VERSION = 1

# The manifest is small: 32 hooks with a 4 KiB task each still fits comfortably.
MAX_MANIFEST_BYTES = 256 * 1024
MAX_STATE_BYTES = 128 * 1024
MAX_HOOKS = 32
MIN_SECRET = 16
MAX_SECRET = 256
MAX_TASK = 4000
# A template may name `{{body.a.b}}`, `{{hook}}`, `{{trigger}}` and `{{received_at}}`. The
# whole body is deliberately not available: this text becomes the prompt of an unattended
# run, so a template is a place to *name* a value from the event, not to forward a document.
MAX_TEMPLATE = 2000
MAX_TEMPLATE_VALUE = 200
MAX_TEMPLATE_DEPTH = 6
TEMPLATE_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z0-9_.\[\]-]{1,64})\s*\}\}")
TEMPLATE_SCALARS = frozenset({"hook", "trigger", "received_at"})
MAX_TRIGGER = 32
MIN_REQUESTS_PER_MINUTE = 1
MAX_REQUESTS_PER_MINUTE = 120
DEFAULT_REQUESTS_PER_MINUTE = 10
MAX_BODY_BYTES = 64 * 1024
DEFAULT_TOLERANCE_SECONDS = 300.0
RATE_WINDOW_SECONDS = 60.0
MAX_STORED_STAMPS = MAX_REQUESTS_PER_MINUTE
MAX_COUNTER = 1_000_000_000
REDACTED = "[redacted]"
ACCEPTED = "accepted"
DEFAULT_TRIGGER = "webhook"

ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
TRIGGER_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")
TIMESTAMP_PART = re.compile(r"(?:^|[,;])\s*(?:t|timestamp|ts)\s*=", re.IGNORECASE)

HOOK_KEYS = frozenset({"id", "secret", "trigger", "task", "template",
                       "max_requests_per_minute", "created_at", "enabled"})
DOCUMENT_KEYS = frozenset({"version", "enabled", "hooks"})

SIGNATURE_HEADER = "x-openclaude-signature"
TIMESTAMP_HEADER = "x-openclaude-timestamp"
# GitHub-style and generic names are accepted too; the value format is the same.
SIGNATURE_HEADERS = (SIGNATURE_HEADER, "x-hub-signature-256", "x-webhook-signature")
TIMESTAMP_HEADERS = (TIMESTAMP_HEADER, "x-webhook-timestamp")

REFUSAL_CODES = frozenset({
    "webhook_disabled", "webhook_hook_disabled", "webhook_unknown_hook",
    "webhook_unauthorized", "webhook_too_large", "webhook_rate_limited", "webhook_stale",
    "webhook_invalid", "manifest_missing", "manifest_invalid", "manifest_too_large",
    "storage_unavailable",
})


class WebhookError(Exception):
    """A hook edit or manifest read that cannot be applied, with a stable code."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


class _Outcome:
    """The reason behind a verification; ``accept`` needs the code, callers do not."""

    __slots__ = ("ok", "code", "timestamp")

    def __init__(self, ok, code=None, timestamp=None):
        self.ok, self.code, self.timestamp = bool(ok), code, timestamp

    def __bool__(self):
        return self.ok


def manifest_path(path=None):
    return Path(path) if path is not None else ROOT / MANIFEST_NAME


def state_path(path=None):
    """The rate-limit/counter file sits beside its manifest, under its own lock."""
    return manifest_path(path).with_name(STATE_NAME)


# ---------------------------------------------------------------------------
# Small shared helpers


def _local(moment):
    """A timezone-aware local datetime for the injected clock."""
    if moment is None:
        return datetime.now().astimezone()
    if not isinstance(moment, datetime):
        raise WebhookError("webhook_invalid", "now")
    return moment.astimezone()


def _stamp(moment):
    try:
        return moment.timestamp()
    except (OverflowError, OSError, ValueError):
        raise WebhookError("webhook_invalid", "now") from None


def _stable_code(code):
    """Keep a known refusal code; anything else means the storage path failed."""
    return code if code in REFUSAL_CODES else "storage_unavailable"


def _body_bytes(raw_body):
    """The exact bytes a signature covers; a str is UTF-8, as every caller writes it."""
    if isinstance(raw_body, str):
        return raw_body.encode("utf-8")
    if isinstance(raw_body, (bytes, bytearray, memoryview)):
        return bytes(raw_body)
    return None


def _header(headers, names):
    """Case-insensitive lookup over a mapping or a sequence of pairs."""
    if headers is None:
        return None
    wanted = {name.lower() for name in names}
    items = getattr(headers, "items", None)
    source = items() if callable(items) else headers
    try:
        pairs = iter(source)
    except TypeError:
        return None
    for item in pairs:
        try:
            key, value = item
        except (TypeError, ValueError):
            continue
        if isinstance(key, bytes):
            key = key.decode("latin-1", "replace")
        if not isinstance(key, str) or key.lower() not in wanted:
            continue
        if isinstance(value, bytes):
            value = value.decode("latin-1", "replace")
        if isinstance(value, str):
            return value
    return None


def _has_timestamp_part(signature):
    return isinstance(signature, str) and TIMESTAMP_PART.search(signature) is not None


def _parse_signature(value):
    """``(hex_digest, timestamp)`` from ``hex``, ``sha256=hex`` or ``t=...,sha256=hex``.

    ``None`` means the header is malformed. Refusing an unknown scheme is deliberate: a
    typo such as ``sha265=`` must not fall through to "no signature supplied".
    """
    if isinstance(value, bytes):
        value = value.decode("latin-1", "replace")
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    signature, timestamp = None, None
    for part in (item.strip() for item in re.split(r"[,;]", text) if item.strip()):
        field, separator, raw = part.partition("=")
        if separator:
            field, raw = field.strip().lower(), raw.strip()
            if field in ("t", "timestamp", "ts"):
                if timestamp is not None:
                    return None
                try:
                    timestamp = float(raw)
                except ValueError:
                    return None
                if not math.isfinite(timestamp):
                    return None
            elif field in ("sha256", "v1", "v0", "sig", "signature"):
                if signature is not None:
                    return None
                signature = raw
            else:
                return None
        else:
            if signature is not None:
                return None
            signature = part
    if signature is None:
        return None
    if signature.lower().startswith("sha256="):
        signature = signature[7:]
    if not HEX64.match(signature):
        return None
    return signature.lower(), timestamp


# ---------------------------------------------------------------------------
# Verification


def _verify(secret, raw_body, signature_header, *, now, tolerance_seconds):
    if not isinstance(secret, str) or not secret:
        return _Outcome(False, "webhook_invalid")
    if isinstance(tolerance_seconds, bool) or not isinstance(tolerance_seconds, (int, float)):
        raise WebhookError("webhook_invalid", "tolerance_seconds")
    tolerance = float(tolerance_seconds)
    if not math.isfinite(tolerance) or tolerance < 0:
        raise WebhookError("webhook_invalid", "tolerance_seconds")
    body = _body_bytes(raw_body)
    if body is None:
        return _Outcome(False, "webhook_invalid")
    if signature_header is None:
        return _Outcome(False, "webhook_unauthorized")
    if isinstance(signature_header, bytes):
        try:
            signature_header = signature_header.decode("ascii")
        except UnicodeDecodeError:
            return _Outcome(False, "webhook_invalid")
    if not isinstance(signature_header, str):
        return _Outcome(False, "webhook_invalid")
    if not signature_header.strip():
        return _Outcome(False, "webhook_unauthorized")
    parsed = _parse_signature(signature_header)
    if parsed is None:
        return _Outcome(False, "webhook_invalid")
    signature, timestamp = parsed
    if timestamp is not None:
        current = _stamp(_local(now))
        if abs(current - timestamp) > tolerance:
            return _Outcome(False, "webhook_stale", timestamp)
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(digest, signature):
        return _Outcome(False, "webhook_unauthorized", timestamp)
    return _Outcome(True, None, timestamp)


def verify_hook(secret, raw_body, signature_header, *, now,
                tolerance_seconds=DEFAULT_TOLERANCE_SECONDS):
    """True when the header authenticates the raw body with ``secret``.

    Accepts a bare hex digest, ``sha256=<hex>``, or a header that also carries
    ``t=<unix>``. A timestamp is only checked when it is supplied; a signature by itself
    remains valid, which is what a caller that already bounds replay elsewhere needs.
    """
    return bool(_verify(secret, raw_body, signature_header, now=now,
                        tolerance_seconds=tolerance_seconds))


# ---------------------------------------------------------------------------
# Manifest validation


def _text(value, field, limit, *, allow_empty=False):
    if not isinstance(value, str):
        raise WebhookError("manifest_invalid", field)
    if len(value) > limit:
        raise WebhookError("manifest_invalid", f"{field}_too_long")
    if any(character in value for character in "\x00\r"):
        raise WebhookError("manifest_invalid", f"{field}_control_character")
    text = value.strip()
    if not text and not allow_empty:
        raise WebhookError("manifest_invalid", f"{field}_empty")
    return text


def _placeholders(template):
    return [match.group(1) for match in TEMPLATE_PLACEHOLDER.finditer(template)]


def _placeholder_ok(name):
    """``{{hook}}`` style scalars, or ``{{body.a.b}}`` reaching a scalar by dotted path."""
    root, _, rest = name.partition(".")
    if root in TEMPLATE_SCALARS:
        return not rest
    if root != "body" or not rest:
        return False
    parts = rest.split(".")
    if len(parts) > MAX_TEMPLATE_DEPTH:
        return False
    return all(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", part) for part in parts)


def _scalar_at(node, parts):
    for part in parts:
        if isinstance(node, dict):
            node = node.get(part)
        elif isinstance(node, list) and part.isdigit():
            index = int(part)
            node = node[index] if 0 <= index < len(node) else None
        else:
            return None
    return node


def _printable(text):
    return "".join(character for character in text
                   if ord(character) >= 32 or character in "\n\t")


def _template_value(value):
    """One event value as text: scalars only, bounded, and never a nested document."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return _printable(value)[:MAX_TEMPLATE_VALUE]
    return ""


def render_template(hook, body, moment):
    """The prompt for one accepted request, or the hook's fixed task when it has no template.

    Extraction is deliberately narrow. The body is attacker-controlled text that ends up as
    the prompt of an unattended run, so a template can name a scalar (``{{body.issue.title}}``)
    but cannot forward the document or reach a header. A missing value renders empty, and a
    template that renders empty falls back to the task rather than queueing a blank prompt.
    """
    template = hook.get("template") or ""
    if not template:
        return hook["task"]
    try:
        parsed = json.loads(body.decode("utf-8")) if body else None
    except (UnicodeDecodeError, ValueError):
        parsed = None
    fixed = {"hook": hook["id"], "trigger": hook["trigger"] or DEFAULT_TRIGGER,
             "received_at": _local(moment).isoformat()}

    def replace(match):
        name = match.group(1)
        root, _, rest = name.partition(".")
        if root in TEMPLATE_SCALARS:
            return fixed.get(root, "")
        return _template_value(_scalar_at(parsed, rest.split(".")))

    rendered = _printable(TEMPLATE_PLACEHOLDER.sub(replace, template)).strip()
    return rendered[:MAX_TASK] or hook["task"]


def normalize_hook(raw, *, label="hook", now=None):
    """One validated hook; ``now`` stamps ``created_at`` when the caller omits it."""
    if not isinstance(raw, dict):
        raise WebhookError("manifest_invalid", label)
    unknown = set(raw) - HOOK_KEYS
    if unknown:
        raise WebhookError("manifest_invalid", f"{label}.{sorted(unknown)[0]}_unknown")
    hook_id = raw.get("id")
    if not isinstance(hook_id, str) or not ID_PATTERN.match(hook_id):
        raise WebhookError("manifest_invalid", f"{label}.id")
    secret = raw.get("secret")
    if not isinstance(secret, str):
        raise WebhookError("manifest_invalid", f"{label}.secret")
    if len(secret) < MIN_SECRET:
        raise WebhookError("manifest_invalid", f"{label}.secret_too_short")
    if len(secret) > MAX_SECRET:
        raise WebhookError("manifest_invalid", f"{label}.secret_too_long")
    if any(ord(character) < 32 or ord(character) == 127 for character in secret):
        raise WebhookError("manifest_invalid", f"{label}.secret_control_character")
    trigger = _text(raw.get("trigger", ""), f"{label}.trigger", MAX_TRIGGER, allow_empty=True)
    if trigger and not TRIGGER_PATTERN.match(trigger):
        raise WebhookError("manifest_invalid", f"{label}.trigger")
    task = _text(raw.get("task"), f"{label}.task", MAX_TASK)
    template = _text(raw.get("template", ""), f"{label}.template", MAX_TEMPLATE,
                     allow_empty=True)
    for name in _placeholders(template):
        if not _placeholder_ok(name):
            raise WebhookError("manifest_invalid", f"{label}.template_placeholder")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise WebhookError("manifest_invalid", f"{label}.enabled")
    per_minute = raw.get("max_requests_per_minute", DEFAULT_REQUESTS_PER_MINUTE)
    if isinstance(per_minute, bool) or not isinstance(per_minute, int):
        raise WebhookError("manifest_invalid", f"{label}.max_requests_per_minute")
    if not MIN_REQUESTS_PER_MINUTE <= per_minute <= MAX_REQUESTS_PER_MINUTE:
        raise WebhookError("manifest_invalid", f"{label}.max_requests_per_minute_range")
    created_at = raw.get("created_at")
    if created_at is None:
        if now is None:
            raise WebhookError("manifest_invalid", f"{label}.created_at")
        created_at = _local(now).isoformat()
    else:
        if not isinstance(created_at, str):
            raise WebhookError("manifest_invalid", f"{label}.created_at")
        try:
            created_at = _local(datetime.fromisoformat(created_at)).isoformat()
        except (TypeError, ValueError):
            raise WebhookError("manifest_invalid", f"{label}.created_at") from None
    return {"id": hook_id, "secret": secret, "trigger": trigger, "task": task,
            "template": template, "enabled": enabled,
            "max_requests_per_minute": per_minute, "created_at": created_at}


def normalize_hooks(raw_hooks):
    if not isinstance(raw_hooks, list):
        raise WebhookError("manifest_invalid", "hooks")
    if len(raw_hooks) > MAX_HOOKS:
        raise WebhookError("manifest_invalid", "hooks_too_many")
    hooks, seen = [], set()
    for index, raw in enumerate(raw_hooks):
        hook = normalize_hook(raw, label=f"hooks[{index}]")
        if hook["id"] in seen:
            raise WebhookError("manifest_invalid", f"hooks[{index}].id_duplicate")
        seen.add(hook["id"])
        hooks.append(hook)
    return hooks


def _empty_document():
    return {"version": MANIFEST_VERSION, "enabled": False, "hooks": []}


def _read(path=None):
    """The validated manifest, or None when the file does not exist yet."""
    target = manifest_path(path)
    try:
        document = manifestStore.read_json(target, limit=MAX_MANIFEST_BYTES,
                                           error=WebhookError)
    except WebhookError as error:
        if error.code in ("manifest_unreadable", "manifest_busy"):
            raise WebhookError("storage_unavailable") from None
        raise
    if document is None:
        return None
    unknown = set(document) - DOCUMENT_KEYS
    if unknown:
        raise WebhookError("manifest_invalid", f"{sorted(unknown)[0]}_unknown")
    version = document.get("version")
    if version != MANIFEST_VERSION or isinstance(version, bool):
        raise WebhookError("manifest_invalid", "version")
    enabled = document.get("enabled", False)
    if not isinstance(enabled, bool):
        raise WebhookError("manifest_invalid", "enabled")
    return {"version": MANIFEST_VERSION, "enabled": enabled,
            "hooks": normalize_hooks(document.get("hooks", []))}


def _save(document, path=None):
    stored = {"version": MANIFEST_VERSION, "enabled": bool(document["enabled"]),
              "hooks": normalize_hooks(document["hooks"])}
    try:
        manifestStore.write_json(manifest_path(path), stored)
    except OSError:
        raise WebhookError("storage_unavailable") from None


def _mutate(path, change):
    """Read-modify-write one manifest under the cross-process lock."""
    target = manifest_path(path)
    try:
        with manifestStore.lock(target, error=WebhookError):
            document = _read(target)
            if document is None:
                document = _empty_document()
            result = change(document)
            _save(document, target)
            return result
    except WebhookError as error:
        if error.code == "manifest_busy":
            raise WebhookError("storage_unavailable") from None
        raise
    except OSError:
        raise WebhookError("storage_unavailable") from None


def _find(hooks, hook_id):
    if not isinstance(hook_id, str):
        return None
    for hook in hooks:
        if hook["id"] == hook_id:
            return hook
    return None


def _view(hook):
    """The only shape a read path may return: the secret is a fixed placeholder."""
    return {"id": hook["id"], "secret": REDACTED, "trigger": hook["trigger"],
            "task": hook["task"], "template": hook.get("template") or "",
            "enabled": bool(hook.get("enabled", True)),
            "max_requests_per_minute": hook["max_requests_per_minute"],
            "created_at": hook["created_at"]}


# ---------------------------------------------------------------------------
# Rate limiting and counters


def _empty_state():
    return {"version": STATE_VERSION, "hooks": {}}


def _count(value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return min(value, MAX_COUNTER)


def _bump(row, key):
    row[key] = min(_count(row.get(key, 0)) + 1, MAX_COUNTER)


def _read_state(target):
    """A corrupt state file is treated as empty: it must never brick the receiver.

    The manifest is the authority; this file only remembers a sliding window and counters.
    """
    try:
        document = manifestStore.read_json(target, limit=MAX_STATE_BYTES, error=WebhookError)
    except (WebhookError, OSError):
        return _empty_state()
    if not isinstance(document, dict):
        return _empty_state()
    raw_hooks = document.get("hooks")
    state = _empty_state()
    if not isinstance(raw_hooks, dict):
        return state
    for hook_id, raw in raw_hooks.items():
        if not isinstance(hook_id, str) or not isinstance(raw, dict):
            continue
        row = {"accepted": _count(raw.get("accepted")), "refused": _count(raw.get("refused")),
               "recent": []}
        last_used = raw.get("last_used_at")
        if (isinstance(last_used, (int, float)) and not isinstance(last_used, bool)
                and math.isfinite(float(last_used))):
            row["last_used_at"] = float(last_used)
        last_code = raw.get("last_refused_code")
        if isinstance(last_code, str) and last_code in REFUSAL_CODES:
            row["last_refused_code"] = last_code
        recent = raw.get("recent")
        if isinstance(recent, list):
            stamps = []
            for value in recent:
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    continue
                seconds = float(value)
                if math.isfinite(seconds):
                    stamps.append(seconds)
            row["recent"] = sorted(stamps)[-MAX_STORED_STAMPS:]
        state["hooks"][hook_id] = row
    return state


def _write_state(target, state):
    try:
        manifestStore.write_json(target, state)
    except OSError:
        raise WebhookError("storage_unavailable") from None


def _mutate_state(target, change):
    try:
        with manifestStore.lock(target, error=WebhookError):
            state = _read_state(target)
            result = change(state)
            _write_state(target, state)
            return result
    except WebhookError as error:
        if error.code == "manifest_busy":
            raise WebhookError("storage_unavailable") from None
        raise
    except OSError:
        raise WebhookError("storage_unavailable") from None


def _prune_hooks(state, hook_ids):
    """Only hooks the manifest still lists keep state; a removed hook cannot accumulate."""
    wanted = set(hook_ids)
    for hook_id in list(state["hooks"]):
        if hook_id not in wanted:
            del state["hooks"][hook_id]
    if len(state["hooks"]) > MAX_HOOKS:
        for hook_id in list(state["hooks"])[:len(state["hooks"]) - MAX_HOOKS]:
            del state["hooks"][hook_id]


def _row(state, hook_id):
    return state["hooks"].setdefault(hook_id, {"accepted": 0, "refused": 0, "recent": []})


def _admit(hook, stamp, path, hook_ids):
    """Consume one slot of the hook's sliding minute; False when the window is full.

    The stamp is written *before* the signature is checked, so the stored window is what
    the limiter counts. A request refused for being over the limit does not extend the
    window, which would let a flood keep a legitimate caller locked out forever.
    """
    limit = hook["max_requests_per_minute"]

    def change(state):
        _prune_hooks(state, hook_ids)
        row = _row(state, hook["id"])
        row["recent"] = [seconds for seconds in row["recent"]
                         if 0 <= stamp - seconds < RATE_WINDOW_SECONDS]
        row["recent"] = row["recent"][-MAX_STORED_STAMPS:]
        if len(row["recent"]) >= limit:
            _bump(row, "refused")
            row["last_refused_code"] = "webhook_rate_limited"
            return False
        row["recent"].append(stamp)
        return True

    return _mutate_state(state_path(path), change)


def _note(hook_id, *, accepted, code, stamp, path, hook_ids):
    def change(state):
        _prune_hooks(state, hook_ids)
        row = _row(state, hook_id)
        if accepted:
            _bump(row, "accepted")
            row["last_used_at"] = stamp
        else:
            _bump(row, "refused")
            row["last_refused_code"] = code

    return _mutate_state(state_path(path), change)


def _note_safely(hook_id, *, accepted, code, stamp, path, hook_ids):
    """Counters are telemetry: a failure here must not change the request outcome."""
    try:
        _note(hook_id, accepted=accepted, code=code, stamp=stamp, path=path,
              hook_ids=hook_ids)
    except WebhookError:
        pass


def _forget_hook(hook_id, path):
    def change(state):
        state["hooks"].pop(hook_id, None)

    try:
        _mutate_state(state_path(path), change)
    except WebhookError:
        pass


# ---------------------------------------------------------------------------
# Edits the dashboard offers


def list_view(*, path=None):
    """Every hook in stored order, with the secret replaced by a placeholder.

    A list rather than a document: ``status`` owns the manifest-level flag and counters,
    and a caller that only draws the table cannot accidentally post a secret back.
    """
    document = _read(path)
    if document is None:
        return []
    return [_view(hook) for hook in document["hooks"]]


def get_hook(hook_id, *, path=None):
    """One redacted hook, or None. This is a read path, so it never returns the secret."""
    document = _read(path)
    if document is None:
        return None
    hook = _find(document["hooks"], hook_id)
    return None if hook is None else _view(hook)


def add_hook(entry, *, path=None, now=None):
    """Add one hook under the manifest lock; returns the redacted entry."""
    if not isinstance(entry, dict):
        raise WebhookError("manifest_invalid", "hook")
    hook = normalize_hook(entry, now=_local(now))

    def change(document):
        if len(document["hooks"]) >= MAX_HOOKS:
            raise WebhookError("manifest_invalid", "hooks_too_many")
        if _find(document["hooks"], hook["id"]) is not None:
            raise WebhookError("hook_exists", hook["id"])
        document["hooks"].append(hook)

    _mutate(path, change)
    return _view(hook)


def update_hook(hook_id, entry, *, path=None, now=None):
    """Merge a partial edit; omitted fields (including the secret) keep their value.

    ``id`` and ``created_at`` are identities, not editable fields, and an unknown key in
    ``entry`` is refused by the same validation a save uses.
    """
    if not isinstance(entry, dict):
        raise WebhookError("manifest_invalid", "hook")

    def change(document):
        current = _find(document["hooks"], hook_id)
        if current is None:
            raise WebhookError("hook_not_found", hook_id)
        merged = {**current, **entry}
        merged["id"] = current["id"]
        merged["created_at"] = current["created_at"]
        if "secret" not in entry:
            merged["secret"] = current["secret"]
        updated = normalize_hook(merged, label=hook_id)
        document["hooks"] = [updated if hook["id"] == hook_id else hook
                             for hook in document["hooks"]]
        return updated

    return _view(_mutate(path, change))


def remove_hook(hook_id, *, path=None):
    """Delete one hook; its counters/window are dropped with it."""
    def change(document):
        if _find(document["hooks"], hook_id) is None:
            raise WebhookError("hook_not_found", hook_id)
        document["hooks"] = [hook for hook in document["hooks"] if hook["id"] != hook_id]

    _mutate(path, change)
    _forget_hook(hook_id, path)
    return True


def set_enabled(enabled, *, path=None):
    """Turn the receiver on or off as a whole; a disabled receiver refuses before HMAC."""
    if not isinstance(enabled, bool):
        raise WebhookError("manifest_invalid", "enabled")

    def change(document):
        document["enabled"] = enabled
        return enabled

    return _mutate(path, change)


# ---------------------------------------------------------------------------
# The request path


def _refused(code, moment):
    return {"ok": False, "code": code, "task_id": None, "entry": None,
            "at": moment.isoformat()}


def _task_entry(hook, moment, stamp, body):
    return {"id": secrets.token_hex(8),
            "trigger": hook["trigger"] or DEFAULT_TRIGGER,
            "slot": moment.replace(second=0, microsecond=0).isoformat(),
            "title": f"Webhook {hook['id']}",
            "prompt": render_template(hook, body, moment),
            "created_at": stamp,
            "delivered_at": None,
            "source": "webhook",
            "hook": hook["id"]}


def accept(hook_id, raw_body, headers, *, path=None, inbox=None, now=None):
    """Authenticate one request and queue its task; refusals come back as values.

    Order matters and is deliberate: the receiver must be enabled, the hook must exist and
    that hook must be enabled *before* the body or the signature is looked at, so a disabled
    hook neither runs HMAC nor consumes its sliding minute. The payload cap comes next, then
    the hook's sliding minute, then the signature, and only then the one inbox append.
    """
    moment = _local(now)
    stamp = _stamp(moment)
    if not isinstance(hook_id, str) or not hook_id:
        return _refused("webhook_unknown_hook", moment)
    try:
        document = _read(path)
    except WebhookError as error:
        return _refused(_stable_code(error.code), moment)
    if document is None:
        return _refused("manifest_missing", moment)
    if not document["enabled"]:
        return _refused("webhook_disabled", moment)
    hook = _find(document["hooks"], hook_id)
    if hook is None:
        return _refused("webhook_unknown_hook", moment)
    hook_ids = [item["id"] for item in document["hooks"]]
    if not hook.get("enabled", True):
        _note_safely(hook["id"], accepted=False, code="webhook_hook_disabled", stamp=stamp,
                     path=path, hook_ids=hook_ids)
        return _refused("webhook_hook_disabled", moment)

    body = _body_bytes(raw_body)
    if body is None:
        _note_safely(hook["id"], accepted=False, code="webhook_invalid", stamp=stamp,
                     path=path, hook_ids=hook_ids)
        return _refused("webhook_invalid", moment)
    if len(body) > MAX_BODY_BYTES:
        _note_safely(hook["id"], accepted=False, code="webhook_too_large", stamp=stamp,
                     path=path, hook_ids=hook_ids)
        return _refused("webhook_too_large", moment)

    try:
        allowed = _admit(hook, stamp, path, hook_ids)
    except WebhookError:
        return _refused("storage_unavailable", moment)
    if not allowed:
        return _refused("webhook_rate_limited", moment)

    signature = _header(headers, SIGNATURE_HEADERS)
    timestamp_header = _header(headers, TIMESTAMP_HEADERS)
    if (signature is not None and timestamp_header is not None
            and not _has_timestamp_part(signature)):
        signature = f"t={timestamp_header};{signature}"
    outcome = _verify(hook["secret"], body, signature, now=moment,
                      tolerance_seconds=DEFAULT_TOLERANCE_SECONDS)
    if not outcome:
        code = _stable_code(outcome.code or "webhook_unauthorized")
        _note_safely(hook["id"], accepted=False, code=code, stamp=stamp,
                     path=path, hook_ids=hook_ids)
        return _refused(code, moment)

    entry = _task_entry(hook, moment, stamp, body)
    try:
        target_inbox = scheduler.inbox_path(path) if inbox is None else Path(inbox)
    except (TypeError, ValueError):
        _note_safely(hook["id"], accepted=False, code="storage_unavailable", stamp=stamp,
                     path=path, hook_ids=hook_ids)
        return _refused("storage_unavailable", moment)
    try:
        # append_inbox is the scheduler's own writer; the lock only serialises the
        # read-modify-write so two webhook requests in flight cannot drop one task.
        with manifestStore.lock(target_inbox, error=WebhookError):
            scheduler.append_inbox(entry, target_inbox)
    except (OSError, scheduler.SchedulerError, WebhookError):
        _note_safely(hook["id"], accepted=False, code="storage_unavailable", stamp=stamp,
                     path=path, hook_ids=hook_ids)
        return _refused("storage_unavailable", moment)

    _note_safely(hook["id"], accepted=True, code=None, stamp=stamp,
                 path=path, hook_ids=hook_ids)
    return {"ok": True, "code": ACCEPTED, "task_id": entry["id"], "entry": entry,
            "at": moment.isoformat(), "hook_id": hook["id"]}


# ---------------------------------------------------------------------------
# Dashboard status


def _iso_seconds(seconds, timezone):
    if seconds is None:
        return None
    try:
        return datetime.fromtimestamp(seconds, tz=timezone).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def status(*, path=None, now=None):
    """Enabled flag, hooks, and each hook's last used instant and counters.

    A missing manifest is an empty receiver, not an error. A broken one is reported as
    ``ok: False`` with the same code ``accept`` would return, so a dashboard can draw it.
    """
    moment = _local(now)
    payload = {"ok": True, "at": moment.isoformat(), "present": False, "enabled": False,
               "hook_count": 0, "hooks": []}
    try:
        document = _read(path)
    except WebhookError as error:
        payload.update(ok=False, code=_stable_code(error.code))
        return payload
    if document is None:
        return payload
    state = _read_state(state_path(path))
    rows = []
    for hook in document["hooks"]:
        counters = state["hooks"].get(hook["id"], {})
        rows.append({**_view(hook),
                     "last_used_at": _iso_seconds(counters.get("last_used_at"),
                                                  moment.tzinfo),
                     "accepted": _count(counters.get("accepted", 0)),
                     "refused": _count(counters.get("refused", 0)),
                     "last_refused_code": counters.get("last_refused_code")})
    payload.update(present=True, enabled=document["enabled"], hook_count=len(rows),
                   hooks=rows)
    return payload
