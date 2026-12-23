# Using asset3d-hub from a coding agent

`asset3d-hub` finds free (CC0) HDRIs, materials and models on Poly Haven and ambientCG, downloads them into one
shared library, and adds them to Blender scenes. It works for any agent that can run shell commands. There are
no keys, logins or windows. Add `--json` to every command: you get one JSON object on stdout, also for errors.

You need `asset3d-hub` and `blender` (5.0 or newer) on `PATH`.

## The whole job in four steps

**1. Search.** Use one to three plain words and a type.

```bash
asset3d-hub search "wooden chair" --type model --limit 5 --json
```

`results` is a list, best first. Each item has `id`, `type`, `name`, `tags`, `resolutions`, `size_m`, `page_url`
and `thumbnail_url`. You can download the thumbnail and look at it before choosing. Types are `hdri` (lighting
and background), `material` (surfaces) and `model` (objects). Most models are on Poly Haven; ambientCG has 34,
mostly food. If you find nothing, try a simpler or broader word.

**2. Import.** This downloads what is missing and creates the scene if it doesn't exist. Pass all ids at once.

```bash
asset3d-hub import polyhaven:venice_sunset ambientcg:PavingStones036 polyhaven:WoodenChair_01 --into scene.blend --json
```

A new scene starts empty: no cube, camera or light. The result tells you the names to use in your script:

| Type | What happens | Where the names are |
|---|---|---|
| HDRI | becomes the scene's world, so it lights everything | `assets[].world` |
| Material | is built and saved, but **not visible until an object uses it** | `assets[].material` |
| Model | is placed at the origin in its own collection, in metres | `assets[].collection`, `objects`, `root_objects`, `bounds_m` |

`bounds_m` has the `min` and `max` corner of the model. Use it to rest the model on the ground and aim the camera.

**3. Finish the scene with your own Blender script.** Add the ground, camera and anything else, then render. This
script works with the import above:

```python
# finish.py - run with: blender -b scene.blend --python-exit-code 1 --python finish.py
import bpy
from mathutils import Vector

scene = bpy.context.scene

# Ground with the imported material. Planes have a UV map; scaling it repeats the texture.
bpy.ops.mesh.primitive_plane_add(size=8)
ground = bpy.context.object
ground.name = "Ground"
ground.data.materials.append(bpy.data.materials["Paving Stones 036"])
for loop in ground.data.uv_layers.active.data:
    loop.uv *= 4

# Frame the model: aim at its centre from a distance that depends on its size.
meshes = [o for o in bpy.data.collections["Wooden Chair 01"].all_objects if o.type == "MESH"]
corners = [o.matrix_world @ Vector(c) for o in meshes for c in o.bound_box]
low = Vector(min(c[i] for c in corners) for i in range(3))
high = Vector(max(c[i] for c in corners) for i in range(3))
center, size = (low + high) / 2, (high - low).length
camera = bpy.data.objects.new("Camera", bpy.data.cameras.new("Camera"))
scene.collection.objects.link(camera)
camera.location = center + Vector((0.8, -1.4, 0.45)).normalized() * size * 2.6
camera.rotation_euler = (center - camera.location).to_track_quat("-Z", "Y").to_euler()
scene.camera = camera

# Small and quick, for a machine without a GPU.
scene.render.engine = "CYCLES"
scene.cycles.samples = 32
scene.cycles.use_denoising = True
scene.render.resolution_x, scene.render.resolution_y = 960, 540
scene.render.image_settings.file_format = "PNG"
scene.render.filepath = bpy.path.abspath("//render.png")
bpy.ops.render.render(write_still=True)
bpy.ops.wm.save_mainfile()
```

```bash
blender -b scene.blend --python-exit-code 1 --python finish.py
```

**4. Look at the render.** Open the PNG. Check that the model is in frame and on the ground, the ground shows its
texture, and the HDRI is visible or clearly lights the scene. Magenta means a missing texture: run
`asset3d-hub sync --project .`, then render again.

## Good to know

- **Put a material on an object that is already in the scene:**
  `asset3d-hub import ambientcg:Wood051 --into scene.blend --object Table --json`. The object needs a UV map.
- **`import` changes a saved file.** Run it before your script, or save the scene before you run it again. The
  previous version is kept as `scene.blend.bak`. A world or materials that an import replaces stay in the file,
  and `warnings` names them.
- **`No module named 'numpy'` in your own Blender script** means that Blender picked up an active Python virtual
  environment. Run `deactivate` first, or take its `bin` folder off `PATH`. `asset3d-hub import` does this for you.
- **Only need the files?** `asset3d-hub get ID --json` downloads without Blender. `assets[].selected` maps each role
  (`base_color`, `roughness`, `normal`, `metallic`, `environment`, `scene`) to an absolute path.
- **Never copy, move or edit files in the library.** Other projects share them. Scenes refer to them directly.
- **Resolution:** the default is 2K. Use `--res 1k` for tests and small props, `--res 4k` for close-ups.
- **More maps:** `get ID --maps default,height,ambient_occlusion`. `--maps` replaces the default list, so include
  `default` to keep it.
- **Sizes differ.** Check `bounds_m` before putting models together. Move and scale `root_objects`, not their children.
- **Credits:** `CREDITS.md` and `asset3d-hub.lock.json` are written next to the scene. Keep both, and commit them.
- **Cleaning up:** `asset3d-hub gc` only shows a plan. Don't add `--apply` unless a person asked you to.

## When something fails

With `--json`, errors look like `{"ok": false, "error": {"code": 3, "type": "not_found", "message": "..."}}`. The
code is also the exit code. `error.details` often lists the valid choices.

| Code | Meaning | What to do |
|---|---|---|
| 1 | Unexpected error | Read the message |
| 2 | Bad usage | Fix the arguments; see `details.available` or `details.choices` |
| 3 | Not found | Search again; ids are case-sensitive |
| 4 | Source or network failure | Wait and retry, or choose an asset from the other source |
| 5 | Assets folder unavailable | Ask the person: a disk may not be mounted. Don't create the folder |
| 6 | Checksum mismatch | The source replaced a file. Tell the person; use `sync --drop-replaced` only if they agree |
| 7 | Blender failure | See `details.log` |

`asset3d-hub COMMAND --help` lists every option.
