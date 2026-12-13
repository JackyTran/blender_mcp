bl_info = {
    "name": "Blender MCP Bridge",
    "author": "local",
    "version": (1, 1, 0),
    "blender": (3, 2, 0),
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
import math
from mathutils import Vector

HOST = "127.0.0.1"
PORT = 9876

_server = None
_requests = queue.Queue()


# ---------------------------------------------------------------- commands
# All of these run on Blender's main thread (via a timer), so bpy is safe.

SCENE_PAGE_MAX = 500


def cmd_get_scene_info(params):
    scene = bpy.context.scene
    offset = int(params.get("offset", 0))
    limit = int(params.get("limit", 100))
    if offset < 0:
        raise ValueError("'offset' must be 0 or more")
    if not 1 <= limit <= SCENE_PAGE_MAX:
        raise ValueError(f"'limit' must be between 1 and {SCENE_PAGE_MAX}")

    objects = list(scene.objects)
    obj_type = params.get("type")
    if obj_type:
        obj_type = obj_type.upper()
        objects = [o for o in objects if o.type == obj_type]
    coll_name = params.get("collection")
    if coll_name:
        coll = bpy.data.collections.get(coll_name)
        if coll is None and coll_name == scene.collection.name:
            coll = scene.collection
        if coll is None:
            raise ValueError(f"Collection not found: {coll_name}")
        in_coll = set(o.name for o in coll.all_objects)
        objects = [o for o in objects if o.name in in_coll]
    name_filter = (params.get("name_contains") or "").lower()
    if name_filter:
        objects = [o for o in objects if name_filter in o.name.lower()]

    page = objects[offset:offset + limit]
    end = offset + len(page)
    return {
        "scene": scene.name,
        "frame": scene.frame_current,
        "frame_range": [scene.frame_start, scene.frame_end],
        "render_engine": scene.render.engine,
        "object_count": len(scene.objects),
        "matching_count": len(objects),
        "offset": offset,
        "returned": len(page),
        "next_offset": end if end < len(objects) else None,
        "objects": [{
            "name": o.name,
            "type": o.type,
            "location": [round(v, 4) for v in o.location],
            "visible": o.visible_get(),
            "collections": [c.name for c in o.users_collection],
        } for o in page],
        "collections": [c.name for c in bpy.data.collections][:100],
        "material_count": len(bpy.data.materials),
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
        "rotation_degrees": [round(math.degrees(v), 4) for v in o.rotation_euler],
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


class CodeError(Exception):
    """User code failed; carries what it printed before the failure."""

    def __init__(self, message, output, tb):
        super().__init__(message)
        self.output = output
        self.code_traceback = tb


def cmd_execute_code(params):
    code = params.get("code", "")
    buf = io.StringIO()
    ns = {"bpy": bpy, "__name__": "__mcp__"}
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            exec(compile(code, "<mcp_code>", "exec"), ns)
    except Exception as e:
        # Keep only the frames from the user's code, not this add-on's.
        tb = traceback.TracebackException.from_exception(e)
        tb.stack = traceback.StackSummary.from_list(
            [f for f in tb.stack if f.filename == "<mcp_code>"])
        raise CodeError(f"{type(e).__name__}: {e}", buf.getvalue(),
                        "".join(tb.format())) from e
    return {"stdout": buf.getvalue()}


def _unique_temp_png(prefix):
    """New, empty temp file, so concurrent clients never share an image file."""
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=".png")
    os.close(fd)
    return path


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
    path = _unique_temp_png("blender_mcp_screenshot_")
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
    path = params.get("filepath") or _unique_temp_png("blender_mcp_render_")
    scene = bpy.context.scene
    settings = scene.render.image_settings
    old_path, old_format = scene.render.filepath, settings.file_format
    scene.render.filepath = path
    settings.file_format = "PNG"  # else Blender may write path + ".jpg" etc.
    try:
        bpy.ops.render.render(write_still=True)
    finally:
        scene.render.filepath = old_path
        settings.file_format = old_format
    return {"filepath": path}


# ---------------------------------------------------------------- typed tools
# Checked inputs instead of raw Python. Rotations are in degrees.

def _ui_context():
    """Context override with a window (and 3D view if any) so operators work
    when called from a timer. In background mode there is no window."""
    wm = bpy.context.window_manager
    if wm is None or not wm.windows:
        return contextlib.nullcontext()
    window, area = _find_view3d()
    window = window or wm.windows[0]
    kw = {"window": window, "screen": window.screen}
    if area is not None:
        kw["area"] = area
    return bpy.context.temp_override(**kw)


def _vec3(value, field, default=None):
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return (float(value),) * 3
    if not isinstance(value, (list, tuple)) or len(value) != 3 \
            or not all(isinstance(v, (int, float)) for v in value):
        raise ValueError(f"'{field}' must be a list of 3 numbers")
    return tuple(float(v) for v in value)


def _color(value, field):
    if value is None:
        return None
    if not isinstance(value, (list, tuple)) or len(value) not in (3, 4) \
            or not all(isinstance(v, (int, float)) for v in value):
        raise ValueError(f"'{field}' must be [r, g, b] or [r, g, b, a] with values 0-1")
    c = [min(max(float(v), 0.0), 1.0) for v in value]
    return tuple(c + [1.0] * (4 - len(c)))


def _radians(deg):
    return tuple(math.radians(v) for v in deg)


def _get_object(name):
    o = bpy.data.objects.get(name or "")
    if o is None:
        raise ValueError(f"Object not found: {name}")
    return o


def _active_collection():
    return bpy.context.view_layer.active_layer_collection.collection


def _summary(o):
    return {
        "name": o.name,
        "type": o.type,
        "location": [round(v, 4) for v in o.location],
        "rotation_degrees": [round(math.degrees(v), 4) for v in o.rotation_euler],
        "scale": [round(v, 4) for v in o.scale],
    }


PRIMITIVES = {
    "cube": lambda s: bpy.ops.mesh.primitive_cube_add(size=s),
    "plane": lambda s: bpy.ops.mesh.primitive_plane_add(size=s),
    "uv_sphere": lambda s: bpy.ops.mesh.primitive_uv_sphere_add(radius=s / 2),
    "ico_sphere": lambda s: bpy.ops.mesh.primitive_ico_sphere_add(radius=s / 2),
    "cylinder": lambda s: bpy.ops.mesh.primitive_cylinder_add(radius=s / 2, depth=s),
    "cone": lambda s: bpy.ops.mesh.primitive_cone_add(radius1=s / 2, depth=s),
    "torus": lambda s: bpy.ops.mesh.primitive_torus_add(major_radius=s / 2, minor_radius=s / 8),
    "monkey": lambda s: bpy.ops.mesh.primitive_monkey_add(size=s),
}


def cmd_create_primitive(params):
    kind = (params.get("type") or "").lower()
    if kind not in PRIMITIVES:
        raise ValueError(f"Unknown primitive '{kind}'. Use one of: {', '.join(PRIMITIVES)}")
    size = float(params.get("size", 2.0))
    if size <= 0:
        raise ValueError("'size' must be greater than 0")
    location = _vec3(params.get("location"), "location", (0.0, 0.0, 0.0))
    rotation = _vec3(params.get("rotation"), "rotation", (0.0, 0.0, 0.0))
    scale = _vec3(params.get("scale"), "scale", (1.0, 1.0, 1.0))

    with _ui_context():
        if bpy.context.object and bpy.context.object.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        PRIMITIVES[kind](size)
    o = bpy.context.view_layer.objects.active
    o.location = location
    o.rotation_euler = _radians(rotation)
    o.scale = scale
    if params.get("name"):
        o.name = params["name"]
        o.data.name = params["name"]
    if params.get("smooth"):
        for p in o.data.polygons:
            p.use_smooth = True
    return _summary(o)


def cmd_set_transform(params):
    o = _get_object(params.get("name"))
    loc = _vec3(params.get("location"), "location")
    rot = _vec3(params.get("rotation"), "rotation")
    scale = _vec3(params.get("scale"), "scale")
    if loc is None and rot is None and scale is None:
        raise ValueError("Give at least one of 'location', 'rotation', 'scale'")
    if loc is not None:
        o.location = loc
    if rot is not None:
        o.rotation_mode = "XYZ"
        o.rotation_euler = _radians(rot)
    if scale is not None:
        o.scale = scale
    return _summary(o)


def _set_input(node, names, value):
    for n in names:
        if n in node.inputs:
            node.inputs[n].default_value = value
            return True
    return False


def cmd_set_material(params):
    o = _get_object(params.get("name"))
    if not hasattr(o.data, "materials"):
        raise ValueError(f"Object '{o.name}' ({o.type}) cannot have materials")
    color = _color(params.get("color"), "color")
    emission = _color(params.get("emission_color"), "emission_color")

    mat_name = params.get("material") or f"{o.name}_Material"
    mat = bpy.data.materials.get(mat_name) or bpy.data.materials.new(mat_name)
    mat.use_nodes = True
    bsdf = next((n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED"), None)
    if bsdf is None:
        raise RuntimeError(f"Material '{mat.name}' has no Principled BSDF node")

    if color is not None:
        _set_input(bsdf, ["Base Color"], color)
        mat.diffuse_color = color  # viewport (solid mode) color
        if color[3] < 1.0:
            _set_input(bsdf, ["Alpha"], color[3])
    for key, inputs in (("metallic", ["Metallic"]), ("roughness", ["Roughness"])):
        if params.get(key) is not None:
            v = min(max(float(params[key]), 0.0), 1.0)
            _set_input(bsdf, inputs, v)
            setattr(mat, key, v)
    if emission is not None:
        _set_input(bsdf, ["Emission Color", "Emission"], emission)  # 4.x / 3.x
        _set_input(bsdf, ["Emission Strength"], float(params.get("emission_strength", 1.0)))
    elif params.get("emission_strength") is not None:
        _set_input(bsdf, ["Emission Strength"], float(params["emission_strength"]))

    if o.data.materials:
        o.data.materials[0] = mat
    else:
        o.data.materials.append(mat)
    return {"object": o.name, "material": mat.name}


LIGHT_TYPES = ("POINT", "SUN", "SPOT", "AREA")


def cmd_add_light(params):
    kind = (params.get("type") or "POINT").upper()
    if kind not in LIGHT_TYPES:
        raise ValueError(f"Unknown light type '{kind}'. Use one of: {', '.join(LIGHT_TYPES)}")
    name = params.get("name") or kind.title() + "Light"
    data = bpy.data.lights.new(name, type=kind)
    default_energy = 3.0 if kind == "SUN" else 1000.0
    data.energy = float(params.get("energy", default_energy))
    color = _color(params.get("color"), "color")
    if color is not None:
        data.color = color[:3]
    if params.get("size") is not None:
        if kind == "AREA":
            data.size = float(params["size"])
        elif kind in ("POINT", "SPOT"):
            data.shadow_soft_size = float(params["size"])
        else:
            data.angle = math.radians(float(params["size"]))
    o = bpy.data.objects.new(name, data)
    _active_collection().objects.link(o)
    o.location = _vec3(params.get("location"), "location", (0.0, 0.0, 5.0))
    o.rotation_euler = _radians(_vec3(params.get("rotation"), "rotation", (0.0, 0.0, 0.0)))
    if params.get("look_at") is not None:
        _aim(o, _vec3(params["look_at"], "look_at"))
    return _summary(o)


def _aim(o, target):
    direction = Vector(target) - o.location
    if direction.length == 0:
        raise ValueError("'look_at' point is the same as the object's location")
    o.rotation_mode = "XYZ"
    o.rotation_euler = direction.to_track_quat("-Z", "Y").to_euler()


def cmd_set_camera(params):
    name = params.get("name") or "Camera"
    o = bpy.data.objects.get(name)
    if o is None:
        o = bpy.data.objects.new(name, bpy.data.cameras.new(name))
        _active_collection().objects.link(o)
    elif o.type != "CAMERA":
        raise ValueError(f"Object '{name}' exists but is a {o.type}, not a camera")

    loc = _vec3(params.get("location"), "location")
    if loc is not None:
        o.location = loc
    rot = _vec3(params.get("rotation"), "rotation")
    if rot is not None:
        o.rotation_mode = "XYZ"
        o.rotation_euler = _radians(rot)
    target = params.get("look_at")
    if isinstance(target, str):
        _aim(o, _get_object(target).matrix_world.translation)
    elif target is not None:
        _aim(o, _vec3(target, "look_at"))
    if params.get("lens") is not None:
        o.data.lens = float(params["lens"])
    if params.get("make_active", True):
        bpy.context.scene.camera = o
    info = _summary(o)
    info["lens"] = o.data.lens
    info["active"] = bpy.context.scene.camera == o
    return info


def cmd_delete_object(params):
    o = _get_object(params.get("name"))
    name = o.name
    bpy.data.objects.remove(o, do_unlink=True)
    return {"deleted": name}


# ---------------------------------------------------------------- import / export
# The MCP server checks that paths are inside the project folder before sending them.

MODEL_FORMATS = {
    "gltf": (".glb", ".gltf"),
    "fbx": (".fbx",),
    "obj": (".obj",),
    "usd": (".usd", ".usda", ".usdc", ".usdz"),
}

def _model_format(path):
    ext = os.path.splitext(path)[1].lower()
    for fmt, exts in MODEL_FORMATS.items():
        if ext in exts:
            return fmt, ext
    allowed = ", ".join(e for exts in MODEL_FORMATS.values() for e in exts)
    raise ValueError(f"Unsupported file type '{ext}'. Use one of: {allowed}")


IMPORTERS = {
    "gltf": lambda path: bpy.ops.import_scene.gltf(filepath=path),
    "fbx": lambda path: bpy.ops.import_scene.fbx(filepath=path),
    "obj": lambda path: bpy.ops.wm.obj_import(filepath=path),
    "usd": lambda path: bpy.ops.wm.usd_import(filepath=path),
}

EXPORTERS = {
    "gltf": lambda path, ext, sel: bpy.ops.export_scene.gltf(
        filepath=path, use_selection=sel,
        export_format="GLB" if ext == ".glb" else "GLTF_SEPARATE"),
    "fbx": lambda path, ext, sel: bpy.ops.export_scene.fbx(filepath=path, use_selection=sel),
    "obj": lambda path, ext, sel: bpy.ops.wm.obj_export(filepath=path, export_selected_objects=sel),
    "usd": lambda path, ext, sel: bpy.ops.wm.usd_export(filepath=path, selected_objects_only=sel),
}


def _run_io(fn):
    try:
        with _ui_context():
            if bpy.context.object and bpy.context.object.mode != "OBJECT":
                bpy.ops.object.mode_set(mode="OBJECT")
            result = fn()
    except AttributeError as e:
        raise RuntimeError(f"This format's add-on is not available in Blender: {e}") from e
    if "FINISHED" not in result:
        raise RuntimeError(f"Blender did not finish the operation ({', '.join(result)})")


def cmd_import_model(params):
    path = params.get("filepath") or ""
    fmt, _ = _model_format(path)
    if not os.path.isfile(path):
        raise ValueError(f"File not found: {path}")
    before = set(bpy.data.objects)
    _run_io(lambda: IMPORTERS[fmt](path))
    new = [o for o in bpy.data.objects if o not in before]
    return {"filepath": path, "format": fmt, "imported_count": len(new),
            "objects": [{"name": o.name, "type": o.type} for o in new[:200]]}


def cmd_export_model(params):
    path = params.get("filepath") or ""
    fmt, ext = _model_format(path)
    names = params.get("objects")
    if names is not None and (not isinstance(names, list) or not names):
        raise ValueError("'objects' must be a non-empty list of object names")
    selected_only = bool(params.get("selected_only")) or names is not None

    view_layer = bpy.context.view_layer
    old_selected = [o for o in view_layer.objects if o.select_get()]
    old_active = view_layer.objects.active
    if names is not None:
        targets = [_get_object(n) for n in names]
        for o in view_layer.objects:
            o.select_set(False)
        for o in targets:
            if o.name not in view_layer.objects:
                raise ValueError(f"Object '{o.name}' is not in the current view layer")
            o.select_set(True)
        view_layer.objects.active = targets[0]
    elif selected_only and not old_selected:
        raise ValueError("Nothing is selected. Select objects or pass 'objects'")
    exported = [o.name for o in view_layer.objects if o.select_get()] if selected_only \
        else [o.name for o in bpy.context.scene.objects]
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _run_io(lambda: EXPORTERS[fmt](path, ext, selected_only))
    finally:
        if names is not None:  # put the user's selection back
            for o in view_layer.objects:
                o.select_set(o in old_selected)
            view_layer.objects.active = old_active
    if not os.path.isfile(path):
        raise RuntimeError(f"Export finished but no file was written at {path}")
    return {"filepath": path, "format": fmt, "bytes": os.path.getsize(path),
            "object_count": len(exported), "objects": exported[:200]}


# ---------------------------------------------------------------- animation

INTERPOLATIONS = ("CONSTANT", "LINEAR", "BEZIER")
KEY_PATHS = {"location": "location", "rotation": "rotation_euler", "scale": "scale"}


def _fcurves(o):
    """F-curves of an object's action, for both layered (4.4+) and legacy actions."""
    ad = o.animation_data
    act = ad.action if ad else None
    if act is None:
        return []
    if getattr(act, "layers", None):
        curves = []
        for layer in act.layers:
            for strip in layer.strips:
                bag = strip.channelbag(ad.action_slot) if ad.action_slot else None
                if bag:
                    curves.extend(bag.fcurves)
        return curves
    return list(act.fcurves)


def _int(params, key, default=None, minimum=None):
    v = params.get(key, default)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != int(v):
        raise ValueError(f"'{key}' must be a whole number")
    v = int(v)
    if minimum is not None and v < minimum:
        raise ValueError(f"'{key}' must be {minimum} or more")
    return v


def cmd_set_keyframe(params):
    o = _get_object(params.get("name"))
    frame = _int(params, "frame", minimum=0)
    if frame is None:
        raise ValueError("'frame' is required")
    values = {
        "location": _vec3(params.get("location"), "location"),
        "rotation": _vec3(params.get("rotation"), "rotation"),
        "scale": _vec3(params.get("scale"), "scale"),
    }
    keys = params.get("keys")
    if keys is None:
        keys = [k for k, v in values.items() if v is not None] or list(KEY_PATHS)
    if not isinstance(keys, list) or not keys or any(k not in KEY_PATHS for k in keys):
        raise ValueError(f"'keys' must be a list from: {', '.join(KEY_PATHS)}")
    interp = params.get("interpolation")
    if interp is not None:
        interp = interp.upper()
        if interp not in INTERPOLATIONS:
            raise ValueError(f"'interpolation' must be one of: {', '.join(INTERPOLATIONS)}")

    # Go to the frame first, so channels keyed without a value keep the
    # animated value they already have there.
    scene = bpy.context.scene
    old_frame = scene.frame_current
    scene.frame_set(frame)
    try:
        if values["location"] is not None:
            o.location = values["location"]
        if values["rotation"] is not None:
            o.rotation_mode = "XYZ"
            o.rotation_euler = _radians(values["rotation"])
        if values["scale"] is not None:
            o.scale = values["scale"]
        paths = set()
        for k in dict.fromkeys(keys):
            o.keyframe_insert(data_path=KEY_PATHS[k], frame=frame)
            paths.add(KEY_PATHS[k])
    finally:
        scene.frame_set(old_frame)

    curves = [fc for fc in _fcurves(o) if fc.data_path in paths]
    if interp is not None:
        for fc in curves:
            for kp in fc.keyframe_points:
                if round(kp.co.x) == frame:
                    kp.interpolation = interp
    keyed = sorted({round(kp.co.x) for fc in _fcurves(o) for kp in fc.keyframe_points})
    info = _summary(o)
    info.update({"frame": frame, "keyed": list(dict.fromkeys(keys)), "keyframes": keyed})
    return info


def cmd_set_frame_range(params):
    scene = bpy.context.scene
    start = _int(params, "start", minimum=0)
    end = _int(params, "end", minimum=0)
    fps = _int(params, "fps", minimum=1)
    current = _int(params, "current", minimum=0)
    if start is None and end is None and fps is None and current is None:
        raise ValueError("Give at least one of 'start', 'end', 'fps', 'current'")
    new_start = scene.frame_start if start is None else start
    new_end = scene.frame_end if end is None else end
    if new_start > new_end:
        raise ValueError(f"start ({new_start}) must not be after end ({new_end})")
    if fps is not None and fps > 240:
        raise ValueError("'fps' must be 240 or less")
    # Set end first when moving the range forward, so start never passes end.
    if new_start > scene.frame_end:
        scene.frame_end, scene.frame_start = new_end, new_start
    else:
        scene.frame_start, scene.frame_end = new_start, new_end
    if fps is not None:
        scene.render.fps, scene.render.fps_base = fps, 1.0
    if current is not None:
        scene.frame_set(current)
    return {
        "frame_range": [scene.frame_start, scene.frame_end],
        "fps": round(scene.render.fps / scene.render.fps_base, 3),
        "current": scene.frame_current,
        "duration_seconds": round((scene.frame_end - scene.frame_start + 1)
                                  * scene.render.fps_base / scene.render.fps, 3),
    }


def cmd_render_animation_preview(params):
    import numpy as np
    scene = bpy.context.scene
    if scene.camera is None:
        raise RuntimeError("The scene has no active camera. Use set_camera first")
    start = _int(params, "start", scene.frame_start, minimum=0)
    end = _int(params, "end", scene.frame_end, minimum=0)
    count = _int(params, "frames", 6, minimum=1)
    if start > end:
        raise ValueError(f"start ({start}) must not be after end ({end})")
    if count > 16:
        raise ValueError("'frames' must be 16 or fewer")
    count = min(count, end - start + 1)
    frames = [round(start + i * (end - start) / max(count - 1, 1)) for i in range(count)]
    cols = min(count, int(params.get("columns") or math.ceil(math.sqrt(count))))
    rows = math.ceil(count / cols)
    max_size = min(max(int(params.get("max_size", 1024)), 128), 2048)

    r = scene.render
    aspect = (r.resolution_x * r.pixel_aspect_x) / (r.resolution_y * r.pixel_aspect_y)
    gap = 4  # light lines between frames
    tile_w = max(1, min((max_size - gap * (cols - 1)) // cols,
                        int((max_size - gap * (rows - 1)) / rows * aspect)))
    tile_h = max(1, round(tile_w / aspect))
    full_w = r.resolution_x
    pct = max(1, min(100, math.ceil(tile_w * 100 / full_w)))

    saved = {"frame": scene.frame_current, "filepath": r.filepath, "engine": r.engine,
             "format": r.image_settings.file_format, "pct": r.resolution_percentage}
    sheet_w, sheet_h = cols * tile_w + gap * (cols - 1), rows * tile_h + gap * (rows - 1)
    sheet = np.full((sheet_h, sheet_w, 4), 0.85, dtype=np.float32)
    sheet[..., 3] = 1.0
    tmp_files = []
    try:
        if params.get("fast", True):
            r.engine = "BLENDER_WORKBENCH"
        r.image_settings.file_format = "PNG"
        r.resolution_percentage = pct
        for i, f in enumerate(frames):
            scene.frame_set(f)
            path = _unique_temp_png("blender_mcp_frame_")
            tmp_files.append(path)
            r.filepath = path
            bpy.ops.render.render(write_still=True)
            img = bpy.data.images.load(path, check_existing=False)
            try:
                img.scale(tile_w, tile_h)
                px = np.empty(tile_w * tile_h * 4, dtype=np.float32)
                img.pixels.foreach_get(px)
            finally:
                bpy.data.images.remove(img)
            row, col = divmod(i, cols)
            y0 = (rows - 1 - row) * (tile_h + gap)  # image rows start at the bottom
            x0 = col * (tile_w + gap)
            sheet[y0:y0 + tile_h, x0:x0 + tile_w] = px.reshape(tile_h, tile_w, 4)
    finally:
        scene.frame_set(saved["frame"])
        r.filepath, r.engine = saved["filepath"], saved["engine"]
        r.image_settings.file_format, r.resolution_percentage = saved["format"], saved["pct"]
        for p in tmp_files:
            try:
                os.remove(p)
            except OSError:
                pass

    out = params.get("filepath") or _unique_temp_png("blender_mcp_preview_")
    img = bpy.data.images.new("mcp_preview", sheet_w, sheet_h, alpha=True)
    try:
        img.pixels.foreach_set(sheet.ravel())
        img.filepath_raw = out
        img.file_format = "PNG"
        img.save()
    finally:
        bpy.data.images.remove(img)
    return {"filepath": out, "frames": frames, "columns": cols, "rows": rows,
            "tile_size": [tile_w, tile_h], "engine": "BLENDER_WORKBENCH"
            if params.get("fast", True) else saved["engine"]}


# ---------------------------------------------------------------- render settings

def _eevee_id():
    """Eevee is BLENDER_EEVEE_NEXT in Blender 4.2-4.x and BLENDER_EEVEE elsewhere."""
    ids = {e.identifier for e in bpy.types.RenderSettings.bl_rna.properties["engine"].enum_items}
    return "BLENDER_EEVEE_NEXT" if "BLENDER_EEVEE_NEXT" in ids else "BLENDER_EEVEE"


ENGINES = {"eevee": _eevee_id, "cycles": lambda: "CYCLES",
           "workbench": lambda: "BLENDER_WORKBENCH"}


def _cycles_prefs():
    addon = bpy.context.preferences.addons.get("cycles")
    if addon is None:
        raise RuntimeError("The Cycles add-on is not enabled")
    return addon.preferences


def _gpu_devices(prefs, backend):
    prefs.compute_device_type = backend
    prefs.refresh_devices()
    return [d for d in prefs.devices if d.type == backend]


def _use_gpu(backend):
    """Turn on Cycles GPU rendering with the given backend (default: Metal on Mac)."""
    prefs = _cycles_prefs()
    available = [t[0] for t in prefs.get_device_types(bpy.context) if t[0] != "NONE"]
    if backend is None:
        backend = "METAL" if "METAL" in available else (available[0] if available else None)
    if backend is None or backend not in available:
        raise RuntimeError(f"GPU backend {backend or ''} is not available in this Blender. "
                           f"Available: {', '.join(available) or 'none'}")
    old = prefs.compute_device_type
    devices = _gpu_devices(prefs, backend)
    if not devices:
        _gpu_devices(prefs, old)  # put the preference back
        raise RuntimeError(f"No {backend} GPU found on this computer. Cycles stays on the CPU")
    for d in prefs.devices:
        d.use = d.type == backend
    return [d.name for d in devices]


def _render_settings_info():
    scene = bpy.context.scene
    r = scene.render
    engine = r.engine
    info = {
        "engine": next((k for k, f in ENGINES.items() if f() == engine), engine),
        "resolution": [r.resolution_x, r.resolution_y],
        "resolution_percentage": r.resolution_percentage,
        "output_size": [r.resolution_x * r.resolution_percentage // 100,
                        r.resolution_y * r.resolution_percentage // 100],
    }
    if engine == "CYCLES":
        prefs = _cycles_prefs()
        info.update({
            "samples": scene.cycles.samples,
            "denoise": scene.cycles.use_denoising,
            "device": scene.cycles.device,
            "gpu_backend": prefs.compute_device_type,
            "gpu_devices": [d.name for d in prefs.devices if d.use and d.type != "CPU"],
        })
    elif engine == _eevee_id():
        info["samples"] = scene.eevee.taa_render_samples
    return info


def cmd_set_render_settings(params):
    scene = bpy.context.scene
    r = scene.render
    engine = params.get("engine")
    if engine is not None:
        engine = engine.lower()
        if engine not in ENGINES:
            raise ValueError(f"'engine' must be one of: {', '.join(ENGINES)}")
    samples = _int(params, "samples", minimum=1)
    if samples is not None and samples > 65536:
        raise ValueError("'samples' must be 65536 or less")
    res = params.get("resolution")
    if res is not None:
        if not isinstance(res, list) or len(res) != 2 or not all(
                isinstance(v, int) and not isinstance(v, bool) and 4 <= v <= 16384 for v in res):
            raise ValueError("'resolution' must be [width, height], whole numbers from 4 to 16384")
    pct = _int(params, "resolution_percentage", minimum=1)
    if pct is not None and pct > 100:
        raise ValueError("'resolution_percentage' must be 1-100")
    device = params.get("device")
    if device is not None:
        device = device.upper()
        if device not in ("CPU", "GPU"):
            raise ValueError("'device' must be CPU or GPU")
    backend = params.get("gpu_backend")
    backend = backend.upper() if backend else None
    if backend is not None and device != "GPU":
        raise ValueError("'gpu_backend' needs 'device': 'GPU'")
    denoise = params.get("denoise")

    # Check everything first, so a bad value changes nothing.
    target = ENGINES[engine]() if engine is not None else r.engine
    is_cycles = target == "CYCLES"
    if (device is not None or denoise is not None) and not is_cycles:
        raise ValueError("'device' and 'denoise' apply to Cycles only. Set 'engine': 'cycles'")
    if samples is not None and not is_cycles and target != _eevee_id():
        raise ValueError("'samples' applies to Eevee and Cycles only")
    if device == "GPU":
        _use_gpu(backend)  # raises, changing nothing, if there is no GPU

    r.engine = target
    if samples is not None:
        if is_cycles:
            scene.cycles.samples = samples
        else:
            scene.eevee.taa_render_samples = samples
    if device is not None:
        scene.cycles.device = device
    if denoise is not None:
        scene.cycles.use_denoising = bool(denoise)
    if res is not None:
        r.resolution_x, r.resolution_y = res
    if pct is not None:
        r.resolution_percentage = pct
    return _render_settings_info()


# ---------------------------------------------------------------- undo

def _undo_push(message):
    """Add an undo step so one Ctrl+Z (or the undo tool) reverts one MCP action."""
    if bpy.app.background:
        return  # no undo stack without a UI
    try:
        with _ui_context():
            bpy.ops.ed.undo_push(message=message[:60])
    except Exception as e:  # never fail the command because of undo
        print(f"[Blender MCP] undo_push failed: {e}")


def cmd_undo(params):
    if bpy.app.background:
        raise RuntimeError("Undo is not available when Blender runs without a UI")
    steps = int(params.get("steps", 1))
    if not 1 <= steps <= 50:
        raise ValueError("'steps' must be between 1 and 50")
    done = 0
    with _ui_context():
        for _ in range(steps):
            if not bpy.ops.ed.undo.poll():
                break
            bpy.ops.ed.undo()
            done += 1
    return {"undone_steps": done}


COMMANDS = {
    "ping": lambda p: {"pong": True, "blender": bpy.app.version_string},
    "get_scene_info": cmd_get_scene_info,
    "get_object_info": cmd_get_object_info,
    "execute_code": cmd_execute_code,
    "get_viewport_screenshot": cmd_get_viewport_screenshot,
    "render": cmd_render,
    "create_primitive": cmd_create_primitive,
    "set_transform": cmd_set_transform,
    "set_material": cmd_set_material,
    "add_light": cmd_add_light,
    "set_camera": cmd_set_camera,
    "delete_object": cmd_delete_object,
    "undo": cmd_undo,
    "import_model": cmd_import_model,
    "export_model": cmd_export_model,
    "set_keyframe": cmd_set_keyframe,
    "set_frame_range": cmd_set_frame_range,
    "render_animation_preview": cmd_render_animation_preview,
    "set_render_settings": cmd_set_render_settings,
}

# Commands that change the scene get their own undo step.
MUTATING = {"execute_code", "create_primitive", "set_transform", "set_material",
            "add_light", "set_camera", "delete_object", "import_model",
            "set_keyframe", "set_frame_range", "set_render_settings"}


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
        except CodeError as e:
            holder["response"] = {
                "status": "error",
                "message": str(e),
                "stdout": e.output,
                "traceback": e.code_traceback,
            }
        except Exception as e:
            holder["response"] = {
                "status": "error",
                "message": f"{type(e).__name__}: {e}",
                "traceback": traceback.format_exc(),
            }
        if req.get("type") in MUTATING:
            # Also after errors: failed code may have changed the scene partway.
            _undo_push(f"MCP: {req.get('type')}")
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
