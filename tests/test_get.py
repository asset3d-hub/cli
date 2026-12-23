import hashlib
import json
import os
import stat
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
from conftest import make_zip

from asset3d_hub import ChecksumError, NotFoundError, SourceError, UsageError
from asset3d_hub.hub import archive_members


def one(out):
    assert len(out["assets"]) == 1
    return out["assets"][0]


def paths(asset):
    return [f["path"] for f in asset["files"]]


def test_polyhaven_material_defaults(hub):
    asset = one(hub.get("polyhaven:aerial_asphalt_01"))
    assert asset["revision"] == "cdf3c8f091b3"
    assert set(asset["selected"]) == {"base_color", "roughness", "normal"}
    assert paths(asset) == [
        "textures/aerial_asphalt_01_diff_2k.jpg",
        "textures/aerial_asphalt_01_nor_gl_2k.jpg",
        "textures/aerial_asphalt_01_rough_2k.jpg",
    ]
    normal = asset["files"][1]
    assert (normal["normal_convention"], normal["color_space"]) == ("opengl", "linear")
    for file in asset["files"]:
        data = Path(file["absolute_path"]).read_bytes()
        assert hashlib.sha256(data).hexdigest() == file["sha256"]
    assert asset["license"]["attribution"] == "Aerial Asphalt 01 by Rob Tuytel, Poly Haven (CC0)"
    assert asset["source_credit"] == "Powered by Poly Haven"
    on_disk = json.loads(Path(asset["directory"], "asset.json").read_text("utf-8"))
    assert on_disk["schema"] == "asset3d-hub/asset@1"


def test_polyhaven_model_keeps_relative_paths(hub):
    asset = one(hub.get("polyhaven:ArmChair_01", res="1k"))
    assert "textures/Armchair_01_diff_1k.jpg" in paths(asset)
    roles = {f["path"]: f["role"] for f in asset["files"]}
    assert roles["ArmChair_01_1k.gltf"] == "scene"
    assert roles["ArmChair_01.bin"] == "dependency"
    assert list(asset["selected"]) == ["scene"]


def test_hdri_formats(hub):
    assert one(hub.get("polyhaven:venice_sunset"))["selected"]["environment"].endswith("_2k.exr")
    hdr = one(hub.get("polyhaven:venice_sunset", format="hdr", res="1k"))
    assert hdr["selected"]["environment"].endswith("_1k.hdr")
    asset = one(hub.get("ambientcg:DayEnvironmentHDRI001"))
    assert paths(asset) == ["DayEnvironmentHDRI001_2K_HDR.exr"]


def test_ambientcg_material_extracts_only_what_is_needed(hub):
    asset = one(hub.get("ambientcg:Facade021A"))
    assert asset["revision"] == "2Cvx59s7"
    assert set(asset["selected"]) == {"base_color", "roughness", "metallic", "normal"}
    assert len(asset["files"]) == 4
    file = asset["files"][0]
    assert file["archive_member"] == file["path"] == "Facade021A_2K-JPG_Color.jpg"
    assert file["resolution"] == "2k"


def test_ambientcg_model_uses_sq(hub):
    asset = one(hub.get("ambientcg:3DApple001"))
    assert asset["selected"]["scene"].endswith("3DApple001_SQ-2K-JPG.usdc")
    assert {f["variant"] for f in asset["files"]} == {"SQ"}
    assert not [p for p in paths(asset) if "NormalDX" in p or p.endswith(".blend")]


@pytest.mark.parametrize(
    "asset_id",
    ["polyhaven:aerial_asphalt_01", "polyhaven:ArmChair_01", "ambientcg:Facade021A", "ambientcg:3DApple001"],
)
def test_second_get_downloads_nothing(hub, make_hub, web, asset_id):
    assert hub.get(asset_id)["downloaded_bytes"] > 0
    count = len(web.downloads())
    assert make_hub().get(asset_id)["downloaded_bytes"] == 0
    assert len(web.downloads()) == count


def test_more_maps_and_resolutions_join_the_same_revision(hub):
    first = one(hub.get("ambientcg:Facade021A"))
    second = one(hub.get("ambientcg:Facade021A", res="1k", maps=["height", "ambient_occlusion"]))
    assert first["directory"] == second["directory"]
    assert len(second["files"]) == 6
    assert set(second["selected"]) == {"height", "ambient_occlusion"}
    third = one(hub.get("polyhaven:aerial_asphalt_01", maps=["default", "normal_dx", "other"]))
    assert {"normal_dx", "other:rough_ao", "base_color"} <= set(third["selected"])


def test_bad_requests(hub, web):
    for kwargs in (
        {"res": "3k"},
        {"res": "huge"},
        {"format": "tiff"},
        {"maps": ["colour"]},
        {"maps": ["emission"]},
    ):
        with pytest.raises(UsageError):
            hub.get("polyhaven:aerial_asphalt_01", **kwargs)
    with pytest.raises(UsageError):
        hub.get("ambientcg:3DApple001", maps=["height"])
    with pytest.raises(NotFoundError):
        hub.get("polyhaven:nope")
    for bad in ("nope", "polyhaven:../../etc", "polyhaven:", "x:y"):
        with pytest.raises(UsageError):
            hub.get(bad)
    assert web.downloads() == []


def test_updated_asset_lands_in_a_new_revision(hub, make_hub, web, tmp_path):
    old_ph = one(hub.get("polyhaven:venice_sunset"))
    old_acg = one(hub.get("ambientcg:Rock064"))
    web.version = {"venice_sunset": "v2", "Rock064": "NewRev99"}
    # The file list is cached per revision, so an unseen file fails its checksum and triggers a fresh look.
    new_ph = one(make_hub().get("polyhaven:venice_sunset", res="1k"))
    new_acg = one(make_hub().get("ambientcg:Rock064"))
    assert new_ph["revision"] != old_ph["revision"]
    assert new_acg["revision"] == "NewRev99"
    for old in (old_ph, old_acg):
        assert all(Path(f["absolute_path"]).exists() for f in old["files"])


def test_missing_suffix_falls_back_to_the_zip_checksum(hub, web):
    web.hide_suffix = True
    asset = one(hub.get("ambientcg:Rock064"))
    expected = hashlib.sha256(web.zip("Rock064_2K-JPG.zip")).hexdigest()[:12]
    assert asset["revision"] == expected
    assert hub.get("ambientcg:Rock064")["downloaded_bytes"] == 0


def test_works_offline_once_downloaded(hub, web):
    hub.get(["ambientcg:Rock064", "polyhaven:venice_sunset"])
    web.down |= {"ambientcg.com", "api.polyhaven.com", "dl.polyhaven.org"}
    out = hub.get(["ambientcg:Rock064", "polyhaven:venice_sunset"])
    assert out["downloaded_bytes"] == 0
    assert "Could not check" in out["warnings"][0]


def test_corrupt_download_is_rejected(hub, web):
    web.queue["venice_sunset_2k.exr"] = [httpx.Response(200, content=b"x" * 1280) for _ in range(2)]
    with pytest.raises(ChecksumError):
        hub.get("polyhaven:venice_sunset")
    assert hub.list()["assets"] == []


def test_a_dead_link_is_a_source_failure(hub, web):
    web.queue["venice_sunset_2k.exr"] = [httpx.Response(404)]
    with pytest.raises(SourceError):
        hub.get("polyhaven:venice_sunset")


def test_retry_honours_retry_after(hub, web):
    waits = []
    hub._http["polyhaven"]._sleep = waits.append
    web.queue["venice_sunset_2k.exr"] = [
        httpx.Response(429, headers={"retry-after": "42"}),
        httpx.Response(503),
    ]
    hub.get("polyhaven:venice_sunset")
    assert waits[0] == 42
    assert len(waits) == 2
    web.queue["_1k.exr"] = [httpx.Response(429, headers={"retry-after": "9999"})]
    with pytest.raises(SourceError):
        hub.get("polyhaven:venice_sunset", res="1k")


def test_interrupted_download_resumes(hub, make_hub, web, tmp_path):
    class Cut(httpx.SyncByteStream):
        def __iter__(self):
            yield web.content(url, "")[:500]
            raise httpx.ReadError("cable unplugged")

    url = "https://dl.polyhaven.org/file/ph-assets/HDRIs/exr/2k/venice_sunset_2k.exr"
    web.queue["venice_sunset_2k.exr"] = [
        httpx.Response(200, stream=Cut(), headers={"content-length": "1280"})
    ]
    web.queue["venice_sunset_2k.exr"] += [httpx.Response(503) for _ in range(4)]
    with pytest.raises(SourceError):
        hub.get("polyhaven:venice_sunset")
    assert hub.gc(partial=True)["delete"][0]["bytes"] == 500
    out = make_hub().get("polyhaven:venice_sunset")
    assert web.requests[-1].headers["range"] == "bytes=499-"
    assert out["downloaded_bytes"] == 781
    assert hub.gc(partial=True)["delete"] == []


@pytest.mark.parametrize("name", ["../evil.jpg", "/etc/evil", "a/../../b", "C:\\evil", "..\\evil", "C:evil"])
def test_archive_paths_that_escape_are_rejected(hub, web, tmp_path, name):
    file = tmp_path / "bad.zip"
    data = make_zip({"Rock064_2K-JPG_Color.jpg": b"ok", name.replace("\\", "|"): b"bad"})
    file.write_bytes(data.replace(name.replace("\\", "|").encode(), name.encode()))
    data = file.read_bytes()
    with pytest.raises(SourceError, match="unsafe path"):
        archive_members(file)
    web.zip_override["Rock064_2K-JPG.zip"] = data
    with pytest.raises(SourceError, match="unsafe path"):
        hub.get("ambientcg:Rock064")
    assert not list(tmp_path.rglob("*evil*"))


def test_damaged_archive_is_a_checksum_error(hub, web):
    good = web.zip("Rock064_2K-JPG.zip")
    content = web.content("Rock064_2K-JPG_Color.jpg", "Rock064")
    web.zip_override["Rock064_2K-JPG.zip"] = good.replace(content, b"\0" + content[1:])
    with pytest.raises(ChecksumError, match="damaged"):
        hub.get("ambientcg:Rock064")


def test_parallel_hubs_download_once(make_hub, web):
    hubs = [make_hub() for _ in range(6)]
    hubs[0].search("rock")
    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(lambda h: h.get("ambientcg:Facade021A")["downloaded_bytes"], hubs))
    assert sorted(results)[:5] == [0] * 5
    assert len(web.downloads()) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_group_permissions_follow_the_assets_folder(make_hub, tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o2775)
    old = os.umask(0o077)
    try:
        make_hub(assets=shared).get(["ambientcg:Rock064", "polyhaven:venice_sunset"])
    finally:
        os.umask(old)
    for path in shared.rglob("*"):
        mode = stat.S_IMODE(path.stat().st_mode)
        wanted = 0o070 if path.is_dir() else 0o060
        assert mode & wanted == wanted, f"{path} is {mode:o}"
        assert not mode & 0o002
