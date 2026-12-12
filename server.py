#!/usr/bin/env python3
"""Dependency-free MCP (stdio) server that forwards tool calls to the
Blender MCP Bridge add-on listening on localhost:9876.
Works on any Mac (Intel or Apple Silicon) with Python 3.8+."""

import base64
import json
import os
import socket
import sys

BLENDER_HOST = os.environ.get("BLENDER_HOST", "127.0.0.1")
BLENDER_PORT = int(os.environ.get("BLENDER_PORT", "9876"))
SERVER_INFO = {"name": "blender-mcp-local", "version": "1.0.0"}

TOOLS = [
    {
        "name": "get_scene_info",
        "description": "Get an overview of the current Blender scene: objects, materials, render engine, frame range.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_object_info",
        "description": "Get detailed info about one object (transform, dimensions, materials, modifiers, mesh stats).",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Object name"}},
            "required": ["name"],
        },
    },
    {
        "name": "execute_blender_code",
        "description": "Execute Python code inside Blender (bpy is pre-imported). Use print() to return values. "
                       "Use this to create/modify objects, materials, lights, cameras, animation, etc.",
        "inputSchema": {
            "type": "object",
            "properties": {"code": {"type": "string", "description": "Python code to run in Blender"}},
            "required": ["code"],
        },
    },
    {
        "name": "get_viewport_screenshot",
        "description": "Capture a screenshot of the Blender 3D viewport and return it as an image.",
        "inputSchema": {
            "type": "object",
            "properties": {"max_size": {"type": "integer", "description": "Max width/height in px (default 1024)"}},
        },
    },
    {
        "name": "render_image",
        "description": "Render the current scene with the active camera and return the image.",
        "inputSchema": {
            "type": "object",
            "properties": {"filepath": {"type": "string", "description": "Optional output .png path"}},
        },
    },
]


def call_blender(cmd_type, params=None, timeout=600):
    with socket.create_connection((BLENDER_HOST, BLENDER_PORT), timeout=10) as s:
        s.settimeout(timeout)
        s.sendall((json.dumps({"type": cmd_type, "params": params or {}}) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    resp = json.loads(buf.decode())
    if resp.get("status") != "ok":
        raise RuntimeError(resp.get("message", "Unknown error") + "\n" + resp.get("traceback", ""))
    return resp["result"]


def text(t):
    return {"type": "text", "text": t}


def image_from_file(path):
    with open(path, "rb") as f:
        return {"type": "image", "data": base64.b64encode(f.read()).decode(), "mimeType": "image/png"}


def run_tool(name, args):
    if name == "get_scene_info":
        return [text(json.dumps(call_blender("get_scene_info"), indent=2))]
    if name == "get_object_info":
        return [text(json.dumps(call_blender("get_object_info", {"name": args["name"]}), indent=2))]
    if name == "execute_blender_code":
        r = call_blender("execute_code", {"code": args["code"]})
        return [text(r["stdout"] or "Code executed successfully (no output).")]
    if name == "get_viewport_screenshot":
        r = call_blender("get_viewport_screenshot", {"max_size": args.get("max_size", 1024)})
        return [image_from_file(r["filepath"])]
    if name == "render_image":
        r = call_blender("render", {"filepath": args.get("filepath")})
        return [text(f"Rendered to {r['filepath']}"), image_from_file(r["filepath"])]
    raise ValueError(f"Unknown tool: {name}")


def send(msg):
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def handle(req):
    method, rid = req.get("method"), req.get("id")
    if rid is None:  # notification
        return
    if method == "initialize":
        result = {
            "protocolVersion": req.get("params", {}).get("protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {}},
            "serverInfo": SERVER_INFO,
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        p = req.get("params", {})
        try:
            result = {"content": run_tool(p.get("name"), p.get("arguments") or {}), "isError": False}
        except ConnectionRefusedError:
            result = {"content": [text("Cannot connect to Blender on port %d. Open Blender and make sure the "
                                       "'Blender MCP Bridge' add-on is enabled (View3D sidebar > MCP > Start)."
                                       % BLENDER_PORT)], "isError": True}
        except Exception as e:
            result = {"content": [text(f"Error: {e}")], "isError": True}
    else:
        send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"Method not found: {method}"}})
        return
    send({"jsonrpc": "2.0", "id": rid, "result": result})


def log(msg):
    # stderr appears in Claude's MCP log (~/Library/Logs/Claude/mcp-server-*.log)
    print(f"[blender-mcp] {msg}", file=sys.stderr, flush=True)


def main():
    log(f"starting: python {sys.version.split()[0]}, blender at {BLENDER_HOST}:{BLENDER_PORT}")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            continue
        try:
            handle(req)
        except Exception as e:
            if req.get("id") is not None:
                send({"jsonrpc": "2.0", "id": req["id"], "error": {"code": -32603, "message": str(e)}})


if __name__ == "__main__":
    try:
        main()
        log("stdin closed by client, exiting")
    except BaseException:
        import traceback
        log("crashed:\n" + traceback.format_exc())
        raise
