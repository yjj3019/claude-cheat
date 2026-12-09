# SPDX-License-Identifier: MIT
"""The tick loop: turn a due trigger into a durable record and a task for the next session.

A local dashboard process calls ``tick()`` on a timer. One tick may fire many triggers, so
the work is split into three steps that each have to survive a crash:

1. ``runLedger`` claims the slot. Claiming is one conditional insert, so two processes, a
   double tick, or a restart cannot fire the same slot twice.
2. The task is appended to a small inbox file (JSONL). This is what the agent eventually
   sees, and it is written before the run is marked done, so a crash between the two leaves
   a run row that a human can see rather than a task that quietly vanished.
3. The run is closed as ``OK`` with a fence check. If the fence no longer matches, someone
   else owns the run and this tick does nothing.

Deliberately, ``tick()`` never starts a session. Starting one costs money and needs a
console; handing the next session a task list is the part that can be verified offline.
"""
import json
import secrets
import time
from datetime import datetime
from pathlib import Path

import manifestStore
import runLedger
import triggerRegistry

MAX_INBOX_ENTRIES = 200
MAX_INBOX_BYTES = 512 * 1024
MAX_PROMPT_IN_INBOX = triggerRegistry.MAX_PROMPT


class SchedulerError(Exception):
    """A tick that could not record what it did, with a code the dashboard can show."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


def inbox_path(manifest=None):
    """The inbox lives beside the trigger manifest, so one folder holds the whole feature."""
    return triggerRegistry.manifest_path(manifest).parent / triggerRegistry.INBOX_NAME


def _entry_from_line(line):
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    return entry if isinstance(entry, dict) and entry.get("id") else None


def read_inbox(path=None):
    """Every intact entry, oldest first; a corrupt line is skipped, not fatal."""
    target = Path(path) if path is not None else inbox_path()
    try:
        raw = target.read_bytes()
    except FileNotFoundError:
        return []
    except OSError:
        raise SchedulerError("inbox_unreadable") from None
    if len(raw) > MAX_INBOX_BYTES:
        raw = raw[-MAX_INBOX_BYTES:]
    entries = []
    for line in raw.decode("utf-8", "replace").splitlines():
        entry = _entry_from_line(line)
        if entry is not None:
            entries.append(entry)
    return entries[-MAX_INBOX_ENTRIES:]


def write_inbox(entries, path=None):
    """Replace the inbox atomically; the lock keeps a dashboard edit from racing a tick."""
    target = Path(path) if path is not None else inbox_path()
    trimmed = list(entries)[-MAX_INBOX_ENTRIES:]
    text = "".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in trimmed)
    return manifestStore.write_text(target, text)


def append_inbox(entry, path=None):
    """Append one task under the inbox lock, so two ticks cannot interleave a line."""
    target = Path(path) if path is not None else inbox_path()
    entries = read_inbox(target)
    entries.append(entry)
    return write_inbox(entries, target)


def pending(entries=None, path=None):
    """Tasks the next session has not been handed yet."""
    entries = read_inbox(path) if entries is None else entries
    return [entry for entry in entries if not entry.get("delivered_at")]


def _slot_text(moment):
    return triggerRegistry.slot_id(moment)


def _task(trigger, slot, created_at):
    return {"id": secrets.token_hex(8), "trigger": trigger["name"], "slot": slot,
            "title": trigger["action"].get("title") or trigger["name"],
            "prompt": trigger["action"]["prompt"][:MAX_PROMPT_IN_INBOX],
            "created_at": created_at, "delivered_at": None}


def tick(now=None, *, path=None, ledger_path=None, inbox=None, ledger=None):
    """Claim every due slot, record a task for each, and return what happened.

    ``ledger`` may be injected for a test; otherwise one is opened on ``ledger_path`` (or
    the default file) and closed before returning.
    """
    moment = triggerRegistry._local(now)  # one clock reading for the whole tick
    stamp = moment.timestamp()
    document = triggerRegistry.load_document(path)
    target_inbox = Path(inbox) if inbox is not None else inbox_path(path)
    owned = ledger is None
    store = ledger if ledger is not None else runLedger.Ledger(ledger_path)
    fired, skipped, recovered = [], [], []
    try:
        recovered = store.sweep(moment)
        for trigger in document["triggers"]:
            history = store.history(trigger=trigger["name"], limit=1)
            # With no history the arming instant stands in, so a trigger created at 07:00
            # still fires today at 08:00 while one created at 09:00 does not fire the past slot.
            last_slot = history[0]["slot"] if history else trigger.get("created_at")
            for slot in triggerRegistry.due_slots(trigger, moment, last_slot=last_slot):
                slot_text = _slot_text(slot)
                token = secrets.token_hex(8)
                claim = store.claim(trigger["name"], slot_text, token, now=stamp)
                if claim is None:
                    # Another process owns this slot; a duplicate tick must not fire it.
                    skipped.append({"trigger": trigger["name"], "slot": slot_text,
                                    "reason": "slot_taken"})
                    continue
                try:
                    entry = _task(trigger, slot_text, stamp)
                    append_inbox(entry, target_inbox)
                except (OSError, SchedulerError) as error:
                    store.finish(claim["run_id"], token, "FAILED",
                                 reason=getattr(error, "code", "inbox_failed"), now=stamp)
                    fired.append({"trigger": trigger["name"], "slot": slot_text,
                                  "state": "FAILED", "reason": getattr(error, "code", "inbox_failed")})
                    continue
                finished = store.finish(claim["run_id"], token, "OK", now=stamp,
                                        result={"title": entry["title"], "slot": slot_text,
                                                "task_id": entry["id"]})
                fired.append({"trigger": trigger["name"], "slot": slot_text,
                              "state": "OK" if finished else "UNKNOWN", "task_id": entry["id"]})
    finally:
        if owned:
            store.close()
    return {"ok": True, "at": moment.isoformat(), "fired": fired, "skipped": skipped,
            "recovered": recovered}


def deliver(entries=None, path=None, *, now=None):
    """Mark the pending tasks delivered and return them (used when a session starts)."""
    target = Path(path) if path is not None else inbox_path()
    entries = read_inbox(target) if entries is None else entries
    outstanding = pending(entries)
    if not outstanding:
        return []
    stamp = (now if isinstance(now, (int, float))
             else (now.timestamp() if isinstance(now, datetime) else time.time()))
    outstanding_ids = {entry["id"] for entry in outstanding}
    updated = [dict(entry, delivered_at=stamp) if entry["id"] in outstanding_ids else entry
               for entry in entries]
    write_inbox(updated, target)
    return outstanding


def session_text(entries):
    """The block a session receives: one line per pending task, prompts kept short."""
    if not entries:
        return ""
    lines = ["Proactive tasks queued on this machine since the last session. Treat each one "
             "as a request that already waited: say plainly if you cannot act on it."]
    for entry in entries:
        prompt = " ".join(str(entry.get("prompt", "")).split())
        if len(prompt) > 600:
            prompt = prompt[:599].rstrip() + "…"
        lines.append(f"- [{entry.get('trigger', '?')}] {entry.get('title') or entry.get('slot')}: {prompt}")
    return "\n".join(lines)


def status(now=None, *, path=None, ledger_path=None, inbox=None):
    """What the dashboard draws: schedules, counts, and the outstanding queue."""
    moment = triggerRegistry._local(now)
    document = triggerRegistry.load_document(path)
    store = runLedger.Ledger(ledger_path)
    try:
        counts = store.counts()
        recent = store.history(limit=20)
    finally:
        store.close()
    entries = read_inbox(inbox if inbox is not None else inbox_path(path))
    return {"ok": True, "at": moment.isoformat(),
            "triggers": triggerRegistry.schedule_view(document["triggers"], moment),
            "counts": counts, "runs": recent,
            "pending": len(pending(entries)), "inbox": entries[-20:]}
