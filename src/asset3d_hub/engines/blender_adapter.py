"""Runs inside Blender and uses only Blender's own Python. Started by ``blender.py``.

Reads a job file, adds the assets to the scene, saves it, and writes a result file.
"""

import json
import os
import shutil
import sys
import tempfile
import traceback

import bpy
from mathutils import Vector

ID_KEY = "asset3d_hub_id"
REVISION_KEY = "asset3d_hub_revision"
FILES_KEY = "asset3d_hub_files"


class BadUsage(Exception):
    def __init__(self, message, **details):
        super().__init__(message)
        self.details = details


def tag(block, asset):
    block[ID_KEY] = asset["id"]
    block[REVISION_KEY] = asset["revision"]
    block[FILES_KEY] = fingerprint(asset)


def fingerprint(asset):
    return "\n".join(sorted(f["path"] for f in asset["files"]))


def tagged(blocks, asset):
    """A data-block already made from exactly these files, so repeated imports don't pile up copies."""
    return next((b for b in blocks if b.library is None and b.get(FILES_KEY) == fingerprint(asset)), None)


def load_image(file):
    image = bpy.data.images.load(file["path"], check_existing=True)
    # Always explicit: Blender would guess wrong for EXR colour maps, which hold sRGB values.
    if file["role"] == "environment":
        image.colorspace_settings.name = "Linear Rec.709"
    else:
        image.colorspace_settings.name = "sRGB" if file.get("color_space") == "srgb" else "Non-Color"
    return image


# HDRI


def keep(blocks, warnings, what):
    """Blender doesn't save what nothing uses, so protect what an import replaces."""
    kept = [b for b in blocks if b.library is None]
    for block in kept:
        block.use_fake_user = True
    if kept:
        names = ", ".join(b.name for b in kept)
        warnings.append(f"{what} {names}, still in the file but no longer used there.")


def import_hdri(asset, scene, warnings):
    world = tagged(bpy.data.worlds, asset)
    if world is None:
        world = bpy.data.worlds.new(asset["name"])
        if world.node_tree is None:
            world.use_nodes = True
        nodes, links = world.node_tree.nodes, world.node_tree.links
        nodes.clear()
        output = nodes.new("ShaderNodeOutputWorld")
        background = nodes.new("ShaderNodeBackground")
        texture = nodes.new("ShaderNodeTexEnvironment")
        mapping = nodes.new("ShaderNodeMapping")
        coordinates = nodes.new("ShaderNodeTexCoord")
        for i, node in enumerate((coordinates, mapping, texture, background, output)):
            node.location = (i * 300 - 1200, 0)
        texture.image = load_image(next(f for f in asset["files"] if f["role"] == "environment"))
        links.new(coordinates.outputs["Generated"], mapping.inputs["Vector"])
        links.new(mapping.outputs["Vector"], texture.inputs["Vector"])
        links.new(texture.outputs["Color"], background.inputs["Color"])
        links.new(background.outputs["Background"], output.inputs["Surface"])
        tag(world, asset)
    # Two HDRIs in one import, or a later one, must not make this one disappear.
    world.use_fake_user = True
    if scene.world and scene.world != world:
        keep([scene.world], warnings, f"{world.name} replaced the scene's world:")
    scene.world = world
    return {"world": world.name}


# Material


def pick_maps(files):
    maps = {}
    for file in files:
        role = file["role"]
        if role == "normal" and file.get("normal_convention") == "directx":
            role = "normal_dx"
        if role != "other":
            maps.setdefault(role, file)
    return maps


def build_material(asset):
    material = bpy.data.materials.new(asset["name"])
    if material.node_tree is None:
        material.use_nodes = True
    nodes, links = material.node_tree.nodes, material.node_tree.links
    nodes.clear()
    output = nodes.new("ShaderNodeOutputMaterial")
    output.location = (400, 0)
    shader = nodes.new("ShaderNodeBsdfPrincipled")
    links.new(shader.outputs["BSDF"], output.inputs["Surface"])
    coordinates = nodes.new("ShaderNodeTexCoord")
    coordinates.location = (-1400, 0)
    mapping = nodes.new("ShaderNodeMapping")
    mapping.location = (-1200, 0)
    links.new(coordinates.outputs["UV"], mapping.inputs["Vector"])

    maps = pick_maps(asset["files"])
    row = [600]

    def texture(role):
        node = nodes.new("ShaderNodeTexImage")
        node.label = role
        node.image = load_image(maps[role])
        node.location = (-900, row[0])
        row[0] -= 300
        links.new(mapping.outputs["Vector"], node.inputs["Vector"])
        return node

    packed = None
    if "packed_arm" in maps:
        packed = nodes.new("ShaderNodeSeparateColor")
        packed.location = (-550, -300)
        links.new(texture("packed_arm").outputs["Color"], packed.inputs["Color"])

    color = texture("base_color").outputs["Color"] if "base_color" in maps else None
    occlusion = texture("ambient_occlusion").outputs["Color"] if "ambient_occlusion" in maps else None
    if color and occlusion:
        multiply = nodes.new("ShaderNodeMix")
        multiply.data_type = "RGBA"
        multiply.blend_type = "MULTIPLY"
        multiply.location = (-400, 600)
        # The Mix node has one set of sockets per data type; these are the colour ones.
        next(s for s in multiply.inputs if s.identifier == "Factor_Float").default_value = 1.0
        links.new(color, next(s for s in multiply.inputs if s.identifier == "A_Color"))
        links.new(occlusion, next(s for s in multiply.inputs if s.identifier == "B_Color"))
        color = next(s for s in multiply.outputs if s.identifier == "Result_Color")
    if color:
        links.new(color, shader.inputs["Base Color"])

    for role, socket, channel in (("roughness", "Roughness", "Green"), ("metallic", "Metallic", "Blue")):
        if role in maps:
            links.new(texture(role).outputs["Color"], shader.inputs[socket])
        elif packed:
            links.new(packed.outputs[channel], shader.inputs[socket])
    if "opacity" in maps:
        links.new(texture("opacity").outputs["Color"], shader.inputs["Alpha"])
    if "emission" in maps:
        links.new(texture("emission").outputs["Color"], shader.inputs["Emission Color"])
        shader.inputs["Emission Strength"].default_value = 1.0

    if "normal" in maps or "normal_dx" in maps:
        role = "normal" if "normal" in maps else "normal_dx"
        source = texture(role).outputs["Color"]
        if role == "normal_dx":  # flip green to get the OpenGL convention that Blender uses
            split = nodes.new("ShaderNodeSeparateColor")
            flip = nodes.new("ShaderNodeMath")
            join = nodes.new("ShaderNodeCombineColor")
            flip.operation = "SUBTRACT"
            flip.inputs[0].default_value = 1.0
            links.new(source, split.inputs["Color"])
            links.new(split.outputs["Red"], join.inputs["Red"])
            links.new(split.outputs["Green"], flip.inputs[1])
            links.new(flip.outputs["Value"], join.inputs["Green"])
            links.new(split.outputs["Blue"], join.inputs["Blue"])
            source = join.outputs["Color"]
        normal = nodes.new("ShaderNodeNormalMap")
        normal.location = (-300, -500)
        links.new(source, normal.inputs["Color"])
        links.new(normal.outputs["Normal"], shader.inputs["Normal"])
    if "height" in maps:
        displacement = nodes.new("ShaderNodeDisplacement")
        displacement.location = (100, -400)
        displacement.inputs["Scale"].default_value = 0.02
        links.new(texture("height").outputs["Color"], displacement.inputs["Height"])
        links.new(displacement.outputs["Displacement"], output.inputs["Displacement"])
    tag(material, asset)
    return material


def import_material(asset, target, warnings):
    material = tagged(bpy.data.materials, asset) or build_material(asset)
    # Without this, Blender drops a material that nothing uses yet when it saves.
    material.use_fake_user = True
    out = {"material": material.name}
    if target:
        if target.data.users > 1:
            warnings.append(f"Other objects share {target.name}'s mesh, so they get the material too.")
        slots = [s for o in bpy.data.objects if o.data == target.data for s in o.material_slots]
        old = {s.material: None for s in slots if s.material and s.material != material}
        keep(old, warnings, f"{material.name} replaced the materials of {target.name}:")
        target.data.materials.clear()
        target.data.materials.append(material)
        out["assigned_to"] = target.name
        if target.type == "MESH" and not target.data.uv_layers:
            warnings.append(
                f"{target.name} has no UV map, so {material.name} will look like one flat colour."
            )
    return out


# Model


def import_model(asset, scene):
    path = next(f["path"] for f in asset["files"] if f["role"] == "scene")
    before = set(bpy.data.objects)
    old_collections = set(bpy.data.collections)
    old_materials = set(bpy.data.materials)
    if path.lower().endswith((".gltf", ".glb")):
        # Not packing keeps the textures in the shared library instead of copying them into the scene.
        done = bpy.ops.import_scene.gltf(filepath=path, import_pack_images=False)
    else:
        done = bpy.ops.wm.usd_import(
            filepath=path,
            import_textures_mode="IMPORT_NONE",
            import_cameras=False,
            import_lights=False,
            create_world_material=False,
            set_frame_range=False,
        )
    created = [o for o in bpy.data.objects if o not in before]
    if "FINISHED" not in done or not created:
        raise RuntimeError(f"Blender could not import {path}")
    collection = bpy.data.collections.new(asset["name"])
    scene.collection.children.link(collection)
    for item in created:
        for parent in list(item.users_collection):
            parent.objects.unlink(item)
        collection.objects.link(item)
    for extra in [c for c in bpy.data.collections if c not in old_collections and c != collection]:
        if not extra.objects and not extra.children:
            bpy.data.collections.remove(extra)
    tag(collection, asset)

    bpy.context.view_layer.update()
    corners = [
        item.matrix_world @ Vector(corner)
        for item in created
        if item.type == "MESH"
        for corner in item.bound_box
    ]
    out = {
        "collection": collection.name,
        "objects": [o.name for o in created],
        "root_objects": [o.name for o in created if o.parent is None],
        "materials": [m.name for m in bpy.data.materials if m not in old_materials],
    }
    if corners:
        out["bounds_m"] = {
            "min": [round(min(c[i] for c in corners), 4) for i in range(3)],
            "max": [round(max(c[i] for c in corners), 4) for i in range(3)],
        }
    return out


# Job


def check_images(before):
    """Fail now, instead of rendering magenta later. Reading the size makes Blender open the file."""
    for image in bpy.data.images:
        if image in before or image.source != "FILE" or image.packed_file:
            continue
        path = os.path.normpath(bpy.path.abspath(image.filepath))
        if not os.path.isfile(path) or 0 in image.size:
            raise RuntimeError(f"Missing or unreadable texture: {path}")
        image.filepath = path


def names(blocks):
    return {b.name for b in blocks}


def run(job):
    if bpy.app.version < (5, 0, 0):
        raise RuntimeError(
            f"Blender {bpy.app.version_string} is too old. asset3d-hub needs Blender 5 or newer."
        )
    if job["exists"]:
        bpy.ops.wm.open_mainfile(filepath=job["scene"], load_ui=False)
    else:
        bpy.ops.wm.read_homefile(use_factory_startup=True, use_empty=True)
    scene = bpy.context.scene
    target = None
    if job["object"]:
        found = [o for o in bpy.data.objects if o.name == job["object"]]
        target = next((o for o in found if o.library is None), found[0] if found else None)
        if target is None:
            raise BadUsage(
                f"The scene has no object named {job['object']!r}.", available=sorted(names(bpy.data.objects))
            )
        if not hasattr(target.data, "materials"):
            raise BadUsage(f"{target.name} is a {target.type.lower()} object, which can't have a material.")
        library = target.library or target.data.library
        if library:  # Blender would show the change but not save it
            raise BadUsage(
                f"{target.name} is linked from {library.filepath}, so its material can't be changed here. "
                "Change it in that file, or make it local first."
            )

    if job["check"]:
        return {}

    kinds = ("objects", "materials", "collections", "worlds")
    before = {kind: names(getattr(bpy.data, kind)) for kind in kinds}
    old_images = set(bpy.data.images)
    warnings, imported = [], []
    for asset in job["assets"]:
        if asset["type"] == "hdri":
            made = import_hdri(asset, scene, warnings)
        elif asset["type"] == "material":
            made = import_material(asset, target, warnings)
        else:
            made = import_model(asset, scene)
        imported.append({"id": asset["id"], "type": asset["type"], **made})
    check_images(old_images)

    if job["backup"]:
        # Copy to a new file first, so that an existing link at the backup's name is replaced, not followed.
        handle, copy = tempfile.mkstemp(prefix=".asset3d-hub-", dir=os.path.dirname(job["backup"]))
        os.close(handle)
        shutil.copy2(job["scene"], copy)
        os.replace(copy, job["backup"])
    bpy.context.preferences.filepaths.save_version = 0  # the .bak file replaces Blender's own .blend1
    bpy.ops.wm.save_as_mainfile(filepath=job["scene"], check_existing=False, relative_remap=False)
    created = {kind: sorted(names(getattr(bpy.data, kind)) - before[kind]) for kind in kinds}
    return {"created": created, "imported": imported, "warnings": warnings}


def main():
    with open(sys.argv[sys.argv.index("--") + 1], encoding="utf-8") as file:
        job = json.load(file)
    try:
        result = run(job)
    except BadUsage as exc:
        result = {"error": str(exc), "bad_usage": True, "details": exc.details}
    except Exception as exc:
        result = {
            "error": f"Blender failed: {exc}",
            "details": {"log": traceback.format_exc().splitlines()[-15:]},
        }
    with open(job["result"], "w", encoding="utf-8") as file:
        json.dump(result, file)


main()
