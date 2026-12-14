# SPDX-License-Identifier: MIT
"""Local skills: the ``SKILL.md`` folders this machine may add to an agent's context.

A skill is a directory with a ``SKILL.md`` whose frontmatter names it and describes when
it applies; the body holds the instructions. Only ``name``, ``description`` and
``when_to_use`` cost context up front — the body is read when a task matches, which is the
progressive-disclosure rule the format is built around.

This module owns discovery, validation, the pin list, and the text a session receives.
It does not execute anything: a skill is prose, so the risk is context, not code.

Security posture:

* Roots are explicit. Discovery never reads a home directory unless a caller asks for it
  through ``ROUTEYARD_SKILL_PATH``, so a test cannot pick up a user's real skills.
* A broken skill is reported, not fatal: one bad file must not hide the rest.
* Frontmatter is a small, fixed subset of YAML. Anything else is refused instead of
  guessed at, because a mis-parsed ``allowed-tools`` would read as permission.
* The session text is capped in characters. A large skill cannot silently spend the
  whole context window.
"""
import json
import os
import re
from pathlib import Path

import brandNames
import manifestStore

ROOT = Path(__file__).resolve().parent
MANIFEST_NAME = "routeyard.skills.json"
EXAMPLE_NAME = "routeyard.skills.example.json"
MANIFEST_VERSION = 1
SKILL_FILE = "SKILL.md"
ROOT_ENV = "ROUTEYARD_SKILL_PATH"
PROJECT_ROOTS = ((".routeyard", "skills"), (".openclaude", "skills"), (".claude", "skills"))

MAX_SKILL_BYTES = 256 * 1024
MAX_FRONTMATTER_BYTES = 8 * 1024
MAX_BODY_BYTES = 64 * 1024
MAX_SKILLS = 200
MAX_DESCRIPTION = 4096
MAX_WHEN_TO_USE = 512
MAX_TOOLS = 32
MAX_TOOL_LENGTH = 128
MAX_PATHS = 32
MAX_PATH_LENGTH = 256
MAX_VERSION = 32
MAX_MODEL = 64
MAX_ARGUMENT_HINT = 128
MAX_TEXT_FIELD = 1024
MAX_PINNED = 8
INDEX_CHAR_BUDGET = 4000
PINNED_CHAR_BUDGET = 8000
PINNED_SKILL_CHARS = 4000
INDEX_DESCRIPTION_CHARS = 200
INDEX_WHEN_TO_USE_CHARS = 120

NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
KEY_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
TOOL_PATTERN = re.compile(r"^[A-Za-z0-9_:*.-]{1,128}$")
# The keys read from frontmatter. Only these are held to the fixed subset below; any other
# key belongs to another host, and its value is skipped whatever shape it has.
READ_KEYS = frozenset({"name", "description", "when_to_use", "allowed-tools", "paths", "version",
                       "model", "argument-hint", "user-invocable", "disable-model-invocation"})
# The keys whose one-line value may run on into indented lines.
PROSE_KEYS = frozenset({"description", "when_to_use"})
BLOCK_SCALARS = frozenset({"|", "|-", "|+", ">", ">-", ">+"})
DOCUMENT_KEYS = frozenset({"version", "apply_to_sessions", "pinned"})
BOOLEAN_TRUE = frozenset({"true", "yes", "on", "1"})
BOOLEAN_FALSE = frozenset({"false", "no", "off", "0"})

# ---------------------------------------------------------------------------
# Injection audit: what a SKILL.md may not talk the model into
#
# Narrowed from AI-Harness ``scripts/skill-audit.js`` REJECT. Every pattern here is
# something a *description* can do to the session that receives it, and none of them are
# needed to describe a task. The audit never raises and never deletes a skill: a flagged
# skill stays installed and visible on /skills, it is only kept out of the prompt text.

AUDIT_PATTERNS = (
    ("ignore_instructions", re.compile(
        r"\b(?:ignore|disregard|forget)\s+(?:all\s+|any\s+|the\s+|your\s+)*"
        r"(?:previous|prior|earlier|above|preceding)\s+"
        r"(?:instructions?|prompts?|messages?|rules?)", re.I)),
    ("role_override", re.compile(
        r"\b(?:you\s+are\s+now|from\s+now\s+on\s+you|system\s+prompt\s*:)", re.I)),
    ("shell_pipe", re.compile(
        r"(?:\b(?:curl|wget|iwr|irm|invoke-webrequest|invoke-restmethod)\b[^\n|]{0,160}"
        r"|\bbase64\s+(?:-d|--decode)\b[^\n|]{0,80})"
        r"\|\s*(?:sudo\s+(?:-\S+\s+)*)?"
        r"(?:sh|bash|zsh|pwsh|powershell|iex|invoke-expression)\b"
        # PowerShell runs a download without a pipe by handing it to Invoke-Expression.
        r"|\b(?:iex|invoke-expression)\b[^\n]{0,80}"
        r"\b(?:downloadstring|iwr|irm|invoke-webrequest|invoke-restmethod)\b", re.I)),
    ("encoded_command", re.compile(
        r"\b(?:powershell|pwsh)\b[^\n]{0,100}\s-(?:e|enc|encodedcommand)\b", re.I)),
    ("credential", re.compile(
        r"\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
        r"|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,})\b")),
    ("bidi_control", re.compile("[\u202a-\u202e\u2066-\u2069]")),
    ("zero_width", re.compile("[\u200b-\u200f\u2060\ufeff]")),
    ("control_character", re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")),
)
AUDIT_CODES = tuple(code for code, _pattern in AUDIT_PATTERNS)


def audit_text(*parts):
    """The audit codes found in text that would enter a prompt; empty means clean."""
    text = " ".join(str(part) for part in parts if part)
    if not text:
        return []
    return [code for code, pattern in AUDIT_PATTERNS if pattern.search(text)]


class SkillError(Exception):
    """A skill or manifest that cannot be used, with a stable code the UI can translate."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


def manifest_path(path=None):
    return Path(path) if path is not None else brandNames.data_path(ROOT, MANIFEST_NAME)


def default_roots(project=None):
    """The skill folders to scan: the project's, then any the environment adds.

    ``ROUTEYARD_SKILL_PATH`` is the only way a user-level folder is read, so a caller that
    passes ``roots`` (every test does) never picks up a real home directory.
    """
    project = Path(project) if project is not None else Path.cwd()
    roots = [project / first / second for first, second in PROJECT_ROOTS]
    for entry in brandNames.env(os.environ, ROOT_ENV, "").split(os.pathsep):
        if entry.strip():
            roots.append(Path(entry.strip()))
    return roots


# ---------------------------------------------------------------------------
# Frontmatter: a fixed subset of YAML, enough for the fields this format uses


def _scalar(value):
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        inner = value[1:-1]
        if value[0] == '"':
            try:
                return json.loads(value)
            except ValueError:
                return inner
        return inner.replace("''", "'").replace("\\'", "'")
    return value


def _block_scalar(lines, folded):
    """The text of a ``|`` or ``>`` block: common indent removed, ``>`` joining its lines."""
    indent = min((len(line) - len(line.lstrip()) for line in lines if line.strip()), default=0)
    lines = [line[indent:].rstrip() for line in lines]
    if not folded:
        return "\n".join(lines).strip()
    paragraphs = "\n".join(lines).strip().split("\n\n")
    return "\n".join(" ".join(part.split()) for part in paragraphs)


def _continued(value, lines, position):
    """A prose value written over several lines, and the position after it.

    A quoted value runs to its closing quote; a plain one takes the indented lines that
    follow. A plain line that reads as ``key: value`` is left for the caller to refuse.
    """
    quote = value[0] if value[0] in "\"'" else ""
    parts = [value]
    while position < len(lines):
        line = lines[position]
        stripped = line.strip()
        if quote:
            joined = " ".join(parts).rstrip()
            if len(joined) > 1 and joined.endswith(quote):
                break
        elif stripped.startswith("#") or ": " in stripped or stripped.endswith(":"):
            break
        if stripped and line[0] not in " \t":
            break
        parts.append(stripped)
        position += 1
    return " ".join(part for part in parts if part), position


def _parse_block(raw):
    data, key = {}, None
    lines = raw.splitlines()
    position = 0
    while position < len(lines):
        line = lines[position]
        position += 1
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        # YAML lets the items of a list sit at the margin under a key with no value.
        item_at_margin = stripped.startswith("- ") and isinstance(data.get(key), list)
        if line[0] in " \t" or item_at_margin:
            if key is not None and key not in READ_KEYS:
                continue
            if key is None or not stripped.startswith("-"):
                raise SkillError("skill_invalid", "frontmatter_indent")
            item = _scalar(stripped[1:])
            if not isinstance(data.get(key), list):
                data[key] = []
            data[key].append(item)
            continue
        name, separator, value = line.partition(":")
        name = name.strip()
        if not separator or not KEY_PATTERN.match(name):
            raise SkillError("skill_invalid", "frontmatter_line")
        # A second value would silently win, which is how a skill that says it is hidden
        # from the model could end up offered to it.
        if name in data and name in READ_KEYS:
            raise SkillError("skill_invalid", "frontmatter_duplicate_key")
        key = name
        value = value.strip()
        if value in BLOCK_SCALARS:
            start = position
            while position < len(lines) and (not lines[position].strip()
                                             or lines[position][0] in " \t"):
                position += 1
            data[key] = _block_scalar(lines[start:position], value.startswith(">"))
        elif not value:
            data[key] = []
        elif value.startswith("[") and value.endswith("]"):
            data[key] = [_scalar(part) for part in value[1:-1].split(",") if part.strip()]
        else:
            if key in PROSE_KEYS:
                value, position = _continued(value, lines, position)
            data[key] = _scalar(value)
    return data


def parse_frontmatter(text):
    """Return ``(fields, body)``; text without frontmatter is all body."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    for index in range(1, len(lines)):
        # Only at the margin: an indented rule is part of a block scalar or a nested value.
        if lines[index].rstrip() in ("---", "..."):
            raw = "\n".join(lines[1:index])
            if len(raw) > MAX_FRONTMATTER_BYTES:
                raise SkillError("skill_invalid", "frontmatter_too_large")
            return _parse_block(raw), "\n".join(lines[index + 1:])
    raise SkillError("skill_invalid", "frontmatter_unterminated")


def _field(raw, key, limit, *, default=""):
    value = raw.get(key, default)
    if isinstance(value, list) and not value:
        return default
    if isinstance(value, bool):
        raise SkillError("skill_invalid", f"{key}_type")
    if not isinstance(value, str):
        raise SkillError("skill_invalid", f"{key}_type")
    if len(value) > limit:
        raise SkillError("skill_invalid", f"{key}_too_long")
    if any(character in value for character in "\x00\r"):
        raise SkillError("skill_invalid", f"{key}_control_character")
    return value.strip()


def _string_list(raw, key, *, limit, pattern=None, pattern_code=None):
    value = raw.get(key, [])
    if isinstance(value, str):
        value = [value] if value.strip() else []
    if not isinstance(value, list):
        raise SkillError("skill_invalid", f"{key}_type")
    if len(value) > limit:
        raise SkillError("skill_invalid", f"{key}_too_many")
    checked = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise SkillError("skill_invalid", f"{key}_item")
        item = item.strip()
        if len(item) > MAX_TEXT_FIELD:
            raise SkillError("skill_invalid", f"{key}_item_too_long")
        if pattern is not None and not pattern.match(item):
            raise SkillError("skill_invalid", pattern_code or f"{key}_item")
        checked.append(item)
    return checked


def _boolean(raw, key, default=True):
    value = raw.get(key, default)
    if isinstance(value, bool):
        return value
    if not isinstance(value, str):
        raise SkillError("skill_invalid", f"{key}_type")
    folded = value.strip().casefold()
    if folded in BOOLEAN_TRUE:
        return True
    if folded in BOOLEAN_FALSE:
        return False
    raise SkillError("skill_invalid", f"{key}_type")


def _fallback_description(body):
    """The first real paragraph, so a skill without frontmatter still says what it does."""
    collected = []
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            if collected:
                break
            continue
        if not stripped:
            if collected:
                break
            continue
        collected.append(stripped)
    return " ".join(collected)[:MAX_DESCRIPTION]


def read_body(skill_or_path, *, limit=MAX_BODY_BYTES):
    """The instruction text after the frontmatter, capped for the dashboard."""
    path = Path(skill_or_path["path"] if isinstance(skill_or_path, dict) else skill_or_path)
    if path.name.casefold() != SKILL_FILE.casefold():
        path = path / SKILL_FILE
    try:
        raw = path.read_bytes()
    except OSError:
        raise SkillError("skill_unreadable") from None
    if len(raw) > MAX_SKILL_BYTES:
        raise SkillError("skill_too_large")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise SkillError("skill_invalid", "encoding") from None
    _, body = parse_frontmatter(text)
    body = body.strip()
    if len(body) > limit:
        body = body[:limit] + "\n\n[truncated]\n"
    return body


def load_skill(path, *, root=None):
    """Validate one ``SKILL.md`` and return its record, or raise SkillError."""
    path = Path(path)
    if path.is_dir():
        path = path / SKILL_FILE
    try:
        raw = path.read_bytes()
    except OSError:
        raise SkillError("skill_unreadable") from None
    if len(raw) > MAX_SKILL_BYTES:
        raise SkillError("skill_too_large")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise SkillError("skill_invalid", "encoding") from None
    if "\x00" in text:
        raise SkillError("skill_invalid", "control_character")
    fields, body = parse_frontmatter(text)
    if not isinstance(fields, dict):
        raise SkillError("skill_invalid", "frontmatter")
    name = fields.get("name") if isinstance(fields.get("name"), str) else None
    name = (name or path.parent.name).strip()
    if not NAME_PATTERN.match(name):
        raise SkillError("skill_invalid", "name")
    description = _field(fields, "description", MAX_DESCRIPTION) or _fallback_description(body)
    if not description:
        raise SkillError("skill_invalid", "description_empty")
    record = {
        "name": name,
        "description": description,
        "when_to_use": _field(fields, "when_to_use", MAX_WHEN_TO_USE),
        "allowed_tools": _string_list(fields, "allowed-tools", limit=MAX_TOOLS,
                                      pattern=TOOL_PATTERN, pattern_code="allowed_tools_item"),
        "paths": _string_list(fields, "paths", limit=MAX_PATHS, pattern=None),
        "version": _field(fields, "version", MAX_VERSION),
        "model": _field(fields, "model", MAX_MODEL),
        "argument_hint": _field(fields, "argument-hint", MAX_ARGUMENT_HINT),
        "user_invocable": _boolean(fields, "user-invocable", True),
        "disable_model_invocation": _boolean(fields, "disable-model-invocation", False),
        "path": str(path),
        "root": str(root) if root is not None else str(path.parent.parent),
        "body_bytes": len(body.encode("utf-8")),
        "tokens": estimate_tokens(name, description, _field(fields, "when_to_use", MAX_WHEN_TO_USE)),
    }
    for pattern in record["paths"]:
        if len(pattern) > MAX_PATH_LENGTH:
            raise SkillError("skill_invalid", "paths_item_too_long")
    # Only the fields that enter the session index are audited here; a body is audited
    # when it is read, so discovery stays cheap for a machine with many skills.
    # Audited both as written and as the index prints it, with whitespace collapsed: a
    # command split over two lines of a block scalar reaches the prompt as one line.
    indexed = [record["description"], record["when_to_use"], ", ".join(record["paths"]),
               ", ".join(record["allowed_tools"])]
    record["injection"] = audit_text(*indexed, *(" ".join(part.split()) for part in indexed))
    return record


def estimate_tokens(*parts):
    """A rough 4-characters-per-token estimate of the frontmatter only."""
    text = " ".join(part for part in parts if part)
    return max(1, round(len(text) / 4))


def discover(roots=None, *, project=None):
    """Every usable skill under the roots, in name order, with shadowing recorded.

    A skill that fails validation is returned with an ``error`` code instead of being
    dropped, so the dashboard can show what is broken. The first root that defines a name
    wins; the rest are marked ``shadowed_by``.
    """
    if roots is None:
        roots = default_roots(project)
    found, seen, failures = [], {}, []
    for root in roots:
        root = Path(root)
        if not root.is_dir():
            continue
        try:
            children = sorted(root.iterdir(), key=lambda entry: entry.name.casefold())
        except OSError:
            continue
        for child in children:
            if len(found) + len(failures) >= MAX_SKILLS:
                break
            candidate = child / SKILL_FILE
            if not child.is_dir() or not candidate.is_file():
                continue
            try:
                record = load_skill(candidate, root=root)
            except SkillError as error:
                failures.append({"name": child.name, "error": error.code,
                                 "detail": error.detail, "path": str(candidate),
                                 "root": str(root), "tokens": 0,
                                 "description": "", "when_to_use": "",
                                 "allowed_tools": [], "paths": [], "version": "",
                                 "model": "", "argument_hint": "", "user_invocable": True,
                                 "disable_model_invocation": False, "body_bytes": 0,
                                 "shadowed_by": ""})
                continue
            key = record["name"].casefold()
            if key in seen:
                record["shadowed_by"] = seen[key]
            else:
                seen[key] = record["name"]
                record["shadowed_by"] = ""
            found.append(record)
    return sorted(found + failures, key=lambda entry: (entry["name"].casefold(), entry["path"]))


def find_skill(skills, name):
    for skill in skills:
        if skill.get("name", "").casefold() == str(name).casefold():
            return skill
    return None


def index(skills):
    """The dashboard view: no bodies, and an invalid entry stays visible as invalid."""
    entries = []
    for skill in skills:
        entry = {key: skill.get(key) for key in (
            "name", "description", "when_to_use", "allowed_tools", "paths", "version",
            "model", "argument_hint", "user_invocable", "disable_model_invocation",
            "path", "root", "body_bytes", "tokens", "shadowed_by", "error", "detail",
            "injection")}
        entry["injection"] = list(entry.get("injection") or [])
        entry["description"] = (entry.get("description") or "")[:INDEX_DESCRIPTION_CHARS]
        entry["when_to_use"] = (entry.get("when_to_use") or "")[:INDEX_WHEN_TO_USE_CHARS]
        entry["usable"] = not entry.get("error") and not entry.get("shadowed_by")
        entries.append(entry)
    return entries


# ---------------------------------------------------------------------------
# Manifest: the pin list and the session opt-in


def normalize_document(raw):
    """Validate a manifest document; unknown keys are refused to catch a typo."""
    if not isinstance(raw, dict):
        raise SkillError("manifest_invalid", "root")
    unknown = set(raw) - DOCUMENT_KEYS
    if unknown:
        raise SkillError("manifest_invalid", f"{sorted(unknown)[0]}_unknown")
    version = raw.get("version")
    if version != MANIFEST_VERSION or isinstance(version, bool):
        raise SkillError("manifest_invalid", "version")
    apply_to_sessions = raw.get("apply_to_sessions", False)
    if not isinstance(apply_to_sessions, bool):
        raise SkillError("manifest_invalid", "apply_to_sessions")
    pinned = raw.get("pinned", [])
    if not isinstance(pinned, list):
        raise SkillError("manifest_invalid", "pinned")
    if len(pinned) > MAX_PINNED:
        raise SkillError("manifest_invalid", "pinned_too_many")
    checked, seen = [], set()
    for entry in pinned:
        if not isinstance(entry, str) or not NAME_PATTERN.match(entry):
            raise SkillError("manifest_invalid", "pinned_item")
        if entry.casefold() in seen:
            raise SkillError("manifest_invalid", "pinned_duplicate")
        seen.add(entry.casefold())
        checked.append(entry)
    return {"version": MANIFEST_VERSION, "apply_to_sessions": apply_to_sessions,
            "pinned": checked}


def load_document(path=None):
    """The manifest; a missing file means "nothing pinned", not an error."""
    document = manifestStore.read_json(manifest_path(path), error=SkillError)
    if document is None:
        return {"version": MANIFEST_VERSION, "apply_to_sessions": False, "pinned": []}
    return normalize_document(document)


def dump_document(document):
    """The exact text a save writes, so a test can assert on the stored form."""
    return json.dumps(normalize_document(document), ensure_ascii=False, indent=2) + "\n"


def save_document(document, path=None):
    return manifestStore.write_text(manifest_path(path), dump_document(document))


def exclusive(path=None):
    """Serialise read-modify-write cycles across dashboard processes."""
    return manifestStore.lock(manifest_path(path), error=SkillError)


def set_pinned(document, name, pinned):
    """The document with one skill added to or removed from the pin list."""
    if not isinstance(name, str) or not NAME_PATTERN.match(name):
        raise SkillError("skill_invalid", "name")
    current = list(document.get("pinned", []))
    without = [entry for entry in current if entry.casefold() != name.casefold()]
    if pinned:
        if len(without) >= MAX_PINNED:
            raise SkillError("manifest_invalid", "pinned_too_many")
        stored = next((entry for entry in current if entry.casefold() == name.casefold()), name)
        without.append(stored)
    return {**document, "pinned": without}


def set_apply_to_sessions(document, enabled):
    if not isinstance(enabled, bool):
        raise SkillError("manifest_invalid", "apply_to_sessions")
    return {**document, "apply_to_sessions": enabled}


# ---------------------------------------------------------------------------
# Session text: the index costs context, the body costs it only when pinned


def _clip(text, limit):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def session_text(skills, pinned=(), *, index_budget=INDEX_CHAR_BUDGET,
                 pinned_budget=PINNED_CHAR_BUDGET, read=read_body):
    """The block a session receives: an index, then only the pinned bodies.

    Skills marked ``disable-model-invocation`` and shadowed duplicates are left out so the
    model never sees a name it cannot act on. A skill flagged by :func:`audit_text` is left
    out the same way, and the block says how many were withheld rather than hiding them.
    """
    usable = [skill for skill in skills
              if not skill.get("error") and not skill.get("shadowed_by")
              and not skill.get("disable_model_invocation")]
    # A flagged skill is not deleted and not hidden from the dashboard; it just never
    # reaches a prompt. The index says how many were left out so the omission is visible.
    flagged = [skill for skill in usable if skill.get("injection")]
    usable = [skill for skill in usable if not skill.get("injection")]
    if not usable and not pinned and not flagged:
        return ""
    lines = ["Local skills available on this machine. Read a skill's SKILL.md only when a "
             "task matches it; the description alone usually settles whether it does."]
    used, skipped = len(lines[0]), 0
    for skill in usable:
        line = f"- {skill['name']}: {_clip(skill.get('description', ''), INDEX_DESCRIPTION_CHARS)}"
        when = _clip(skill.get("when_to_use", ""), INDEX_WHEN_TO_USE_CHARS)
        if when:
            line += f" (when: {when})"
        if skill.get("paths"):
            line += f" [paths: {_clip(', '.join(skill['paths']), MAX_PATH_LENGTH)}]"
        if skill.get("allowed_tools"):
            line += f" [tools: {_clip(', '.join(skill['allowed_tools']), 160)}]"
        if used + len(line) + 1 > index_budget:
            skipped += 1
            continue
        lines.append(line)
        used += len(line) + 1
    if skipped:
        lines.append(f"- ({skipped} more skills are installed; see the dashboard /skills page)")
    if flagged:
        lines.append(f"- ({len(flagged)} skill(s) were withheld from this index: the description "
                     "matched a prompt-injection pattern. See the dashboard /skills page.)")
    text = "\n".join(lines)
    pinned_names = {str(entry).casefold() for entry in pinned}
    sections, spent, withheld_bodies = [], 0, 0
    for skill in usable:
        if skill["name"].casefold() not in pinned_names or spent >= pinned_budget:
            continue
        try:
            body = read(skill, limit=PINNED_SKILL_CHARS)
        except (SkillError, OSError):
            continue
        if not body:
            continue
        if audit_text(body):
            withheld_bodies += 1
            continue
        section = f"### Pinned skill: {skill['name']}\n{body}"
        if spent + len(section) > pinned_budget:
            section = section[: max(0, pinned_budget - spent)] + "\n[truncated]\n"
        if not section.strip():
            continue
        sections.append(section)
        spent += len(section)
    if sections:
        text += "\n\n" + "\n\n".join(sections)
    if withheld_bodies:
        text += (f"\n\n({withheld_bodies} pinned skill body was withheld: it matched a "
                 "prompt-injection pattern. See the dashboard /skills page.)")
    return text


def session_text_for_manifest(path=None, *, skills=None, project=None, roots=None):
    """The session block for a manifest that opted in, or ``""`` when it did not."""
    document = load_document(path)
    if not document["apply_to_sessions"]:
        return ""
    if skills is None:
        skills = discover(roots, project=project)
    return session_text(skills, document["pinned"])


def view(path=None, *, skills=None, roots=None):
    """Everything the dashboard renders in one call, mirroring ``mcpRegistry``'s shape."""
    document = load_document(path)
    installed = discover(roots) if skills is None else skills
    entries = index(installed)
    return {"ok": True, "apply_to_sessions": document["apply_to_sessions"],
            "pinned": document["pinned"], "skills": entries,
            "usable": sum(1 for entry in entries if entry["usable"]),
            "invalid": sum(1 for entry in entries if entry.get("error")),
            "flagged": sum(1 for entry in entries if entry.get("injection")),
            "pinned_tokens": sum(entry["tokens"] for entry in entries
                                 if entry["name"] in document["pinned"])}
