"""Runs the adapter in a real Blender, if there is one. Needs no network."""

import json
import os
import shutil
import struct
import subprocess
import zlib

import pytest

from asset3d_hub import EngineError, UsageError
from asset3d_hub.engines.blender import Blender

pytestmark = pytest.mark.skipif(not shutil.which("blender"), reason="Blender is not installed")

INSPECT = """
import bpy, json, sys
print("RESULT" + json.dumps({
    "objects": sorted(o.name for o in bpy.data.objects),
    "collections": sorted(c.name for c in bpy.data.collections),
    "materials": sorted(m.name for m in bpy.data.materials),
    "world": bpy.context.scene.world and bpy.context.scene.world.name,
    "slots": {o.name: [s.name for s in o.material_slots] for o in bpy.data.objects},
    "images": {i.name: [i.filepath, i.colorspace_settings.name, bool(i.packed_file)]
               for i in bpy.data.images if i.source == "FILE"},
    "links": sorted(l.to_socket.name for m in bpy.data.materials for l in m.node_tree.links
                    if l.to_node.type == "BSDF_PRINCIPLED"),
}))
"""


def png(path, color):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0)
    rows = zlib.compress((b"\0" + bytes(color) * 2) * 2)
    data = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", rows) + chunk(b"IEND", b"")
    path.write_bytes(data)
    return str(path)


def inspect(scene):
    command = ["blender", "-b", "--factory-startup", str(scene), "--python-expr", INSPECT]
    out = subprocess.run(command, capture_output=True, text=True, check=True).stdout
    return json.loads(next(line for line in out.splitlines() if line.startswith("RESULT"))[6:])


def asset(kind, name, files):
    return {
        "id": f"test:{name}",
        "name": name,
        "type": kind,
        "revision": "r1",
        "size_m": None,
        "files": files,
    }


@pytest.fixture
def material(tmp_path):
    maps = {"base_color": "srgb", "roughness": "linear", "metallic": "linear", "normal": "linear"}
    maps |= {"opacity": "linear", "emission": "srgb"}
    files = [
        {"path": png(tmp_path / f"{r}.png", (99, 128, 255)), "role": r, "color_space": c}
        for r, c in maps.items()
    ]
    return asset("material", "Test Stone", files)


@pytest.fixture
def model(tmp_path):
    png(tmp_path / "skin.png", (200, 10, 10))
    points = struct.pack("<9f", 0, 0, 0, 1, 0, 0, 0, 1, 0)
    (tmp_path / "tri.bin").write_bytes(points + struct.pack("<6f", 0, 0, 1, 0, 0, 1))
    scene = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0, "name": "Tri"}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "TEXCOORD_0": 1}, "material": 0}]}],
        "materials": [{"name": "Skin", "pbrMetallicRoughness": {"baseColorTexture": {"index": 0}}}],
        "textures": [{"source": 0}],
        "images": [{"uri": "skin.png"}],
        "buffers": [{"uri": "tri.bin", "byteLength": 60}],
        "bufferViews": [{"buffer": 0, "byteLength": 36}, {"buffer": 0, "byteOffset": 36, "byteLength": 24}],
        "accessors": [
            {
                "bufferView": 0,
                "componentType": 5126,
                "count": 3,
                "type": "VEC3",
                "min": [0, 0, 0],
                "max": [1, 1, 0],
            },
            {"bufferView": 1, "componentType": 5126, "count": 3, "type": "VEC2"},
        ],
    }
    path = tmp_path / "tri.gltf"
    path.write_text(json.dumps(scene), "utf-8")
    return asset("model", "Test Triangle", [{"path": str(path), "role": "scene"}])


def test_build_then_extend_a_scene(tmp_path, material, model):
    folder = tmp_path / "my scenes"
    folder.mkdir()
    scene = folder / "scène.blend"
    engine = Blender(None)
    out = engine.import_assets(scene, [model, material], None)
    assert out["backup"] is None
    assert out["created"]["collections"] == ["Test Triangle"]
    assert out["created"]["materials"] == ["Skin", "Test Stone"]
    assert out["imported"][0]["bounds_m"]["max"] == [1.0, 0.0, 1.0]

    seen = inspect(scene)
    assert seen["images"]["skin.png"] == [str(tmp_path / "skin.png"), "sRGB", False]
    assert seen["images"]["base_color.png"][1] == "sRGB"
    assert seen["images"]["normal.png"][1] == "Non-Color"
    expected = {"Base Color", "Roughness", "Metallic", "Normal", "Alpha", "Emission Color"}
    assert expected <= set(seen["links"])

    old = scene.read_bytes()
    victim = tmp_path / "victim"
    victim.write_bytes(b"keep me")
    (folder / "scène.blend.bak").symlink_to(victim)
    sky = asset("hdri", "Test Sky", [{"path": png(tmp_path / "sky.png", (9, 9, 99)), "role": "environment"}])
    out = engine.import_assets(scene, [sky, material], "Tri")
    assert (folder / "scène.blend.bak").read_bytes() == old
    assert victim.read_bytes() == b"keep me"
    assert out["created"] == {"objects": [], "materials": [], "collections": [], "worlds": ["Test Sky"]}
    seen = inspect(scene)
    assert seen["world"] == "Test Sky"
    assert seen["slots"]["Tri"] == ["Test Stone"]


def test_an_active_virtual_environment_does_not_reach_blender(tmp_path, monkeypatch, model):
    code = "import sys; print('.'.join(map(str, sys.version_info[:2])))"
    command = ["blender", "-b", "--factory-startup", "--python-expr", code]
    out = subprocess.run(command, capture_output=True, text=True, check=True).stdout
    version = next(line for line in out.splitlines() if line.startswith("3."))
    python = shutil.which(f"python{version}", path=os.defpath + os.pathsep + "/usr/bin")
    if not python:
        pytest.skip(f"no system Python {version}")
    subprocess.run([python, "-m", "venv", "--without-pip", str(tmp_path / "venv")], check=True)
    monkeypatch.setenv("PATH", f"{tmp_path / 'venv' / 'bin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "venv"))
    Blender(None).import_assets(tmp_path / "scene.blend", [model], None)


def test_failures_leave_the_scene_alone(tmp_path, material, model):
    scene = tmp_path / "scene.blend"
    engine = Blender(None)
    engine.import_assets(scene, [model], None)
    before = scene.read_bytes()
    with pytest.raises(UsageError, match="no object named"):
        engine.import_assets(scene, [material], "Nope")
    (tmp_path / "roughness.png").unlink()
    with pytest.raises(EngineError, match="roughness.png"):
        engine.import_assets(scene, [material], None)
    assert scene.read_bytes() == before
    assert not (tmp_path / "scene.blend.bak").exists()


def test_a_blender_in_the_current_folder_is_not_used(tmp_path, monkeypatch):
    fake = tmp_path / "blender"
    fake.write_text("#!/bin/sh\n", "utf-8")
    fake.chmod(0o755)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", ".")
    with pytest.raises(EngineError, match="not found"):
        Blender(None).import_assets(tmp_path / "s.blend", [], None)


def test_replaced_worlds_and_materials_stay_in_the_file(tmp_path, material, model):
    def sky(name):
        files = [{"path": png(tmp_path / f"{name}.png", (9, 9, 99)), "role": "environment"}]
        return asset("hdri", name, files)

    scene = tmp_path / "scene.blend"
    engine = Blender(None)
    out = engine.import_assets(scene, [model, sky("Day"), sky("Night")], None)
    assert out["created"]["worlds"] == ["Day", "Night"]
    assert "Day" in out["warnings"][0]
    out = engine.import_assets(scene, [material], "Tri")
    assert "Skin" in out["warnings"][0]
    assert not [w for w in engine.import_assets(scene, [material], "Tri")["warnings"] if "replaced" in w]

    show = "import bpy; print('RESULT', sorted(w.name for w in bpy.data.worlds))"
    command = ["blender", "-b", "--factory-startup", str(scene), "--python-expr", show]
    assert "['Day', 'Night']" in subprocess.run(command, capture_output=True, text=True, check=True).stdout
    seen = inspect(scene)
    assert seen["world"] == "Night"
    assert seen["materials"] == ["Skin", "Test Stone"]


def test_an_object_from_another_file_is_refused(tmp_path, material, model):
    engine = Blender(None)
    engine.import_assets(tmp_path / "library.blend", [model], None)
    scene = tmp_path / "scene.blend"
    link = f"""
import bpy
bpy.ops.wm.read_homefile(use_factory_startup=True, use_empty=True)
with bpy.data.libraries.load({str(tmp_path / "library.blend")!r}, link=True) as (source, target):
    target.objects = ["Tri"]
bpy.context.scene.collection.objects.link(target.objects[0])
bpy.ops.wm.save_as_mainfile(filepath={str(scene)!r})
"""
    subprocess.run(["blender", "-b", "--python-expr", link], capture_output=True, check=True)
    before = scene.read_bytes()
    for action in (
        lambda: engine.check(scene, "Tri"),
        lambda: engine.import_assets(scene, [material], "Tri"),
    ):
        with pytest.raises(UsageError, match=r"linked from .*library\.blend"):
            action()
    assert scene.read_bytes() == before


def test_home_folder_in_the_blender_path(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "blender").symlink_to(shutil.which("blender"))
    assert Blender("~/blender")._find() == str(tmp_path / "blender")


def test_check_finds_a_wrong_object_name(tmp_path, model):
    scene = tmp_path / "scene.blend"
    engine = Blender(None)
    engine.import_assets(scene, [model], None)
    before = scene.read_bytes()
    engine.check(scene, "Tri")
    with pytest.raises(UsageError, match="no object named"):
        engine.check(scene, "Nope")
    assert scene.read_bytes() == before
