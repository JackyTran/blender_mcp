# Blender MCP (Intel and Apple Silicon Macs)

Control Blender from Claude through the Model Context Protocol (MCP).

This bridge uses only plain Python, with nothing to compile and no packages to
install. It runs on **Intel (x86_64)** and **Apple Silicon** Macs, and on any
platform that has Blender and Python 3.8 or newer.

```
Claude  ──stdio──▶  server.py  ──TCP 127.0.0.1:9876──▶  Blender add-on  ──▶  bpy
```

## Files

| File | Purpose |
|------|---------|
| `blender_mcp_addon.py` | Blender add-on. It runs a local socket server inside Blender and carries out commands on Blender's main thread. |
| `server.py` | MCP server that Claude starts. It turns tool calls into commands for the add-on. |
| `CLAUDE.md` | Security rules the AI follows in this project. |
| `.claude/settings.json` | Claude Code permission rules that enforce the security rules. |

## Requirements

- Blender 3.2 or newer (tested with Blender 4.5 LTS on an Intel Mac)
- Python 3.8 or newer (`/usr/local/bin/python3` or any `python3`)
- Claude Code or the Claude Desktop app

## Installation

> **Apple Silicon Mac or Blender 5.0 or newer?**
> You can also use the official plugin/extension from
> [Blender Lab](https://www.blender.org/lab/) instead of the add-on in this
> repository. Follow the install steps on that page.

### 1. Install the Blender add-on

**Option A, from Blender's menus**
1. Open Blender, then go to **Edit → Preferences → Add-ons**.
2. Click **Install…** (on Blender 4.2 or newer: the **⌄** menu, then **Install from Disk…**).
3. Choose `blender_mcp_addon.py`.
4. Turn on **Blender MCP Bridge**.

**Option B, from the command line (Blender 4.5)**
```bash
D="$HOME/Library/Application Support/Blender/4.5/scripts/addons"
mkdir -p "$D" && cp blender_mcp_addon.py "$D/"
/Applications/Blender.app/Contents/MacOS/Blender -b --python-expr \
  'import bpy, addon_utils; addon_utils.enable("blender_mcp_addon", default_set=True, persistent=True); bpy.ops.wm.save_userpref()'
```
If your Blender version isn't 4.5, change `4.5` in the path to match it.

The server starts automatically when Blender opens. To check it, look in the
**3D Viewport → sidebar (press N) → MCP** tab, which shows the status and has
**Start**/**Stop** buttons.

### 2. Connect Claude

**Claude Code**
```bash
claude mcp add --scope user blender -- python3 /full/path/to/server.py
claude mcp list   # should show: blender ... ✔ Connected
```

**Claude Desktop**: edit
`~/Library/Application Support/Claude/claude_desktop_config.json`:
```json
{
  "mcpServers": {
    "blender": {
      "command": "/usr/local/bin/python3",
      "args": ["/full/path/to/server.py"]
    }
  }
}
```
Then restart Claude Desktop.

## Usage

1. Open Blender.
2. Start a new Claude session.
3. Ask in plain language, for example:
   - "Describe the current Blender scene."
   - "Add a low-poly tree with brown trunk and green leaves, then show me a screenshot."
   - "Set up three-point lighting and a camera looking at Suzanne, then render it."

### Tools

| Tool | Description |
|------|-------------|
| `get_scene_info` | Lists objects, collections, materials, render engine, frame range, and active object. Objects come 100 per page (`offset`, `limit` up to 500) and can be filtered by `type`, `collection`, or `name_contains`. |
| `get_object_info` | Shows an object's transform, dimensions, materials, modifiers, and mesh stats. |
| `execute_blender_code` | Runs Python inside Blender (`bpy` is already imported). Use `print()` to return output. If the code fails, the error includes what it printed before the failure and the traceback. |
| `get_viewport_screenshot` | Returns a PNG of the 3D viewport (`max_size` defaults to 1024 px). |
| `render_image` | Renders with the active camera and returns the image. A `filepath` must be a `.png` inside this project folder or the system temp folder. |
| `set_render_settings` | Sets the engine (Eevee, Cycles, Workbench), samples, resolution, and Cycles CPU or GPU (Metal on a Mac). With no arguments, just reports the current settings. Choosing GPU also changes Blender's Cycles device preferences. |
| `create_primitive` | Adds a cube, plane, UV sphere, ico sphere, cylinder, cone, torus, or monkey. |
| `set_transform` | Sets an object's location, rotation, and scale. |
| `set_material` | Creates or updates a material (color, metallic, roughness, emission) and assigns it. |
| `add_light` | Adds a point, sun, spot, or area light, optionally aimed at a point. |
| `set_camera` | Creates or moves a camera, aims it at a point or object, and makes it the scene camera. |
| `delete_object` | Deletes an object by name. |
| `import_model` | Imports a glTF (`.glb`/`.gltf`), FBX, OBJ, or USD (`.usd`/`.usda`/`.usdc`/`.usdz`) file from this project folder. |
| `export_model` | Exports the whole scene, the selection, or named objects to one of those formats, inside this project folder only. |
| `set_keyframe` | Keys an object's location, rotation, and/or scale at a frame, optionally setting the values and interpolation (constant, linear, Bézier). |
| `set_frame_range` | Sets the start and end frame, frames per second, and current frame. |
| `render_animation_preview` | Renders up to 16 evenly spaced frames (fast Workbench by default) and returns them as one contact-sheet image. |
| `undo` | Undoes the last step or steps. Each change Claude makes is one undo step. |

Rotations are in degrees. The typed tools check their inputs, so prefer them over
`execute_blender_code` for simple changes. Every change Claude makes is added to
Blender's undo history, so you can also press **Ctrl+Z** (**⌘Z**) to revert it.

## Configuration

| Environment variable | Default | Meaning |
|----------------------|---------|---------|
| `BLENDER_HOST` | `127.0.0.1` | Host the add-on listens on |
| `BLENDER_PORT` | `9876` | Port the add-on listens on |

To change the port inside Blender, edit `PORT` at the top of
`blender_mcp_addon.py` as well.

## Security

- The add-on accepts connections only from this Mac (`127.0.0.1`).
- **`execute_blender_code` runs any Python code with your user's full access.**
  Read the code before you approve it, and save your work before large changes.
- `CLAUDE.md` tells the AI not to read, copy, or upload secrets such as SSH keys,
  cloud credentials, `.env` files, keys, the Keychain, or browser data.
- `.claude/settings.json` enforces this in Claude Code. It blocks reading
  sensitive files and running upload or network commands, and it asks before each
  `execute_blender_code` call, each web fetch, and each artifact publish.
- These protections apply only when Claude Code is started in this folder. They
  lower the risk but can't remove it completely.

## Troubleshooting

| Problem | Fix |
|---------|-----|
| "Cannot connect to Blender on port 9876" | Open Blender and check the MCP tab in the sidebar. If it says Stopped, click **Start**. |
| "Address already in use" in Blender's console | Another Blender window is already using the port. Close it or change the port. |
| Screenshot fails: "No 3D Viewport found" | Show a 3D Viewport in the current workspace. |
| A render takes a long time | Commands time out after 10 minutes. Lower samples or resolution. |
| Claude doesn't list the tools | Run `claude mcp list`, then start a new Claude session. |

To see the add-on's logs, start Blender from Terminal:
```bash
/Applications/Blender.app/Contents/MacOS/Blender
```

## Testing without Claude

With Blender open and the add-on running:
```bash
printf '%s\n' \
'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}' \
'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"get_scene_info","arguments":{}}}' \
| python3 server.py
```

## Uninstall

```bash
claude mcp remove blender --scope user
rm "$HOME/Library/Application Support/Blender/4.5/scripts/addons/blender_mcp_addon.py"
```

## License

Released under the [MIT License](LICENSE).
