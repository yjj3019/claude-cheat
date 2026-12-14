# SPDX-License-Identifier: MIT
"""Session-only Claude Code launcher and one stdio MCP advisor tool."""

import http.client
import base64
import binascii
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import contextlib
import queue
import random
import secrets
import socket
import threading
import time
import argparse
import uuid
import localProcessTree
import atomicReplace
import brandNames
import routeConfig
import routeHttp
import routeCli
import routeVersion
import cliBackend
from urllib.parse import urlsplit, urlunsplit
import urllib.request
import urllib.error

ROOT = Path(__file__).resolve().parent
LEGACY_MODEL = "deepseek/deepseek-v4.1-flash-1017"
PRO_SESSION_GATE = "CLAUDE_PRO_CONSULT_ENABLED"
# A console-less parent (the dashboard's detached takeover tree, or a service run) leaves
# every console-APP child to allocate its own console window — that is the frequent
# cmd-window flash. On Windows, opt every captured/background child out unless the caller
# explicitly wants the child attached (run_cli, the user's foreground session).
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
# Captured before any caller can replace it: ownership checks must recognise a real child
# even while a test or an embedder stubs `subprocess.Popen`.
_REAL_POPEN = subprocess.Popen
LOCAL_STARTUP_MESSAGES = {
    "local_cli_backend_unavailable": "CLI backend startup check failed. Check the configured executable, version and login.",
    "local_cli_not_found": "Claude Code executable not found. Install it or check PATH, then restart Local mode.",
    "local_node_not_found": "Node.js executable not found. Install it or check PATH, then restart Local mode.",
    "local_cli_unsupported": "Local CLI mode requires Claude Code 2.1.304 or later. Check claude --version.",
    "local_cli_version_check_failed": "Could not check Claude Code version. Run claude --version and check executable permissions.",
    "local_configuration_invalid": "Invalid Local configuration. Check routeyard.config.yaml and process environment: Messages URL, HTTP approval, model, key format, and same-origin model-list URL. Values hidden.",
    "local_output_budget_invalid": "Local output budget must be a positive integer. Check CLAUDE_CODE_MAX_OUTPUT_TOKENS.",
    "local_proxy_start_failed": "Local routing proxy did not start. Check Node.js, proxy files, and loopback permissions, then restart Local mode.",
    "local_cli_start_failed": "Could not start Claude Code. Check executable permissions and restart Local mode.",
    "local_process_cleanup_failed": "Windows Local process cleanup could not be prepared. Check Python and Windows job permissions, then restart Local mode. No unmanaged Local session was started.",
}


class LocalStartupError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(LOCAL_STARTUP_MESSAGES[code])


class OpenRouterStartupError(LocalStartupError):
    def __init__(self, code):
        self.code = code.replace("local_", "openrouter_", 1)
        RuntimeError.__init__(self, LOCAL_STARTUP_MESSAGES[code].replace("Local", "OpenRouter").replace("local routing", "OpenRouter routing"))


class OpenRouterConfigError(ValueError):
    def __init__(self):
        super().__init__(
            "Set a valid ANTHROPIC_AUTH_TOKEN and OPENROUTER_MODEL in routeyard.config.yaml "
            "(openrouter: api_key, model) beside openrouterAdvisor.py. "
            "No default model is selected. Values hidden. "
            "Or run RouteYard.ps1 -Setup (RouteYardDashboard.ps1); the dashboard auto-opens on its "
            "token-backed write_url, and only that page can save settings. A plain http://127.0.0.1:8787/ "
            "tab is read-only and rejects saves.")


class PlanLoginError(RuntimeError):
    def __init__(self):
        super().__init__("Existing first-party Plan login required; run claude auth login, then restart RouteYard")


class LauncherArgumentsError(ValueError):
    pass


class ProviderChoiceError(ValueError):
    """Several services are configured; a launch must not pick one silently."""

    code = "provider_choice_required"

    def __init__(self, providers=("openrouter", "local")):
        self.providers = list(providers)
        super().__init__("Multiple services are configured; choose one explicitly")


def read_env(path: Path) -> dict:
    """Legacy single-line KEY=VALUE reader (strict); kept for the deprecated .env.* files."""
    return routeConfig.read_legacy(path)


def settings(provider: str) -> dict:
    """One service's stored settings from routeyard.config.yaml, else its legacy .env file."""
    return routeConfig.Store(brandNames.data_path(ROOT, routeConfig.CONFIG_NAME)).read_provider(provider)


def read_key(values: dict | None = None) -> str:
    if values is None:
        values = settings("openrouter")
    token = values.get("ANTHROPIC_AUTH_TOKEN", "")
    if not re.fullmatch(r"sk-or-[A-Za-z0-9_-]+", token):
        raise ValueError("Invalid OpenRouter ANTHROPIC_AUTH_TOKEN; value hidden")
    return token


def local_endpoint(url: str, allow_remote: bool, http_url: str = "") -> tuple:
    if not isinstance(url, str) or any(ord(char) < 33 or ord(char) == 127 for char in url):
        raise ValueError("Invalid Local LLM URL; value hidden")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise ValueError("Invalid Local LLM URL; value hidden") from None
    loopback = parsed.hostname in {"127.0.0.1", "::1"}
    internal_http = parsed.scheme == "http" and url == http_url
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname or port == 0
            or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment
            or parsed.path != "/v1/messages" or (not loopback and not internal_http and (not allow_remote or parsed.scheme != "https"))):
        raise ValueError("Local LLM requires loopback Messages, approved internal HTTP, or explicitly allowed remote HTTPS")
    return parsed, (parsed.scheme, parsed.hostname, port if port is not None else (443 if parsed.scheme == "https" else 80))


def provider_config(provider: str, require_model: bool = True) -> dict:
    if provider == "cli":
        values = settings("cli")
        kind = (values.get("CLI_KIND") or "").strip()
        model = (values.get("CLI_MODEL") or "").strip()
        binary = (values.get("CLI_BINARY") or "").strip()
        seconds = values.get("CLI_TIMEOUT_S") or "60"
        if kind not in routeCli.KINDS or model and not routeCli._MODEL_RE.fullmatch(model):
            raise routeCli.CliError("invalid_cli_configuration")
        if not re.fullmatch(r"[0-9]{1,3}", seconds) or not 10 <= int(seconds) <= 120:
            raise routeCli.CliError("invalid_cli_timeout")
        if binary:
            routeCli.validate_binary(kind, binary)
        return {"SONNET_PROVIDER": "cli", "CLI_KIND": kind, "CLI_MODEL": model,
                "CLI_BINARY": binary, "CLI_TIMEOUT_S": seconds}
    if provider == "openrouter":
        try:
            values = settings("openrouter")
            model = values.get("OPENROUTER_MODEL", "").strip()
            if not re.fullmatch(r"[A-Za-z0-9~@][A-Za-z0-9._:/@+~-]{0,255}", model) or model.startswith(("REPLACE_WITH_", "YOUR_")):
                raise ValueError("Invalid OpenRouter model")
            upstream = values.get("OPENROUTER_UPSTREAM_PROVIDER", "")
            if not isinstance(upstream, str) or (upstream and
                    (len(upstream) > 128 or not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", upstream)
                     or any(part in (".", "..") for part in upstream.split("/")))):
                raise ValueError("Invalid OpenRouter upstream provider")
            # Optional OpenRouter reasoning knob, forwarded to the proxy as OPENROUTER_REASONING.
            # 'off'/'' keeps the previous wire format; valid values are a token budget (int) or
            # a named effort the OpenRouter API accepts (minimal|low|medium|high|xhigh|max).
            reasoning = values.get("OPENROUTER_REASONING", "")
            if not isinstance(reasoning, str) or len(reasoning) > 32 or not re.fullmatch(
                    r"(|off|minimal|low|medium|high|xhigh|max|[1-9][0-9]{0,5})", reasoning):
                raise ValueError("Invalid OpenRouter reasoning option")
            result = {"SONNET_PROVIDER": provider, "OPENROUTER_API_KEY": read_key(values), "OPENROUTER_MODEL": model}
            if upstream:
                result["OPENROUTER_UPSTREAM_PROVIDER"] = upstream
            if reasoning and reasoning != "off":
                result["OPENROUTER_REASONING"] = reasoning
            return result
        except (OSError, ValueError):
            raise OpenRouterConfigError() from None
    if provider != "local":
        raise ValueError("Unknown Sonnet provider")
    values = settings("local")
    values = {**values, **{name: os.environ[name] for name in
              ("LOCAL_LLM_URL", "LOCAL_LLM_MODEL", "LOCAL_LLM_API_KEY", "LOCAL_LLM_ALLOW_REMOTE", "LOCAL_LLM_HTTP_URL", "LOCAL_LLM_MODELS_URL", "LOCAL_LLM_CA_FILE", "LOCAL_LLM_ALT_MODEL") if name in os.environ}}
    url = values.get("LOCAL_LLM_URL", "http://127.0.0.1:11434/v1/messages")
    remote = values.get("LOCAL_LLM_ALLOW_REMOTE", "false").strip().lower()
    if remote not in {"true", "false"}:
        raise ValueError("LOCAL_LLM_ALLOW_REMOTE must be true or false")
    http_url = values.get("LOCAL_LLM_HTTP_URL", "")
    parsed, origin = local_endpoint(url, remote == "true", http_url)
    model = values.get("LOCAL_LLM_MODEL", "").strip()
    if (require_model and not model) or any(ord(char) < 32 for char in model):
        raise ValueError("Set LOCAL_LLM_MODEL in routeyard.config.yaml (local: model) or the process environment")
    key = values.get("LOCAL_LLM_API_KEY", "")
    if any(ord(char) < 32 or ord(char) == 127 for char in key):
        raise ValueError("Invalid Local LLM key; value hidden")
    models_url = values.get("LOCAL_LLM_MODELS_URL", "") or urlunsplit((parsed.scheme, parsed.netloc, "/v1/models", "", ""))
    if any(ord(char) < 33 or ord(char) == 127 for char in models_url):
        raise ValueError("Invalid Local model-list URL; value hidden")
    try:
        models = urlsplit(models_url)
        models_origin = (models.scheme, models.hostname, models.port if models.port is not None else (443 if models.scheme == "https" else 80))
    except ValueError:
        raise ValueError("Invalid Local model-list URL; value hidden") from None
    if (models_origin != origin or models.port == 0 or models.username is not None or models.password is not None
            or models.query or models.fragment or not models.path.startswith("/")):
        raise ValueError("Local model-list URL must have the same origin without credentials or query")
    ca_file = values.get("LOCAL_LLM_CA_FILE", "").strip()
    if ca_file:
        try:
            routeHttp.tls_context(ca_file)
        except ValueError:
            raise ValueError("Invalid Local CA file; set ca_file to the absolute path of a PEM certificate") from None
    result = {"SONNET_PROVIDER": provider, "LOCAL_LLM_URL": url, "LOCAL_LLM_MODEL": model,
              "LOCAL_LLM_API_KEY": key, "LOCAL_LLM_ALLOW_REMOTE": remote, "LOCAL_LLM_HTTP_URL": http_url, "LOCAL_LLM_MODELS_URL": models_url}
    alt_model = values.get("LOCAL_LLM_ALT_MODEL", "").strip()
    if any(ord(char) < 32 for char in alt_model):
        raise ValueError("Invalid alt_model in routeyard.config.yaml (local: alt_model)")
    if alt_model:
        result["LOCAL_LLM_ALT_MODEL"] = alt_model
    return {**result, "LOCAL_LLM_CA_FILE": ca_file} if ca_file else result


def configured_provider() -> str:
    """Use the saved default, otherwise select the only usable service without guessing."""
    preferred = routeConfig.Store(brandNames.data_path(ROOT, routeConfig.CONFIG_NAME)).default_provider()
    if preferred != "auto":
        # A broken preference must not silently route to a different service.
        if preferred != "sonnet":
            provider_config(preferred)
        return preferred
    ready, failures = [], []
    for name in ("openrouter", "local", "cli"):
        try:
            provider_config(name)
        except (OSError, ValueError) as error:
            failures.append((name, error))
        else:
            ready.append(name)
    if len(ready) > 1:
        raise ProviderChoiceError(ready)
    if len(ready) == 1:
        return ready[0]
    if any(settings("cli").get(key) for key in ("CLI_KIND", "CLI_MODEL", "CLI_BINARY")):
        raise routeCli.CliError("invalid_cli_configuration")
    # Nothing is usable. Point a Local-only user at the Local section instead of telling
    # them to fill OpenRouter; a first-run install still gets the OpenRouter setup help.
    try:
        local_source = routeConfig.Store(brandNames.data_path(ROOT, routeConfig.CONFIG_NAME)).source("local")
    except (OSError, ValueError):
        local_source = "none"
    if local_source != "none":
        raise LocalStartupError("local_configuration_invalid")
    raise OpenRouterConfigError()


DUAL_ALIASES = {"openrouter": "claude-route-openrouter", "local": "claude-route-local"}


def _second_model_named() -> bool:
    """Whether a second Local model is set at all, before the full Local check is worth running."""
    if os.environ.get("LOCAL_LLM_ALT_MODEL", "").strip():
        return True
    try:
        return bool(settings("local").get("LOCAL_LLM_ALT_MODEL", "").strip())
    except (OSError, ValueError):
        return False


def dual_provider_setup(provider: str) -> dict | None:
    """Proxy env that exposes one extra /model entry, or None.

    A second Local model (``local: alt_model``) takes the slot; otherwise the other configured
    provider does, opt-in through ``routing: dual_provider``. A missing or broken alternate keeps
    the session single-model instead of failing startup: this is a convenience, not a need.
    """
    if provider not in DUAL_ALIASES:
        return None
    if provider == "local" and _second_model_named():
        try:
            config = provider_config("local")
        except (OSError, ValueError):
            config = {}
        second = config.get("LOCAL_LLM_ALT_MODEL")
        if second and second != config.get("LOCAL_LLM_MODEL"):
            return _local_alternate(config, second)
    try:
        enabled = (settings("routing").get("ROUTE_DUAL_PROVIDER") or "").strip().lower()
    except (OSError, ValueError):
        return None
    if enabled not in {"true", "1", "yes"}:
        return None
    other = "local" if provider == "openrouter" else "openrouter"
    try:
        config = provider_config(other)
    except (OSError, ValueError):
        return None
    fragment = {"ROUTE_ALT_PROVIDER": other, "ROUTE_ALT_ALIAS": DUAL_ALIASES[other]}
    if other == "openrouter":
        fragment.update(ROUTE_ALT_MODEL=config["OPENROUTER_MODEL"], ROUTE_ALT_KEY=config["OPENROUTER_API_KEY"])
        if config.get("OPENROUTER_UPSTREAM_PROVIDER"):
            fragment["ROUTE_ALT_UPSTREAM_PROVIDER"] = config["OPENROUTER_UPSTREAM_PROVIDER"]
        if config.get("OPENROUTER_REASONING"):
            fragment["ROUTE_ALT_REASONING"] = config["OPENROUTER_REASONING"]
    else:
        return _local_alternate(config, config["LOCAL_LLM_MODEL"])
    return fragment


def _local_alternate(config: dict, model: str) -> dict:
    fragment = {"ROUTE_ALT_PROVIDER": "local", "ROUTE_ALT_ALIAS": DUAL_ALIASES["local"],
                "ROUTE_ALT_URL": config["LOCAL_LLM_URL"], "ROUTE_ALT_MODEL": model,
                "ROUTE_ALT_KEY": config.get("LOCAL_LLM_API_KEY", ""),
                "ROUTE_ALT_ALLOW_REMOTE": config["LOCAL_LLM_ALLOW_REMOTE"],
                "ROUTE_ALT_HTTP_URL": config.get("LOCAL_LLM_HTTP_URL", "")}
    if config.get("LOCAL_LLM_CA_FILE"):
        fragment["LOCAL_LLM_CA_FILE"] = config["LOCAL_LLM_CA_FILE"]
    return fragment


def dual_cli_env(fragment: dict) -> dict:
    """Show the alternate provider in Claude Code's /model picker (one custom entry)."""
    label = "OpenRouter" if fragment["ROUTE_ALT_PROVIDER"] == "openrouter" else "Local"
    name = f"{label} ({fragment['ROUTE_ALT_MODEL']})"
    if len(name) > 60:
        name = name[:57] + "..."
    return {"ANTHROPIC_CUSTOM_MODEL_OPTION": fragment["ROUTE_ALT_ALIAS"],
            "ANTHROPIC_CUSTOM_MODEL_OPTION_NAME": name,
            "ANTHROPIC_CUSTOM_MODEL_OPTION_DESCRIPTION": f"Send this model's requests to {label}"}


# Env names the CLI must never see: alternate-provider routing (proxy-only secrets) and the
# /model picker hooks this launcher owns. Shared by the session environment and the auth
# probe, which otherwise rebuilds the caller's environment and would inherit a stale export.
_CLI_ENV_STRIP = ("ROUTE_ALT_PROVIDER", "ROUTE_ALT_MODEL", "ROUTE_ALT_URL", "ROUTE_ALT_KEY",
                  "ROUTE_ALT_ALLOW_REMOTE", "ROUTE_ALT_HTTP_URL", "ROUTE_ALT_ALIAS",
                  "ROUTE_ALT_UPSTREAM_PROVIDER", "OPENROUTER_UPSTREAM_PROVIDER",
                  "ANTHROPIC_CUSTOM_MODEL_OPTION", "ANTHROPIC_CUSTOM_MODEL_OPTION_NAME",
                  "ANTHROPIC_CUSTOM_MODEL_OPTION_DESCRIPTION")


class NoLocalRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def check_local() -> dict:
    """Read model metadata only: no CLI authentication, inference, fallback, or installation."""
    base = {"local_check": False, "inference_checked": False}
    try:
        config = provider_config("local", require_model=False)
        headers = {"Accept": "application/json"}
        if config["LOCAL_LLM_API_KEY"]:
            headers["Authorization"] = "Bearer " + config["LOCAL_LLM_API_KEY"]
        request = urllib.request.Request(config["LOCAL_LLM_MODELS_URL"], headers=headers)
        opener = routeHttp.build_opener(NoLocalRedirect(), config.get("LOCAL_LLM_CA_FILE", ""))
        with opener.open(request, timeout=5) as response:
            if response.status != 200:
                return {**base, "reason": "http_error", "status": response.status}
            payload = response.read(1024 * 1024 + 1)
        if len(payload) > 1024 * 1024:
            return {**base, "reason": "response_too_large"}
        data = json.loads(payload)
        if not isinstance(data, dict):
            return {**base, "reason": "invalid_model_list"}
        entries = data.get("data", data.get("models"))
        if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
            return {**base, "reason": "invalid_model_list"}
        ids = [item.get("id", item.get("name", item.get("model"))) for item in entries]
        if any(not isinstance(item, str) or not item for item in ids):
            return {**base, "reason": "invalid_model_list"}
        model = config["LOCAL_LLM_MODEL"]
        found = bool(model) and model in ids
        return {**base, "local_check": found, "model_count": len(ids), "configured_model_found": found,
                "reason": "ready_metadata_only" if found else "model_not_found" if model else "model_not_configured"}
    except urllib.error.HTTPError as error:
        result = {**base, "reason": "redirect_rejected" if 300 <= error.code < 400 else "http_error", "status": error.code}
        error.close()
        return result
    except urllib.error.URLError as error:
        # A refused certificate is fixed with ca_file, so it is named apart from a dead server.
        untrusted = isinstance(error.reason, ssl.SSLCertVerificationError)
        return {**base, "reason": "tls_untrusted" if untrusted else "connection_failed"}
    except (TimeoutError, OSError):
        return {**base, "reason": "connection_failed"}
    except http.client.HTTPException:
        return {**base, "reason": "connection_failed"}
    except (ValueError, UnicodeError):
        return {**base, "reason": "invalid_configuration_or_response"}


def log_route_marker(text: str) -> None:
    """Append a launcher lifecycle marker beside the proxy events, so a dropped session is explainable."""
    stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    try:
        with (ROOT / ".route.log").open("a", encoding="utf-8") as handle:
            handle.write(f"{stamp} --- {text} ---\n")
    except OSError:
        pass


# Overridable so tests never touch a real session's handoff file.
HANDOFF_FILE = Path(os.environ.get("ROUTE_HANDOFF_PATH") or (ROOT / ".session-handoff.json"))

# Renaming over a file some Windows reader or scanner holds open fails with these.
def _rename_with_retry(source: Path, target: Path) -> bool:
    """os.replace with bounded jittered retries for Windows sharing/locking contention."""
    try:
        atomicReplace.replace(source, target)
        return True
    except OSError:
        return False


def write_json_state(path: Path, payload: dict) -> bool:
    """Write JSON state so no reader can observe a partially written file.

    The rename retries Windows contention, then falls back to a documented non-atomic
    in-place rewrite: a reader holding the target open can block every rename, and a
    stale handoff is worse than a briefly torn one. One diagnostic reports that fallback.
    Returns False when the state could not be written at all; temp files never survive.
    A target that is a symbolic link or junction is never followed (audit L15).
    """
    text = json.dumps(payload)
    temporary = None
    try:
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            # Follow a planted link and the state rewrite lands on an arbitrary target
            # (audit L15). Refuse instead: a stale handoff is recoverable, a redirected
            # write is not. The caller already treats False as "state unavailable".
            print(json.dumps({"event": "state_write_refused", "file": path.name}), file=sys.stderr, flush=True)
            return False
        descriptor, name = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent))
        temporary = Path(name)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if _rename_with_retry(temporary, path):
            return True
        # Re-check after the retries: the window is exactly when a link can be planted.
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            print(json.dumps({"event": "state_write_refused", "file": path.name}), file=sys.stderr, flush=True)
            return False
        path.write_text(text, encoding="utf-8")
        print(json.dumps({"event": "state_write_fallback", "file": path.name}),
              file=sys.stderr, flush=True)
        return True
    except (OSError, TypeError):
        return False
    finally:
        try:
            if temporary is not None:
                temporary.unlink()
        except OSError:
            pass


def _git_branch(repo_root: Path):
    """Branch name from .git/HEAD, including worktree gitdir indirection; no subprocess."""
    head = None
    marker = repo_root / ".git"
    if marker.is_dir():
        head = marker / "HEAD"
    elif marker.is_file():
        try:
            pointer = marker.read_text(encoding="utf-8").strip()
        except OSError:
            pointer = ""
        if pointer.startswith("gitdir:"):
            target = Path(pointer.split(":", 1)[1].strip())
            if not target.is_absolute():
                target = (repo_root / target).resolve()
            head = target / "HEAD"
    if head is None:
        return None
    try:
        value = head.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if value.startswith("ref: refs/heads/"):
        return value[len("ref: refs/heads/"):][:200] or None
    return value[:40] or None


def project_context(cwd=None) -> dict:
    """Describe the launch directory and its git checkout without invoking git."""
    base = Path(cwd or Path.cwd()).resolve()
    project = base.name or str(base)
    repo = branch = None
    for parent in (base, *base.parents):
        if (parent / ".git").exists():
            repo = parent.name
            branch = _git_branch(parent)
            break
    return {"cwd": str(base)[:1024], "project": project[:200],
            "repo": repo[:200] if repo else None, "branch": branch}


def _process_start_time(pid):
    """Creation time of a pid as epoch seconds, or None when it cannot be verified."""
    identity = localProcessTree.process_identity(pid)
    if identity is None:
        return None
    # Windows FILETIME uses 100 ns ticks from 1601. Handoffs store Unix seconds.
    return (identity[1] - 116444736000000000) / 10_000_000


def _set_handoff_owner(record, pid):
    record["launcher_pid"] = pid
    started = _process_start_time(pid)
    if started is None:
        record.pop("launcher_started", None)
    else:
        record["launcher_started"] = started


def _publish_handoff(path, payload, previous=None, replacing_instance=None):
    """Publish under the same lock used by cleanup and other session writers."""
    try:
        with routeConfig.Store(path)._cross_process_lock():
            if previous is not None and json.loads(path.read_text(encoding="utf-8")) != previous:
                return False
            if replacing_instance is not None:
                try:
                    current = json.loads(path.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    pass  # The old owner already cleared its pointer.
                else:
                    if not isinstance(current, dict) or current.get("instance_id") != replacing_instance:
                        return True  # Keep a newer primary session selected.
            return write_json_state(path, payload)
    except (OSError, ValueError):
        return False


def write_handoff(*, port, nonce, proxy_pid, provider, cli_pid, mode, dual=None, instance_id=None,
                  instance_dir=None, detached=False, replacing_instance=None, detach_pending=False,
                  frontend_owner=None):
    """Record the live route so another terminal can take it over without changing the port.

    ``dual`` is the non-secret alternate topology ({provider, alias, model}) an ordinary
    session exposed in the CLI's /model picker; a takeover must keep accepting the same
    alias or the already-running CLI would start getting 403s for its own model entry.
    """
    if not isinstance(port, int) or not isinstance(proxy_pid, int):
        return  # nothing usable to record (also keeps mocked sessions out of the file)
    payload = {"port": port, "nonce": nonce, "proxy_pid": proxy_pid,
               "provider": provider, "mode": mode, "started": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    # The takeover path keeps serving after the original launcher exits; a start-time
    # snapshot lets it distinguish "pid reused by another process" from "client gone".
    _set_handoff_owner(payload, cli_pid)
    if frontend_owner is not None:
        payload["frontend_pid"], payload["frontend_started"] = frontend_owner
    if detached:
        payload["detached"] = True
    if detach_pending:
        payload["detach_pending"] = True
    if dual:
        payload["dual"] = {"provider": dual["ROUTE_ALT_PROVIDER"], "alias": dual["ROUTE_ALT_ALIAS"],
                           "model": dual["ROUTE_ALT_MODEL"]}
    context = project_context()
    for key in ("cwd", "project", "repo", "branch"):
        if context.get(key):
            payload[key] = context[key]
    if instance_id and instance_dir:
        payload["instance_id"] = instance_id
        if not _publish_handoff(instance_dir / "handoff.json", payload):
            print(json.dumps({"event": "instance_handoff_unavailable"}), file=sys.stderr, flush=True)
    if not _publish_handoff(HANDOFF_FILE, payload, replacing_instance=replacing_instance):
        print(json.dumps({"event": "session_handoff_unavailable"}), file=sys.stderr, flush=True)


def read_handoff():
    """The live session record, retrying the window where another process replaces it.

    Windows reports a file that is being renamed over as "access denied", not "missing",
    so a single read during a heartbeat or takeover update would look like no session.
    """
    data = None
    for attempt in range(3):
        try:
            data = json.loads(HANDOFF_FILE.read_text(encoding="utf-8"))
            break
        except (FileNotFoundError, ValueError):
            return None
        except OSError:
            if attempt == 2:
                return None
            time.sleep(0.02)
    if not isinstance(data, dict) or not isinstance(data.get("port"), int):
        return None
    return data


def _clear_owned_handoff(path, proxy_pid, nonce=None, instance_id=None):
    try:
        with routeConfig.Store(path)._cross_process_lock():
            current = json.loads(path.read_text(encoding="utf-8"))
            if (isinstance(current, dict) and current.get("proxy_pid") == proxy_pid
                    and (nonce is None or current.get("nonce") == nonce)
                    and (instance_id is None or current.get("instance_id") == instance_id)):
                path.unlink()
    except (OSError, ValueError):
        pass


def clear_handoff(*, proxy_pid, nonce=None, instance_id=None):
    _clear_owned_handoff(HANDOFF_FILE, proxy_pid, nonce, instance_id)


def instance_directory(root, instance_id):
    """Create one private session directory; never follow user-supplied links."""
    if str(uuid.UUID(instance_id)) != instance_id:
        raise ValueError("invalid_instance_id")
    current = Path(root)
    for part in (".usage-stats", "instances", instance_id):
        current = current / part
        if current.is_symlink() or getattr(current, "is_junction", lambda: False)():
            raise ValueError("unsafe_instance_directory")
        current.mkdir(mode=0o700, exist_ok=True)
        if current.is_symlink() or getattr(current, "is_junction", lambda: False)():
            raise ValueError("unsafe_instance_directory")
    return current


def clear_instance_handoff(instance_dir, proxy_pid):
    """Remove only this launcher's own live pointer; retain observed usage data."""
    _clear_owned_handoff(instance_dir / "handoff.json", proxy_pid)


def port_open(port, timeout=0.5):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(timeout)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def verify_owned_proxy(port, nonce, timeout=5.0) -> bool:
    """Prove the listener on `port` is this launcher's proxy, not a squatter.

    Audit L5: after a takeover the old proxy releases the port and a replacement binds it.
    Nothing stops another local process from grabbing it in that window, and the CLI would
    then send its OAuth login and prompts to that process. The proxy answers /api/hello only
    for the token it was started with, so a matching answer is evidence of ownership. Any
    failure — including a proxy that is not listening yet — reports False and the caller aborts
    before the CLI starts.
    """
    deadline = time.monotonic() + timeout
    request = urllib.request.Request(f"http://127.0.0.1:{port}/api/hello", method="HEAD",
                                     headers={"x-local-route-token": nonce})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoLocalRedirect())
    while time.monotonic() < deadline:
        try:
            with opener.open(request, timeout=1) as response:
                return response.status == 200
        except urllib.error.HTTPError as error:
            # A different token or a foreign HTTP server: this port is not ours.
            error.close()
            return False
        except (urllib.error.URLError, OSError):
            time.sleep(0.05)
    return False


def read_instance_handoff(instance_dir):
    """Read one instance handoff without raising."""
    try:
        data = json.loads((Path(instance_dir) / "handoff.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, AttributeError):
        return None
    return data if isinstance(data, dict) else None


def spawn_instance_keeper(instance_dir, stdin):
    """Detach a keeper that holds one routed proxy for a --bg (detached) session.

    The keeper inherits ``stdin`` — a duplicated end of the proxy's parent pipe — so
    the proxy keeps serving after this launcher exits. The proxy exits when that last
    pipe end closes, which the keeper does when it decides the session is over
    (see ``keep_instance_alive``) or is itself stopped.
    """
    flags = _NO_WINDOW | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    return subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--keep-instance", str(instance_dir)],
                            stdin=stdin, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)


def _adopt_detached_handoff(directory, pid):
    record = read_instance_handoff(directory)
    if not record or type(record.get("proxy_pid")) is not int:
        return
    owned = record.copy()
    _set_handoff_owner(owned, pid)
    owned["detached"] = True
    owned.pop("detach_pending", None)
    if owned != record and _publish_handoff(directory / "handoff.json", owned, previous=record):
        _publish_handoff(HANDOFF_FILE, owned, previous=record)


def keep_instance_alive(instance_dir, poll_seconds=2.0) -> int:
    """Hold a routed proxy for a detached (--bg) session after its launcher exits.

    A ``--bg`` native session returns to the shell while the detached CLI keeps
    running, so the launcher must not terminate its proxy on exit. This keeper owns
    a duplicated proxy pipe end (see ``spawn_instance_keeper``); it returns the
    moment the instance handoff for that proxy is gone (takeover completed, the
    session was stopped, or an orphan sweep cleared the instance) or the proxy
    stops answering its own token. Exiting closes the last pipe end and the proxy
    exits with it. Returns 0.

    Both parent and keeper may publish the keeper's pid after frontend success.
    Publishing before the launcher exits protects the new session from the
    dashboard's dead-owner sweep.
    """
    _adopt_detached_handoff(instance_dir, os.getpid())
    while True:
        record = read_instance_handoff(instance_dir)
        if record is None:
            log_route_marker("keeper instance handoff gone; releasing the routed proxy")
            return 0
        port = record.get("port")
        if type(port) is not int or not 1 <= port <= 65535:
            # A corrupt handoff must end the keeper, not raise out of it: an exception here
            # would drop the keeper's pipe end and take a healthy proxy with it.
            log_route_marker("keeper instance handoff has no usable port; releasing the routed proxy")
            return 0
        if not port_open(port):
            log_route_marker(f"keeper proxy port closed; releasing the routed proxy")
            return 0
        try:
            if not verify_owned_proxy(record.get("port"), record.get("nonce"), timeout=poll_seconds):
                log_route_marker("keeper proxy no longer answers its token; releasing the routed proxy")
                return 0
        except (OSError, ValueError):
            return 0
        time.sleep(poll_seconds)


def handover_timeout_seconds() -> float:
    """Client wait must cover the proxy's drain cap, or the launcher fails first."""
    try:
        milliseconds = int(os.environ.get("ROUTE_HANDOVER_TIMEOUT_MS") or 120000)
    except ValueError:
        milliseconds = 120000
    return max(milliseconds, 1000) / 1000 + 5




def _handover_report(response):
    raw = response.read(65537)
    if len(raw) > 65536:
        raise ValueError("oversized handover response")
    report = json.loads(raw)
    if not isinstance(report, dict):
        raise ValueError("invalid handover response")
    return report


def _instance_handover(port, nonce, expected_instance, timeout):
    """Verify the selected proxy and drain it on the very same TCP connection."""
    headers = {"x-local-route-token": nonce}
    with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=2)) as connection:
        connection.connect()
        connection.auto_open = False  # Losing this socket must never select another listener.
        connection.request("GET", "/api/metrics", headers=headers)
        with connection.getresponse() as response:
            raw = response.read(256 * 1024 + 1)
            if response.status != 200 or len(raw) > 256 * 1024:
                raise RuntimeError("Cannot verify the selected proxy; automatic takeover skipped")
            metrics = json.loads(raw)
        if not isinstance(metrics, dict) or metrics.get("instanceId") != expected_instance:
            raise RuntimeError("Selected proxy instance changed; automatic takeover skipped")
        if metrics.get("inflightRequests") != 0 or connection.sock is None:
            raise RuntimeError("Selected proxy is busy or disconnected; automatic takeover skipped")
        connection.sock.settimeout(timeout)
        connection.request("POST", "/api/handover", body=b"", headers=headers)
        with connection.getresponse() as response:
            report = _handover_report(response)
            if response.status == 409 and report.get("reverted") is True:
                raise RuntimeError("The proxy kept serving an active turn and reverted the handover")
            if response.status != 200:
                raise RuntimeError(f"The proxy answered the handover with HTTP {response.status}")
            return report


def request_handover(port, nonce, timeout=None, *, expected_instance=None):
    """Ask the running proxy to drain and exit so this launcher can rebind its port.

    A 409 means the drain cap expired with turns still active and the proxy reverted to
    serving; the body carries the report, so surface it instead of a bare HTTP error.
    """
    if timeout is None:
        timeout = handover_timeout_seconds()
    if expected_instance is not None:
        return _instance_handover(port, nonce, expected_instance, timeout)
    request = urllib.request.Request(f"http://127.0.0.1:{port}/api/handover", data=b"",
                                     method="POST", headers={"x-local-route-token": nonce})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoLocalRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            try:
                return _handover_report(response)
            except (ValueError, RecursionError) as exc:
                raise RuntimeError("Invalid handover response") from exc
    except urllib.error.HTTPError as error:
        try:
            report = _handover_report(error)
        except (ValueError, RecursionError):
            report = {}
        finally:
            # An unclosed HTTPError keeps the socket until GC; close it explicitly.
            error.close()
        if error.code == 409 and report.get("reverted") is True:
            raise RuntimeError(
                "The proxy kept serving an active turn and reverted the handover; "
                "retry after it finishes") from None
        raise RuntimeError(f"The proxy answered the handover with HTTP {error.code}") from None


def wait_for_port_release(port, timeout=25):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not port_open(port):
            return True
        time.sleep(0.1)
    return False


def clean_env() -> dict:
    # Keep OS execution variables; never inherit another provider's auth or model routing.
    return {k: v for k, v in os.environ.items()
            if not k.upper().startswith(("ANTHROPIC_", "CLAUDE_CODE_", "OPENROUTER_"))
            and k.upper() not in {"CLAUDE_CONFIG_DIR", "CLAUDECODE", PRO_SESSION_GATE, "ROUTE_ALT_UPSTREAM_PROVIDER"}}


def node_trust(env: dict) -> None:
    """Let a Node child trust the Local CA named in ``env``, on top of what it already trusts.

    ``NODE_EXTRA_CA_CERTS`` takes one file, so a CA the user already set there (a company
    gateway, say) is kept by writing both into a bundle. The trust is process-wide in Node.
    """
    ca_file = env.get("LOCAL_LLM_CA_FILE")
    if not ca_file:
        return
    existing = env.get("NODE_EXTRA_CA_CERTS")
    env["NODE_EXTRA_CA_CERTS"] = ca_file
    if not existing or os.path.normcase(os.path.abspath(existing)) == os.path.normcase(os.path.abspath(ca_file)):
        return
    try:
        bundle = Path(existing).read_bytes().rstrip() + b"\n" + Path(ca_file).read_bytes()
    except OSError:
        return  # the earlier file is unreadable, so Node was not trusting it either
    target = ROOT / f".ca-bundle-{hashlib.sha256(bundle).hexdigest()[:16]}.pem"
    if not target.exists():
        partial = target.with_name(f"{target.name}.{os.getpid()}.tmp")
        partial.write_bytes(bundle)
        os.replace(partial, target)
    env["NODE_EXTRA_CA_CERTS"] = str(target)


def run_cli(command: list, env: dict, prompt: str | None = None) -> int:
    """Run Claude Code in the foreground; a --print prompt goes through stdin, not argv.

    An argv prompt is visible to every process the same user runs. Print mode reads text from
    stdin by default (`--input-format text`), so piping it keeps the prompt out of the process
    list while stdout/stderr and the exit code behave exactly like the previous direct call.
    """
    if prompt is None:
        return subprocess.call(command, env=env)
    # The CLI reads its stdin as UTF-8 (the proxy already speaks UTF-8 to CLI backends);
    # the console code page would reject a prompt that contains another script's letters.
    return subprocess.run(command, env=env, input=prompt, text=True, encoding="utf-8",
                          check=False).returncode


def run_owned(args: list, env: dict, cwd: str, prompt: str = "", timeout: int = 120) -> dict:
    process = subprocess.Popen(args, env=env, cwd=cwd, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, encoding="utf-8", creationflags=_NO_WINDOW)
    # Captured while the child is alive; the Popen handle keeps this pid ours until reaped.
    identity = localProcessTree.process_identity(process.pid)
    try:
        output, error_text = process.communicate(prompt, timeout=timeout)
    except (subprocess.TimeoutExpired, KeyboardInterrupt):
        # A tree kill by bare pid is only safe while the pid still names this child.
        localProcessTree.kill_owned_tree(process, identity)
        try:
            process.communicate(timeout=5)
        except (subprocess.TimeoutExpired, OSError, ValueError):
            pass
        raise
    if process.returncode:
        detail = " ".join((error_text or "").split())[:300]
        raise RuntimeError("Claude Plan request failed; no fallback attempted"
                           + (f" (exit {process.returncode}: {detail})" if detail else f" (exit {process.returncode})"))
    result = json.loads(output)
    if not isinstance(result, dict):
        raise ValueError("Expected Claude JSON response")
    return result


@contextlib.contextmanager
def _prepared_cli(check=False, values=None):
    if values is None:
        values = provider_config("cli")
    with cliBackend.serve(values) as (backend, url, token):
        if check and check_cli_backend(backend) != 0:
            raise LocalStartupError("local_cli_backend_unavailable")
        config = {**values, "LOCAL_LLM_URL": url, "LOCAL_LLM_MODEL": backend.protocol_model,
                  "LOCAL_LLM_API_KEY": token, "LOCAL_LLM_ALLOW_REMOTE": "false", "LOCAL_LLM_HTTP_URL": ""}
        yield config, backend


@contextlib.contextmanager
def _background_cli_session(debug, port, nonce, detach_if):
    # The long-lived owner opens both listeners. Configuration and credentials stay
    # on anonymous pipes; EOF before the detach acknowledgement cancels startup.
    stderr = None if debug and sys.stderr.isatty() else subprocess.DEVNULL
    child = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--own-cli-session"],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
                             text=True, encoding="utf-8", creationflags=_NO_WINDOW | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    detached = False
    try:
        child.stdin.write(json.dumps([debug, port, nonce]) + "\n")
        child.stdin.flush()
        for line in child.stdout:
            notice = json.loads(line)
            if "route_env" in notice:
                delta = notice["route_env"]
                break
            if notice.get("owner_error") == "plan_login":
                raise PlanLoginError()
            if notice.get("owner_error") == "cli_backend":
                raise cliBackend.BackendError(notice["reason"])
            if notice.get("provider") == "cli" and "connection_check" in notice:
                print(json.dumps(notice), flush=True)
        else:
            raise LocalStartupError("local_cli_backend_unavailable")
        env = os.environ.copy()
        for name in delta["unset"]:
            env.pop(name, None)
        env.update(delta["set"])
        yield env
        if detach_if is None or detach_if():
            child.stdin.write("detach\n")
            child.stdin.flush()
            detached = True
    finally:
        with contextlib.suppress(BrokenPipeError):
            child.stdin.close()
        child.stdout.close()
        if not detached:
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.terminate()
                child.wait()


def _own_cli_session():
    debug, port, nonce = json.loads(sys.stdin.readline())
    # The parent forwards the ordinary connection check, then consumes the route
    # environment privately. No child retains a handle to its parent's output pipe.
    with _prepared_cli() as (config, backend):
        with _routed_session("cli", debug=debug, port=port, nonce=nonce, _config=config,
                             _backend=backend, _with_owner=True, _detach_pending=True) as (env, proxy, directory):
            delta = {"set": {key: value for key, value in env.items() if os.environ.get(key) != value},
                     "unset": [key for key in os.environ if key not in env]}
            print(json.dumps({"route_env": delta}), flush=True)
            if sys.stdin.readline().strip() == "detach":
                _adopt_detached_handoff(directory, os.getpid())
                _wait_for_detached_proxy(proxy, directory)
    return 0


def _wait_for_detached_proxy(proxy, directory):
    while proxy.poll() is None:
        record = read_instance_handoff(directory)
        if not record or record.get("proxy_pid") != proxy.pid:
            break
        time.sleep(1)


@contextlib.contextmanager
def routed_session(provider: str = "openrouter", local_only: bool = False, local_compat: bool = False,
                   openrouter_compat: bool = False, debug: bool = False, port=None, nonce=None,
                   background: bool = False, _prepared=None, _with_owner=False, _detach_if=None,
                   _replacing_instance=None, _plan_checked=False, _takeover_config=None, _frontend_owner=None):
    options = dict(local_only=local_only, local_compat=local_compat, openrouter_compat=openrouter_compat,
                   debug=debug, port=port, nonce=nonce, background=background)
    if _replacing_instance is not None:
        options["_replacing_instance"] = _replacing_instance
    if _plan_checked:
        options["_plan_checked"] = True
    if _with_owner:
        options["_with_owner"] = True
    if _frontend_owner is not None:
        options["_frontend_owner"] = _frontend_owner
    if _takeover_config is not None:
        options["_takeover_config"] = _takeover_config
    if provider != "cli":
        if _detach_if is not None:
            options["_detach_if"] = _detach_if
        with _routed_session(provider, **options) as env:
            yield env
        return
    if local_only or local_compat or openrouter_compat:
        raise ValueError("CLI backend requires ordinary Claude Code mode")
    if background:
        with _background_cli_session(debug, port, nonce, _detach_if) as env:
            yield env
        return
    with (contextlib.nullcontext(_prepared) if _prepared is not None else _prepared_cli()) as (config, backend):
        with _routed_session(provider, **options, _config=config, _backend=backend,
                             _cli_checked=_prepared is not None) as env:
            yield env


def _verify_port_owned(port, nonce, proxy) -> bool:
    """Prove the listener is the proxy this launcher spawned before the CLI uses it (audit L5).

    A squatter that wins the release/rebind window of a takeover would otherwise receive the
    session's login and prompts. Only a live child can be verified: when a caller stubs the
    spawner (tests, embedders) the "proxy" is not running and there is nothing to check, so
    those callers keep their previous contract. A real `Popen.poll()` returns None while the
    child runs and an int once it exited.
    """
    pid = getattr(proxy, "pid", None)
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return True
    if not isinstance(proxy, _REAL_POPEN):
        return True    # a stub: nothing was spawned, so there is no port to prove
    status = proxy.poll()
    if isinstance(status, int):
        return False   # the child already exited: whatever answers is not ours
    return verify_owned_proxy(port, nonce)


# Local admission tuning forwarded to the proxy: (name, lower bound, upper bound). The
# bounds mirror the proxy's own startup validation (claudeRouteProxy.mjs), so the launcher
# never forwards a value the proxy would reject.
_LOCAL_ADMISSION_LIMITS = (
    ("ROUTE_LOCAL_CONCURRENCY", 1, 64),
    ("ROUTE_LOCAL_QUEUE_LIMIT", 0, 256),
    ("ROUTE_LOCAL_QUEUE_WAIT_MS", 0, 600000),
    ("ROUTE_LOCAL_ATTEMPT_TIMEOUT_MS", 30000, 900000),
)


def _local_admission_env(environ=None):
    """Validated Local admission tuning for the proxy environment.

    Only ASCII-digit values inside the documented bounds are forwarded so a typo
    cannot fail the proxy at startup (the proxy itself rejects out-of-range values);
    a set-but-invalid value is skipped so the proxy applies its own default.
    """
    environ = os.environ if environ is None else environ
    forwarded = {}
    for name, minimum, maximum in _LOCAL_ADMISSION_LIMITS:
        value = environ.get(name)
        if value is None:
            continue
        try:
            number = int(value)
        except ValueError:
            number = -1  # non-numeric or over-long: cannot be in range
        if not value.isascii() or number < minimum or number > maximum:
            print(json.dumps({"event": "local_admission_env_ignored", "name": name}), file=sys.stderr, flush=True)
            continue
        forwarded[name] = value
    return forwarded


def _normalize_config_dir(env):
    config_dir = env.get("CLAUDE_CONFIG_DIR")
    if not config_dir or Path(config_dir).resolve() == (Path.home() / ".claude-openrouter").resolve():
        # An explicit ~/.claude moves .claude.json inside it and hides native MCP registrations.
        env.pop("CLAUDE_CONFIG_DIR", None)


def _check_plan_login(claude):
    # Use the caller's login (including its OAuth token), independent of provider routing.
    probe_env = os.environ.copy()
    _normalize_config_dir(probe_env)
    for name in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", *_CLI_ENV_STRIP):
        probe_env.pop(name, None)
    try:
        auth = run_owned([claude, "auth", "status", "--json"], probe_env, str(Path.home()), timeout=60)
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
        raise PlanLoginError() from None
    if not (auth.get("loggedIn") is True and auth.get("authMethod") == "claude.ai"
            and auth.get("apiProvider") == "firstParty" and auth.get("subscriptionType") in ("pro", "max")):
        raise PlanLoginError()


@contextlib.contextmanager
def _routed_session(provider: str = "openrouter", local_only: bool = False, local_compat: bool = False,
                  openrouter_compat: bool = False, debug: bool = False,
                  port: int | None = None, nonce: str | None = None, _config=None, _backend=None,
                  background: bool = False, _cli_checked=False, _with_owner=False, _replacing_instance=None,
                  _plan_checked=False, _detach_if=None, _detach_pending=False, _takeover_config=None, _frontend_owner=None):
    """Own one loopback proxy; ordinary sessions alone use the subscription login."""
    if (local_only and provider != "local") or (local_compat and not local_only):
        raise ValueError("Local CLI mode requires the local provider")
    if openrouter_compat and (provider != "openrouter" or local_only or local_compat):
        raise ValueError("OpenRouter compatibility mode requires the OpenRouter provider only")
    isolated = local_only or openrouter_compat
    compat = local_compat or openrouter_compat
    startup_error = OpenRouterStartupError if openrouter_compat else LocalStartupError
    claude = shutil.which("claude")
    if not claude:
        if isolated:
            raise startup_error("local_cli_not_found")
        raise FileNotFoundError("Claude Code executable not found")
    env = clean_env() if isolated else os.environ.copy()
    if compat:
        # Preserve client preferences, never inherited provider routing or credentials.
        for name in ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_EFFORT_LEVEL", "MAX_THINKING_TOKENS",
                     "CLAUDE_CODE_MAX_OUTPUT_TOKENS", "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
                     "CLAUDE_CODE_MAX_CONTEXT_TOKENS", "CLAUDE_CODE_AUTOCOMPACT_PCT_OVERRIDE",
                     "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS", "CLAUDE_CODE_FORK_SUBAGENT",
                     "CLAUDE_CODE_FORWARD_SUBAGENT_TEXT", "CLAUDE_CODE_ENABLE_TASKS",
                     "CLAUDE_CODE_ENABLE_TODO_TOOLS", "CLAUDE_CODE_TASK_LIST_ID",
                     "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS", "CLAUDE_CODE_DISABLE_AGENT_VIEW",
                     "CLAUDE_CODE_DISABLE_MCP_TASK_BACKGROUND", "CLAUDE_CODE_AUTO_CONNECT_IDE",
                     "CLAUDE_CODE_PLUGIN_CACHE_DIR", "CLAUDE_CODE_PLUGIN_DIRS",
                     "CLAUDE_CODE_PLUGIN_DIR_WATCH", "CLAUDE_CODE_PLUGIN_SEED_DIR",
                     "CLAUDE_CODE_SYNC_PLUGIN_INSTALL", "CLAUDE_CODE_SYNC_PLUGIN_INSTALL_TIMEOUT_MS",
                     "CLAUDE_CODE_SYNC_SKILLS", "CLAUDE_CODE_SYNC_SKILLS_INSTALL_TIMEOUT_MS",
                     "CLAUDE_CODE_SYNC_SKILLS_WAIT_TIMEOUT_MS"):
            if name in os.environ:
                env[name] = os.environ[name]
        env.update(ANTHROPIC_DEFAULT_SONNET_MODEL="claude-sonnet-5-5", ANTHROPIC_DEFAULT_OPUS_MODEL="claude-opus-5-5",
                   ANTHROPIC_DEFAULT_HAIKU_MODEL="claude-haiku-5-5", ANTHROPIC_DEFAULT_FABLE_MODEL="claude-fable-5-1",
                   ANTHROPIC_SMALL_FAST_MODEL="claude-haiku-5-5", CLAUDE_CODE_SUBAGENT_MODEL="claude-sonnet-5-5")
    # Dual provider is an ordinary-session convenience: local-only and compatibility modes
    # rewrite requests and disable Plan fallback, so they never get a second provider.
    # OpenRouter keeps the stable protocol required by R1. Ordinary Local keeps
    # experimental betas so Claude Code can use deferred MCP ToolSearch; native
    # features that cannot be represented still route to Plan.
    if _takeover_config is None:
        dual = None if isolated or compat else dual_provider_setup(provider)
    else:
        primary_config, dual = _takeover_config
        if _config is None:  # The prepared CLI backend supplies its own loopback credentials.
            _config = primary_config
    if openrouter_compat or provider == "openrouter" or (
            dual is not None and dual.get("ROUTE_ALT_PROVIDER") == "openrouter"):
        # User requirement R1 (docs/USER-REQUIREMENTS.ko.md): an ordinary OpenRouter session
        # must route externally without -OpenRouterCompat. Narrowing this to compat mode in
        # e075542 made every request fall back to Plan; do not repeat that regression.
        env.update(CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS="1", CLAUDE_CODE_DISABLE_ADVISOR_TOOL="1")
    elif provider == "local" and not isolated:
        # Retain the pre-existing Advisor policy while enabling ToolSearch. Honor
        # an explicit user beta setting instead of overriding it.
        env["CLAUDE_CODE_DISABLE_ADVISOR_TOOL"] = os.environ.get("CLAUDE_CODE_DISABLE_ADVISOR_TOOL", "1")
    elif provider == "cli":
        # Claude Code is still the frontend in a CLI-backed session. Its experimental
        # beta headers can make ordinary Sonnet requests bypass the CLI for Plan before
        # they reach the bridge. Ask the frontend for the stable protocol instead;
        # never remove unknown betas or native tools from requests in the proxy.
        # Do not override an explicit Advisor setting here.
        env["CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS"] = "1"
    # The user's own Git Bash location is needed by the Bash tool; it is not provider routing.
    if isolated and "CLAUDE_CODE_GIT_BASH_PATH" in os.environ:
        env["CLAUDE_CODE_GIT_BASH_PATH"] = os.environ["CLAUDE_CODE_GIT_BASH_PATH"]
    env.pop("LOCAL_ROUTE_COMPAT", None)
    env.pop("OPENROUTER_ROUTE_COMPAT", None)
    for name in ("LOCAL_LLM_URL", "LOCAL_LLM_MODEL", "LOCAL_LLM_API_KEY", "LOCAL_LLM_ALLOW_REMOTE", "LOCAL_LLM_HTTP_URL", "LOCAL_LLM_MODELS_URL", "LOCAL_LLM_CA_FILE", "LOCAL_LLM_ALT_MODEL", "SONNET_PROVIDER", "CLI_KIND", "CLI_MODEL", "CLI_BINARY", "CLI_TIMEOUT_S"):
        env.pop(name, None)
    for name in _CLI_ENV_STRIP:
        env.pop(name, None)
    # Remove only provider credentials/routing left by the former OpenRouter setup.
    for name in ["ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN",
                 "OPENROUTER_API_KEY", "OPENROUTER_MODEL", "ANTHROPIC_BASE_URL", PRO_SESSION_GATE]:
        env.pop(name, None)
    for name in ["ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
                 "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_SMALL_FAST_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL"]:
        if env.get(name) == LEGACY_MODEL:
            env.pop(name)
    _normalize_config_dir(env)
    if not isolated and not _plan_checked:
        _check_plan_login(claude)
    node = shutil.which("node")
    if not node:
        if isolated:
            raise startup_error("local_node_not_found")
        raise FileNotFoundError("Node.js required for local routing")
    nonce = nonce or secrets.token_urlsafe(32)
    proxy_env = clean_env()
    for name in ("LOCAL_LLM_URL", "LOCAL_LLM_MODEL", "LOCAL_LLM_API_KEY", "LOCAL_LLM_ALLOW_REMOTE", "LOCAL_LLM_HTTP_URL", "LOCAL_LLM_MODELS_URL", "LOCAL_LLM_CA_FILE", "LOCAL_LLM_ALT_MODEL", "SONNET_PROVIDER",
                 "ROUTE_ALT_PROVIDER", "ROUTE_ALT_MODEL", "ROUTE_ALT_URL", "ROUTE_ALT_KEY", "ROUTE_ALT_ALLOW_REMOTE", "ROUTE_ALT_HTTP_URL", "ROUTE_ALT_ALIAS", "ROUTE_ALT_UPSTREAM_PROVIDER"):
        proxy_env.pop(name, None)
    try:
        config = _config if _config is not None else provider_config(provider)
    except (OSError, ValueError):
        if local_only:
            raise LocalStartupError("local_configuration_invalid") from None
        raise
    if provider == "openrouter" and not openrouter_compat:
        for name in ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
                     "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_DEFAULT_FABLE_MODEL", "ANTHROPIC_SMALL_FAST_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL"):
            if env.get(name) == config["OPENROUTER_MODEL"]:
                env.pop(name)
    if dual:
        env.update(dual_cli_env(dual))
    if _backend is None:
        connection_result = check_connection(provider, config=config)
    else:
        connection_result = 0 if _cli_checked else check_cli_backend(_backend)
    if connection_result != 0:
        if _backend is not None:
            # A failing CLI backend cannot be continued into: the session would start only to
            # die on its first turn. Abort before the CLI is spawned so the failure surfaces
            # as the startup diagnostic instead of a mid-session crash.
            raise LocalStartupError("local_cli_backend_unavailable")
        print(json.dumps({"event": "provider_connection_unavailable", "provider": provider,
                          "action": "continue", "plan_fallback": False}), flush=True)
    proxy_env.update(config, LOCAL_ROUTE_TOKEN=nonce, LOCAL_ROUTE_ONLY="1" if local_only else "0")
    if dual:
        proxy_env.update(dual)
    node_trust(proxy_env)
    instance_id, instance_dir, keeper = str(uuid.uuid4()), None, None
    try:
        instance_dir = instance_directory(ROOT, instance_id)
        proxy_env.update(ROUTE_INSTANCE_ID=instance_id,
                         ROUTE_INSTANCE_METRICS_PATH=str(instance_dir / "metrics.json"),
                         ROUTE_USAGE_EVENTS_PATH=str(instance_dir / "events.jsonl"),
                         # Skill usage evidence lives beside the usage rows so one instance
                         # directory is the whole story of a session.
                         ROUTE_SKILL_EVENTS_PATH=str(instance_dir / "skills.jsonl"))
    except (OSError, ValueError):
        # Monitoring must not prevent the original model session from starting.
        print(json.dumps({"event": "instance_monitoring_unavailable"}), file=sys.stderr, flush=True)
    if provider in {"openrouter", "local", "cli"}:
        # Keep routing decisions for later diagnosis; -Debug only shows them live in the terminal.
        proxy_env["ROUTE_LOG_PATH"] = str(ROOT / ".route.log")
        proxy_env["ROUTE_METRICS_PATH"] = str(ROOT / ".proxy-metrics.json")
        # Opt-in frame passthrough (RouteYard.ps1 -Stream); the proxy reads it at startup.
        if provider in {"openrouter", "local"} and os.environ.get("ROUTE_STREAM_PASSTHROUGH"):
            proxy_env["ROUTE_STREAM_PASSTHROUGH"] = os.environ["ROUTE_STREAM_PASSTHROUGH"]
        # The same switch lets a local-only/compat session stream: the proxy validates frame by
        # frame and bounds silence between chunks instead of the whole generation.
        if provider == "local" and os.environ.get("ROUTE_STREAM_PASSTHROUGH"):
            proxy_env["ROUTE_LOCAL_STREAM"] = "1"
        # Opt-in Local admission tuning (Agent Teams / slow local servers). Only well-formed
        # ASCII-digit values inside the documented bounds are forwarded so a typo cannot
        # fail the proxy at startup (the proxy itself rejects out-of-range values); a
        # set-but-invalid value is skipped and the proxy applies its own default.
        proxy_env.update(_local_admission_env())
    proxy_env.pop("LOCAL_ROUTE_COMPAT", None)
    proxy_env.pop("OPENROUTER_ROUTE_COMPAT", None)
    if local_compat:
        proxy_env["LOCAL_ROUTE_COMPAT"] = "1"
    if openrouter_compat:
        proxy_env["OPENROUTER_ROUTE_COMPAT"] = "1"
    # Every mode ties the proxy (and its API key) to this launcher: it exits when the pipe closes.
    # A long session keeps V8 lazily expanding its heap (measured 1.1GB after 1.2M
    # requests while the live set stayed collectable at 256MB). Cap it so a routing
    # proxy cannot drift into gigabytes of resident memory.
    proxy_command = [node, "--max-old-space-size=512", str(ROOT / "claudeRouteProxy.mjs"),
                     "--parent-pipe"] + (["--port", str(port)] if port else [])
    import startupDiagnostics
    def startup_status(stage, code, exit_code=None):
        data = startupDiagnostics.record(ROOT, instance_id, provider, stage, code, exit_code)
        if code not in {"starting", "ready"}:
            print(json.dumps({"event": "proxy_startup", **data}), file=sys.stderr, flush=True)
    startup_status("spawn", "starting")
    try:
        proxy = subprocess.Popen(proxy_command, env=proxy_env,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8",
                                 stderr=subprocess.PIPE, creationflags=_NO_WINDOW)
    except OSError:
        startup_status("spawn", "spawn_failed")
        if isolated:
            raise startup_error("local_proxy_start_failed") from None
        raise
    ready = queue.Queue()
    startup_failure = {}
    stderr_done = threading.Event()
    def drain_stderr():
        try:
            for line in getattr(proxy, "stderr", ()) or ():
                if debug:
                    print(line.rstrip(), file=sys.stderr)
                try:
                    data = json.loads(line)
                    if isinstance(data, dict) and data.get("event") == "proxy_start_failed" and data.get("code") in startupDiagnostics.CODES:
                        startup_failure.update(code=data["code"], stage=data.get("stage") if data.get("stage") in {"bind", "configuration"} else "configuration")
                except (ValueError, TypeError):
                    pass
        except (OSError, UnicodeError, TypeError):
            pass
        finally:
            stderr_done.set()
    threading.Thread(target=drain_stderr, daemon=True).start()
    def read_ready():
        try:
            ready.put(proxy.stdout.readline())
        except (OSError, UnicodeError):
            ready.put("")
    threading.Thread(target=read_ready, daemon=True).start()
    try:
        try:
            port = json.loads(ready.get(timeout=15))["port"]
        except (queue.Empty, ValueError, KeyError, TypeError) as error:
            stderr_done.wait(0.2)
            startup_status(startup_failure.get("stage", "readiness"),
                           startup_failure.get("code", "ready_timeout" if isinstance(error, queue.Empty) else "invalid_ready"), proxy.poll())
            if isolated:
                raise startup_error("local_proxy_start_failed") from None
            raise RuntimeError("Local routing proxy did not start") from None
        if not isinstance(port, int) or not 1 <= port <= 65535:
            startup_status("readiness", "invalid_ready", proxy.poll())
            if isolated:
                raise startup_error("local_proxy_start_failed")
            raise RuntimeError("Invalid local routing port")
        if not _verify_port_owned(port, nonce, proxy):
            startup_status("ownership", "ownership_failed", proxy.poll())
            # Never hand the CLI an unverified listener: a squatter on this loopback port
            # would receive the session's login and prompts (audit L5).
            log_route_marker(f"launcher abort unverified port={port}")
            if isolated:
                raise startup_error("local_proxy_start_failed")
            raise RuntimeError("Local routing port is held by another process; refusing to start the session")
        startup_status("ownership", "ready")
        headers = env.get("ANTHROPIC_CUSTOM_HEADERS", "").strip()
        env.update({"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}",
                    "ANTHROPIC_CUSTOM_HEADERS": (headers + "\n" if headers else "") + f"X-Local-Route-Token: {nonce}"})
        if isolated:
            # A proxy Bearer token takes precedence over saved OAuth and API-key helpers.
            env.update(ANTHROPIC_AUTH_TOKEN=nonce, CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")
        if local_only and not local_compat:
            env.update(CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS="1",
                       CLAUDE_CODE_DISABLE_ADVISOR_TOOL="1", MAX_THINKING_TOKENS="0",
                       CLAUDE_CODE_AUTO_CONNECT_IDE="false", CLAUDE_CODE_DISABLE_BACKGROUND_TASKS="1",
                       CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")
        log_route_marker(f"launcher start pid={os.getpid()} proxy={proxy.pid} port={port}")
        # Remember the live route so a second terminal can take it over without the CLI noticing.
        mode = "openrouter_compat" if openrouter_compat else "local_compat" if local_compat else "local_only" if local_only else "ordinary"
        write_handoff(port=port, nonce=nonce, proxy_pid=proxy.pid, provider=provider,
                      cli_pid=os.getpid(), dual=dual, mode=mode,
                      instance_id=instance_id if instance_dir else None, instance_dir=instance_dir,
                      detached=_with_owner, replacing_instance=_replacing_instance,
                      detach_pending=background or _detach_pending, frontend_owner=_frontend_owner)
        # A --bg native session detaches after the CLI spawns its detached child, so the
        # launcher must not terminate its proxy when the foreground returns. The keeper
        # inherits a duplicated proxy pipe end; once it returns the last end closes and
        # the proxy exits with it (keep_instance_alive).
        if (background or _with_owner) and (instance_dir is None or not read_instance_handoff(instance_dir)):
            raise RuntimeError("Background session could not register its handoff")
        yield (env, proxy, instance_dir) if _with_owner or _frontend_owner is not None else env
        if background and (_detach_if is None or _detach_if()):
            keeper = spawn_instance_keeper(instance_dir, proxy.stdin)
            _adopt_detached_handoff(instance_dir, keeper.pid)
    finally:
        log_route_marker(f"launcher exit pid={os.getpid()}")
        if background and keeper is not None:
            log_route_marker(f"launcher handed the proxy to keeper pid={keeper.pid}; the --bg session keeps routing")
        else:
            clear_handoff(proxy_pid=proxy.pid, nonce=nonce, instance_id=instance_id if instance_dir else None)
            if instance_dir is not None:
                clear_instance_handoff(instance_dir, proxy.pid)
            proxy.terminate()
            try:
                proxy.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proxy.kill()
                proxy.wait(timeout=5)
            proxy.stdout.close()
            proxy.stdin.close()
            stderr_done.wait(0.5)
            if getattr(proxy, "stderr", None):
                proxy.stderr.close()


def diagnose_local() -> int:
    """One synthetic Local inference; no CLI, native features, retries or Plan fallback."""
    config = provider_config("local")
    node = shutil.which("node")
    if not node:
        raise FileNotFoundError("Node.js required for Local diagnostics")
    env = clean_env()
    env.pop("LOCAL_LLM_CA_FILE", None)
    env.update(config)
    node_trust(env)
    # This is a foreground diagnostic: inherit the console so its JSON result is visible.
    return subprocess.call([node, str(ROOT / "claudeRouteProxy.mjs"), "--diagnose-local"], env=env)


def check_cli_backend(backend):
    import cliBackend
    result = {"connection_check": False, "provider": "cli", "kind": backend.kind,
              "inference_checked": False, "model_confirmed": False, "reply_confirmed": False}
    try:
        result["inference_checked"] = True
        message, metadata = backend.generate({"model": backend.protocol_model, "max_tokens": 512,
            "messages": [{"role": "user", "content": "Reply with exactly OK"}]})
        reply = "".join(b.get("text", "") for b in message["content"] if b.get("type") == "text").strip()
        result.update(connection_check=reply == "OK", reply_confirmed=reply == "OK",
                      model_confirmed=bool(metadata["reported_model"] and (not backend.model or metadata["reported_model"] == backend.model)),
                      reason="ready" if reply == "OK" else "unexpected_reply")
    except cliBackend.BackendError as error:
        result["reason"] = error.code
    print(json.dumps(result), flush=True)
    return 0 if result["connection_check"] else 1


def check_connection(provider: str, config: dict | None = None) -> int:
    """One provider-only inference before interactive startup; no Plan route."""
    failed = {"connection_check": False, "provider": provider, "inference_checked": False,
              "model_confirmed": False, "reply_confirmed": False}
    try:
        if config is None:
            config = provider_config(provider)
    except (OSError, ValueError):
        print(json.dumps({**failed, "reason": "invalid_configuration"}), flush=True)
        if provider == "local":
            raise LocalStartupError("local_configuration_invalid") from None
        raise
    node = shutil.which("node")
    if not node:
        print(json.dumps({**failed, "reason": "node_unavailable"}), flush=True)
        error = LocalStartupError if provider == "local" else OpenRouterStartupError
        raise error("local_node_not_found")
    env = clean_env()
    for name in ("LOCAL_LLM_URL", "LOCAL_LLM_MODEL", "LOCAL_LLM_API_KEY", "LOCAL_LLM_ALLOW_REMOTE",
                 "LOCAL_LLM_HTTP_URL", "LOCAL_LLM_MODELS_URL", "LOCAL_LLM_CA_FILE", "LOCAL_LLM_ALT_MODEL", "LOCAL_ROUTE_COMPAT", "LOCAL_ROUTE_ONLY", "SONNET_PROVIDER"):
        env.pop(name, None)
    env.update(config)
    node_trust(env)
    try:
        return subprocess.call([node, str(ROOT / "claudeRouteProxy.mjs"), "--check-connection"], env=env,
                           creationflags=_NO_WINDOW)
    except OSError:
        print(json.dumps({**failed, "reason": "connection_check_failed"}), flush=True)
        return 1


CONTEXT_WINDOW_FLOOR = 80000  # Claude Code 2.1.341 honored 80000 and ignored 70000 in measurement.


def declared_context_window(value=None, inherited=False):
    """The compaction window to hand Claude Code, or None. Anything unusable is reported, never fatal.

    ``inherited`` says the session keeps the user's own CLAUDE_CODE_* variables (compatibility
    mode); only then does their value win. A Local-only session strips them, so nothing else
    could apply and ours is sent.
    """
    if inherited and "CLAUDE_CODE_AUTO_COMPACT_WINDOW" in os.environ:
        return None
    raw = (value if value is not None else os.environ.get("LOCAL_LLM_CONTEXT_WINDOW") or "").strip()
    if not raw:
        return None
    if not (raw.isascii() and raw.isdigit() and 1 <= int(raw) <= 10_000_000):
        print("Ignoring LOCAL_LLM_CONTEXT_WINDOW: use a whole number of tokens between 1 and 10000000.", file=sys.stderr)
        return None
    if int(raw) < CONTEXT_WINDOW_FLOOR:
        print(f"LOCAL_LLM_CONTEXT_WINDOW is below {CONTEXT_WINDOW_FLOOR}, which Claude Code ignores. "
              "A context overflow is translated so Claude Code compacts after the error instead.", file=sys.stderr)
        return None
    return str(int(raw))


def stored_context_window():
    """The Local window from the environment, else the saved settings (like the other Local settings)."""
    if os.environ.get("LOCAL_LLM_CONTEXT_WINDOW", "").strip():
        return os.environ["LOCAL_LLM_CONTEXT_WINDOW"]
    try:
        return settings("local").get("LOCAL_LLM_CONTEXT_WINDOW")
    except (OSError, ValueError):
        return None


def local_cli_command(claude: str, compat: bool = False, context_window=None) -> list:
    try:
        version = subprocess.run([claude, "--version"], capture_output=True, text=True, timeout=10, check=True,
                          encoding="utf-8", errors="replace", creationflags=_NO_WINDOW)
    except (OSError, subprocess.SubprocessError, ValueError):
        raise LocalStartupError("local_cli_version_check_failed") from None
    match = re.match(r"(\d+)\.(\d+)\.(\d+)", version.stdout.strip())
    if not match or tuple(map(int, match.groups())) < (2, 1, 304):
        raise LocalStartupError("local_cli_unsupported")
    try:
        output_tokens = float(os.environ.get("CLAUDE_CODE_MAX_OUTPUT_TOKENS") or "8192")
    except ValueError:
        raise LocalStartupError("local_output_budget_invalid") from None
    if not output_tokens.is_integer() or output_tokens <= 0:
        raise LocalStartupError("local_output_budget_invalid")
    # Set the budget before context calculation; safe mode still probes API-key helpers at startup.
    settings = {"alwaysThinkingEnabled": False, "disableAllHooks": True, "autoMemoryEnabled": False,
                "apiKeyHelper": "", "env": {
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(max(8192, int(output_tokens)))}}
    window = declared_context_window(context_window, inherited=compat)
    if window:
        settings["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = window
    if compat:
        for name in ("alwaysThinkingEnabled", "disableAllHooks", "autoMemoryEnabled"):
            settings.pop(name)
    # Keep the inherited workspace explicit when compaction exposes transcript paths.
    workspace_context = (
        f"Local session workspace directory (JSON string): {json.dumps(str(Path.cwd()), ensure_ascii=False)}\n"
        "Resolve relative file-tool paths from this workspace unless the user explicitly specifies another base. "
        "Paths mentioned for transcripts, history, configuration or logs do not change that default base. "
        "Retain this workspace context after compaction. Existing tool permissions still apply.")
    # Safe mode keeps all file tools; retain setting sources so deny/ask rules still apply.
    if compat:
        return [claude, "--model", "sonnet", "--permission-mode", "default",
                "--settings", json.dumps(settings), "--append-system-prompt", workspace_context]
    return [claude, "--safe-mode", "--model", "sonnet", "--permission-mode", "default",
            "--tools", "Bash,Read,Edit,Write,Glob,Grep", "--disallowedTools", "mcp__*",
            "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
            "--no-chrome", "--settings", json.dumps(settings), "--append-system-prompt", workspace_context]


def apply_session_mcp(command, *, path=None):
    """Hand opted-in MCP connectors to an isolated session.

    A session starts with an empty MCP configuration on purpose, so this only changes the
    command when the user's own manifest says ``"apply_to_sessions": true``. Anything that
    goes wrong (unreadable manifest, missing executable, forwarded variable that is not
    set) leaves the contained command in place and reports one line; a connector problem
    must never stop a session or half-apply a configuration.
    """
    if "--mcp-config" not in command:
        return command  # compatibility mode does not include the MCP flags
    try:
        import mcpRegistry
    except (ImportError, OSError, ValueError) as error:
        print(f"MCP connectors skipped: {getattr(error, 'code', 'unavailable')}", file=sys.stderr)
        return command
    try:
        manifest = Path(path) if path is not None else brandNames.data_path(ROOT, mcpRegistry.MANIFEST_NAME)
        servers = mcpRegistry.session_servers(manifest)
    except (mcpRegistry.ManifestError, OSError, ValueError) as error:
        print(f"MCP connectors skipped: {getattr(error, 'code', 'unavailable')}", file=sys.stderr)
        return command
    if not servers:
        return command
    try:
        target = mcpRegistry.write_session_config(servers, mcpRegistry.session_path(manifest))
    except (mcpRegistry.ManifestError, OSError) as error:
        print(f"MCP connectors skipped: {getattr(error, 'code', 'session_config_failed')}", file=sys.stderr)
        return command
    updated = list(command)
    updated[updated.index("--mcp-config") + 1] = str(target)
    if "--disallowedTools" in updated:
        index = updated.index("--disallowedTools")
        if index + 1 < len(updated) and updated[index + 1] == "mcp__*":
            del updated[index:index + 2]
    return updated


def apply_session_skills(command, *, path=None, roots=None):
    """Append the skills index to an isolated session's system prompt.

    Skills are prose the agent may read, so delivery is one extra paragraph on the prompt
    the session already carries. Like the connector handoff this is opt-in: a manifest that
    says ``"apply_to_sessions": false`` changes nothing, and a scan that fails prints one
    line instead of stopping the session.
    """
    if "--append-system-prompt" not in command:
        return command
    try:
        import skillRegistry
    except (ImportError, OSError, ValueError) as error:
        print(f"Skills skipped: {getattr(error, 'code', 'unavailable')}", file=sys.stderr)
        return command
    try:
        manifest = Path(path) if path is not None else brandNames.data_path(ROOT, skillRegistry.MANIFEST_NAME)
        text = skillRegistry.session_text_for_manifest(manifest, project=Path.cwd(), roots=roots)
    except (skillRegistry.SkillError, OSError, ValueError) as error:
        print(f"Skills skipped: {getattr(error, 'code', 'unavailable')}", file=sys.stderr)
        return command
    if not text:
        return command
    updated = list(command)
    index = updated.index("--append-system-prompt") + 1
    if index >= len(updated):
        return command
    # The flag carries the workspace context; the skill index is appended to that text so
    # the session still passes exactly one system prompt.
    updated[index] = f"{updated[index]}\n\n{text}"
    return updated


def prepare_session_triggers(command, *, path=None):
    """Extend the session prompt with the pending proactive tasks, without consuming them.

    Returns ``(command, handoff)``. ``handoff`` is None when nothing was added; otherwise pass
    it to ``commit_session_triggers`` immediately before the CLI is launched and to
    ``release_session_triggers`` if the launch fails. A trigger records a task while nobody is
    watching; this is where the task reaches an agent, and it is stamped only once the
    session is really about to start, so a proxy or CLI that fails to come up leaves the task
    pending for the next session.
    """
    if "--append-system-prompt" not in command:
        return command, None
    index = list(command).index("--append-system-prompt") + 1
    if index >= len(command):
        return command, None
    try:
        import scheduler
    except (ImportError, OSError, ValueError) as error:
        print(f"Triggers skipped: {getattr(error, 'code', 'unavailable')}", file=sys.stderr)
        return command, None
    try:
        inbox = scheduler.inbox_path(path)
        outstanding = scheduler.pending(path=inbox)
        if not outstanding:
            return command, None
        text = scheduler.session_text(outstanding)
    except (scheduler.SchedulerError, OSError, ValueError) as error:
        print(f"Triggers skipped: {getattr(error, 'code', 'unavailable')}", file=sys.stderr)
        return command, None
    updated = list(command)
    updated[index] = f"{updated[index]}\n\n{text}"
    return updated, {"inbox": inbox, "tasks": outstanding}


def commit_session_triggers(handoff):
    """Stamp the handed tasks as delivered; returns the stamp (or None) for a later release.

    ``deliver`` re-reads the queue under its lock and stamps only the tasks shown to this
    session, so a task queued in the meantime stays pending for the next one.
    """
    if not handoff:
        return None
    import scheduler
    stamp = time.time()
    try:
        scheduler.deliver(handoff["tasks"], handoff["inbox"], now=stamp)
    except (scheduler.SchedulerError, OSError, ValueError) as error:
        print(f"Triggers not marked delivered: {getattr(error, 'code', 'unavailable')}",
              file=sys.stderr)
        return None
    return stamp


def release_session_triggers(handoff, stamp):
    """Put the tasks back in the queue after the session failed to start."""
    if not handoff or stamp is None:
        return
    import scheduler
    try:
        scheduler.undeliver([task["id"] for task in handoff["tasks"]], handoff["inbox"],
                            stamp=stamp)
    except (scheduler.SchedulerError, OSError, ValueError):
        pass


def apply_session_triggers(command, *, path=None):
    """Prepare and immediately commit: the one-step form for a caller that launches at once."""
    updated, handoff = prepare_session_triggers(command, path=path)
    commit_session_triggers(handoff)
    return updated


def takeover(provider: str = "auto", debug: bool = False, *, expected_instance=None) -> int:
    """Hand the live port to a fresh proxy so the running CLI keeps working across a restart."""
    record = read_handoff()
    if not record:
        raise RuntimeError("No running session to take over (missing .session-handoff.json)")
    if expected_instance is not None and record.get("instance_id") != expected_instance:
        raise RuntimeError("Selected session changed; automatic takeover skipped")
    # Older records lack mode metadata and cannot prove that fallback was permitted.
    if record.get("mode") != "ordinary":
        raise RuntimeError("Session mode cannot be safely preserved during takeover; restart the session instead")
    if record.get("detach_pending") is True:
        raise RuntimeError("Background frontend startup is in progress; retry takeover after it has detached")
    port, nonce = record["port"], record.get("nonce")
    if not isinstance(nonce, str) or not nonce:
        raise RuntimeError("The recorded session has no token; restart the session normally")
    if provider == "auto":
        # The replacement must serve the same provider as the session it takes over.
        recorded = record.get("provider")
        provider = recorded if recorded in ("openrouter", "local", "cli") else configured_provider()
    if not port_open(port):
        raise RuntimeError(f"Nothing is listening on the recorded port {port}; start a normal session")
    # The recorded session may expose the other provider in the CLI's /model picker
    # (routing: dual_provider). The replacement must keep accepting the exact alias the
    # running CLI already offers, so refuse before draining when the current settings
    # would drop or change that topology: mid-session 403s on a picker entry are worse
    # than an explicit "restart instead". Credentials are rebuilt from disk either way.
    recorded_dual = record.get("dual")
    wanted = dual_provider_setup(provider)
    if recorded_dual is not None:
        topology = (isinstance(recorded_dual, dict) and isinstance(wanted, dict)
                    and wanted.get("ROUTE_ALT_PROVIDER") == recorded_dual.get("provider")
                    and wanted.get("ROUTE_ALT_ALIAS") == recorded_dual.get("alias")
                    and wanted.get("ROUTE_ALT_MODEL") == recorded_dual.get("model"))
        if not topology:
            alt = recorded_dual.get("provider") if isinstance(recorded_dual, dict) else None
            raise RuntimeError(
                f"The recorded session exposes the {alt or 'alternate'} service in /model"
                " (routing: dual_provider), but the current settings no longer provide that"
                " same alternate; restart the CLI session instead of taking over")
    # Check predictable local failures before stopping the only working proxy. This cannot
    # guarantee a successful bind, authentication or replacement startup after the drain.
    claude = shutil.which("claude")
    if not claude or not shutil.which("node"):
        raise RuntimeError("Claude Code and Node.js are required; existing session was not changed")
    with contextlib.ExitStack() as stack:
        options = {}
        try:
            config = provider_config(provider)
            if provider == "cli":
                options["_prepared"] = stack.enter_context(_prepared_cli(check=True, values=config))
        except (OSError, ValueError, LocalStartupError):
            raise RuntimeError("Replacement provider configuration is invalid; existing session was not changed") from None
        _check_plan_login(claude)
        options["_plan_checked"] = True
        options["_takeover_config"] = (config, wanted)
        return _take_over_port(provider, port, nonce, record, debug, options, expected_instance)


def _detached_handoff(record):
    if "detached" in record:
        return record["detached"] is True
    # Older Windows keepers did not stamp their handoff. The keeper is created
    # after its proxy, whereas a foreground launcher always predates its child.
    owner_started = record.get("launcher_started")
    proxy_pid = record.get("proxy_pid")
    if type(owner_started) in (float, int) and type(proxy_pid) is int:
        proxy_started = _process_start_time(proxy_pid)
        return proxy_started is not None and owner_started > proxy_started
    return False


def _take_over_port(provider, port, nonce, record, debug, options, expected_instance):
    if expected_instance is not None and read_handoff() != record:
        raise RuntimeError("Selected session changed during preflight; automatic takeover skipped")
    detached = _detached_handoff(record)
    # Authentication and backend checks may take time. Compare effective settings
    # immediately before drain, then start the replacement from that same snapshot.
    try:
        current_config = provider_config(provider), dual_provider_setup(provider)
    except (OSError, ValueError, LocalStartupError):
        raise RuntimeError("Replacement settings changed during preflight; existing session was not changed") from None
    if current_config != options["_takeover_config"]:
        raise RuntimeError("Replacement settings changed during preflight; existing session was not changed")
    try:
        report = (request_handover(port, nonce) if expected_instance is None else
                  request_handover(port, nonce, expected_instance=expected_instance))
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise RuntimeError(f"The running proxy refused the handover: {error}") from None
    if not report.get("drained"):
        # A revert means the proxy is still listening and serving; starting a replacement
        # now would race it for the port, so stop here instead of killing anything.
        raise RuntimeError("The previous proxy is still serving an active turn; retry later")
    if not wait_for_port_release(port):
        raise RuntimeError("The previous proxy did not release its port")
    log_route_marker(f"takeover port={port} provider={provider}")
    if expected_instance is not None:
        options["_replacing_instance"] = expected_instance
    if detached:
        options["_with_owner"] = True
    else:
        # Legacy foreground records identify the frontend by their launcher.
        if "frontend_pid" in record:
            client_pid, client_started = record["frontend_pid"], record.get("frontend_started")
        else:
            client_pid, client_started = record.get("launcher_pid"), record.get("launcher_started")
        if type(client_started) not in (int, float):
            client_started = _process_start_time(client_pid) if isinstance(client_pid, int) else None
        options["_frontend_owner"] = (client_pid, client_started)
    with routed_session(provider, port=port, nonce=nonce, debug=debug, **options) as active:
        print(json.dumps({"takeover": True, "port": port, "provider": provider,
                          "drained": bool(report.get("drained")),
                          "waited_ms": report.get("waitedMs"),
                          "forced": bool(report.get("forced"))}), flush=True)
        try:
            if detached:
                _, proxy, directory = active
                # Old keepers can miss the brief port release and authenticate to
                # the replacement using the shared token. Release their own pointer.
                old_id = record.get("instance_id")
                if isinstance(old_id, str):
                    with contextlib.suppress(OSError, ValueError):
                        old_dir = instance_directory(ROOT, old_id)
                        _clear_owned_handoff(old_dir / "handoff.json", record.get("proxy_pid"), nonce, old_id)
                _wait_for_detached_proxy(proxy, directory)
                return 0
            _, proxy, _ = active
            # Serve until the original frontend exits or a subsequent takeover drains this proxy.
            while proxy.poll() is None:
                time.sleep(1)
                if not isinstance(client_pid, int):
                    continue
                current = _process_start_time(client_pid)
                if current is not None and client_started is None:
                    client_started = current  # first observation of an already-running pid
                gone = not localProcessTree.process_alive(client_pid)
                if current is not None and client_started != current:
                    gone = True
                if gone:
                    log_route_marker(f"takeover client pid={client_pid} gone; ending the takeover session")
                    return 0
            return 0
        except KeyboardInterrupt:
            return 0


_CLAUDE_MANAGEMENT = {"--help", "-h", "--version", "-v", "auth", "mcp", "plugin", "plugins", "agents", "doctor", "install", "update", "upgrade", "import", "ultrareview",
                      "attach", "logs", "respawn", "stop", "kill", "rm", "purge", "gateway", "setup-token"}

# Direct mode must not silently route a purported first-party Sonnet request to a
# different endpoint/model. The values are checked but never echoed or modified.
_SONNET_ROUTE_KEYS = frozenset({"ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY",
    "ANTHROPIC_CUSTOM_HEADERS", "ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "CLAUDE_CODE_USE_ANTHROPIC_AWS", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY"})


def prepare_blackbox_hook(env, native_args):
    """Connect an explicitly enabled detailed recording only to a known new session.

    User-supplied settings and resumed sessions are left untouched. The helper's
    argv form avoids shell interpretation of executable and workspace paths.
    """
    env.pop("ROUTEYARD_BLACKBOX_TOKEN", None)
    env.pop("CLAUDE_CHEAT_BLACKBOX_TOKEN", None)
    try:
        import blackbox
        recorder = blackbox.Blackbox(ROOT)
        state = recorder.status()
        if not state.get("active") or state.get("mode") != "detailed":
            return None
        flags = {value.split("=", 1)[0] for value in native_args}
        if flags & {"--resume", "-r", "--continue", "-c", "--session-id", "--fork-session",
                    "--from-pr", "--settings", "--setting-sources"}:
            print("[RouteYard] 상세 블랙박스: 기존 세션/사용자 설정 인자는 자동 연결하지 않습니다. Claude는 그대로 실행합니다.", file=sys.stderr)
            return None
        helper = ROOT / "blackbox_hook.py"
        if not helper.is_file():
            raise ValueError("missing_helper")
        session_id = str(uuid.uuid4())
        config_dir = Path(env.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))
        projects = config_dir / "projects"
        token = recorder.prepare_launch(session_id, projects)
        if token is None:
            print("[RouteYard] 상세 블랙박스가 이 새 세션에 연결되지 않았습니다. 기존 기록 상태를 확인하세요.", file=sys.stderr)
            return None
        env["ROUTEYARD_BLACKBOX_TOKEN"] = token
        hook = {"SessionStart": [{"hooks": [{"type": "command", "command": sys.executable,
                                               "args": [str(helper)], "timeout": 3}]}]}
        return session_id, hook
    except (ImportError, OSError, ValueError, TypeError):
        print("[RouteYard] 상세 블랙박스 연결을 준비하지 못했습니다. Claude는 그대로 실행합니다.", file=sys.stderr)
        return None


def validate_original_sonnet(env, native_args):
    flags = {value.split("=", 1)[0] for value in native_args}
    if flags & {"--model", "-m", "--settings", "--setting-sources"}:
        raise LauncherArgumentsError("original_sonnet_conflicting_arguments")
    if any(env.get(key) for key in _SONNET_ROUTE_KEYS):
        raise LauncherArgumentsError("original_sonnet_routing_environment_conflict")
    config_dir = Path(env.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))
    cwd = Path.cwd()
    candidates = [config_dir / "settings.json"]
    for parent in (cwd, *cwd.parents):
        candidates.extend((parent / ".claude" / "settings.json", parent / ".claude" / "settings.local.json"))
    for path in dict.fromkeys(candidates):
        try:
            with path.open("rb") as handle:
                raw = handle.read(1024 * 1024 + 1)
        except FileNotFoundError:
            continue
        except OSError:
            raise LauncherArgumentsError("original_sonnet_settings_unreadable") from None
        try:
            if len(raw) > 1024 * 1024:
                raise ValueError()
            config = json.loads(raw.decode("utf-8-sig"))
            if not isinstance(config, dict) or not isinstance(config.get("env", {}), dict):
                raise ValueError()
        except (ValueError, UnicodeError, RecursionError):
            raise LauncherArgumentsError("original_sonnet_settings_unreadable") from None
        if config.get("apiKeyHelper") or any(config.get("env", {}).get(key) for key in _SONNET_ROUTE_KEYS):
            raise LauncherArgumentsError("original_sonnet_settings_routing_conflict")


def original_sonnet_advisor(command, env, native_args):
    """Request Opus advisor only when the installed Claude version is known to support it."""
    if any(value.split("=", 1)[0] == "--advisor" for value in native_args):
        return []  # Explicit user selection (including off) takes precedence.
    if env.get("CLAUDE_CODE_DISABLE_ADVISOR_TOOL") == "1":
        print("[RouteYard] Advisor is disabled by the existing environment setting.", file=sys.stderr)
        return []
    try:
        result = routeCli.probe_version(command, routeCli.child_env("claude", env))
        version = result.get("version") if result.get("ok") else None
        if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version):
            raise ValueError("unknown_version")
        if tuple(int(x) for x in version.split(".")) < (2, 1, 260):
            raise ValueError("unsupported_version")
    except (ValueError, TypeError, OSError, routeCli.CliError):
        print("[RouteYard] Opus advisor was not enabled: Claude Code version could not be verified as 2.1.260 or newer.", file=sys.stderr)
        return []
    print("[RouteYard] Requesting Opus advisor; availability depends on Claude, account and policy and may use additional tokens.", file=sys.stderr)
    return ["--advisor", "opus"]


def validate_claude_args(values, *, local_only=False, compat=False, print_prompt=None):
    if not isinstance(values, (list, tuple)) or any(not isinstance(value, str) or "\0" in value for value in values):
        raise LauncherArgumentsError("invalid_cli_arguments")
    result = list(values)
    if result and local_only and not compat:
        raise LauncherArgumentsError("Native CLI arguments require ordinary or compatibility mode; LocalMode is restricted")
    flags = {value.split("=", 1)[0] for value in result}
    if compat and "--settings" in flags:
        raise LauncherArgumentsError("--settings cannot override compatibility routing; use ordinary mode for custom settings")
    if print_prompt is not None and flags & {"-p", "--print", "--output-format"}:
        raise LauncherArgumentsError("Do not combine launcher -Print with native print/output arguments")
    if print_prompt is not None and result and result[0] in _CLAUDE_MANAGEMENT:
        raise LauncherArgumentsError("Do not combine launcher -Print with native management commands")
    return result


def decode_claude_args(encoded):
    try:
        raw = base64.b64decode(encoded, validate=True)
        if len(raw) > 1024 * 1024:
            raise ValueError()
        values = json.loads(raw.decode("utf-8"))
        return validate_claude_args(values)
    except (ValueError, UnicodeError, binascii.Error):
        raise LauncherArgumentsError("invalid_cli_arguments") from None


def _resolved_cli(command: list) -> list:
    """Always start Claude through the same interpreter path.

    `shutil.which("claude")` may yield an npm `.cmd` shim. Launching that shim lets
    cmd.exe re-parse the composed command line (audit L10), and resolving it only when
    native args exist made the executable depend on the invocation shape. Resolve once,
    unconditionally, so a shim becomes `[node, script]` and a native `.exe` passes through.
    A shim that cannot be parsed falls back to the raw path with the documented warning:
    isolated modes already refuse metacharacters there, and breaking the start of a working
    session over an exotic shim is a worse outcome than the risk the warning names.
    """
    try:
        return routeCli.resolve_command(command[0]) + command[1:]
    except routeCli.CliError:
        return command


def launch(provider: str = "auto", local_only: bool = False, local_compat: bool = False, openrouter_compat: bool = False, debug: bool = False,
           print_prompt: str | None = None, print_json: bool = True, cli_args: list[str] | None = None,
           background: bool = False) -> int:
    native_args = validate_claude_args(cli_args or [], local_only=local_only,
                                       compat=local_compat or openrouter_compat, print_prompt=print_prompt)
    if any(value.split("=", 1)[0] == "--bg" for value in native_args):
        background = True
    if native_args and native_args[0] in _CLAUDE_MANAGEMENT:
        claude = shutil.which("claude")
        if not claude:
            raise FileNotFoundError("Claude Code executable not found")
        env = os.environ.copy()
        for name in ("OPENROUTER_UPSTREAM_PROVIDER", "OPENROUTER_REASONING", "ROUTE_ALT_UPSTREAM_PROVIDER"):
            env.pop(name, None)
        return subprocess.call(routeCli.resolve_command(claude) + native_args, env=env)
    if provider == "auto":
        provider = configured_provider()
    if (local_only and provider != "local") or (local_compat and not local_only):
        raise ValueError("Local CLI mode requires the local provider")
    if openrouter_compat and (provider != "openrouter" or local_only or local_compat):
        raise ValueError("OpenRouter compatibility mode requires the OpenRouter provider only")
    isolated = local_only or openrouter_compat
    compat = local_compat or openrouter_compat
    startup_error = OpenRouterStartupError if openrouter_compat else LocalStartupError
    # --print runs one non-interactive turn through the same proxy, which is what makes an
    # automated end-to-end check possible.
    print_args = []
    if print_prompt is not None:
        # The prompt itself travels on stdin (see run_cli), so only the mode flags stay in argv.
        print_args = ["-p"] + (["--output-format", "json"] if print_json else [])
    # Say which build is running, plus any update the last check recorded, before session
    # output starts. --print keeps stdout clean for machine consumption.
    banner = version_banner()
    if banner:
        print(banner, file=sys.stderr if print_prompt is not None else sys.stdout, flush=True)
    claude = shutil.which("claude")
    if not claude:
        if isolated:
            raise startup_error("local_cli_not_found")
        raise FileNotFoundError("Claude Code executable not found")
    if provider == "sonnet":
        env = os.environ.copy()
        for name in ("OPENROUTER_UPSTREAM_PROVIDER", "OPENROUTER_REASONING", "ROUTE_ALT_UPSTREAM_PROVIDER"):
            env.pop(name, None)
        validate_original_sonnet(env, native_args)
        print("Original Sonnet: direct Claude Code session; proxy metrics are not available.")
        executable = routeCli.resolve_command(claude)
        command = executable + ["--model", "sonnet"] + original_sonnet_advisor(executable, env, native_args)
        recording = prepare_blackbox_hook(env, native_args)
        if recording:
            session_id, hooks = recording
            command += ["--session-id", session_id, "--settings", json.dumps({"hooks": hooks})]
        command += print_args + native_args
        return run_cli(command, env, print_prompt)
    exit_code = None
    options = {"_detach_if": lambda: exit_code == 0} if background else {}
    if isolated and Path(claude).suffix.lower() in (".cmd", ".bat"):
        # cmd.exe re-parses the composed command line; quotes/&/%/^ in the executable path can
        # be split out of the launcher's control through a shim, so refuse those instead of
        # passing them through (audit C5). A plain shim keeps working with a warning.
        if any(char in claude for char in '&%^"'):
            raise SystemExit(f"refusing {claude}: isolated modes need a native .exe when the path contains shell metacharacters")
        print("Warning: 'claude' resolves to a .cmd/.bat shim; prefer the native claude.exe for isolated modes.", file=sys.stderr)
    if isolated:
        print("OpenRouter compatibility mode: client integrations enabled. No Plan fallback." if openrouter_compat else
              "Local compatibility mode: client integrations enabled. No Plan fallback." if local_compat else
              "Local CLI mode: built-in file/shell tools; native integrations disabled. No Plan fallback.")
        try:
            window = stored_context_window() if provider == "local" and not openrouter_compat else None
            command = (local_cli_command(claude, compat=True, context_window=window) if compat
                       else local_cli_command(claude, context_window=window))
        except LocalStartupError as exc:
            if openrouter_compat:
                raise OpenRouterStartupError(exc.code) from None
            raise
        command = apply_session_mcp(command)
        command = apply_session_skills(command)
        command, trigger_handoff = prepare_session_triggers(command)
        if openrouter_compat:
            prompt_index = command.index("--append-system-prompt") + 1
            command[prompt_index] = command[prompt_index].replace("Local session", "OpenRouter session")
        mode_options = {"openrouter_compat": True} if openrouter_compat else {"local_only": True}
        if local_compat:
            mode_options["local_compat"] = True
        with routed_session(provider, background=background, debug=debug, **mode_options, **options) as env:
            # CLI settings.env outranks process env: pin the same isolated route at that boundary.
            settings_index = command.index("--settings") + 1
            settings = json.loads(command[settings_index])
            for name in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_CUSTOM_HEADERS"):
                settings["env"][name] = env[name]
            # Model and hardening pins exist only in the modes that set them.
            for name in ("ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
                         "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_DEFAULT_FABLE_MODEL",
                         "ANTHROPIC_SMALL_FAST_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL",
                         "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS",
                         "CLAUDE_CODE_DISABLE_ADVISOR_TOOL", "MAX_THINKING_TOKENS", "CLAUDE_CODE_AUTO_CONNECT_IDE",
                         "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"):
                if name in env:
                    settings["env"][name] = env[name]
            for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "OPENROUTER_API_KEY", "OPENROUTER_MODEL", "OPENROUTER_ROUTE_COMPAT", "OPENROUTER_UPSTREAM_PROVIDER", "ROUTE_ALT_UPSTREAM_PROVIDER",
                         "ANTHROPIC_MODEL", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
                         "CLAUDE_CODE_USE_FOUNDRY", "LOCAL_LLM_URL", "LOCAL_LLM_MODEL", "LOCAL_LLM_API_KEY",
                         "LOCAL_LLM_ALLOW_REMOTE", "LOCAL_LLM_HTTP_URL", "LOCAL_LLM_MODELS_URL", "SONNET_PROVIDER", PRO_SESSION_GATE):
                settings["env"][name] = ""
            command[settings_index] = json.dumps(settings)
            # The tasks are stamped delivered only now, with the proxy up and the command final.
            trigger_stamp = commit_session_triggers(trigger_handoff)
            try:
                exit_code = run_cli(_resolved_cli(command) + print_args + native_args, env, print_prompt)
                return exit_code
            except OSError:
                release_session_triggers(trigger_handoff, trigger_stamp)
                raise startup_error("local_cli_start_failed") from None
    print(f"Sonnet replacement: {provider}. Opus/Haiku/Fable keep Claude Plan OAuth.")
    print("Provider failures return an error without Plan fallback; native-only requests may still use Plan.")
    print("Native-only features stay on Plan. Replacement replies are buffered until validated.")
    with routed_session(provider, background=background, debug=debug, **options) as env:
        if (provider == "local" and "CLAUDE_CODE_DISABLE_ADVISOR_TOOL" not in os.environ
                and any(arg.split("=", 1)[0] == "--advisor" for arg in native_args)):
            env.pop("CLAUDE_CODE_DISABLE_ADVISOR_TOOL", None)
        command = [claude, "--model", "sonnet"]
        recording = prepare_blackbox_hook(env, native_args)
        session_settings = {}
        if provider in {"local", "cli"}:
            # Avoid the native Sonnet output cap exhausting a smaller Local context window.
            budget = env.get("CLAUDE_CODE_MAX_OUTPUT_TOKENS") or "8192"
            try:
                tokens = float(budget)
            except ValueError:
                raise LocalStartupError("local_output_budget_invalid") from None
            if not tokens.is_integer() or tokens <= 0:
                raise LocalStartupError("local_output_budget_invalid")
            session_settings["env"] = {"CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(int(tokens))}
        if recording:
            session_id, hooks = recording
            command += ["--session-id", session_id]
            session_settings["hooks"] = hooks
        if session_settings:
            command += ["--settings", json.dumps(session_settings)]
        exit_code = run_cli(_resolved_cli(command) + print_args + native_args, env, print_prompt)
        return exit_code


def self_test() -> None:
    # Keep diagnostics independent of user settings, credentials and inherited routing.
    from unittest.mock import patch
    with tempfile.TemporaryDirectory() as directory, \
            patch.dict(globals(), ROOT=Path(directory), HANDOFF_FILE=Path(directory) / "handoff.json"), \
            patch.dict(os.environ, {}, clear=True):
        _self_test_isolated()


def _self_test_isolated() -> None:
    import contextlib
    import io
    from unittest.mock import Mock, patch

    auth = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "subscriptionType": "pro"}
    original_env = os.environ.copy()
    with tempfile.TemporaryDirectory() as directory, patch.dict(globals(), ROOT=Path(directory)):
        for quote in ('"', "'", ""):
            (Path(directory) / ".env.openrouter").write_text("ANTHROPIC_AUTH_TOKEN=" + quote + "sk-or-test-placeholder" + quote)
            assert read_key() == "sk-or-test-placeholder"
    process = Mock(pid=123, returncode=0)
    process.communicate.side_effect = [subprocess.TimeoutExpired("claude", 1), ("", "")]
    with patch("subprocess.Popen", return_value=process), patch.object(localProcessTree, "process_identity", return_value=(123, 1)), patch.object(localProcessTree, "own_tree_pids", return_value=set()), patch("subprocess.run") as terminate:
        try:
            run_owned(["claude"], {}, ".", timeout=1)
            raise AssertionError("timeout accepted")
        except subprocess.TimeoutExpired:
            pass
        process.kill.assert_called_once()
        if os.name == "nt":
            terminate.assert_called_once()
    with contextlib.redirect_stdout(io.StringIO()) as launch_output, patch(__name__ + ".configured_provider", return_value="openrouter"), patch("shutil.which", return_value="claude"), patch("builtins.input", side_effect=AssertionError("Launch must not ask for input")), patch(__name__ + ".routed_session", return_value=contextlib.nullcontext({})), patch("subprocess.call", return_value=0) as child:
        assert launch() == 0
        child.assert_called_once()
        args = child.call_args.args[0]
        assert args == ["claude", "--model", "sonnet"]
        assert "sk-or-test-placeholder" not in repr(args)
        assert "Fable is blocked" not in launch_output.getvalue()
        assert "remain OFF" not in launch_output.getvalue()
    assert dict(os.environ) == original_env
    proxy = Mock()
    proxy.stdout.readline.return_value = '{"port": 12345}\n'
    with patch(__name__ + ".run_owned", return_value=auth), patch("shutil.which", return_value="executable"), patch(__name__ + ".read_env", return_value={"ANTHROPIC_AUTH_TOKEN": "sk-or-test-placeholder", "OPENROUTER_MODEL": "fixture/model"}), patch(__name__ + ".provider_config", return_value={"SONNET_PROVIDER": "openrouter", "OPENROUTER_API_KEY": "sk-or-test-placeholder", "OPENROUTER_MODEL": "fixture/model"}), patch(__name__ + ".check_connection", return_value=0), patch("subprocess.Popen", return_value=proxy) as start:
        with routed_session() as env:
            assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:12345"
            # Regression guard: a configured OpenRouter session must route externally without
            # the extra compat flag, so the experimental betas stay disabled here.
            assert env["CLAUDE_CODE_DISABLE_ADVISOR_TOOL"] == "1"
            assert env["CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS"] == "1"
            assert "MAX_THINKING_TOKENS" not in env
            assert "CLAUDE_CONFIG_DIR" not in env
            assert "ANTHROPIC_AUTH_TOKEN" not in env and "ANTHROPIC_API_KEY" not in env
            assert "OPENROUTER_API_KEY" not in env and "CLAUDE_CODE_OAUTH_TOKEN" not in env
            assert start.call_args.kwargs["env"]["OPENROUTER_API_KEY"] == "sk-or-test-placeholder"
            assert start.call_args.kwargs["env"]["OPENROUTER_MODEL"] == "fixture/model"
            assert "OPENROUTER_MODEL" not in env
            assert "sk-or-test-placeholder" not in repr(start.call_args.args)
            assert start.call_args.kwargs["stderr"] == subprocess.PIPE
        proxy.terminate.assert_called_once()
    assert dict(os.environ) == original_env
    with patch(__name__ + ".run_owned", return_value=auth), patch("shutil.which", return_value="executable"), patch(__name__ + ".read_env", return_value={"ANTHROPIC_AUTH_TOKEN": "sk-or-test-placeholder", "OPENROUTER_MODEL": "fixture/model"}), patch(__name__ + ".provider_config", return_value={"SONNET_PROVIDER": "openrouter", "OPENROUTER_API_KEY": "sk-or-test-placeholder", "OPENROUTER_MODEL": "fixture/model"}), patch(__name__ + ".check_connection", return_value=0), patch("subprocess.Popen", return_value=proxy) as start:
        with routed_session(debug=True):
            assert start.call_args.kwargs["stderr"] == subprocess.PIPE
    proxy = Mock()
    proxy.stdout.readline.return_value = '{"port": 12345}\n'
    with patch.dict(os.environ, {"LOCAL_LLM_URL": "http://127.0.0.1:11434/v1/messages", "LOCAL_LLM_MODELS_URL": "http://127.0.0.1:11434/v1/models", "LOCAL_LLM_MODEL": "fixture-local", "LOCAL_LLM_API_KEY": "test-local-key"}), patch(__name__ + ".run_owned", return_value=auth), patch("shutil.which", return_value="executable"), patch(__name__ + ".read_key", side_effect=AssertionError("Local must not read OpenRouter key")), patch(__name__ + ".check_connection", return_value=0), patch("subprocess.Popen", return_value=proxy) as start:
        with routed_session("local") as env:
            assert "LOCAL_LLM_API_KEY" not in env and "LOCAL_LLM_URL" not in env and "LOCAL_LLM_HTTP_URL" not in env
            assert start.call_args.kwargs["env"]["SONNET_PROVIDER"] == "local"
            assert start.call_args.kwargs["env"]["LOCAL_LLM_MODEL"] == "fixture-local"
            assert "OPENROUTER_API_KEY" not in start.call_args.kwargs["env"]
        proxy.terminate.assert_called_once()
    assert dict(os.environ) == original_env
    with tempfile.TemporaryDirectory() as directory, patch.dict(globals(), ROOT=Path(directory)):
        with patch(__name__ + ".read_key", side_effect=AssertionError("Local must not read OpenRouter key")):
            (Path(directory) / ".env.local-llm").write_text(
                "LOCAL_LLM_URL=http://127.0.0.1:11434/v1/messages\nLOCAL_LLM_MODEL=fixture-local\nLOCAL_LLM_API_KEY=test-local-key\n")
            with patch.dict(os.environ, {}, clear=True):
                config = provider_config("local")
                assert config["LOCAL_LLM_MODEL"] == "fixture-local"
                assert "OPENROUTER_API_KEY" not in config
                for invalid in ("https://example.invalid/v1/messages", "http://localhost:11434/v1/messages",
                                "http://127.0.0.1:11434/v1/messages?redirect=1", "http://user@127.0.0.1/v1/messages"):
                    with patch.dict(os.environ, {"LOCAL_LLM_URL": invalid}):
                        try:
                            provider_config("local")
                            raise AssertionError("Unsafe local URL accepted")
                        except ValueError:
                            pass
    with patch(__name__ + ".run_owned", return_value={**auth, "authMethod": "api_key"}), patch("shutil.which", return_value="executable"), patch("subprocess.Popen") as start:
        try:
            with routed_session():
                raise AssertionError("API auth accepted")
        except RuntimeError:
            pass
        start.assert_not_called()
    print("PASS: key parser, app-managed credits, Plan auth gate, native feature environment preservation, local/OpenRouter credential separation and launcher lifecycle")


def version_banner(notice: bool = True) -> str:
    """One startup line: the running build, plus any update the last check recorded.

    Never waits for git or the network; ``--version`` runs an explicit check.
    """
    try:
        report = routeVersion.version_report(include_update=False)
    except Exception:  # noqa: BLE001 - a banner is never worth failing a launch
        return ""
    local = report.get("local") or {}
    label = local.get("label") or f"v{local.get('version') or '?'}"
    update = report.get("update") or {}
    state = update.get("state")
    if state in ("behind", "diverged", "different"):
        detail = (f"{update.get('behind_by')}개 커밋 뒤짐" if update.get("behind_by")
                  else "원격과 다름")
        return (f"RouteYard {label} · 업데이트 있음({detail}) — "
                f"git pull 후 다시 실행 (자세히: python routeDashboard.py --version)")
    if state == "ahead":
        return f"RouteYard {label} · 로컬이 원격보다 앞섬({update.get('ahead_by')}개 커밋)"
    return f"RouteYard {label}"


def main(argv=None) -> int:
    try:
        arguments = list(sys.argv[1:] if argv is None else argv)
        native_args = []
        if "--" in arguments:
            split = arguments.index("--")
            arguments, native_args = arguments[:split], arguments[split + 1:]
        if arguments == ["--self-test"] and not native_args:
            self_test()
            return 0
        parser = argparse.ArgumentParser(
            description="RouteYard: Sonnet replacement with Plan fallback",
            formatter_class=argparse.RawDescriptionHelpFormatter,
            epilog=r"""Examples:
  python openrouterAdvisor.py                         Use the saved default service
  python openrouterAdvisor.py --provider openrouter   Override it for this session
  python openrouterAdvisor.py --provider local        Use Local LLM for this session
  python openrouterAdvisor.py --provider cli          Keep Claude Code; use the saved CLI model backend
  python openrouterAdvisor.py --provider sonnet       Run original Sonnet without the routing proxy
  python openrouterAdvisor.py -- --continue           Forward native Claude session arguments
  python openrouterAdvisor.py --check-local           Check Local model metadata only
  python openrouterAdvisor.py --takeover              Keep the live session's service

Setup: .\RouteYard.ps1 -Setup
Save a default service in the dashboard to launch without --provider.
CLI backend mode keeps Claude Code as the tool host. Select claude/codex/grok in dashboard settings.
Exit codes: 0 = success, 2 = usage/service choice required, others = failure.
""")
        parser.add_argument("--provider", choices=("auto", "openrouter", "local", "cli", "sonnet"), default="auto",
                            help="auto uses the saved default, then the only configured service; explicit values override the default")
        parser.add_argument("--check-local", action="store_true", help="Check local model metadata without inference or Plan login")
        parser.add_argument("--diagnose-local", action="store_true", help="One synthetic Local inference without CLI, native features or Plan fallback")
        parser.add_argument("--local-mode", action="store_true", help="Interactive Local-only CLI with native integrations disabled and no Plan fallback")
        parser.add_argument("--local-compat", action="store_true", help="Opt-in Local-only CLI compatibility mode with client integrations and no Plan fallback")
        parser.add_argument("--openrouter-compat", action="store_true", help="Opt-in OpenRouter-only CLI compatibility mode with client integrations and no Plan fallback")
        parser.add_argument("--debug", action="store_true", help="Show proxy routing logs (route_selected, circuit_open, ...) on stderr")
        parser.add_argument("--takeover", action="store_true",
                            help="Restart the routing proxy on the running session's port (no new CLI)")
        parser.add_argument("--expect-instance", help=argparse.SUPPRESS)
        parser.add_argument("--print", dest="print_prompt", metavar="PROMPT",
                            help="Run one non-interactive turn through the proxy and exit (automation/CI)")
        parser.add_argument("--print-text", action="store_true",
                            help="With --print, keep the CLI's human output instead of JSON")
        parser.add_argument("--version", action="store_true",
                            help="Print the running version and update state, then exit")
        parser.add_argument("--cli-args-b64", default=None, help=argparse.SUPPRESS)
        parser.add_argument("--keep-instance", default=None, help=argparse.SUPPRESS,
                           metavar="INSTANCE_DIR")
        options = parser.parse_args(arguments)
        if options.expect_instance is not None and not options.takeover:
            parser.error("--expect-instance requires --takeover")
        if options.version:
            # The explicit command may wait: a person asked for the answer.
            report = routeVersion.version_report(refresh=True, async_update=False, blocking=True)
            print(routeVersion.summarize(report))
            return 0
        if options.cli_args_b64 is not None:
            if native_args:
                parser.error("Use either -- suffix or encoded CLI arguments, not both")
            native_args = decode_claude_args(options.cli_args_b64)
        if options.keep_instance is not None:
            if options.takeover or options.local_mode or options.local_compat or options.openrouter_compat \
                    or options.check_local or options.diagnose_local or options.print_prompt is not None \
                    or options.print_text or options.provider != "auto" or options.cli_args_b64 is not None:
                parser.error("--keep-instance is an internal helper and cannot be combined with other options")
            return keep_instance_alive(Path(options.keep_instance))
        if options.takeover and (options.local_mode or options.local_compat or options.openrouter_compat
                                 or options.check_local or options.diagnose_local or options.print_prompt is not None
                                 or options.print_text):
            parser.error("--takeover cannot be combined with session modes, diagnostics or --print")
        if native_args and (options.takeover or options.check_local or options.diagnose_local):
            parser.error("Native Claude arguments cannot be combined with takeover or connection diagnostics")
        validate_claude_args(native_args, local_only=options.local_mode or options.local_compat,
                             compat=options.local_compat or options.openrouter_compat, print_prompt=options.print_prompt)
        if options.openrouter_compat and options.provider == "auto":
            # The flag itself names the provider; keep the pre-Auto behavior for this mode.
            options.provider = "openrouter"
        if options.openrouter_compat and (options.provider != "openrouter" or options.local_mode or options.local_compat or options.check_local or options.diagnose_local):
            parser.error("--openrouter-compat requires --provider openrouter and cannot be combined with Local modes or diagnostic checks")
        if options.local_compat and (options.provider != "local" or options.local_mode or options.check_local or options.diagnose_local):
            parser.error("--local-compat requires --provider local and cannot be combined with --local-mode or diagnostic checks")
        if options.local_mode and (options.provider != "local" or options.check_local or options.diagnose_local):
            parser.error("--local-mode requires --provider local and cannot be combined with diagnostic checks")
        if options.diagnose_local and (options.provider != "local" or options.check_local):
            parser.error("--diagnose-local requires --provider local and cannot be combined with --check-local")
        if options.diagnose_local:
            return diagnose_local()
        if options.check_local:
            result = check_local()
            print(json.dumps(result))
            return 0 if result["local_check"] else 1
        if options.local_mode or options.local_compat or options.openrouter_compat:
            try:
                localProcessTree.ensure_windows_local_tree()
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                error = OpenRouterStartupError if options.openrouter_compat else LocalStartupError
                raise error("local_process_cleanup_failed") from None
        if options.takeover:
            if options.provider == "sonnet":
                parser.error("--takeover is unavailable for original Sonnet sessions")
            return takeover(options.provider, debug=options.debug, expected_instance=options.expect_instance)
        return launch(options.provider, local_only=options.local_mode or options.local_compat,
                      local_compat=options.local_compat, openrouter_compat=options.openrouter_compat,
                      debug=options.debug, print_prompt=options.print_prompt,
                      print_json=not options.print_text, **({"cli_args": native_args} if native_args else {}))
    except ProviderChoiceError as error:
        payload = {"event": "provider_choice_required", "providers": error.providers,
                   "action": "choose_provider",
                   "commands": ["RouteYard.ps1 -Provider " + ("CLI" if p == "cli" else p.title()) for p in error.providers]}
        print(json.dumps(payload), file=sys.stderr)
        print("Multiple services are configured. Choose one explicitly:" if "cli" in error.providers else
              "Both OpenRouter and Local settings are configured. Choose one explicitly:", file=sys.stderr)
        for provider in error.providers:
            print("  RouteYard.ps1 -Provider " + ("CLI" if provider == "cli" else provider.title()), file=sys.stderr)
        print("  (or run RouteYard.ps1 -Setup to save a default service)", file=sys.stderr)
        print("\n[RouteYard] 실행할 서비스를 선택해야 합니다. 저장된 기본 서비스가 있으면 추가 옵션 없이 실행됩니다.", file=sys.stderr)
        print("  OpenRouter 사용: .\\RouteYard.ps1 -Provider OpenRouter", file=sys.stderr)
        print("  Local LLM 사용:  .\\RouteYard.ps1 -Provider Local", file=sys.stderr)
        print("  설정 확인:      .\\RouteYard.ps1 -Setup", file=sys.stderr)
        print("  대시보드에서 서비스 설정을 저장한 뒤 '기본 실행 서비스'를 지정하면 옵션 없이 실행할 수 있습니다.", file=sys.stderr)
        print("  CLI 백엔드도 선택할 수 있으며 앞단 Claude Code의 MCP·Skills·Plugins·hooks를 유지합니다.", file=sys.stderr)
        print("  설정은 유지되며 세션은 시작하지 않았습니다. 원하는 서비스의 명령을 실행하세요.", file=sys.stderr)
        return 2
    except LauncherArgumentsError as error:
        print(json.dumps({"event": "invalid_launcher_arguments", "project": "RouteYard", "code": str(error),
                          "action": "review_cli_arguments"}), file=sys.stderr)
        if str(error).startswith("original_sonnet_"):
            print("[RouteYard] 원본 Sonnet 직접 실행을 확인할 수 없습니다. Claude 설정과 환경변수의 제공자 주소·인증·모델 덮어쓰기 또는 --model/--settings 인자를 확인하세요. 값은 표시하지 않았으며 설정을 변경하지 않았습니다.", file=sys.stderr)
        return 2
    except PlanLoginError:
        if brandNames.env(os.environ, "ROUTEYARD_HUMAN_GUIDANCE") != "1":
            print(json.dumps({"event": "claude_login_required", "project": "RouteYard", "code": "plan_login_required",
                              "action": "login_front_claude", "command": "claude auth login"}), file=sys.stderr)
        print("\n[RouteYard] Claude Code 로그인이 필요하여 세션을 시작하지 않았습니다.", file=sys.stderr)
        print("  1. 현재 터미널에서 claude auth login 을 실행하고 로그인을 완료하세요.", file=sys.stderr)
        print("  2. claude auth status 로 로그인 상태를 확인하세요.", file=sys.stderr)
        print("  3. RouteYard.ps1 을 다시 실행하세요. Local LLM 설정은 그대로 유지됩니다.", file=sys.stderr)
        return 1
    except (cliBackend.BackendError, routeCli.CliError) as error:
        print(json.dumps({"event": "cli_backend_start_failed", "project": "RouteYard", "code": error.code,
                          "action": "review_cli_backend", "command": ".\\RouteYard.ps1 -Setup"}), file=sys.stderr)
        return 1
    except routeConfig.ConfigError as exc:
        print(json.dumps({"event": "routing_configuration_invalid", "code": exc.code,
                          "line": exc.line, "action": "review_default_provider",
                          "command": ".\\RouteYard.ps1 -Setup"}), file=sys.stderr)
        print("[RouteYard] 기본 실행 서비스 설정을 확인하세요. 설정 화면에서 자동 선택 또는 사용할 서비스를 저장하세요.", file=sys.stderr)
        return 2
    except (LocalStartupError, OpenRouterConfigError) as exc:
        payload = {"event": "openrouter_start_failed", "kind": type(exc).__name__,
                   "code": exc.code if isinstance(exc, LocalStartupError) else "openrouter_configuration_invalid",
                   "message": str(exc)}
        if isinstance(exc, OpenRouterConfigError):
            payload.update({"action": "open_dashboard", "dashboard": "http://127.0.0.1:8787/",
                            "command": f"powershell -File \"{ROOT / 'RouteYardDashboard.ps1'}\""})
            print("[setup required] routeyard.config.yaml (openrouter section) is missing or invalid", file=sys.stderr)
            print(f"  powershell -File \"{ROOT / 'RouteYardDashboard.ps1'}\"   (opens the dashboard on its write_url)", file=sys.stderr)
            print("  or run: RouteYard.ps1 -Setup   (opens the settings page in your browser)", file=sys.stderr)
            print("  save the OpenRouter settings in THAT tab (a plain http://127.0.0.1:8787/ visit is read-only),", file=sys.stderr)
            print("  then run RouteYard.ps1 again", file=sys.stderr)
            print("  Not using OpenRouter? Save CLI or Local settings in the setup page and set", file=sys.stderr)
            print("  '기본 실행 서비스' to that service, then run RouteYard with no extra options.", file=sys.stderr)
        print(json.dumps(payload), file=sys.stderr)
        return 1
    except (OSError, RuntimeError, EOFError, ValueError, subprocess.SubprocessError,
            http.client.HTTPException) as exc:
        message = " ".join(str(exc).split())[:300]
        print(json.dumps({"event": "openrouter_start_failed", "kind": type(exc).__name__,
                          **({"message": message} if message else {})}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    if sys.argv[1:] == ["--own-cli-session"]:
        try:
            raise SystemExit(_own_cli_session())
        except PlanLoginError:
            print(json.dumps({"owner_error": "plan_login"}), flush=True)
        except (cliBackend.BackendError, routeCli.CliError) as error:
            print(json.dumps({"owner_error": "cli_backend", "reason": error.code}), flush=True)
        raise SystemExit(1)
    sys.exit(main())
