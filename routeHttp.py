# SPDX-License-Identifier: MIT
"""Direct JSON requests and wall-clock-bounded requests for model probes."""
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A provider credential must never follow a redirect to another origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def tls_context(ca_file):
    """The default trust store plus the certificates in ``ca_file``; verification stays on."""
    path = str(ca_file)
    if not os.path.isabs(path):
        raise ValueError("invalid_local_ca_file")
    context = ssl.create_default_context()
    try:
        context.load_verify_locations(cafile=path)
    except (OSError, ssl.SSLError, ValueError):
        raise ValueError("invalid_local_ca_file") from None
    # Python 3.13+ refuses a CA without keyUsage under this flag. Node, which carries the
    # session's traffic, accepts it, so a check here must not fail where the session works.
    context.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
    return context


def build_opener(redirect_handler, ca_file=""):
    """A proxy-less opener; ``ca_file`` additionally trusts a private CA for its HTTPS."""
    handlers = [urllib.request.ProxyHandler({}), redirect_handler]
    if ca_file:
        handlers.append(urllib.request.HTTPSHandler(context=tls_context(ca_file)))
    return urllib.request.build_opener(*handlers)


def _request(url, headers, body, timeout, ca_file=""):
    opener = build_opener(NoRedirect(), ca_file)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, headers=headers,
                                     method="POST" if body is not None else "GET")
    with opener.open(request, timeout=timeout) as response:
        return response.status, json.loads(response.read(4 * 1024 * 1024 + 1))


def request_json(url, headers, body=None, timeout=12, *, deadline=None, ca_file=""):
    if deadline is None or deadline == float("inf"):
        return _request(url, headers, body, timeout, ca_file)
    if time.monotonic() >= deadline:
        raise TimeoutError("probe_deadline")

    # urllib's timeout bounds an individual socket operation. A slow header or
    # body can keep those operations succeeding indefinitely. Own the transport
    # in a process so expiry also closes the socket and reaps the outstanding read.
    payload = json.dumps([url, headers, body, timeout, deadline, ca_file]).encode("utf-8")
    with subprocess.Popen([sys.executable, "-I", "-B", str(Path(__file__).resolve())],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as worker:
        try:
            output, _ = worker.communicate(payload, timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise TimeoutError("probe_deadline") from None
        finally:
            if worker.poll() is None:
                worker.kill()
                worker.communicate()
    if worker.returncode == 2 or time.monotonic() >= deadline:
        raise TimeoutError("probe_timeout")
    if worker.returncode:
        raise ValueError("probe_request_failed")
    status, message = json.loads(output)
    return status, message


if __name__ == "__main__":
    try:
        url, headers, body, timeout, deadline, ca_file = json.load(sys.stdin.buffer)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            sys.exit(2)
        # The supervisor may exit during a blocking read. Enforce its original
        # monotonic deadline in this disposable process as well.
        watchdog = threading.Timer(remaining, os._exit, args=(2,))
        watchdog.daemon = True
        watchdog.start()
        result = _request(url, headers, body, timeout, ca_file)
        sys.stdout.buffer.write(json.dumps(result).encode("utf-8"))
    except TimeoutError:
        sys.exit(2)
    except urllib.error.URLError as exc:
        sys.exit(2 if isinstance(exc.reason, TimeoutError) else 1)
