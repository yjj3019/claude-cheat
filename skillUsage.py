# SPDX-License-Identifier: MIT
"""Skill usage evidence: what a session actually read, not what was offered.

``skillRegistry`` knows what is installed and ``session_text`` knows what was offered. Neither
can say whether the model ever used a skill. The proxy watches every request it routes: a
``Skill`` tool call names a skill, and a ``Read`` whose file is a ``SKILL.md`` names the folder
that holds it. For each one it appends a short line to
``.usage-stats/instances/<id>/skills.jsonl``, so the dashboard can show "read 3 times, last
yesterday" next to a skill instead of a guess.

The reader is deliberately conservative, because the events are files on disk:

* every field is validated and a name must pass the registry's own pattern, so an event can
  never point at a path or carry free text into the page;
* the scan is bounded by instance count, bytes per file, total events and the number of names,
  so a corrupt or huge file cannot stall a page render;
* events older than :data:`RETENTION_DAYS` are ignored, matching the instance sweep;
* nothing but the aggregate leaves this module - the per-event rows are never returned.

Usage evidence is advisory. It says a session *read* a skill, never that the skill helped, and
a missing row means "no evidence", not "not used": a session that read a skill in its last turn
only shows up on the next request.
"""
import datetime as dt
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
INSTANCE_ROOT = (".usage-stats", "instances")
EVENTS_NAME = "skills.jsonl"
SCHEMA_VERSION = 1
VIA = ("skill", "read")
# ``skill`` is the tool a session calls on purpose; ``read`` is a file it opened. Both count,
# but the stronger one is what the summary reports as the last way the skill was used.
VIA_RANK = {"read": 1, "skill": 2}
NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
INSTANCE_PATTERN = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
MAX_INSTANCES = 32
MAX_FILE_BYTES = 512 * 1024
MAX_LINE_BYTES = 512
MAX_EVENTS = 20000
MAX_NAMES = 200
RETENTION_DAYS = 30


def instances_root(root=None):
    """The folder that holds one directory per routed session."""
    return Path(root or ROOT).joinpath(*INSTANCE_ROOT)


def _safe_directory(path):
    """A directory we may scan: not a link or junction, so a scan cannot leave the tree."""
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        return False
    return path.is_dir()


def _instance_directories(base, *, limit=MAX_INSTANCES):
    """Newest instances first; a machine with many sessions must not make this unbounded."""
    if not _safe_directory(base):
        return []
    found = []
    try:
        entries = list(base.iterdir())
    except OSError:
        return []
    for entry in entries:
        if not INSTANCE_PATTERN.match(entry.name) or not _safe_directory(entry):
            continue
        try:
            found.append((entry.stat().st_mtime, entry))
        except OSError:
            continue
    found.sort(key=lambda pair: pair[0], reverse=True)
    return [entry for _mtime, entry in found[:limit]]


def _moment(value):
    """An ISO instant, normalized to local time; anything unparseable is not evidence."""
    if not isinstance(value, str) or not value or len(value) > 40:
        return None
    try:
        moment = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment.astimezone()


def _event(row, instance):
    """One validated event, or ``None``. Unknown keys are ignored, not trusted."""
    if not isinstance(row, dict):
        return None
    if row.get("schema_version") != SCHEMA_VERSION:
        return None
    if row.get("instance_id") != instance:
        return None
    name = row.get("name")
    via = row.get("via")
    if not isinstance(name, str) or not NAME_PATTERN.match(name):
        return None
    if via not in VIA:
        return None
    at = _moment(row.get("at"))
    if at is None:
        return None
    return {"name": name, "via": via, "at": at}


def _read_events(path, instance, *, cutoff, today):
    """Yield the events this file could contribute, bounded by bytes and count."""
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_FILE_BYTES + 1)
    except OSError:
        return [], False
    truncated = len(raw) > MAX_FILE_BYTES
    # A half-written last line is normal (the proxy appends); it is dropped, not an error.
    lines = raw[:MAX_FILE_BYTES].split(b"\n")
    if truncated and lines:
        lines.pop()
    events = []
    for line in lines:
        if not line.strip() or len(line) > MAX_LINE_BYTES:
            continue
        try:
            row = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            continue
        event = _event(row, instance)
        if event is None or event["at"] < cutoff or event["at"] > today:
            continue
        events.append(event)
        if len(events) >= MAX_EVENTS:
            return events, True
    return events, truncated


def _fold(event, row):
    """Fold one sighting into a skill's row; the strongest evidence wins for ``via``."""
    row["count"] += 1
    if event["via"] == "skill":
        row["invoked"] += 1
    if row["_first"] is None or event["at"] < row["_first"]:
        row["_first"] = event["at"]
    if row["_last"] is None or event["at"] > row["_last"]:
        row["_last"] = event["at"]
    row["_rank"] = max(row["_rank"], VIA_RANK[event["via"]])


def summary(*, root=None, now=None, known=None, limit=MAX_NAMES):
    """Per-skill evidence: counts, the first and last sighting, and how it was used.

    ``known`` restricts the answer to the skills that are installed right now, so evidence for
    a skill the user deleted does not linger on the page. The result is JSON-safe as-is.
    """
    moment = now.astimezone() if isinstance(now, dt.datetime) else dt.datetime.now().astimezone()
    cutoff = moment - dt.timedelta(days=RETENTION_DAYS)
    wanted = None if known is None else {str(name).casefold() for name in known}
    rows, total, scanned, truncated = {}, 0, 0, False
    for directory in _instance_directories(instances_root(root)):
        scanned += 1
        events, cut = _read_events(directory / EVENTS_NAME, directory.name, cutoff=cutoff,
                                   today=moment)
        truncated = truncated or cut
        for event in events:
            if wanted is not None and event["name"].casefold() not in wanted:
                continue
            rows.setdefault(event["name"], {"count": 0, "invoked": 0, "via": None,
                                            "first_at": None, "last_at": None,
                                            "_first": None, "_last": None, "_rank": 0})
            _fold(event, rows[event["name"]])
            total += 1
            if len(rows) > limit:
                break
    skills = {}
    for name, row in list(rows.items())[:limit]:
        skills[name] = {"count": row["count"], "invoked": row["invoked"],
                        "via": "skill" if row["_rank"] >= VIA_RANK["skill"] else "read",
                        "first_at": row["_first"].isoformat() if row["_first"] else None,
                        "last_at": row["_last"].isoformat() if row["_last"] else None}
    return {"ok": True, "skills": skills, "events": total, "instances": scanned,
            "truncated": truncated or len(rows) > limit, "error": None}
