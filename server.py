#!/usr/bin/env python3
"""Dependency-free MCP (stdio) server that forwards tool calls to the
Blender MCP Bridge add-on listening on localhost:9876.
Works on any Mac (Intel or Apple Silicon) with Python 3.8+."""

import base64
import json
import os
import socket
import sys
import tempfile

BLENDER_HOST = os.environ.get("BLENDER_HOST", "127.0.0.1")
BLENDER_PORT = int(os.environ.get("BLENDER_PORT", "9876"))
SERVER_INFO = {"name": "blender-mcp-local", "version": "1.1.0"}

# Renders may only be written inside these folders (see CLAUDE.md, section 4).
PROJECT_DIR = os.path.dirname(os.path.realpath(__file__))
OUTPUT_DIRS = [PROJECT_DIR, os.path.realpath(tempfile.gettempdir())]

VEC3 = {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3}
COLOR = {"type": "array", "items": {"type": "number", "minimum": 0, "maximum": 1},
         "minItems": 3, "maxItems": 4, "description": "[r, g, b] or [r, g, b, a], each 0-1"}

MODEL_EXTS = (".glb", ".gltf", ".fbx", ".obj", ".usd", ".usda", ".usdc", ".usdz")
MODEL_PATH = {"type": "string",
              "description": "File path inside the project folder (relative paths are relative to it). "
                             "Format from the extension: .glb/.gltf, .fbx, .obj, .usd/.usda/.usdc/.usdz"}

TOOLS = [
    {
        "name": "get_scene_info",
        "description": "Get an overview of the current Blender scene: objects, collections, materials, render "
                       "engine, frame range. Objects come in pages: if 'next_offset' is set, call again with "
                       "that offset. Filter by type, collection or name to narrow large scenes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "offset": {"type": "integer", "minimum": 0, "description": "Skip this many objects. Default 0"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500,
                          "description": "Objects per page. Default 100"},
                "type": {"type": "string", "description": "Only this object type, e.g. MESH, LIGHT, CAMERA, "
                                                         "EMPTY, CURVE"},
                "collection": {"type": "string", "description": "Only objects in this collection "
                                                               "(including its child collections)"},
                "name_contains": {"type": "string", "description": "Only objects whose name contains this "
                                                                  "text (case-insensitive)"},
            },
        },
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
            "properties": {"filepath": {
                "type": "string",
                "description": "Optional output .png path. Must be inside the project folder or the "
                               "system temp folder; relative paths are relative to the project folder."}},
        },
    },
    {
        "name": "create_primitive",
        "description": "Add a mesh primitive. Prefer this over execute_blender_code for simple shapes. "
                       "Rotation is in degrees.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "type": {"type": "string", "enum": ["cube", "plane", "uv_sphere", "ico_sphere",
                                                    "cylinder", "cone", "torus", "monkey"]},
                "name": {"type": "string"},
                "size": {"type": "number", "description": "Overall size (diameter for round shapes). Default 2"},
                "location": {**VEC3, "description": "[x, y, z]. Default [0, 0, 0]"},
                "rotation": {**VEC3, "description": "[x, y, z] in degrees"},
                "scale": {**VEC3, "description": "[x, y, z]. Default [1, 1, 1]"},
                "smooth": {"type": "boolean", "description": "Shade smooth"},
            },
            "required": ["type"],
        },
    },
    {
        "name": "set_transform",
        "description": "Set an object's location, rotation (degrees) and/or scale.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Object name"},
                "location": VEC3,
                "rotation": {**VEC3, "description": "[x, y, z] in degrees"},
                "scale": VEC3,
            },
            "required": ["name"],
        },
    },
    {
        "name": "set_material",
        "description": "Create or update a Principled BSDF material and assign it to an object's first slot.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Object name"},
                "material": {"type": "string", "description": "Material name. Reused if it exists. "
                                                              "Default '<object>_Material'"},
                "color": COLOR,
                "metallic": {"type": "number", "minimum": 0, "maximum": 1},
                "roughness": {"type": "number", "minimum": 0, "maximum": 1},
                "emission_color": COLOR,
                "emission_strength": {"type": "number", "minimum": 0},
            },
            "required": ["name"],
        },
    },
    {
        "name": "add_light",
        "description": "Add a light. Energy is in watts (sun: strength). Rotation is in degrees.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "type": {"type": "string", "enum": ["POINT", "SUN", "SPOT", "AREA"]},
                "name": {"type": "string"},
                "location": {**VEC3, "description": "[x, y, z]. Default [0, 0, 5]"},
                "rotation": {**VEC3, "description": "[x, y, z] in degrees"},
                "look_at": {**VEC3, "description": "Point the light at [x, y, z] (overrides rotation)"},
                "energy": {"type": "number", "description": "Default 1000 W (sun: 3)"},
                "color": COLOR,
                "size": {"type": "number", "description": "Area: size in m. Point/spot: radius. "
                                                          "Sun: angle in degrees"},
            },
        },
    },
    {
        "name": "set_camera",
        "description": "Create or update a camera, aim it, and make it the scene camera.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Camera name. Default 'Camera'; created if missing"},
                "location": VEC3,
                "rotation": {**VEC3, "description": "[x, y, z] in degrees"},
                "look_at": {"description": "Object name or [x, y, z] point to aim at (overrides rotation)",
                            "anyOf": [{"type": "string"}, VEC3]},
                "lens": {"type": "number", "description": "Focal length in mm"},
                "make_active": {"type": "boolean", "description": "Make it the scene camera. Default true"},
            },
        },
    },
    {
        "name": "delete_object",
        "description": "Delete one object by name.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
    },
    {
        "name": "import_model",
        "description": "Import a glTF, FBX, OBJ or USD file from the project folder into the scene.",
        "inputSchema": {
            "type": "object",
            "properties": {"filepath": MODEL_PATH},
            "required": ["filepath"],
        },
    },
    {
        "name": "export_model",
        "description": "Export the scene, the selection, or named objects to a glTF, FBX, OBJ or USD file "
                       "in the project folder. Overwrites an existing file.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "filepath": MODEL_PATH,
                "objects": {"type": "array", "items": {"type": "string"}, "minItems": 1,
                            "description": "Export only these objects (the selection is restored afterwards)"},
                "selected_only": {"type": "boolean", "description": "Export only the selected objects. "
                                                                    "Default false (whole scene)"},
            },
            "required": ["filepath"],
        },
    },
    {
        "name": "set_keyframe",
        "description": "Insert a keyframe on an object at a frame. Optionally set location, rotation (degrees) "
                       "or scale first; those are the channels keyed. With no values, keys the current "
                       "location, rotation and scale (or the channels in 'keys').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Object name"},
                "frame": {"type": "integer", "minimum": 0},
                "location": VEC3,
                "rotation": {**VEC3, "description": "[x, y, z] in degrees"},
                "scale": VEC3,
                "keys": {"type": "array", "items": {"type": "string", "enum": ["location", "rotation", "scale"]},
                         "description": "Channels to key. Default: the ones given values, else all three"},
                "interpolation": {"type": "string", "enum": ["CONSTANT", "LINEAR", "BEZIER"],
                                  "description": "Interpolation from this keyframe on. Default: Blender's"},
            },
            "required": ["name", "frame"],
        },
    },
    {
        "name": "set_frame_range",
        "description": "Set the scene's start and end frame, frames per second, and/or current frame.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "start": {"type": "integer", "minimum": 0},
                "end": {"type": "integer", "minimum": 0},
                "fps": {"type": "integer", "minimum": 1, "maximum": 240},
                "current": {"type": "integer", "minimum": 0, "description": "Jump to this frame"},
            },
        },
    },
    {
        "name": "render_animation_preview",
        "description": "Render evenly spaced frames of the animation with the active camera and return them "
                       "as one contact-sheet image (left to right, top to bottom). Fast Workbench render "
                       "by default.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "start": {"type": "integer", "minimum": 0, "description": "Default: scene start"},
                "end": {"type": "integer", "minimum": 0, "description": "Default: scene end"},
                "frames": {"type": "integer", "minimum": 1, "maximum": 16, "description": "Default 6"},
                "columns": {"type": "integer", "minimum": 1, "description": "Default: about square"},
                "max_size": {"type": "integer", "minimum": 128, "maximum": 2048,
                             "description": "Max sheet width/height in px. Default 1024"},
                "fast": {"type": "boolean", "description": "Use Workbench (fast). false = scene's own "
                                                          "render engine. Default true"},
                "filepath": {"type": "string", "description": "Optional .png path to keep the sheet. Must be "
                                                             "inside the project folder or the temp folder"},
            },
        },
    },
    {
        "name": "set_render_settings",
        "description": "Set the render engine, samples, resolution, and Cycles device (CPU or GPU, e.g. Metal "
                       "on a Mac). Returns the resulting settings; call with no arguments to just read them. "
                       "Choosing GPU also changes Blender's Cycles device preferences.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "engine": {"type": "string", "enum": ["eevee", "cycles", "workbench"]},
                "samples": {"type": "integer", "minimum": 1, "maximum": 65536,
                            "description": "Render samples (Eevee or Cycles)"},
                "resolution": {"type": "array", "items": {"type": "integer", "minimum": 4, "maximum": 16384},
                               "minItems": 2, "maxItems": 2, "description": "[width, height] in px"},
                "resolution_percentage": {"type": "integer", "minimum": 1, "maximum": 100},
                "device": {"type": "string", "enum": ["CPU", "GPU"], "description": "Cycles only"},
                "gpu_backend": {"type": "string", "enum": ["METAL", "CUDA", "OPTIX", "HIP", "ONEAPI"],
                                "description": "With device GPU. Default: METAL on a Mac"},
                "denoise": {"type": "boolean", "description": "Cycles only"},
            },
        },
    },
    {
        "name": "undo",
        "description": "Undo the last step(s) in Blender. Each MCP change is one step.",
        "inputSchema": {
            "type": "object",
            "properties": {"steps": {"type": "integer", "minimum": 1, "maximum": 50,
                                     "description": "Default 1"}},
        },
    },
]

# Tools forwarded as-is to the add-on command of the same name; result returned as JSON.
TYPED_TOOLS = {"create_primitive", "set_transform", "set_material", "add_light",
               "set_camera", "delete_object", "undo", "set_keyframe", "set_frame_range",
               "set_render_settings"}


def resolve_path(path, roots, exts):
    """Return the absolute path if it has an allowed extension and lies inside one of roots."""
    if not isinstance(path, str) or not path.strip():
        raise ValueError("filepath is required")
    if not path.lower().endswith(exts):
        raise ValueError(f"filepath must end with {' or '.join(exts)}")
    full = os.path.realpath(os.path.join(PROJECT_DIR, os.path.expanduser(path)))
    for root in roots:
        if os.path.commonpath([full, root]) == root:
            return full
    raise ValueError("filepath must be inside " + " or ".join(roots))


def check_output_path(path):
    """Renders: project folder or temp folder, .png only."""
    return resolve_path(path, OUTPUT_DIRS, (".png",))


def check_model_path(path):
    """Model import/export: project folder only."""
    return resolve_path(path, [PROJECT_DIR], MODEL_EXTS)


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
        parts = [resp.get("message", "Unknown error")]
        if resp.get("stdout"):
            parts.append("Output before the error:\n" + resp["stdout"].rstrip())
        if resp.get("traceback"):
            parts.append(resp["traceback"].rstrip())
        raise RuntimeError("\n\n".join(parts))
    return resp["result"]


def remove_temp_file(path):
    """Delete a per-call temp image once it has been sent (only inside the temp folder)."""
    full = os.path.realpath(path)
    if os.path.commonpath([full, OUTPUT_DIRS[1]]) == OUTPUT_DIRS[1]:
        try:
            os.remove(full)
        except OSError:
            pass


def text(t):
    return {"type": "text", "text": t}


def image_from_file(path):
    with open(path, "rb") as f:
        return {"type": "image", "data": base64.b64encode(f.read()).decode(), "mimeType": "image/png"}


def run_tool(name, args):
    if name == "get_scene_info":
        keys = ("offset", "limit", "type", "collection", "name_contains")
        params = {k: args[k] for k in keys if args.get(k) is not None}
        return [text(json.dumps(call_blender("get_scene_info", params), indent=2))]
    if name == "get_object_info":
        return [text(json.dumps(call_blender("get_object_info", {"name": args["name"]}), indent=2))]
    if name == "execute_blender_code":
        r = call_blender("execute_code", {"code": args["code"]})
        return [text(r["stdout"] or "Code executed successfully (no output).")]
    if name == "get_viewport_screenshot":
        r = call_blender("get_viewport_screenshot", {"max_size": args.get("max_size", 1024)})
        try:
            return [image_from_file(r["filepath"])]
        finally:
            remove_temp_file(r["filepath"])
    if name == "render_image":
        path = args.get("filepath")
        r = call_blender("render", {"filepath": check_output_path(path) if path else None})
        return [text(f"Rendered to {r['filepath']}"), image_from_file(r["filepath"])]
    if name == "render_animation_preview":
        params = dict(args)
        if args.get("filepath"):
            params["filepath"] = check_output_path(args["filepath"])
        r = call_blender(name, params)
        note = text(f"Frames {r['frames']} in a {r['columns']}x{r['rows']} grid "
                    f"(left to right, top to bottom), engine {r['engine']}"
                    + (f". Saved to {r['filepath']}" if args.get("filepath") else ""))
        try:
            return [note, image_from_file(r["filepath"])]
        finally:
            if not args.get("filepath"):
                remove_temp_file(r["filepath"])
    if name in ("import_model", "export_model"):
        params = dict(args, filepath=check_model_path(args.get("filepath")))
        return [text(json.dumps(call_blender(name, params), indent=2))]
    if name in TYPED_TOOLS:
        return [text(json.dumps(call_blender(name, args), indent=2))]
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
