# SPDX-License-Identifier: MIT
"""A minimal MCP server over stdio, used only by the connector tests.

The real connectors are third-party programs, so the tests cannot install one. This
fixture speaks just enough of the protocol to exercise the client's happy path and each
way a server fails: a crash before initialize, a hang, garbage on stdout, an oversized
line, a server-to-client request, pagination, and results that must be truncated.

``MCP_FIXTURE_MODE`` picks the behaviour; the default is a working server.
"""
import json
import os
import sys
import time

TOOLS = [
    {"name": "echo", "description": "Return the text argument",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}},
    {"name": "env", "description": "Return the environment variable names this server sees",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "read_env", "description": "Return one environment variable's value",
     "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}}},
    {"name": "slow", "description": "Answer after the given number of seconds",
     "inputSchema": {"type": "object", "properties": {"seconds": {"type": "number"}}}},
    {"name": "fail", "description": "Answer with isError",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "big", "description": "Return more text than the client keeps",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "ping_me", "description": "Send a ping request to the client, then answer",
     "inputSchema": {"type": "object", "properties": {}}},
]


def send(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def tool_result(payload, is_error=False):
    return {"content": [{"type": "text", "text": payload}], "isError": is_error}


def main():
    # MCP stdio is UTF-8 by contract; a console-less child would otherwise decode the
    # client's bytes with the locale code page and echo mojibake back.
    for stream in (sys.stdin, sys.stdout):
        stream.reconfigure(encoding="utf-8")
    mode = os.environ.get("MCP_FIXTURE_MODE", "normal")
    if mode == "crash":
        sys.exit(3)
    if mode == "garbage":
        sys.stdout.write("this is not json\n")
        sys.stdout.flush()
        sys.exit(0)
    if mode == "huge":
        # Stay alive after the oversized line: the client must reject it and tear down.
        sys.stdout.write("x" * (1024 * 1024 + 10) + "\n")
        sys.stdout.flush()
        for _line in sys.stdin:
            pass
        return 0
    if mode == "stderr_exit":
        sys.stderr.write("fixture refused to start\n")
        sys.stderr.flush()
        sys.exit(4)
    pages = [TOOLS[:3], TOOLS[3:]] if mode == "pages" else [TOOLS]
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        method = message.get("method")
        if method is None:
            continue
        request_id = message.get("id")
        if request_id is None:
            continue
        if mode == "hang":
            # Never answer: the client must time out instead of waiting for ever.
            time.sleep(30)
            continue
        if mode == "silent":
            continue
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": request_id, "result": {
                "protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                "serverInfo": {"name": "fixture", "version": "1.2.3"}}})
        elif method == "tools/list":
            cursor = (message.get("params") or {}).get("cursor")
            index = 1 if cursor == "page-2" else 0
            if mode != "pages":
                index = 0
            result = {"tools": pages[index]}
            if mode == "pages" and index == 0:
                result["nextCursor"] = "page-2"
            send({"jsonrpc": "2.0", "id": request_id, "result": result})
        elif method == "tools/call":
            params = message.get("params") or {}
            name = params.get("name")
            arguments = params.get("arguments") or {}
            if name == "echo":
                send({"jsonrpc": "2.0", "id": request_id,
                      "result": tool_result(str(arguments.get("text", "")))})
            elif name == "env":
                send({"jsonrpc": "2.0", "id": request_id,
                      "result": tool_result("\n".join(sorted(os.environ)))})
            elif name == "read_env":
                send({"jsonrpc": "2.0", "id": request_id,
                      "result": tool_result(os.environ.get(str(arguments.get("name", "")), ""))})
            elif name == "slow":
                time.sleep(float(arguments.get("seconds", 1)))
                send({"jsonrpc": "2.0", "id": request_id, "result": tool_result("done")})
            elif name == "fail":
                send({"jsonrpc": "2.0", "id": request_id,
                      "result": tool_result("it failed", is_error=True)})
            elif name == "big":
                send({"jsonrpc": "2.0", "id": request_id,
                      "result": tool_result("y" * (80 * 1024))})
            elif name == "ping_me":
                send({"jsonrpc": "2.0", "id": "fixture-ping", "method": "ping"})
                send({"jsonrpc": "2.0", "id": request_id,
                      "result": tool_result("pinged")})
            else:
                send({"jsonrpc": "2.0", "id": request_id,
                      "error": {"code": -32602, "message": "unknown tool"}})
        else:
            send({"jsonrpc": "2.0", "id": request_id,
                  "error": {"code": -32601, "message": "method not found"}})
    return 0


if __name__ == "__main__":
    sys.exit(main())
