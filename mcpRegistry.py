# SPDX-License-Identifier: MIT
"""MCP connectors: the local servers this machine may hand to an agent.

Every session this launcher starts passes ``--mcp-config {"mcpServers":{}}``, so a
connector a user installed is invisible: the agent has no tools beyond the built-in ones.
This module owns the local manifest that lists those servers, validates it, and speaks
the Model Context Protocol over stdio, so the dashboard can list a server's tools and
call one without vendoring an SDK.

Security posture, because a connector is a third-party program:

* The manifest is a local JSON file; nothing is fetched from the network here.
* A server is spawned with a *clean* environment. Only the runtime variables in
  ``BASE_ENV`` are inherited, so a connector never receives the proxy's provider
  credentials by accident. A manifest may forward one variable on purpose with
  ``${NAME}``; that is the only way in.
* Snapshots expose environment *names*, never values, and never the raw argument list
  (people pass tokens as arguments).
* Children start without a console window, are placed in a kill-on-close job object when
  Windows offers one, and are killed as a tree on timeout.
"""
import hashlib
import json
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import atomicReplace
import localProcessTree

ROOT = Path(__file__).resolve().parent
MANIFEST_NAME = "openclaude.mcp.json"
EXAMPLE_NAME = "openclaude.mcp.example.json"
MANIFEST_VERSION = 1

MAX_MANIFEST_BYTES = 256 * 1024
MAX_SERVERS = 32
MAX_ARGS = 64
MAX_ARG_LENGTH = 4096
MAX_ARGV_LENGTH = 8192
MAX_ENV_ENTRIES = 32
MAX_ENV_VALUE = 8192
MAX_DESCRIPTION = 200
MAX_COMMAND = 512
MAX_TOOLS = 500
MAX_TOOL_PAGES = 5
MAX_TOOL_NAME = 128
MAX_TOOL_SCHEMA = 32 * 1024
MAX_MESSAGE_BYTES = 1024 * 1024
MAX_RESULT_TEXT = 64 * 1024
MAX_ARGUMENTS_BYTES = 64 * 1024
MAX_STDERR_LINES = 20
DEFAULT_TIMEOUT_SECONDS = 20.0
MAX_TIMEOUT_SECONDS = 120.0
PROBE_TIMEOUT_SECONDS = 20.0
CLOSE_TIMEOUT_SECONDS = 5.0
PROTOCOL_VERSION = "2024-11-05"
CLIENT_NAME = "claude-cheat"

# Runtime variables a child needs to start, and nothing that carries a credential.
BASE_ENV = (
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC",
    "TEMP", "TMP", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "USERNAME",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "COMMONPROGRAMFILES", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS",
)

NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
PLACEHOLDER = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]{0,63})\}$")
SHELL_SCRIPT = re.compile(r"\.(?:cmd|bat)$", re.IGNORECASE)
CMD_UNSAFE = re.compile(r"[&|<>^%\r\n\x00]")
TOOL_NAME = re.compile(r"^[^\x00-\x1f\x7f]{1,128}$")
SERVER_KEYS = frozenset({"name", "command", "args", "env", "enabled", "description", "timeout_s"})


class ManifestError(Exception):
    """A manifest that cannot be used, described by a stable code and a field detail."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


class McpError(Exception):
    """A connector that did not answer the protocol; the code is what the UI shows."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


def manifest_path(path=None):
    return Path(path) if path is not None else ROOT / MANIFEST_NAME


# ---------------------------------------------------------------------------
# Manifest: validate, read, write


def _text(value, field, limit):
    if not isinstance(value, str):
        raise ManifestError("manifest_invalid", field)
    if len(value) > limit:
        raise ManifestError("manifest_invalid", f"{field}_too_long")
    if any(character in value for character in "\x00\r\n"):
        raise ManifestError("manifest_invalid", f"{field}_control_character")
    return value


def normalize_server(raw, *, label="server"):
    """Return one validated server definition, or raise ManifestError."""
    if not isinstance(raw, dict):
        raise ManifestError("manifest_invalid", label)
    unknown = set(raw) - SERVER_KEYS
    if unknown:
        # A misspelled key would otherwise be accepted and silently ignored.
        raise ManifestError("manifest_invalid", f"{label}.{sorted(unknown)[0]}_unknown")
    name = raw.get("name")
    if not isinstance(name, str) or not NAME_PATTERN.match(name):
        raise ManifestError("manifest_invalid", f"{label}.name")
    command = _text(raw.get("command"), "command", MAX_COMMAND)
    if not command.strip():
        raise ManifestError("manifest_invalid", "command_empty")
    args = raw.get("args", [])
    if not isinstance(args, list) or len(args) > MAX_ARGS:
        raise ManifestError("manifest_invalid", "args")
    total = 0
    checked = []
    for index, argument in enumerate(args):
        argument = _text(argument, f"args[{index}]", MAX_ARG_LENGTH)
        total += len(argument)
        checked.append(argument)
    if total > MAX_ARGV_LENGTH:
        raise ManifestError("manifest_invalid", "args_too_long")
    environment = raw.get("env", {})
    if not isinstance(environment, dict) or len(environment) > MAX_ENV_ENTRIES:
        raise ManifestError("manifest_invalid", "env")
    resolved_env = {}
    for key, value in environment.items():
        if not isinstance(key, str) or not ENV_NAME.match(key):
            raise ManifestError("manifest_invalid", "env_name")
        if not isinstance(value, str) or len(value) > MAX_ENV_VALUE:
            raise ManifestError("manifest_invalid", f"env.{key}")
        if "${" in value and not PLACEHOLDER.match(value):
            # A half-resolved value would be handed to the server verbatim.
            raise ManifestError("manifest_invalid", f"env.{key}_placeholder")
        resolved_env[key] = value
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ManifestError("manifest_invalid", "enabled")
    description = raw.get("description", "")
    description = _text(description, "description", MAX_DESCRIPTION)
    timeout_s = raw.get("timeout_s", DEFAULT_TIMEOUT_SECONDS)
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
        raise ManifestError("manifest_invalid", "timeout_s")
    timeout_s = float(timeout_s)
    if not 1.0 <= timeout_s <= MAX_TIMEOUT_SECONDS:
        raise ManifestError("manifest_invalid", "timeout_s_range")
    return {"name": name, "command": command, "args": checked, "env": resolved_env,
            "enabled": enabled, "description": description, "timeout_s": timeout_s}


def normalize_servers(raw_servers):
    """Validate a server list and refuse duplicate names (case-insensitively)."""
    if not isinstance(raw_servers, list):
        raise ManifestError("manifest_invalid", "servers")
    if len(raw_servers) > MAX_SERVERS:
        raise ManifestError("manifest_invalid", "servers_too_many")
    servers, seen = [], set()
    for index, raw in enumerate(raw_servers):
        server = normalize_server(raw, label=f"servers[{index}]")
        if server["name"].casefold() in seen:
            raise ManifestError("manifest_invalid", f"servers[{index}].name_duplicate")
        seen.add(server["name"].casefold())
        servers.append(server)
    return servers


def load_document(path=None):
    """The whole manifest, including the session opt-in; a missing file is empty."""
    target = manifest_path(path)
    try:
        raw = target.read_bytes()
    except FileNotFoundError:
        return {"version": MANIFEST_VERSION, "apply_to_sessions": False, "servers": []}
    except OSError:
        raise ManifestError("manifest_unreadable") from None
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ManifestError("manifest_too_large")
    try:
        document = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        raise ManifestError("manifest_invalid", "json") from None
    if not isinstance(document, dict):
        raise ManifestError("manifest_invalid", "root")
    unknown = set(document) - {"version", "apply_to_sessions", "servers"}
    if unknown:
        raise ManifestError("manifest_invalid", f"{sorted(unknown)[0]}_unknown")
    if document.get("version") != MANIFEST_VERSION or isinstance(document.get("version"), bool):
        raise ManifestError("manifest_invalid", "version")
    apply_to_sessions = document.get("apply_to_sessions", False)
    if not isinstance(apply_to_sessions, bool):
        raise ManifestError("manifest_invalid", "apply_to_sessions")
    return {"version": MANIFEST_VERSION, "apply_to_sessions": apply_to_sessions,
            "servers": normalize_servers(document.get("servers", []))}


def load_servers(path=None):
    """The manifest's servers; a missing file means "no connectors", not an error."""
    return load_document(path)["servers"]


def dump_document(document):
    """The exact text a save writes, so a test can assert on the stored form."""
    apply_to_sessions = document.get("apply_to_sessions", False)
    if not isinstance(apply_to_sessions, bool):
        raise ManifestError("manifest_invalid", "apply_to_sessions")
    stored = {"version": MANIFEST_VERSION, "apply_to_sessions": apply_to_sessions,
              "servers": normalize_servers(document.get("servers", []))}
    return json.dumps(stored, ensure_ascii=False, indent=2) + "\n"


def _write_text(target, text, *, mode=0o600):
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


def save_document(document, path=None):
    return _write_text(manifest_path(path), dump_document(document))


def save_servers(servers, path=None):
    """Replace the server list, keeping the session opt-in the user chose."""
    document = load_document(path)
    document["servers"] = servers
    return save_document(document, path)


def exclusive(path=None):
    """Serialise read-modify-write cycles across dashboard processes.

    Two dashboards on different ports can edit connectors at once. Without the lock the
    later save replaces the earlier one and a server silently disappears.
    """
    target = manifest_path(path)
    lock_path = target.with_name("." + target.name + ".lock")
    return _FileLock(lock_path)


class _FileLock:
    def __init__(self, path, timeout=10.0):
        self.path, self.timeout, self._handle, self._acquired = Path(path), timeout, None, False

    def __enter__(self):
        try:
            self._handle = open(self.path, "a+b")
        except OSError:
            raise ManifestError("manifest_busy") from None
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
                            raise ManifestError("manifest_busy") from None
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


# ---------------------------------------------------------------------------
# Spawning: resolve the command, build a clean environment


def resolve_command(server, *, env=None, which=shutil.which):
    """The argv prefix for a server, or ManifestError when it cannot be started."""
    command = server["command"]
    environment = os.environ if env is None else env
    expanded = os.path.expandvars(os.path.expanduser(command))
    if os.path.dirname(expanded):
        path = Path(expanded)
        if not path.is_file():
            raise ManifestError("command_not_found")
        if os.name != "nt" and not os.access(path, os.X_OK):
            raise ManifestError("command_not_found")
        executable = str(path)
    else:
        found = which(expanded, path=environment.get("PATH"))
        if not found:
            raise ManifestError("command_not_found")
        executable = found
    if SHELL_SCRIPT.search(executable):
        # Start-Process cannot run a batch file directly; cmd.exe can, but only with
        # arguments that survive its own quoting rules.
        if any(CMD_UNSAFE.search(argument) for argument in server.get("args", [])):
            raise ManifestError("command_quoting_unsupported")
        interpreter = environment.get("COMSPEC") or os.environ.get("COMSPEC") or "cmd.exe"
        line = subprocess.list2cmdline([executable, *server.get("args", [])])
        return [interpreter, "/d", "/s", "/c", line]
    return [executable, *server.get("args", [])]


def build_env(server, *, base=None):
    """The child's environment: runtime variables plus the manifest's explicit forwards."""
    source = os.environ if base is None else base
    wanted = {name.upper() for name in BASE_ENV}
    clean = {name: value for name, value in source.items() if name.upper() in wanted}
    for name, value in server.get("env", {}).items():
        placeholder = PLACEHOLDER.match(value)
        if placeholder:
            forwarded = placeholder.group(1)
            if forwarded not in source:
                raise ManifestError("env_missing", forwarded)
            clean[name] = source[forwarded]
        else:
            clean[name] = value
    return clean


# ---------------------------------------------------------------------------
# Protocol: one child, newline-delimited JSON-RPC


class _Overflow:
    """Sentinel: the server wrote a line larger than MAX_MESSAGE_BYTES."""


class Client:
    """One MCP server over stdio, entered and exited exactly once."""

    def __init__(self, server, *, timeout=None, cwd=None, base_env=None, spawn=None):
        self.server = server
        self.timeout = float(timeout if timeout is not None else server.get("timeout_s", DEFAULT_TIMEOUT_SECONDS))
        self.cwd = cwd
        self.base_env = base_env
        self.spawn = spawn or subprocess.Popen
        self.process = None
        self._job = None
        self._identity = None
        self._inbox = queue.Queue()
        self._stderr = []
        self._stderr_lock = threading.Lock()
        self._next_id = 0
        self._threads = []
        self.server_info = {}
        self.protocol_version = None
        self.capabilities = {}
        self.tools = None

    # -- lifecycle ---------------------------------------------------------
    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc_info):
        self.close()
        return False

    def start(self):
        argv = resolve_command(self.server)
        environment = build_env(self.server, base=self.base_env)
        options = {}
        if os.name == "nt":
            options["creationflags"] = subprocess.CREATE_NO_WINDOW
        try:
            self.process = self.spawn(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, cwd=self.cwd, env=environment,
                                      close_fds=True, **options)
        except (OSError, ValueError) as error:
            raise McpError("mcp_spawn_failed", type(error).__name__) from None
        # A connector can leave helpers behind; the job object kills them with the root.
        self._identity = localProcessTree.process_identity(self.process.pid)
        self._job = localProcessTree.create_job_for(self.process.pid, self._identity)
        for stream, sink in ((self.process.stdout, self._inbox), (self.process.stderr, None)):
            thread = threading.Thread(target=self._drain, args=(stream, sink), daemon=True)
            thread.start()
            self._threads.append(thread)

    def close(self):
        process = self.process
        if process is None:
            return
        self.process = None
        try:
            if process.stdin:
                process.stdin.close()
        except (OSError, ValueError):
            pass
        if self._job:
            localProcessTree.close_job(self._job)
            self._job = None
        try:
            process.wait(timeout=CLOSE_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            localProcessTree.kill_owned_tree(process, self._identity)
        for stream in (process.stdout, process.stderr):
            try:
                if stream:
                    stream.close()
            except (OSError, ValueError):
                pass

    def _drain(self, stream, sink):
        try:
            while True:
                line = stream.readline(MAX_MESSAGE_BYTES + 1)
                if not line:
                    break
                if sink is None:
                    with self._stderr_lock:
                        self._stderr.append(line[:4096])
                        del self._stderr[:-MAX_STDERR_LINES]
                    continue
                if len(line) > MAX_MESSAGE_BYTES:
                    # Stop reading: the rest of that line is not protocol traffic, and the
                    # caller tears the child down as soon as it sees the sentinel.
                    sink.put(_Overflow())
                    break
                sink.put(line)
        except (OSError, ValueError):
            pass
        finally:
            if sink is not None:
                sink.put(None)

    # -- messages ----------------------------------------------------------
    def _send(self, message):
        process = self.process
        if process is None or process.poll() is not None:
            raise McpError("mcp_exited", self._exit_detail())
        data = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        if len(data) > MAX_MESSAGE_BYTES:
            raise McpError("mcp_message_too_large")
        try:
            process.stdin.write(data)
            process.stdin.flush()
        except (OSError, ValueError):
            raise McpError("mcp_exited", self._exit_detail()) from None

    def _notify(self, method, params=None):
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)

    def _exit_detail(self):
        process = self.process
        code = process.poll() if process is not None else None
        return "exit_code" if code is None else f"exit_code_{code}"

    def _stderr_text(self):
        with self._stderr_lock:
            return b"".join(self._stderr).decode("utf-8", "replace")

    def _request(self, method, params=None, timeout=None):
        if self.process is None:
            raise McpError("mcp_exited", "not_started")
        self._next_id += 1
        request_id = self._next_id
        message = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)
        deadline = time.monotonic() + (self.timeout if timeout is None else float(timeout))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise McpError("mcp_timeout", method)
            try:
                item = self._inbox.get(timeout=min(remaining, 0.2))
            except queue.Empty:
                if self.process.poll() is not None:
                    raise McpError("mcp_exited", self._exit_detail()) from None
                continue
            if item is None:
                raise McpError("mcp_exited", self._exit_detail()) from None
            if isinstance(item, _Overflow):
                raise McpError("mcp_output_too_large")
            try:
                reply = json.loads(item.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise McpError("mcp_protocol_error", "invalid_json") from None
            if not isinstance(reply, dict):
                raise McpError("mcp_protocol_error", "not_an_object")
            if "method" in reply:
                # Server-to-client request or notification. Answer ping, refuse the rest:
                # silence would leave the server waiting for ever on a request we never saw.
                self._answer_server(reply)
                continue
            if reply.get("id") != request_id:
                continue
            if "error" in reply:
                error = reply.get("error") if isinstance(reply.get("error"), dict) else {}
                raise McpError("mcp_rpc_error", f"{error.get('code')}:{error.get('message')}"[:300])
            if "result" not in reply or not isinstance(reply["result"], dict):
                raise McpError("mcp_protocol_error", "invalid_result")
            return reply["result"]

    def _answer_server(self, message):
        request_id = message.get("id")
        if request_id is None:
            return  # a notification needs no answer
        if message.get("method") == "ping":
            reply = {"jsonrpc": "2.0", "id": request_id, "result": {}}
        else:
            reply = {"jsonrpc": "2.0", "id": request_id,
                     "error": {"code": -32601, "message": "method not supported"}}
        try:
            self._send(reply)
        except McpError:
            pass

    # -- protocol surface --------------------------------------------------
    def initialize(self, *, timeout=None):
        result = self._request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": CLIENT_NAME, "version": _version()},
        }, timeout=timeout)
        info = result.get("serverInfo")
        self.server_info = info if isinstance(info, dict) else {}
        version = result.get("protocolVersion")
        self.protocol_version = version if isinstance(version, str) else None
        capabilities = result.get("capabilities")
        self.capabilities = capabilities if isinstance(capabilities, dict) else {}
        self._notify("notifications/initialized")
        return result

    def list_tools(self, *, timeout=None):
        """Every tool the server advertises, following cursors for a few pages."""
        tools, cursor, seen = [], None, set()
        for _ in range(MAX_TOOL_PAGES):
            params = {} if cursor is None else {"cursor": cursor}
            result = self._request("tools/list", params, timeout=timeout)
            page = result.get("tools")
            if not isinstance(page, list):
                raise McpError("mcp_protocol_error", "invalid_tools")
            for raw in page:
                tool = self._normalize_tool(raw)
                if tool is None:
                    continue
                if tool["name"] in {existing["name"] for existing in tools}:
                    continue
                tools.append(tool)
                if len(tools) >= MAX_TOOLS:
                    self.tools = tools
                    return tools
            cursor = result.get("nextCursor")
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                break
            seen.add(cursor)
        self.tools = tools
        return tools

    @staticmethod
    def _normalize_tool(raw):
        if not isinstance(raw, dict):
            return None
        name = raw.get("name")
        if not isinstance(name, str) or not TOOL_NAME.match(name):
            return None
        description = raw.get("description")
        if not isinstance(description, str):
            description = ""
        schema = raw.get("inputSchema")
        if not isinstance(schema, dict):
            schema = {}
        try:
            encoded = json.dumps(schema, ensure_ascii=False)
        except (TypeError, ValueError):
            return None
        if len(encoded.encode("utf-8", "replace")) > MAX_TOOL_SCHEMA:
            return None
        return {"name": name, "description": description[:MAX_DESCRIPTION], "inputSchema": schema}

    def call_tool(self, name, arguments=None, *, timeout=None):
        """Call one advertised tool; the name must be listed, so a typo fails locally."""
        if not isinstance(name, str) or not TOOL_NAME.match(name):
            raise McpError("mcp_tool_invalid")
        if self.tools is None:
            self.list_tools()
        if name not in {tool["name"] for tool in self.tools or []}:
            raise McpError("mcp_tool_not_found", name)
        arguments = {} if arguments is None else arguments
        if not isinstance(arguments, dict):
            raise McpError("mcp_arguments_invalid")
        try:
            encoded = json.dumps(arguments, ensure_ascii=False)
        except (TypeError, ValueError):
            raise McpError("mcp_arguments_invalid") from None
        if len(encoded.encode("utf-8", "replace")) > MAX_ARGUMENTS_BYTES:
            raise McpError("mcp_arguments_too_large")
        result = self._request("tools/call", {"name": name, "arguments": arguments}, timeout=timeout)
        return self._normalize_result(result)

    @staticmethod
    def _normalize_result(result):
        content = result.get("content")
        items, texts, size, truncated = [], [], 0, False
        if isinstance(content, list):
            for raw in content[:MAX_TOOLS]:
                if not isinstance(raw, dict):
                    continue
                kind = raw.get("type")
                if kind == "text" and isinstance(raw.get("text"), str):
                    text = raw["text"]
                    if size + len(text) > MAX_RESULT_TEXT:
                        text = text[:max(0, MAX_RESULT_TEXT - size)]
                        truncated = True
                    size += len(text)
                    texts.append(text)
                    items.append({"type": "text", "text": text})
                else:
                    items.append({"type": kind if isinstance(kind, str) else "unknown"})
        return {"isError": result.get("isError") is True, "text": "\n".join(texts),
                "content": items, "truncated": truncated}


def _version():
    try:
        return (ROOT / "VERSION").read_text(encoding="utf-8").strip() or "0"
    except OSError:
        return "0"


# ---------------------------------------------------------------------------
# Operations the dashboard offers


def probe(server, *, timeout=None, cwd=None, base_env=None, spawn=None):
    """Start a server, hand it the initialization, and report its tools.

    Never raises for a connector problem: the caller renders ``ok: false`` and the code.
    """
    started = time.monotonic()
    result = {"name": server.get("name"), "ok": False, "tools": [], "error": None,
              "protocol_version": None, "server": {}, "elapsed_ms": 0}
    client = Client(server, timeout=timeout, cwd=cwd, base_env=base_env, spawn=spawn)
    try:
        with client:
            client.initialize(timeout=timeout)
            tools = client.list_tools(timeout=timeout)
        result.update(ok=True, protocol_version=client.protocol_version,
                      server={key: value for key, value in client.server_info.items()
                              if key in ("name", "version") and isinstance(value, str)},
                      tools=[{"name": tool["name"], "description": tool["description"]} for tool in tools])
    except McpError as error:
        result.update(error=error.code, detail=error.detail)
    except ManifestError as error:
        result.update(error=error.code, detail=error.detail)
    except (OSError, ValueError, AttributeError) as error:
        result.update(error="mcp_failed", detail=type(error).__name__)
    result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
    return result


_PROBE_CACHE = {}
_PROBE_LOCK = threading.Lock()
_PROBE_SLOTS = threading.BoundedSemaphore(2)
PROBE_CACHE_SECONDS = 30.0
# Salting the cache key keeps a hash of an environment value from being reusable.
_CACHE_SALT = secrets.token_bytes(16)


def _cache_key(server):
    material = json.dumps({key: server.get(key) for key in ("name", "command", "args", "env", "timeout_s")},
                          ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(_CACHE_SALT + material.encode("utf-8")).hexdigest()


def probe_cached(server, *, refresh=False, timeout=None, cwd=None, base_env=None, spawn=None):
    """probe() with a short cache and a cap of two concurrent children."""
    key = _cache_key(server)
    now = time.monotonic()
    if not refresh:
        with _PROBE_LOCK:
            cached = _PROBE_CACHE.get(key)
            if cached and now - cached[0] < PROBE_CACHE_SECONDS:
                return {**cached[1], "cached": True}
    if not _PROBE_SLOTS.acquire(blocking=False):
        return {"name": server.get("name"), "ok": False, "tools": [], "error": "mcp_busy",
                "protocol_version": None, "server": {}, "elapsed_ms": 0}
    try:
        result = probe(server, timeout=timeout, cwd=cwd, base_env=base_env, spawn=spawn)
    finally:
        _PROBE_SLOTS.release()
    if result.get("ok"):
        with _PROBE_LOCK:
            _PROBE_CACHE[key] = (time.monotonic(), result)
    return {**result, "cached": False}


def clear_probe_cache():
    with _PROBE_LOCK:
        _PROBE_CACHE.clear()


def snapshot(servers):
    """Dashboard view: no environment values, no argument text, no child processes."""
    entries = []
    for server in servers:
        entry = {"name": server["name"], "enabled": server["enabled"],
                 "description": server["description"], "command": server["command"],
                 "arg_count": len(server["args"]), "env_names": sorted(server["env"]),
                 "timeout_s": server["timeout_s"]}
        try:
            resolve_command(server)
        except ManifestError as error:
            entry["resolved"], entry["error"] = False, error.code
        else:
            entry["resolved"] = True
        entries.append(entry)
    return entries


def add_server(servers, entry):
    server = normalize_server(entry)
    if any(existing["name"].casefold() == server["name"].casefold() for existing in servers):
        raise ManifestError("server_exists", server["name"])
    if len(servers) >= MAX_SERVERS:
        raise ManifestError("manifest_invalid", "servers_too_many")
    return servers + [server]


def find_server(servers, name):
    if not isinstance(name, str):
        raise ManifestError("server_not_found")
    for server in servers:
        if server["name"] == name:
            return server
    raise ManifestError("server_not_found", name)


def update_server(servers, name, entry):
    """Replace one entry with the fields the caller sent; omitted fields are kept.

    The dashboard's edit form re-posts only what the user changed, because a definition's
    argument list and environment values are never sent back to the browser. Defaulting an
    omitted field would therefore wipe a server's arguments or silently re-enable a
    connector the user switched off; ``args: []`` or ``env: {}`` clears one explicitly.
    """
    current = find_server(servers, name)
    if not isinstance(entry, dict):
        raise ManifestError("manifest_invalid", "server")
    replaced = normalize_server({**current, **entry})
    if replaced["name"].casefold() != current["name"].casefold():
        if any(existing["name"].casefold() == replaced["name"].casefold() for existing in servers):
            raise ManifestError("server_exists", replaced["name"])
    return [replaced if server["name"] == current["name"] else server for server in servers]


def remove_server(servers, name):
    current = find_server(servers, name)
    return [server for server in servers if server["name"] != current["name"]]


def set_enabled(servers, name, enabled):
    if not isinstance(enabled, bool):
        raise ManifestError("manifest_invalid", "enabled")
    current = find_server(servers, name)
    return [{**server, "enabled": enabled} if server["name"] == current["name"] else server
            for server in servers]


SESSION_CONFIG_NAME = ".mcp-session.json"


def session_path(path=None):
    return manifest_path(path).with_name(SESSION_CONFIG_NAME)


def session_servers(path=None):
    """The servers a session may start: only after the user opted the manifest in."""
    document = load_document(path)
    if not document["apply_to_sessions"]:
        return []
    return [server for server in document["servers"] if server["enabled"]]


def session_config(servers, *, base_env=None):
    """The ``--mcp-config`` document Claude Code reads for one session.

    ``command``/``args``/``env`` are resolved here: the CLI does not expand placeholders
    in this file, so a forwarded ``${NAME}`` is replaced with its value before writing.
    """
    config = {"mcpServers": {}}
    for server in servers:
        if not server.get("enabled", True):
            continue
        argv = resolve_command(server)
        config["mcpServers"][server["name"]] = {
            "command": argv[0], "args": argv[1:], "env": build_env(server, base=base_env)}
    return config


def write_session_config(servers, path=None, *, base_env=None):
    """Write the session config for an opted-in manifest; returns its path."""
    config = session_config(servers, base_env=base_env)
    if not config["mcpServers"]:
        raise ManifestError("no_servers")
    target = Path(path) if path is not None else ROOT / SESSION_CONFIG_NAME
    _write_text(target, json.dumps(config, ensure_ascii=False, indent=2) + "\n")
    return target


def main(argv=None):
    """``python mcpRegistry.py`` prints the manifest the dashboard would serve."""
    document = load_document()
    # A debug helper: ASCII keeps it readable on a console whose code page is not UTF-8.
    print(json.dumps({"version": MANIFEST_VERSION, "apply_to_sessions": document["apply_to_sessions"],
                      "servers": snapshot(document["servers"])}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
