import shutil

import pytest

from asset3d_hub import AssetsUnavailableError, Hub, UsageError
from asset3d_hub.config import default_assets, default_essentials


def test_missing_assets_folder_is_never_created(make_hub, tmp_path):
    missing = tmp_path / "disk" / "assets"
    hub = make_hub(assets=missing)
    for action in (hub.list, hub.reindex, hub.gc, lambda: hub.get("polyhaven:venice_sunset")):
        with pytest.raises(AssetsUnavailableError):
            action()
    assert not missing.parent.exists()
    assert hub.search("rock")["results"]  # search doesn't need the disk


def test_empty_mount_point_is_not_an_empty_library(hub, make_hub):
    hub.get("polyhaven:venice_sunset")
    root = hub.settings.assets
    moved = root.with_name("elsewhere")
    root.rename(moved)
    root.mkdir()
    for action in ("list", "reindex", "gc"):
        with pytest.raises(AssetsUnavailableError):
            getattr(make_hub(), action)()
    assert list(root.iterdir()) == []
    root.rmdir()
    moved.rename(root)
    assert len(make_hub().list()["assets"]) == 1


def test_defaults_are_created_and_split(make_hub):
    hub = make_hub(essentials=None, assets=None)
    hub.get("polyhaven:venice_sunset")
    assert (default_essentials() / "index.sqlite3").exists()
    assert (default_essentials() / "cache/polyhaven/catalog.json").exists()
    assert not list(default_essentials().rglob("*.exr"))
    assert [p.suffix for p in default_assets().rglob("*") if p.is_file() and p.suffix == ".exr"] == [".exr"]


def test_setting_order(tmp_path, monkeypatch):
    a, b, c = (tmp_path / n for n in "abc")
    for folder in (a, b, c):
        folder.mkdir()
    with Hub() as hub:
        assert hub.config()["settings"]["assets"]["origin"] == "default"
        hub.config_set("assets", str(a))
        assert hub.settings.assets == a
    with Hub() as hub:
        assert hub.config()["settings"]["assets"] == {"value": str(a), "origin": "config"}
    monkeypatch.setenv("ASSET3D_HUB_ASSETS", str(b))
    with Hub() as hub:
        assert hub.config()["settings"]["assets"] == {"value": str(b), "origin": "environment"}
        assert hub.config_set("assets", str(c))["warnings"]
    with Hub(assets=c) as hub:
        assert hub.config()["settings"]["assets"] == {"value": str(c), "origin": "argument"}
        hub.config_set("assets", "")
    monkeypatch.delenv("ASSET3D_HUB_ASSETS")
    with Hub() as hub:
        assert hub.settings.assets == default_assets()


def test_moving_essentials_keeps_the_other_settings(tmp_path):
    assets, new = tmp_path / "a", tmp_path / "new"
    assets.mkdir()
    with Hub() as hub:
        hub.config_set("assets", str(assets))
        hub.config_set("essentials", str(new))
    with Hub() as hub:
        assert (hub.settings.essentials, hub.settings.assets) == (new, assets)
        hub.config_set("app_name", "MyApp")
    assert (new / "config.json").exists()
    with Hub() as hub:
        assert hub.settings.app_name == "MyApp"
        hub.config_set("essentials", "")
        assert hub.settings.essentials == default_essentials()


def test_bad_settings(tmp_path):
    with Hub() as hub:
        with pytest.raises(UsageError):
            hub.config_set("colour", "red")
        with pytest.raises(AssetsUnavailableError):
            hub.config_set("assets", str(tmp_path / "missing"))


def test_two_hubs_do_not_share_anything(make_hub, tmp_path):
    other = tmp_path / "tenant"
    other.mkdir()
    first = make_hub()
    second = make_hub(essentials=tmp_path / "e2", assets=other)
    first.get("polyhaven:venice_sunset")
    assert second.list()["assets"] == []
    shutil.rmtree(other)
    assert len(first.list()["assets"]) == 1
