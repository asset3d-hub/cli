import json
import time

import pytest

from asset3d_hub import SourceError, UsageError, __version__
from asset3d_hub.catalog import search
from asset3d_hub.models import CatalogEntry, License


def ids(out):
    return [r["id"] for r in out["results"]]


def test_finds_both_sources_and_ranks_full_matches_first(hub):
    out = hub.search("mossy rock")
    assert ids(out)[0] == "polyhaven:mossy_rock"
    assert "ambientcg:Rock064" in ids(out)
    first = out["results"][0]
    assert first["license"] == "CC0-1.0"
    assert first["source_credit"] == "Powered by Poly Haven"
    assert first["page_url"] == "https://polyhaven.com/a/mossy_rock"
    assert first["thumbnail_url"].startswith("https://")
    assert first["resolutions"][:3] == ["1k", "2k", "4k"]
    other = next(r for r in out["results"] if r["id"] == "ambientcg:Rock064")
    assert "source_credit" not in other


def test_equal_matches_alternate_between_sources():
    def entry(asset_id, popularity):
        return CatalogEntry(asset_id, "material", "Wood", "", License("CC0-1.0", ""), popularity=popularity)

    many = [entry(f"big:w{n}", 1000 + n) for n in range(5)]
    few = [entry("small:a", 3), entry("small:b", 7)]
    found = [e.id for e in search("wood", many + few, None, 5)]
    assert found == ["big:w4", "small:b", "big:w3", "small:a", "big:w2"]


def test_filters(hub):
    assert ids(hub.search("apple", type="hdri")) == []
    assert ids(hub.search("apple", source="ambientcg")) == ["ambientcg:3DApple001"]
    assert len(hub.search("", limit=3)["results"]) == 3
    with pytest.raises(UsageError):
        hub.search("x", source="nope")


def test_units_are_metres_and_zero_is_unknown(hub):
    by_id = {r["id"]: r for r in hub.search("", limit=100)["results"]}
    assert by_id["polyhaven:aerial_asphalt_01"]["size_m"] == [30.0, 30.0]
    assert by_id["ambientcg:3DBread001"]["size_m"] == [0.11, 0.11, 0.07]
    assert by_id["ambientcg:3DApple001"]["size_m"] is None
    assert "ambientcg:Ground095C" not in by_id  # listed without downloads


def test_catalogue_is_reused_for_a_day(hub, make_hub, web):
    hub.search("rock")
    count = len(web.requests)
    make_hub().search("rock")
    assert len(web.requests) == count
    hub.search("rock", refresh=True)
    assert len(web.requests) == 2 * count


def test_old_catalogue_is_used_with_a_warning_when_refresh_fails(hub, make_hub, web, tmp_path):
    hub.search("rock")
    file = tmp_path / "essentials/cache/polyhaven/catalog.json"
    data = json.loads(file.read_text("utf-8"))
    data["fetched_at"] = time.time() - 3 * 86400
    file.write_text(json.dumps(data), "utf-8")
    web.down.add("api.polyhaven.com")
    out = make_hub().search("mossy")
    assert "polyhaven:mossy_rock" in ids(out)
    assert "3.0-day-old Poly Haven" in out["warnings"][0]


def test_one_dead_source_is_a_warning_and_two_are_an_error(hub, make_hub, web):
    web.down.add("api.polyhaven.com")
    out = hub.search("rock")
    assert ids(out) == ["ambientcg:Rock064"]
    assert out["warnings"]
    web.down.add("ambientcg.com")
    with pytest.raises(SourceError):
        make_hub().search("rock", refresh=True, source="polyhaven")


def test_user_agent(make_hub, web):
    make_hub(app_name="MyApp/2.0").search("rock")
    assert {r.headers["user-agent"] for r in web.requests} == {f"asset3d-hub/{__version__} MyApp/2.0"}
    with pytest.raises(UsageError):
        make_hub(app_name="bad\r\nX-Header: 1")
