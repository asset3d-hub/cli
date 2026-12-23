"""Things that go wrong around the edges: races, interruptions, damaged and half-missing files."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import conftest
import httpx
import pytest

from asset3d_hub import ChecksumError, Hub, HubError, SourceError, UsageError
from asset3d_hub import hub as hub_module
from asset3d_hub.http import Http
from asset3d_hub.index import Index
from asset3d_hub.models import is_safe_path
from asset3d_hub.providers.polyhaven import PolyHaven

MATERIAL = "polyhaven:aerial_asphalt_01"
OTHER = "ambientcg:Facade021A"
END = "<!-- asset3d-hub credits: end -->"


@pytest.fixture
def fake_engine(monkeypatch):
    """Replace Blender with a function that gets the assets."""

    def install(action):
        class Engine:
            def __init__(self, executable):
                pass

            def check(self, scene, target):
                if target == "Missing":
                    raise UsageError("no such object")

            def import_assets(self, scene, assets, target):
                action(assets)
                imported = [{"id": a["id"], "type": a["type"]} for a in assets]
                return {"imported": imported, "created": {}, "warnings": [], "backup": None}

        class Point:
            def load(self):
                return Engine

        real = hub_module.entry_points

        def points(group, **kwargs):
            return [Point()] if group.endswith("engines") else real(group=group, **kwargs)

        monkeypatch.setattr(hub_module, "entry_points", points)

    return install


# Cleanup


@pytest.mark.parametrize("include_used", [False, True])
def test_gc_leaves_assets_alone_during_an_import(make_hub, project, fake_engine, include_used):
    other = make_hub()

    def clean_up(assets):
        out = other.gc(apply=True, include_used=include_used)
        assert not out["delete"]
        assert [i["reason"] for i in out["skipped"]] == ["in use by another process"]
        assert all(Path(f["path"]).exists() for a in assets for f in a["files"])

    fake_engine(clean_up)
    make_hub().import_assets(MATERIAL, project / "scene.blend")
    assert [i["reason"] for i in other.gc()["skipped"]] == ["used by a known project"]


def test_gc_looks_again_before_deleting(make_hub, monkeypatch):
    hub, other = make_hub(), make_hub()
    hub.get(MATERIAL)
    store = hub._library()[0]
    real = store.lock

    def lock_after_someone_used_it(*args, **kwargs):
        other.get(MATERIAL)
        return real(*args, **kwargs)

    monkeypatch.setattr(store, "lock", lock_after_someone_used_it)
    out = hub.gc(apply=True)
    assert not out["delete"]
    assert len(out["skipped"]) == 1


def test_a_crashed_command_does_not_block_gc(hub):
    hub.get(MATERIAL)
    left = Path(hub.settings.assets, ".asset3d-hub", "in-use", "dead.json")
    left.parent.mkdir(exist_ok=True)
    left.write_text(json.dumps([MATERIAL]), "utf-8")
    assert len(hub.gc(apply=True)["delete"]) == 1
    assert not list(left.parent.iterdir())


def test_moving_essentials_keeps_what_projects_use(make_hub, project, tmp_path):
    second = tmp_path / "second"
    second.mkdir()
    first = make_hub(essentials=None)
    first.get(MATERIAL, project=project)
    first.config_set("essentials", str(tmp_path / "moved"))

    moved = make_hub(essentials=None)
    assert moved.settings.essentials == tmp_path / "moved"
    assert not moved.gc()["delete"]
    moved.get(OTHER, project=second)
    moved.config_set("essentials", "")  # back to a folder whose index is out of date by now

    back = make_hub(essentials=None)
    assert back.settings.essentials != tmp_path / "moved"
    assert not back.gc()["delete"]
    assert len(back.list()["assets"]) == 2


# Library and index


@pytest.mark.parametrize("damage", ["header", "middle"])
def test_reindex_replaces_a_damaged_index(make_hub, tmp_path, damage):
    hub = make_hub()
    hub.get(MATERIAL)
    hub.close()
    file = tmp_path / "essentials" / "index.sqlite3"
    data = bytearray(file.read_bytes())
    start = 0 if damage == "header" else 4096
    data[start : start + 4096] = b"x" * 4096
    file.write_bytes(data)
    if damage == "header":
        with pytest.raises(HubError, match="asset3d-hub reindex"):
            make_hub().list()
    out = make_hub().reindex()
    assert out["assets"] == 1
    assert "sync" in out["warnings"][0]
    assert list(file.parent.glob("index.sqlite3.damaged-*"))
    assert len(make_hub().list()["assets"]) == 1


def test_library_is_found_once_its_disk_is_mounted(make_hub, tmp_path):
    make_hub().get(MATERIAL)
    assets, away = tmp_path / "assets", tmp_path / "away"
    assets.rename(away)
    assets.mkdir()
    assert not make_hub(essentials=tmp_path / "new").list()["assets"]
    shutil.rmtree(assets)
    away.rename(assets)
    assert len(make_hub(essentials=tmp_path / "new").list()["assets"]) == 1


@pytest.mark.parametrize("asset_id", [MATERIAL, OTHER])
def test_sync_writes_a_complete_manifest(hub, project, asset_id):
    asset = hub.get(asset_id, project=project)["assets"][0]
    manifest = Path(asset["directory"], "asset.json")
    before = json.loads(manifest.read_text("utf-8"))["files"]
    assert len(before) > 1
    manifest.unlink()
    Path(asset["files"][0]["absolute_path"]).unlink()
    assert len(hub.sync(project)["restored"]) == 1
    assert json.loads(manifest.read_text("utf-8"))["files"] == before


def test_hubs_can_refresh_the_same_catalogue_together(make_hub):
    hubs = [make_hub() for _ in range(8)]
    barrier, errors = threading.Barrier(len(hubs)), []

    def refresh(hub):
        barrier.wait()
        try:
            hub.search("rock", refresh=True)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=refresh, args=(hub,)) for hub in hubs]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors


def test_a_new_index_can_be_opened_by_many_at_once(tmp_path):
    errors = []

    def open_index(path, barrier):
        barrier.wait()
        try:
            Index(path, tmp_path).close()
        except Exception as exc:
            errors.append(exc)

    for number in range(20):
        barrier = threading.Barrier(8)
        args = (tmp_path / f"{number}.sqlite3", barrier)
        threads = [threading.Thread(target=open_index, args=args) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert not errors


# Credits


def test_credits_keep_text_after_a_deleted_end_marker(hub, project):
    hub.get(MATERIAL, project=project)
    file = project / "CREDITS.md"
    file.write_text(file.read_text("utf-8").replace(END, "") + "\nMusic by Someone.\n", "utf-8")
    for _ in range(3):
        hub.credits(project)
        assert "Music by Someone." in file.read_text("utf-8")
    assert file.read_text("utf-8").count(END) == 1


def test_unusable_credits_stop_an_import_before_it_starts(hub, project, web, fake_engine):
    (project / "CREDITS.md").write_bytes(b"\xff\xfe not UTF-8")
    started = []
    fake_engine(started.append)
    with pytest.raises(UsageError, match=r"CREDITS\.md"):
        hub.import_assets(MATERIAL, project / "scene.blend")
    with pytest.raises(UsageError, match=r"CREDITS\.md"):
        hub.get(MATERIAL, project=project)
    assert not started
    assert not web.requests
    assert [p.name for p in project.iterdir()] == ["CREDITS.md"]


# Poly Haven materials without a "Diffuse" map


@pytest.mark.parametrize(
    ("keys", "color", "note"),
    [
        (["nor_gl", "col2", "col1", "page"], "col1", "col2"),
        (["col_03", "col_1", "col_2"], "col_1", "col_2, col_03"),
        (["coll2", "coll1"], "coll1", "coll2"),
        (["Rough", "diff_png"], "diff_png", None),
        (["Diffuse", "Rough"], "Diffuse", None),
        (["Rough", "Mask"], None, "no colour map"),
    ],
)
def test_unusual_colour_maps(tmp_path, keys, color, note):
    files = {
        key: {"2k": {"jpg": {"url": f"https://dl.polyhaven.org/x/x_{key}_2k.jpg", "size": 1}}}
        for key in [*keys, "arm"]
    }
    request = hub_module.Request()
    specs, warning = PolyHaven(tmp_path)._material("polyhaven:x", files, request)
    chosen = [s.path for s in specs if s.role == "base_color"]
    assert chosen == ([f"textures/x_{color}_2k.jpg"] if color else [])
    assert (note in warning) if note else warning is None


# Interruptions


def test_cancel_stops_a_running_download(tmp_path):
    def slow():
        for _ in range(1000):
            time.sleep(0.01)
            yield b"x" * 100

    http = Http("Test", None, httpx.MockTransport(lambda request: httpx.Response(200, content=slow())))
    threading.Timer(0.1, http.cancel).start()
    started = time.monotonic()
    with pytest.raises(SourceError, match="Interrupted"):
        http.download("https://example.com/x", tmp_path / "x.part", None)
    assert time.monotonic() - started < 5
    assert (tmp_path / "x.part").stat().st_size  # kept, so that the next run can resume


def test_interrupting_a_hub_cancels_its_threads_and_allows_new_work(hub):
    http = hub._http["polyhaven"]
    seen = []
    with pytest.raises(KeyboardInterrupt), hub._pool(1) as pool:
        pool.submit(lambda: seen.append(http._cancelled.wait(5)))
        time.sleep(0.05)
        raise KeyboardInterrupt
    assert seen == [True]
    assert hub.get(MATERIAL)["assets"]


@pytest.mark.skipif(os.name != "posix", reason="closed pipes are reported differently on Windows")
def test_closed_pipe_is_not_an_error(tmp_path):
    read, write = os.pipe()
    os.close(read)
    command = [sys.executable, "-m", "asset3d_hub", "config", "--essentials", str(tmp_path / "e")]
    run = subprocess.run(command, stdout=write, stderr=subprocess.PIPE, check=False)
    os.close(write)
    assert (run.returncode, run.stderr) == (0, b"")


# Hostile files and answers


@pytest.mark.skipif(os.name != "posix", reason="creating links needs extra rights on Windows")
@pytest.mark.parametrize("link", [Path.symlink_to, Path.hardlink_to])
def test_planted_links_are_not_followed(hub, tmp_path, link):
    victim = tmp_path / "victim"
    victim.write_text("precious", "utf-8")
    victim.chmod(0o600)
    store = hub._library()[0]
    for asset_id in (MATERIAL, OTHER):
        plan = hub._provider(asset_id.partition(":")[0]).plan(
            hub._http[asset_id.partition(":")[0]], hub._entry(asset_id, []), hub_module.Request()
        )
        temp = store.temp_dir(asset_id)
        temp.mkdir(parents=True)
        for download in plan.downloads:
            stem = hashlib.sha256(download.url.encode()).hexdigest()[:16]
            for name in (f"{stem}.part", f"{stem}-0.member"):
                link(temp / name, victim)
        assert hub.get(asset_id)["assets"]
    assert victim.read_text("utf-8") == "precious"
    assert victim.stat().st_mode & 0o777 == 0o600


@pytest.mark.skipif(os.name != "posix", reason="permissions are only shared on POSIX systems")
def test_links_swapped_in_at_the_last_moment_are_refused(hub, tmp_path):
    victim = tmp_path / "victim"
    victim.write_bytes(b"precious")
    victim.chmod(0o600)
    part = tmp_path / "x.part"
    part.write_bytes(b"abcd")

    def swap(request):
        part.unlink()
        part.hardlink_to(victim)
        return httpx.Response(206, content=b"defgh", headers={"content-range": "bytes 3-7/8"})

    with pytest.raises(SourceError, match="Another user"):
        Http("Test", None, httpx.MockTransport(swap)).download("https://example.com/x", part, 8)
    store = hub._library()[0]
    store.root.chmod(0o770)
    with pytest.raises(HubError, match="Another user"):
        store.share(part)
    assert victim.read_bytes() == b"precious"
    assert victim.stat().st_mode & 0o777 == 0o600


def test_download_stops_when_a_source_sends_too_much(tmp_path):
    sent = []

    def endless():
        for _ in range(10_000):
            sent.append(1)
            yield b"x" * 1000

    http = Http("Test", None, httpx.MockTransport(lambda request: httpx.Response(200, content=endless())))
    with pytest.raises(SourceError, match="more data than expected"):
        http.download("https://example.com/x", tmp_path / "x.part", 5000)
    assert len(sent) < 100


def test_archive_that_unpacks_to_something_huge_is_refused(tmp_path):
    archive = tmp_path / "bomb.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as file:
        file.writestr("a.jpg", b"\0" * 101_000_000)
    spec = hub_module.FileSpec("a.jpg", "https://example.com", "other", "jpg", archive_member="a.jpg")
    with pytest.raises(SourceError, match="unpack"):
        hub_module.extract(archive, tmp_path, [spec])
    assert not list(tmp_path.glob("*.member"))


def test_archive_with_unbounded_compression_is_refused(tmp_path):
    archive = tmp_path / "a.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_BZIP2) as file:
        file.writestr("a.jpg", b"data")
    spec = hub_module.FileSpec("a.jpg", "https://example.com", "other", "jpg", archive_member="a.jpg")
    with pytest.raises(SourceError, match="compression"):
        hub_module.extract(archive, tmp_path, [spec])


@pytest.mark.parametrize(
    ("asset_id", "url", "path", "ok"),
    [
        ("polyhaven:rock", "https://dl.polyhaven.org/a/rock/rock_1k.jpg", "textures/rock_1k.jpg", True),
        ("polyhaven:rock", "https://dl.polyhaven.org/rock/../evil/x.jpg", "x.jpg", False),
        ("polyhaven:rock", "https://dl.polyhaven.org/rock/%2e%2e/evil/x.jpg", "x.jpg", False),
        ("polyhaven:rock", "https://dl.polyhaven.org/a/rock/x.jpg?y=1", "x.jpg", False),
        ("ambientcg:Rock1", "https://ambientcg.com/get?file=Rock1_1K-JPG.zip", "a.jpg", True),
        ("ambientcg:Rock1", "https://ambientcg.com/get?file=Rock1_1K-JPG.zip&file=Evil.zip", "a.jpg", False),
        ("ambientcg:Rock1", "https://ambientcg.com/get?file=Rock1_/../Evil.zip", "a.jpg", False),
    ],
)
def test_lockfile_urls_must_be_plain(hub, asset_id, url, path, ok):
    provider = hub._provider(asset_id.partition(":")[0])
    assert provider.owns_file(asset_id, {"url": url, "path": path, "archive_member": path}) is ok


# Lockfiles whose assets changed


def lose_library(hub):
    for folder in ("ambientcg", "polyhaven"):
        shutil.rmtree(hub.settings.assets / folder, ignore_errors=True)


def test_a_replaced_asset_does_not_block_the_others(hub, web, project):
    hub.get([OTHER, MATERIAL], project=project)
    old = json.loads((project / "asset3d-hub.lock.json").read_text("utf-8"))["assets"][0]["revision"]
    lose_library(hub)
    web.version["Facade021A"] = "new9"
    with pytest.raises(ChecksumError, match="--drop-replaced") as caught:
        hub.sync(project)
    assert [f["id"] for f in caught.value.details["failed"]] == [OTHER]
    assert {f["id"] for f in caught.value.details["restored"]} == {MATERIAL}

    hub.get(OTHER, project=project)
    out = hub.sync(project, drop_replaced=True)
    assert out["dropped"] == [{"id": OTHER, "revision": old}]
    assert out["warnings"]
    assert hub.sync(project)["dropped"] == []
    lock = json.loads((project / "asset3d-hub.lock.json").read_text("utf-8"))
    assert [a["revision"] for a in lock["assets"] if a["id"] == OTHER] == ["new9"]


def test_only_replaced_versions_are_dropped(hub, web, project):
    hub.get([OTHER, MATERIAL], project=project)
    before = (project / "asset3d-hub.lock.json").read_bytes()
    lose_library(hub)
    web.zip_override["Facade021A_2K-JPG.zip"] = b"not a zip"
    web.down = {"dl.polyhaven.org"}
    with pytest.raises(ChecksumError) as caught:
        hub.sync(project, drop_replaced=True)
    assert len(caught.value.details["failed"]) == 2
    assert (project / "asset3d-hub.lock.json").read_bytes() == before


def test_sync_starts_again_if_it_resumed_another_version(hub, web, project):
    hub.get(OTHER, project=project)
    lose_library(hub)
    url = "https://ambientcg.com/get?file=Facade021A_2K-JPG.zip"
    part = hub._library()[0].temp_dir(OTHER) / f"{hashlib.sha256(url.encode()).hexdigest()[:16]}.part"
    part.parent.mkdir(parents=True)
    part.write_bytes(b"x" * 1000)
    assert hub.sync(project)["restored"]


def test_lockfile_asset_without_files_is_refused(hub, project):
    hub.get(MATERIAL, project=project)
    path = project / "asset3d-hub.lock.json"
    lock = json.loads(path.read_text("utf-8"))
    lock["assets"][0]["files"] = []
    path.write_text(json.dumps(lock), "utf-8")
    with pytest.raises(UsageError, match="no files"):
        hub.sync(project)


# Working offline


def test_offline_work_gives_up_quickly_and_once(make_hub, web, monkeypatch):
    ids = [OTHER, MATERIAL, "polyhaven:venice_sunset"]
    first = make_hub()
    first.get(ids)
    first.close()
    for file in (first.settings.essentials / "cache").glob("*/catalog.json"):
        data = json.loads(file.read_text("utf-8"))
        file.write_text(json.dumps({**data, "fetched_at": data["fetched_at"] - 2 * 86400}), "utf-8")
    waits = []
    monkeypatch.setattr(Http.__init__, "__defaults__", (None, None, waits.append))
    web.down = {"api.polyhaven.com", "ambientcg.com"}
    hub = make_hub()
    out = hub.get(ids)
    assert out["downloaded_bytes"] == 0
    assert sum(waits) < 4
    assert len([w for w in out["warnings"] if "day-old" in w]) == 2

    web.down = set()  # it recovers without a new Hub
    assert not hub.search("asphalt", refresh=True)["warnings"]


# Libraries that others write to


@pytest.mark.parametrize(
    "bad",
    [
        {"files": None},
        {"name": None},
        {"files": [{}]},
        {"license": None},
        {"files": [{"path": "a", "url": "u", "sha256": "s", "role": "r", "bytes": 1, "resolution": "big"}]},
    ],
)
def test_a_malformed_manifest_is_skipped(make_hub, tmp_path, bad):
    hub = make_hub()
    folder = Path(hub.get(MATERIAL)["assets"][0]["directory"])
    broken = folder.parents[1] / "broken" / "r1"
    broken.mkdir(parents=True)
    manifest = json.loads((folder / "asset.json").read_text("utf-8"))
    manifest |= {"id": "polyhaven:broken", "revision": "r1", **bad}
    (broken / "asset.json").write_text(json.dumps(manifest), "utf-8")
    out = hub.reindex()
    assert out["assets"] == 1
    assert "broken" in out["warnings"][0]
    assert len(make_hub(essentials=tmp_path / "new").list()["assets"]) == 1


def test_list_shows_what_other_users_changed(make_hub, tmp_path):
    ours, theirs = make_hub(), make_hub(essentials=tmp_path / "theirs")
    ours.get(MATERIAL)
    assert len(theirs.list()["assets"]) == 1
    ours.get(OTHER)
    assert len(theirs.list()["assets"]) == 2
    ours.gc(id=MATERIAL, apply=True)
    assert [a["id"] for a in theirs.list()["assets"]] == [OTHER]


@pytest.mark.skipif(os.name != "posix", reason="Unix groups")
def test_new_files_get_the_librarys_group(make_hub, tmp_path):
    group = next((g for g in os.getgroups() if g != os.getegid()), None)
    if group is None:
        pytest.skip("this user is in only one group")
    root = tmp_path / "shared"
    root.mkdir()
    os.chown(root, -1, group)
    root.chmod(0o775)
    make_hub(assets=root).get([MATERIAL, OTHER])
    for path in root.rglob("*"):
        assert path.stat().st_gid == group, path
        assert path.stat().st_mode & 0o060 == 0o060, path


@pytest.mark.skipif(os.name != "posix", reason="Unix groups")
def test_access_is_not_given_to_a_different_group(hub, monkeypatch):
    def refuse(*args):
        raise PermissionError

    def other_group(handle):
        info = path.stat()
        return os.stat_result((*info[:5], info.st_gid + 1, *info[6:]))

    store = hub._library()[0]
    store.root.chmod(0o775)
    path = store.root / "file"
    path.write_text("x", "utf-8")
    path.chmod(0o600)
    monkeypatch.setattr(os, "fstat", other_group)
    monkeypatch.setattr(os, "fchown", refuse)
    store.share(path)
    assert path.stat().st_mode & 0o777 == 0o600


def test_assets_in_use_are_listed_in_one_step(hub, monkeypatch):
    store = hub._library()[0]
    seen = []
    real = Path.write_text

    def write(path, *args, **kwargs):
        out = real(path, *args, **kwargs)
        seen.append(store.in_use())  # another process looks before the list is ready
        return out

    monkeypatch.setattr(Path, "write_text", write)
    with store.using([MATERIAL]):
        assert store.in_use() == {MATERIAL}
    assert seen == [set()]
    assert not list((store.root / ".asset3d-hub" / "in-use").iterdir())


# Settings, maps and imports


def test_moving_essentials_back_keeps_the_current_settings(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    with Hub() as hub:
        hub.config_set("assets", str(old))
        hub.config_set("essentials", str(tmp_path / "fast"))
    with Hub() as hub:
        hub.config_set("assets", str(new))
        hub.config_set("app_name", "MyApp")
        out = hub.config_set("essentials", "")
    assert str(old) in out["warnings"][0]
    with Hub() as hub:
        values = {k: v["value"] for k, v in hub.config()["settings"].items()}
    assert values["assets"] == str(new)
    assert values["app_name"] == "MyApp"
    assert values["essentials"] == str(tmp_path / "default" / "essentials")


def test_missing_maps_are_reported(hub):
    out = hub.get(MATERIAL, maps=["roughness", "Emission", "opacity"])
    assert "emission, opacity" in out["warnings"][0]
    assert not hub.get(MATERIAL, maps=["all"])["warnings"]
    with pytest.raises(UsageError, match="only applies to materials"):
        hub.get("polyhaven:venice_sunset", maps=["normal"])


def test_import_mistakes_are_found_before_downloading(make_hub, web, project, fake_engine, tmp_path):
    with pytest.raises(HubError, match="Blender was not found"):
        make_hub(blender=str(tmp_path / "nothing")).import_assets(MATERIAL, project / "s.blend")
    fake_engine(lambda assets: None)
    with pytest.raises(UsageError, match="no such object"):
        make_hub().import_assets(MATERIAL, project / "s.blend", object="Missing")
    assert not web.downloads()


@pytest.mark.skipif(os.name != "posix", reason="needs symbolic links")
def test_a_linked_scene_is_refused(hub, web, project, fake_engine):
    fake_engine(lambda assets: None)
    (project / "real.blend").write_bytes(b"x")
    (project / "s.blend").symlink_to(project / "real.blend")
    with pytest.raises(UsageError, match=r"real\.blend"):
        hub.import_assets(MATERIAL, project / "s.blend")
    assert not web.downloads()


# Waiting, partial failures and odd catalogues


def test_ctrl_c_works_while_waiting_for_another_command(make_hub):
    messages = []
    hub, other = make_hub(progress=messages.append), make_hub()
    entry = hub._entry(MATERIAL, [])
    http = hub._http["polyhaven"]
    with other._library()[0].lock(MATERIAL):
        threading.Timer(0.2, http.cancel).start()
        started = time.monotonic()
        with pytest.raises(SourceError, match="Interrupted"):
            hub._fetch(entry, hub_module.Request(), [])
        assert time.monotonic() - started < 5
    assert "Waiting" in messages[0]
    http.resume()
    assert hub.get(MATERIAL)["assets"]


def test_a_missing_source_does_not_block_sync(hub, project):
    hub.get([OTHER, MATERIAL], project=project)
    path = project / "asset3d-hub.lock.json"
    lock = json.loads(path.read_text("utf-8"))
    lock["assets"].insert(0, {**lock["assets"][0], "id": "plugin:thing"})
    path.write_text(json.dumps(lock), "utf-8")
    lose_library(hub)
    with pytest.raises(UsageError, match="'plugin' isn't installed") as caught:
        hub.sync(project, drop_replaced=True)
    assert {f["id"] for f in caught.value.details["restored"]} == {MATERIAL, OTHER}
    assert json.loads(path.read_text("utf-8")) == lock


def test_sync_downloads_in_parallel(hub, web, project, monkeypatch):
    model = "polyhaven:ArmChair_01"
    hub.get([model, OTHER], project=project)
    lose_library(hub)
    running, most, guard = 0, 0, threading.Lock()
    real = type(web).__call__

    def slow(self, request):
        nonlocal running, most
        if request.url.host != "dl.polyhaven.org":
            return real(self, request)
        with guard:
            running += 1
            most = max(most, running)
        time.sleep(0.1)
        with guard:
            running -= 1
        return real(self, request)

    monkeypatch.setattr(type(web), "__call__", slow)
    assert {r["id"] for r in hub.sync(project)["restored"]} == {model, OTHER}
    assert 1 < most <= 4


def test_versions_do_not_mix_when_the_source_hides_them(hub, web):
    web.hide_suffix = True
    old = hub.get("ambientcg:Rock064")["assets"][0]
    Path(old["files"][0]["absolute_path"]).unlink()
    same = hub.get("ambientcg:Rock064")["assets"][0]
    assert (same["revision"], same["files"]) == (old["revision"], old["files"])
    Path(old["files"][0]["absolute_path"]).unlink()
    web.version = {"Rock064": "v2"}
    new = hub.get("ambientcg:Rock064")["assets"][0]
    assert new["revision"] != old["revision"]
    assert len(new["files"]) == len(old["files"])


def test_one_broken_catalogue_item_is_left_out(make_hub, monkeypatch, tmp_path):
    real = conftest.recorded
    broken = {}

    def recorded(name):
        data = real(name)
        if name == "polyhaven_textures":
            for item in list(data.values())[: broken["count"]]:
                del item["files_hash"]
        if name == "ambientcg_assets":
            data["assets"][0]["downloads"][0]["attributes"] = None
        return data

    monkeypatch.setattr(conftest, "recorded", recorded)
    broken["count"] = 1
    out = make_hub().search("", limit=1000)
    assert not out["warnings"]
    assert {r["id"].partition(":")[0] for r in out["results"]} == {"polyhaven", "ambientcg"}
    broken["count"] = 3
    with pytest.raises(SourceError, match="changed its catalogue format"):
        make_hub(essentials=tmp_path / "new").search("", source="polyhaven")


def test_a_catalogue_from_the_future_is_fetched_again(hub, make_hub, web):
    hub.search("rock")
    for file in (hub.settings.essentials / "cache").glob("*/catalog.json"):
        data = json.loads(file.read_text("utf-8"))
        file.write_text(json.dumps({**data, "fetched_at": time.time() + 10**8}), "utf-8")
    count = len(web.requests)
    make_hub().search("rock")
    assert len(web.requests) == 2 * count


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs folder permissions")
def test_folders_that_cannot_be_written_are_found_first(hub, web, project, tmp_path, fake_engine):
    fake_engine(lambda assets: None)
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o555)
    try:
        with pytest.raises(UsageError, match="not writable"):
            hub.import_assets(MATERIAL, locked / "s.blend", project=project)
        with pytest.raises(UsageError, match="not writable"):
            hub.get(MATERIAL, project=locked)
    finally:
        locked.chmod(0o755)
    assert not web.requests


@pytest.mark.parametrize(
    ("path", "ok"),
    [
        ("textures/a_1k.jpg", True),
        ("console/com10.jpg", True),
        (".. /a", False),
        ("a/... /b", False),
        ("CON.jpg", False),
        ("a/nul", False),
        ("a.", False),
        ("a\nb", False),
        ("a//b", False),
        ("/a", False),
        ("", False),
    ],
)
def test_paths_must_be_safe_on_windows_too(path, ok):
    assert is_safe_path(path) is ok


def test_folders_may_disappear_while_the_library_is_read(hub, tmp_path, monkeypatch):
    hub.get([MATERIAL, OTHER])
    store = hub._library()[0]
    (store.root / ".asset3d-hub" / "tmp" / "busy").mkdir(parents=True, exist_ok=True)
    gone = store.root / "ambientcg" / "material"
    real = os.scandir

    def scandir(path="."):
        assert ".asset3d-hub" not in str(path)
        if Path(path) == gone and gone.exists():
            gone.rename(tmp_path / "gone")
        return real(path)

    with monkeypatch.context() as patch:
        patch.setattr("asset3d_hub.storage.os.scandir", scandir)
        assert [m["id"] for _, m in store.scan()] == [MATERIAL]


def test_two_cleanups_at_once(hub, make_hub, monkeypatch):
    hub.get([MATERIAL, OTHER])
    other = make_hub()
    store = hub._library()[0]
    real = store.in_use
    calls = []

    def in_use():
        calls.append(1)
        if len(calls) == 2:  # the plan is made, and the first deletion is about to start
            folder = next(d for d, m in other._library()[0].scan() if m["id"] == OTHER)
            other._library()[0].remove(folder)
        return real()

    monkeypatch.setattr(store, "in_use", in_use)
    assert [i["id"] for i in hub.gc(apply=True)["delete"]] == [MATERIAL]
    assert hub.list()["assets"] == []
