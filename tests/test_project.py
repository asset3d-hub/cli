import json
import shutil
import sys
import time
from pathlib import Path

import pytest

from asset3d_hub import ChecksumError, NotFoundError, UsageError

BOTH = ["polyhaven:aerial_asphalt_01", "ambientcg:Facade021A"]


def lock_of(project):
    return json.loads((project / "asset3d-hub.lock.json").read_text("utf-8"))


def test_lockfile_and_credits(hub, project):
    out = hub.get(BOTH, project=project)
    lock = lock_of(project)
    assert lock["schema"] == "asset3d-hub/lock@1"
    assert [a["id"] for a in lock["assets"]] == sorted(BOTH)
    assert str(project.parent) not in json.dumps(lock)
    text = Path(out["credits"]).read_text("utf-8")
    assert "| Aerial Asphalt 01 | Rob Tuytel | Poly Haven | CC0-1.0 |" in text
    assert "| Facade 021 A | ambientCG | ambientCG | CC0-1.0 | <https://ambientcg.com/a/Facade021A> |" in text


def test_lockfile_lists_only_what_the_project_asked_for(hub, project):
    hub.get(BOTH[0], res="1k")
    hub.get(BOTH[0], project=project)
    hub.get(BOTH[0], maps=["height"], project=project)
    files = [f["path"] for f in lock_of(project)["assets"][0]["files"]]
    assert len(files) == 4
    assert not [f for f in files if "1k" in f]


def test_credits_keep_text_people_wrote(hub, project):
    (project / "CREDITS.md").write_text("# Thanks\n\nMusic by Someone.\n", "utf-8")
    hub.get(BOTH[0], project=project)
    hub.get(BOTH[1], project=project)
    hub.credits(project)
    text = (project / "CREDITS.md").read_text("utf-8")
    assert text.startswith("# Thanks\n\nMusic by Someone.\n")
    assert text.count("credits: begin") == 1
    assert "Facade 021 A" in text


@pytest.mark.parametrize("fresh_machine", [False, True])
def test_sync_restores_everything(hub, make_hub, project, tmp_path, fresh_machine):
    ids = [*BOTH, "polyhaven:ArmChair_01", "ambientcg:3DApple001", "polyhaven:venice_sunset"]
    before = hub.get(ids, project=project)
    library = Path(hub.settings.assets)
    other = hub
    for folder in ("polyhaven", "ambientcg"):
        shutil.rmtree(library / folder)
    if fresh_machine:
        other = make_hub(essentials=tmp_path / "essentials2")
    out = other.sync(project)
    assert len(out["restored"]) == out["checked_files"]
    after = other.get(ids)
    assert after["downloaded_bytes"] == 0
    for old, new in zip(before["assets"], after["assets"], strict=True):
        for key in ("files", "license", "name", "selected", "size_m"):
            assert old[key] == new[key]
    assert other.sync(project)["restored"] == []


def test_sync_repairs_a_damaged_file(hub, project):
    asset = hub.get(BOTH[1], project=project)["assets"][0]
    file = Path(asset["files"][0]["absolute_path"])
    good = file.read_bytes()
    file.write_bytes(b"\0" * len(good))
    assert [r["path"] for r in hub.sync(project)["restored"]] == [file.name]
    assert file.read_bytes() == good


def test_sync_rebuilds_a_lost_manifest_without_downloading(hub, project):
    asset = hub.get(BOTH[1], project=project)["assets"][0]
    Path(asset["directory"], "asset.json").unlink()
    out = hub.sync(project)
    assert (out["restored"], out["downloaded_bytes"]) == ([], 0)
    assert Path(asset["directory"], "asset.json").exists()


@pytest.mark.parametrize("asset_id", ["polyhaven:venice_sunset", "ambientcg:Rock064"])
def test_sync_refuses_a_replaced_file(hub, web, project, asset_id):
    asset = hub.get(asset_id, project=project)["assets"][0]
    file = Path(asset["files"][0]["absolute_path"])
    file.unlink()
    web.version = {asset_id.partition(":")[2]: "changed"}
    with pytest.raises(ChecksumError, match="replaced"):
        hub.sync(project)
    assert not file.exists()


def test_sync_does_not_trust_the_lockfile(hub, project, web):
    hub.get(BOTH[0], project=project)
    file = project / "asset3d-hub.lock.json"
    good = file.read_text("utf-8")
    for old, new in [
        ('"textures/aerial_asphalt_01_diff_2k.jpg"', '"../../../evil"'),
        ('"cdf3c8f091b3"', '"../../evil"'),
        ('"polyhaven:aerial_asphalt_01"', '"polyhaven:../evil"'),
        ("asset3d-hub/lock@1", "asset3d-hub/lock@9"),
    ]:
        assert old in good
        file.write_text(good.replace(old, new), "utf-8")
        with pytest.raises(UsageError):
            hub.sync(project)
    shutil.rmtree(hub.settings.assets / "polyhaven")
    file.write_text(good.replace("https://dl.polyhaven.org", "https://evil.example"), "utf-8")
    with pytest.raises(UsageError, match="isn't from"):
        hub.sync(project)
    assert not [r for r in web.requests if r.url.host == "evil.example"]


@pytest.mark.parametrize("asset_id", BOTH)
def test_a_lockfile_cannot_replace_good_library_files(hub, project, web, asset_id):
    asset = hub.get(asset_id, project=project)["assets"][0]
    path = Path(asset["files"][0]["absolute_path"])
    good = path.read_bytes()
    file = project / "asset3d-hub.lock.json"
    text = file.read_text("utf-8")
    file.write_text(text.replace(asset["files"][0]["sha256"], "0" * 64), "utf-8")
    with pytest.raises(ChecksumError, match="undamaged"):
        hub.sync(project)
    assert path.read_bytes() == good
    count = len(web.downloads())
    path.unlink()
    other = {"polyhaven:aerial_asphalt_01": "rock_04", "ambientcg:Facade021A": "Rock064"}[asset_id]
    lock = json.loads(text)
    for item in lock["assets"][0]["files"]:
        item["url"] = item["url"].replace(asset_id.partition(":")[2], other)
    file.write_text(json.dumps(lock), "utf-8")
    with pytest.raises(UsageError, match="isn't from"):
        hub.sync(project)
    assert len(web.downloads()) == count


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need extra rights on Windows")
@pytest.mark.parametrize("name", ["CREDITS.md", "asset3d-hub.lock.json"])
def test_symlinked_project_files_are_refused(hub, project, tmp_path, name):
    secret = tmp_path / "secret"
    secret.write_text("private", "utf-8")
    (project / name).symlink_to(secret)
    with pytest.raises(UsageError, match="symbolic link"):
        hub.get(BOTH[0], project=project)
    assert secret.read_text("utf-8") == "private"


def test_projects_must_exist(hub, tmp_path):
    with pytest.raises(UsageError):
        hub.get(BOTH[0], project=tmp_path / "nope")
    with pytest.raises(NotFoundError):
        hub.sync(tmp_path)


# Cleanup


def files_in(hub):
    return {p for p in hub.settings.assets.rglob("*") if p.is_file() and ".asset3d-hub" not in p.parts}


def test_gc_plans_then_deletes_only_what_it_listed(hub, project):
    hub.get(BOTH[0], project=project)
    hub.get([BOTH[1], "polyhaven:venice_sunset"])
    before = files_in(hub)
    plan = hub.gc()
    assert files_in(hub) == before
    assert {i["id"] for i in plan["delete"]} == {BOTH[1], "polyhaven:venice_sunset"}
    assert plan["skipped"][0]["used_by"] == [str(project)]
    assert "missing textures" in plan["warnings"][0]
    listed = [Path(i["path"]) for i in plan["delete"]]
    done = hub.gc(apply=True)
    assert [i["path"] for i in done["delete"]] == [str(p) for p in listed]
    assert before - files_in(hub) == {f for f in before if any(p in f.parents for p in listed)}
    assert [a["id"] for a in hub.list()["assets"]] == [BOTH[0]]


def test_gc_options(hub, project):
    hub.get(BOTH, project=project)
    assert hub.gc()["delete"] == []
    assert len(hub.gc(include_used=True)["delete"]) == 2
    assert [i["id"] for i in hub.gc(include_used=True, id=BOTH[1])["delete"]] == [BOTH[1]]
    assert hub.gc(include_used=True, unused_for="30d")["delete"] == []
    index = hub._library()[1]
    index._run("UPDATE usage SET last_used = ? WHERE id = ?", [time.time() - 40 * 86400, BOTH[0]])
    assert [i["id"] for i in hub.gc(include_used=True, unused_for="30d")["delete"]] == [BOTH[0]]
    with pytest.raises(NotFoundError):
        hub.gc(id="polyhaven:mossy_rock")
    for bad in ({"partial": True, "id": BOTH[0]}, {"unused_for": "soon"}):
        with pytest.raises(UsageError):
            hub.gc(**bad)


def test_gc_remembers_projects_it_cannot_read(hub, project):
    hub.get(BOTH[0], project=project)
    shutil.rmtree(project)
    assert hub.gc()["delete"] == []


def test_gc_skips_assets_in_use(hub, make_hub):
    hub.get(BOTH[0])
    with hub._library()[0].lock(BOTH[0]):
        out = make_hub().gc(apply=True)
    assert out["delete"] == []
    assert out["skipped"][0]["reason"] == "in use by another process"


def test_reindex_keeps_projects(hub, make_hub, project):
    hub.get(BOTH, project=project)
    index = hub._library()[1]
    index._run("DELETE FROM assets")
    assert hub.list()["assets"] == []
    assert hub.reindex()["assets"] == 2
    assert len(hub.list()["assets"]) == 2
    assert hub.gc()["delete"] == []


def test_existing_library_is_indexed_on_first_use(hub, make_hub, tmp_path):
    hub.get(BOTH)
    other = make_hub(essentials=tmp_path / "new")
    assert len(other.list()["assets"]) == 2


def test_removed_assets_can_be_downloaded_again(hub):
    hub.get(BOTH)
    hub.gc(apply=True)
    assert hub.get(BOTH)["downloaded_bytes"] > 0
