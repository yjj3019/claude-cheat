# SPDX-License-Identifier: MIT
"""Small JSON manifest primitives shared by the local registries.

Both registries (MCP connectors, skills) keep a JSON file next to the project, edit it
from a dashboard while another dashboard may be editing it too, and must never leave a
half-written file behind. The rules are the same in both places, so they live here:

* Read with a byte cap and reject anything that is not a UTF-8 JSON object.
* Write to a unique temporary name in the same directory, then replace, retrying when
  Windows briefly refuses the replace.
* Serialise a read-modify-write cycle with a cross-process lock.

Each caller passes its own error class so a failure keeps reporting the vocabulary of the
registry that raised it; this module never raises an error a caller cannot catch.
"""
import json
import os
import secrets
import time
from pathlib import Path

import atomicReplace

MAX_JSON_BYTES = 256 * 1024
LOCK_TIMEOUT_SECONDS = 10.0


class StoreError(Exception):
    """A manifest file that cannot be read, written or locked."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


def read_json(target, *, limit=MAX_JSON_BYTES, error=StoreError):
    """The parsed object, or None when the file does not exist yet."""
    target = Path(target)
    try:
        raw = target.read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        raise error("manifest_unreadable") from None
    if len(raw) > limit:
        raise error("manifest_too_large")
    try:
        document = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        raise error("manifest_invalid", "json") from None
    if not isinstance(document, dict):
        raise error("manifest_invalid", "root")
    return document


def write_text(target, text, *, mode=0o600):
    """Write one text file atomically with unique temporary names per writer."""
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f"{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        atomicReplace.replace(temporary, target)
    finally:
        try:
            temporary.unlink()
        except OSError:
            pass
    return target


def write_json(target, document, *, mode=0o600):
    return write_text(target, json.dumps(document, ensure_ascii=False, indent=2) + "\n", mode=mode)


def lock(target, *, error=StoreError, timeout=LOCK_TIMEOUT_SECONDS):
    """Serialise read-modify-write cycles across dashboard processes.

    Two dashboards on different ports can edit the same manifest at once. Without the
    lock the later save replaces the earlier one and an entry silently disappears.
    """
    target = Path(target)
    return FileLock(target.with_name("." + target.name + ".lock"), error=error, timeout=timeout)


class FileLock:
    def __init__(self, path, *, error=StoreError, timeout=LOCK_TIMEOUT_SECONDS):
        self.path, self.error, self.timeout = Path(path), error, timeout
        self._handle, self._acquired = None, False

    def __enter__(self):
        try:
            self._handle = open(self.path, "a+b")
        except OSError:
            raise self.error("manifest_busy") from None
        try:
            if os.name == "nt":
                import msvcrt
                self._handle.seek(0, os.SEEK_END)
                if self._handle.tell() == 0:
                    self._handle.write(b"\0")
                    self._handle.flush()
                deadline = time.monotonic() + self.timeout
                while True:
                    try:
                        self._handle.seek(0)
                        msvcrt.locking(self._handle.fileno(), msvcrt.LK_NBLCK, 1)
                        self._acquired = True
                        return self
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise self.error("manifest_busy") from None
                        time.sleep(0.02)
            import fcntl
            fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX)
            self._acquired = True
            return self
        except BaseException:
            self._handle.close()
            raise

    def __exit__(self, *exc_info):
        try:
            if self._acquired:
                if os.name == "nt":
                    import msvcrt
                    self._handle.seek(0)
                    msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self._handle.close()
        return False
