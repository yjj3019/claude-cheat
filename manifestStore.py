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


# Why the last owner-only restriction did not apply (None when it did or was never asked).
# A failed restriction never blocks a write; callers that care read this afterwards.
last_restrict_error = None
_OWNER = {"sd": False}  # cached (sddl_pointer, dacl_pointer, sid_text) per process; False = not built yet


def _owner_descriptor():
    """A protected DACL granting FILE_ALL_ACCESS to the current user only, or None.

    Built once per process through ctypes (advapi32/kernel32), so the per-write cost is
    one CreateFileW. The security descriptor is deliberately never freed: it is cached for
    the life of the process.
    """
    if _OWNER["sd"] is not False:
        return _OWNER["sd"]
    _OWNER["sd"] = None
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                             wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.DWORD)]
    advapi32.GetSecurityDescriptorDacl.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL),
                                                   ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL)]
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
        return None
    try:
        needed = wintypes.DWORD()
        advapi32.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))  # TokenUser: size probe
        buffer = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(token, 1, buffer, needed.value, ctypes.byref(needed)):
            return None
    finally:
        kernel32.CloseHandle(token)
    sid_pointer = ctypes.c_void_p.from_buffer(buffer).value  # TOKEN_USER begins with the SID pointer
    sid_text = wintypes.LPWSTR()
    if not advapi32.ConvertSidToStringSidW(sid_pointer, ctypes.byref(sid_text)):
        return None
    try:
        sid = sid_text.value
    finally:
        kernel32.LocalFree(ctypes.cast(sid_text, ctypes.c_void_p))
    descriptor = ctypes.c_void_p()
    # D:P = protected (inheritance cut); one allow-all ACE for the current user's SID.
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            f"D:P(A;;FA;;;{sid})", 1, ctypes.byref(descriptor), None):
        return None
    present, defaulted, dacl = wintypes.BOOL(), wintypes.BOOL(), ctypes.c_void_p()
    if not advapi32.GetSecurityDescriptorDacl(descriptor, ctypes.byref(present), ctypes.byref(dacl),
                                              ctypes.byref(defaulted)) or not present.value:
        return None
    _OWNER["sd"] = (descriptor, dacl)
    return _OWNER["sd"]


def _fail(reason):
    global last_restrict_error
    last_restrict_error = reason
    return False


def open_private(target, *, exclusive=True):
    """Create a file (O_WRONLY, binary) readable by its owner only; return a descriptor.

    On Windows the owner-only protected DACL is attached at creation, before any content
    is written. exclusive=True raises FileExistsError like O_EXCL; otherwise the file is
    created or truncated. If the DACL cannot be built the file is still created with the
    ordinary 0o600 mode and last_restrict_error says why. Elsewhere it is plain 0o600.
    """
    global last_restrict_error
    last_restrict_error = None
    target = Path(target)
    flags = os.O_WRONLY | os.O_CREAT | (os.O_EXCL if exclusive else os.O_TRUNC)
    if os.name != "nt":
        return os.open(target, flags, 0o600)
    try:
        owner = _owner_descriptor()
    except Exception:
        owner = None
    if owner is None:
        _fail("owner_sid_unavailable")
        return os.open(target, flags, 0o600)
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class SecurityAttributes(ctypes.Structure):
        _fields_ = [("nLength", wintypes.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p),
                    ("bInheritHandle", wintypes.BOOL)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                     ctypes.POINTER(SecurityAttributes), wintypes.DWORD,
                                     wintypes.DWORD, wintypes.HANDLE]
    attributes = SecurityAttributes(ctypes.sizeof(SecurityAttributes), owner[0], False)
    # GENERIC_WRITE, share read+write, CREATE_NEW / CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL.
    handle = kernel32.CreateFileW(str(target), 0x40000000, 0x3, ctypes.byref(attributes),
                                  1 if exclusive else 2, 0x80, None)
    if handle in (None, wintypes.HANDLE(-1).value):
        error = ctypes.get_last_error()
        if error in (80, 183):  # ERROR_FILE_EXISTS, ERROR_ALREADY_EXISTS
            raise FileExistsError(17, "File exists", str(target))
        _fail(f"create_failed:{error}")
        return os.open(target, flags, 0o600)
    try:
        return msvcrt.open_osfhandle(handle, os.O_WRONLY)
    except OSError:
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle(handle)
        raise


def restrict_to_owner(target):
    """Narrow an existing file to the current user only; True when it is applied.

    Windows: a protected DACL with one ACE (inheritance cut). Elsewhere: chmod 0o600.
    Never raises; on failure returns False and sets last_restrict_error.
    """
    global last_restrict_error
    last_restrict_error = None
    target = Path(target)
    try:
        if os.name != "nt":
            os.chmod(target, 0o600)
            return True
        owner = _owner_descriptor()
        if owner is None:
            return _fail("owner_sid_unavailable")
        import ctypes
        from ctypes import wintypes
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        advapi32.SetNamedSecurityInfoW.argtypes = [wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD,
                                                   ctypes.c_void_p, ctypes.c_void_p,
                                                   ctypes.c_void_p, ctypes.c_void_p]
        advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD
        # SE_FILE_OBJECT; DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION.
        status = advapi32.SetNamedSecurityInfoW(str(target), 1, 0x4 | 0x80000000, None, None, owner[1], None)
        if status != 0:
            return _fail(f"set_acl_failed:{status}")
        return True
    except Exception as error:
        return _fail(f"{type(error).__name__}")


def write_text(target, text, *, mode=0o600, private=False):
    """Write one text file atomically with unique temporary names per writer.

    private=True keeps the file owner-only on Windows, where mode 0o600 does not narrow
    the ACL inherited from the folder: the temporary file is created with a protected
    owner-only DACL before any content is written, and the replace carries it to the target.
    """
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f"{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    if private:
        descriptor = open_private(temporary, exclusive=True)
    else:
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


def write_json(target, document, *, mode=0o600, private=False):
    return write_text(target, json.dumps(document, ensure_ascii=False, indent=2) + "\n",
                      mode=mode, private=private)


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
