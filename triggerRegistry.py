# SPDX-License-Identifier: MIT
"""Local triggers: when this machine should hand an agent work nobody asked for.

A proactive agent needs a clock that is not a chat turn. This module owns the small,
explicit trigger list a user keeps — an interval, a daily time, or a weekly time on chosen
days — and answers the only two questions a scheduler asks: *which slot is due now* and
*when is the next one*.

Design rules, chosen for the failure modes of an unattended clock:

* Slots are wall-clock identities, not "now + interval". A tick that runs late, or twice,
  must resolve to the same slot string so a durable ledger can claim it once.
* Catch-up is bounded to the most recent missed slot. A laptop that was asleep for a day
  produces one pending run, not twenty-four.
* Only the standard library and local time. No timezone database: the local zone is what a
  user means by "02:30", and a repeated hour during a DST fall-back cannot create two
  distinct slots because a slot is minute-resolution wall-clock text.
* Unknown keys are refused. A typo that silently disables a trigger costs more than a
  rejected save.
"""
import json
import re
from datetime import datetime, time as clock_time, timedelta
from pathlib import Path

import brandNames
import manifestStore

ROOT = Path(__file__).resolve().parent
MANIFEST_NAME = "routeyard.triggers.json"
EXAMPLE_NAME = "routeyard.triggers.example.json"
MANIFEST_VERSION = 1
INBOX_NAME = ".openclaude-trigger-inbox.jsonl"

MAX_TRIGGERS = 32
MAX_NAME = 64
MAX_PROMPT = 4000
MAX_TITLE = 200
MIN_INTERVAL_MINUTES = 5
MAX_INTERVAL_MINUTES = 7 * 24 * 60
MAX_CATCH_UP_SLOTS = 1

NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
CLOCK_PATTERN = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
KINDS = ("interval", "daily", "weekly")
TRIGGER_KEYS = frozenset({"name", "enabled", "kind", "every_minutes", "at", "days",
                          "action", "description", "created_at"})
ACTION_KEYS = frozenset({"prompt", "title"})
DOCUMENT_KEYS = frozenset({"version", "triggers"})


class TriggerError(Exception):
    """A trigger list that cannot be used, with a stable code the UI can translate."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


def manifest_path(path=None):
    return Path(path) if path is not None else brandNames.data_path(ROOT, MANIFEST_NAME)


def _text(value, field, limit):
    if not isinstance(value, str):
        raise TriggerError("trigger_invalid", f"{field}_type")
    if len(value) > limit:
        raise TriggerError("trigger_invalid", f"{field}_too_long")
    if any(character in value for character in "\x00\r"):
        raise TriggerError("trigger_invalid", f"{field}_control_character")
    return value.strip()


def _clock(text):
    match = CLOCK_PATTERN.match(text or "")
    if not match:
        raise TriggerError("trigger_invalid", "at")
    return clock_time(int(match.group(1)), int(match.group(2)))


def normalize_trigger(raw, *, label="trigger"):
    """Return one validated trigger, or raise TriggerError."""
    if not isinstance(raw, dict):
        raise TriggerError("trigger_invalid", label)
    unknown = set(raw) - TRIGGER_KEYS
    if unknown:
        raise TriggerError("trigger_invalid", f"{label}.{sorted(unknown)[0]}_unknown")
    name = raw.get("name")
    if not isinstance(name, str) or not NAME_PATTERN.match(name):
        raise TriggerError("trigger_invalid", f"{label}.name")
    kind = raw.get("kind")
    if kind not in KINDS:
        raise TriggerError("trigger_invalid", f"{label}.kind")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise TriggerError("trigger_invalid", f"{label}.enabled")
    description = _text(raw.get("description", ""), "description", MAX_TITLE)
    created_at = raw.get("created_at")
    if created_at is not None:
        if not isinstance(created_at, str):
            raise TriggerError("trigger_invalid", f"{label}.created_at")
        try:
            created_at = _local(datetime.fromisoformat(created_at)).isoformat()
        except ValueError:
            raise TriggerError("trigger_invalid", f"{label}.created_at") from None
    action = raw.get("action")
    if not isinstance(action, dict):
        raise TriggerError("trigger_invalid", f"{label}.action")
    unknown_action = set(action) - ACTION_KEYS
    if unknown_action:
        raise TriggerError("trigger_invalid", f"{label}.action.{sorted(unknown_action)[0]}_unknown")
    prompt = _text(action.get("prompt"), "action.prompt", MAX_PROMPT)
    if not prompt:
        raise TriggerError("trigger_invalid", "action.prompt_empty")
    title = _text(action.get("title", ""), "action.title", MAX_TITLE) or name
    trigger = {"name": name, "kind": kind, "enabled": enabled, "description": description,
               "action": {"prompt": prompt, "title": title}}
    if created_at is not None:
        # The arming instant: a trigger created at 07:00 may fire today at 08:00, and one
        # created at 09:00 must not fire the 08:00 slot it never saw.
        trigger["created_at"] = created_at
    if kind == "interval":
        minutes = raw.get("every_minutes")
        if isinstance(minutes, bool) or not isinstance(minutes, int):
            raise TriggerError("trigger_invalid", f"{label}.every_minutes")
        if not MIN_INTERVAL_MINUTES <= minutes <= MAX_INTERVAL_MINUTES:
            raise TriggerError("trigger_invalid", f"{label}.every_minutes_range")
        trigger["every_minutes"] = minutes
    else:
        trigger["at"] = _clock(raw.get("at")).strftime("%H:%M")
        if kind == "weekly":
            days = raw.get("days")
            if not isinstance(days, list) or not days:
                raise TriggerError("trigger_invalid", f"{label}.days")
            if len(days) > 7:
                raise TriggerError("trigger_invalid", f"{label}.days_too_many")
            checked = []
            for day in days:
                if not isinstance(day, str) or day.casefold() not in DAYS:
                    raise TriggerError("trigger_invalid", f"{label}.days_item")
                folded = day.casefold()
                if folded in checked:
                    raise TriggerError("trigger_invalid", f"{label}.days_duplicate")
                checked.append(folded)
            trigger["days"] = [day for day in DAYS if day in checked]
    return trigger


def normalize_triggers(raw_triggers):
    if not isinstance(raw_triggers, list):
        raise TriggerError("trigger_invalid", "triggers")
    if len(raw_triggers) > MAX_TRIGGERS:
        raise TriggerError("trigger_invalid", "triggers_too_many")
    triggers, seen = [], set()
    for index, raw in enumerate(raw_triggers):
        trigger = normalize_trigger(raw, label=f"triggers[{index}]")
        if trigger["name"] in seen:
            raise TriggerError("trigger_invalid", f"triggers[{index}].name_duplicate")
        seen.add(trigger["name"])
        triggers.append(trigger)
    return triggers


def load_document(path=None):
    """The whole manifest; a missing file means "no triggers", not an error."""
    document = manifestStore.read_json(manifest_path(path), error=TriggerError)
    if document is None:
        return {"version": MANIFEST_VERSION, "triggers": []}
    unknown = set(document) - DOCUMENT_KEYS
    if unknown:
        raise TriggerError("manifest_invalid", f"{sorted(unknown)[0]}_unknown")
    version = document.get("version")
    if version != MANIFEST_VERSION or isinstance(version, bool):
        raise TriggerError("manifest_invalid", "version")
    return {"version": MANIFEST_VERSION,
            "triggers": normalize_triggers(document.get("triggers", []))}


def dump_document(document):
    """The exact text a save writes, so a test can assert on the stored form."""
    stored = {"version": MANIFEST_VERSION,
              "triggers": normalize_triggers(document.get("triggers", []))}
    return json.dumps(stored, ensure_ascii=False, indent=2) + "\n"


def save_document(document, path=None):
    return manifestStore.write_text(manifest_path(path), dump_document(document))


def exclusive(path=None):
    """Serialise read-modify-write cycles across dashboard processes."""
    return manifestStore.lock(manifest_path(path), error=TriggerError)


def find_trigger(triggers, name):
    for trigger in triggers:
        if trigger["name"] == name:
            return trigger
    return None


def add_trigger(triggers, entry):
    trigger = normalize_trigger({**entry, "created_at": _local(None).isoformat()}
                                if isinstance(entry, dict) and "created_at" not in entry
                                else entry)
    if find_trigger(triggers, trigger["name"]) is not None:
        raise TriggerError("trigger_exists", trigger["name"])
    return triggers + [trigger]


def update_trigger(triggers, name, entry):
    """Merge a partial edit; an omitted field keeps its stored value."""
    current = find_trigger(triggers, name)
    if current is None:
        raise TriggerError("trigger_not_found", name)
    entry = dict(entry) if isinstance(entry, dict) else {}
    entry.pop("name", None)
    kind = entry.get("kind", current["kind"])
    if kind != current["kind"]:
        # A different kind means a different field set; keeping `at` while switching to an
        # interval (or the reverse) would be refused as a stray field.
        merged = {key: current[key] for key in ("enabled", "description", "action",
                                                          "created_at")
                  if key in current}
        merged.update(entry)
        if isinstance(entry.get("action"), dict):
            merged["action"] = {**current.get("action", {}), **entry["action"]}
    else:
        merged = {**current, **entry}
        if isinstance(merged.get("action"), dict) and isinstance(current.get("action"), dict):
            merged["action"] = {**current["action"], **merged["action"]}
    merged["name"] = current["name"]
    merged["kind"] = kind
    updated = normalize_trigger(merged, label=name)
    return [updated if trigger["name"] == name else trigger for trigger in triggers]


def remove_trigger(triggers, name):
    if find_trigger(triggers, name) is None:
        raise TriggerError("trigger_not_found", name)
    return [trigger for trigger in triggers if trigger["name"] != name]


def set_enabled(triggers, name, enabled):
    if not isinstance(enabled, bool):
        raise TriggerError("trigger_invalid", "enabled")
    current = find_trigger(triggers, name)
    if current is None:
        raise TriggerError("trigger_not_found", name)
    return [{**trigger, "enabled": enabled} if trigger["name"] == name else trigger
            for trigger in triggers]


# ---------------------------------------------------------------------------
# Schedule: the two questions a scheduler asks


def _local(moment):
    """A timezone-aware local datetime, whatever the caller passed."""
    if moment is None:
        return datetime.now().astimezone()
    if moment.tzinfo is None:
        return moment.astimezone()
    return moment.astimezone()


def _at(moment, clock):
    return moment.replace(hour=clock.hour, minute=clock.minute, second=0, microsecond=0)


def next_slot(trigger, after):
    """The first scheduled instant strictly after ``after``."""
    after = _local(after)
    if trigger["kind"] == "interval":
        minutes = trigger["every_minutes"]
        # Interval slots are anchored to the epoch minute so the identity survives a restart.
        step = minutes * 60
        epoch = int(after.timestamp())
        slot = (epoch // step) * step + step
        return datetime.fromtimestamp(slot, tz=after.tzinfo)
    clock = _clock(trigger["at"])
    if trigger["kind"] == "daily":
        candidate = _at(after, clock)
        if candidate <= after:
            candidate += timedelta(days=1)
        return candidate
    wanted = [DAYS.index(day) for day in trigger["days"]]
    candidate = _at(after, clock)
    for offset in range(0, 8):
        moment = candidate + timedelta(days=offset)
        if moment <= after:
            continue
        if moment.weekday() in wanted:
            return moment
    return candidate + timedelta(days=7)


def slot_id(moment):
    """The durable identity of a slot: minute-resolution local wall clock."""
    return _local(moment).replace(second=0, microsecond=0).isoformat()


def due_slots(trigger, now, *, last_slot=None, limit=MAX_CATCH_UP_SLOTS):
    """The slots a single tick should act on, oldest first.

    Without ``last_slot`` the trigger counts as armed now, so creating a daily 02:30 entry
    at 09:00 does not immediately fire the slot that passed while the entry did not exist.
    With it, every missed slot is enumerable, and only the newest ``limit`` are returned: a
    machine that was off for a day produces one pending run, not a burst.
    """
    if not trigger.get("enabled", True):
        return []
    now = _local(now)
    if last_slot is None:
        previous = now
    else:
        try:
            previous = _local(datetime.fromisoformat(last_slot))
        except (TypeError, ValueError):
            raise TriggerError("trigger_invalid", "last_slot") from None
    missed, cursor = [], previous
    while True:
        following = next_slot(trigger, cursor)
        if following > now:
            break
        missed.append(following)
        cursor = following
        if len(missed) > 4096:
            # A pathological manifest (a 5-minute interval with a year-old slot) must not
            # spin; the newest slots are what matter.
            missed = missed[-limit:]
            break
    return missed[-limit:] if limit else missed


def describe(trigger):
    """One line a person can read, used by the dashboard and the session index."""
    if trigger["kind"] == "interval":
        return f"every {trigger['every_minutes']} min"
    if trigger["kind"] == "daily":
        return f"daily at {trigger['at']}"
    return "weekly at " + trigger["at"] + " on " + ", ".join(trigger["days"])


def schedule_view(triggers, now=None):
    """Each trigger with the two instants a dashboard wants to show."""
    now = _local(now)
    rows = []
    for trigger in triggers:
        upcoming = next_slot(trigger, now) if trigger.get("enabled", True) else None
        rows.append({**trigger, "schedule": describe(trigger),
                     "next_slot": upcoming.isoformat() if upcoming is not None else None})
    return rows
