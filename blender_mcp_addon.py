bl_info = {
    "name": "Blender MCP Bridge",
    "author": "local",
    "version": (1, 0, 0),
    "blender": (3, 0, 0),
    "location": "View3D > Sidebar > MCP",
    "description": "Socket server so an MCP client (Claude) can control Blender",
    "category": "Interface",
}

import bpy
import json
import socket
import threading
import queue
import io
import os
import tempfile
import traceback
import contextlib

HOST = "127.0.0.1"
PORT = 9876

_server = None
_requests = queue.Queue()


# ---------------------------------------------------------------- commands
# All of these run on Blender's main thread (via a timer), so bpy is safe.

def cmd_get_scene_info(params):
    scene = bpy.context.scene
    objs = []
    for o in scene.objects[:100]:
        objs.append({
            "name": o.name,
            "type": o.type,
            "location": [round(v, 4) for v in o.location],
            "visible": o.visible_get(),
        })
    return {
        "scene": scene.name,
        "frame": scene.frame_current,
        "frame_range": [scene.frame_start, scene.frame_end],
        "render_engine": scene.render.engine,
        "object_count": len(scene.objects),
        "objects": objs,
        "materials": [m.name for m in bpy.data.materials][:100],
        "active_object": bpy.context.view_layer.objects.active.name
        if bpy.context.view_layer.objects.active else None,
    }


def cmd_get_object_info(params):
    name = params.get("name")
    o = bpy.data.objects.get(name)
    if o is None:
        raise ValueError(f"Object not found: {name}")
    info = {
        "name": o.name,
        "type": o.type,
        "location": list(o.location),
        "rotation_euler": list(o.rotation_euler),
        "scale": list(o.scale),
        "dimensions": list(o.dimensions),
        "parent": o.parent.name if o.parent else None,
        "visible": o.visible_get(),
        "materials": [s.material.name for s in o.material_slots if s.material],
        "modifiers": [{"name": m.name, "type": m.type} for m in o.modifiers],
    }
    if o.type == "MESH" and o.data:
        info["mesh"] = {
            "vertices": len(o.data.vertices),
            "edges": len(o.data.edges),
            "polygons": len(o.data.polygons),
        }
    return info


def cmd_execute_code(params):
    code = params.get("code", "")
    buf = io.StringIO()
    ns = {"bpy": bpy, "__name__": "__mcp__"}
    with contextlib.redirect_stdout(buf):
        exec(code, ns)
    return {"stdout": buf.getvalue()}


def _find_view3d():
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == "VIEW_3D":
                return window, area
    return None, None


def cmd_get_viewport_screenshot(params):
    max_size = int(params.get("max_size", 1024))
    window, area = _find_view3d()
    if area is None:
        raise RuntimeError("No 3D Viewport found in the current Blender layout")
    path = os.path.join(tempfile.gettempdir(), "blender_mcp_screenshot.png")
    with bpy.context.temp_override(window=window, area=area):
        bpy.ops.screen.screenshot_area(filepath=path)
    img = bpy.data.images.load(path, check_existing=False)
    try:
        w, h = img.size
        if max(w, h) > max_size:
            s = max_size / max(w, h)
            img.scale(max(1, int(w * s)), max(1, int(h * s)))
            img.filepath_raw = path
            img.file_format = "PNG"
            img.save()
        w, h = img.size
    finally:
        bpy.data.images.remove(img)
    return {"filepath": path, "width": w, "height": h}


def cmd_render(params):
    path = params.get("filepath") or os.path.join(
        tempfile.gettempdir(), "blender_mcp_render.png")
    scene = bpy.context.scene
    old = scene.render.filepath
    scene.render.filepath = path
    try:
        bpy.ops.render.render(write_still=True)
    finally:
        scene.render.filepath = old
    return {"filepath": path}


COMMANDS = {
    "ping": lambda p: {"pong": True, "blender": bpy.app.version_string},
    "get_scene_info": cmd_get_scene_info,
    "get_object_info": cmd_get_object_info,
    "execute_code": cmd_execute_code,
    "get_viewport_screenshot": cmd_get_viewport_screenshot,
    "render": cmd_render,
}


def _process_queue():
    while True:
        try:
            req, holder, done = _requests.get_nowait()
        except queue.Empty:
            break
        try:
            fn = COMMANDS.get(req.get("type"))
            if fn is None:
                raise ValueError(f"Unknown command: {req.get('type')}")
            holder["response"] = {"status": "ok", "result": fn(req.get("params") or {})}
        except Exception as e:
            holder["response"] = {
                "status": "error",
                "message": f"{type(e).__name__}: {e}",
                "traceback": traceback.format_exc(),
            }
        done.set()
    return 0.05  # run again in 50 ms


# ---------------------------------------------------------------- socket

class BridgeServer:
    def __init__(self):
        self.sock = None
        self.running = False

    def start(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((HOST, PORT))
        self.sock.listen(5)
        self.sock.settimeout(1.0)
        self.running = True
        threading.Thread(target=self._accept_loop, daemon=True).start()
        if not bpy.app.timers.is_registered(_process_queue):
            bpy.app.timers.register(_process_queue, persistent=True)
        print(f"[Blender MCP] listening on {HOST}:{PORT}")

    def stop(self):
        self.running = False
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
        if bpy.app.timers.is_registered(_process_queue):
            bpy.app.timers.unregister(_process_queue)
        print("[Blender MCP] stopped")

    def _accept_loop(self):
        while self.running:
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._client, args=(conn,), daemon=True).start()

    def _client(self, conn):
        f = conn.makefile("rwb")
        try:
            for line in f:
                if not line.strip():
                    continue
                try:
                    req = json.loads(line)
                except json.JSONDecodeError as e:
                    resp = {"status": "error", "message": f"Bad JSON: {e}"}
                else:
                    holder, done = {}, threading.Event()
                    _requests.put((req, holder, done))
                    if not done.wait(timeout=600):
                        resp = {"status": "error", "message": "Timed out waiting for Blender main thread"}
                    else:
                        resp = holder["response"]
                f.write((json.dumps(resp, default=str) + "\n").encode())
                f.flush()
        except (OSError, ValueError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass


# ---------------------------------------------------------------- UI

class MCP_OT_start(bpy.types.Operator):
    bl_idname = "mcp.start_server"
    bl_label = "Start MCP Server"

    def execute(self, context):
        start_server()
        return {"FINISHED"}


class MCP_OT_stop(bpy.types.Operator):
    bl_idname = "mcp.stop_server"
    bl_label = "Stop MCP Server"

    def execute(self, context):
        stop_server()
        return {"FINISHED"}


class MCP_PT_panel(bpy.types.Panel):
    bl_label = "Blender MCP"
    bl_idname = "MCP_PT_panel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "MCP"

    def draw(self, context):
        col = self.layout.column()
        if _server and _server.running:
            col.label(text=f"Running on port {PORT}", icon="CHECKMARK")
            col.operator("mcp.stop_server")
        else:
            col.label(text="Stopped", icon="X")
            col.operator("mcp.start_server")


def start_server():
    global _server
    if _server and _server.running:
        return
    _server = BridgeServer()
    try:
        _server.start()
    except OSError as e:
        print(f"[Blender MCP] could not start: {e}")
        _server = None


def stop_server():
    global _server
    if _server:
        _server.stop()
    _server = None


classes = (MCP_OT_start, MCP_OT_stop, MCP_PT_panel)


def register():
    for c in classes:
        bpy.utils.register_class(c)
    # auto-start once Blender has finished loading
    bpy.app.timers.register(lambda: (start_server(), None)[1], first_interval=1.0)


def unregister():
    stop_server()
    for c in reversed(classes):
        bpy.utils.unregister_class(c)


if __name__ == "__main__":
    register()
