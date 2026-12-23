import json

import httpx
import pytest

from asset3d_hub import Hub, cli


@pytest.fixture
def run(monkeypatch, capsys, web, tmp_path):
    (tmp_path / "assets").mkdir(exist_ok=True)

    def offline_hub(**kwargs):
        return Hub(transport=httpx.MockTransport(web), **kwargs)

    monkeypatch.setattr(cli, "Hub", offline_hub)

    def call(*argv):
        code = cli.main(
            [*argv, "--assets", str(tmp_path / "assets"), "--essentials", str(tmp_path / "essentials")]
        )
        return code, *capsys.readouterr()

    return call


def test_every_command_speaks_json(run, project):
    commands = [
        ["search", "mossy", "rock"],
        ["get", "polyhaven:venice_sunset", "--project", str(project)],
        ["list"],
        ["sync", "--project", str(project)],
        ["credits", "--project", str(project)],
        ["gc"],
        ["reindex"],
        ["config"],
        ["config", "get", "assets"],
        ["config", "set", "app_name", "MyApp"],
        ["providers"],
    ]
    for command in commands:
        code, out, err = run(*command, "--json")
        assert (code, err) == (0, ""), command
        data = json.loads(out)
        assert data["ok"] is True
        assert "warnings" in data
        code, out, _ = run(*command)
        assert code == 0
        assert out


@pytest.mark.parametrize(
    ("argv", "code", "kind"),
    [
        (["search", "--type", "sound"], 2, "bad_usage"),
        (["frobnicate"], 2, "bad_usage"),
        (["get", "polyhaven:nope"], 3, "not_found"),
        (["get", "polyhaven:venice_sunset", "--res", "64k"], 2, "bad_usage"),
        (["sync"], 3, "not_found"),
        (["import", "polyhaven:venice_sunset", "--into", "scene.max"], 2, "bad_usage"),
    ],
)
def test_errors_have_exit_codes_and_json(run, monkeypatch, tmp_path, argv, code, kind):
    monkeypatch.chdir(tmp_path)
    got, out, err = run(*argv, "--json")
    assert (got, err) == (code, "")
    assert json.loads(out)["error"]["type"] == kind
    got, out, err = run(*argv)
    assert (got, out) == (code, "")
    assert err.startswith("error: ")


def test_failure_codes(run, web, tmp_path):
    web.down |= {"api.polyhaven.com", "ambientcg.com"}
    assert run("search", "rock")[0] == 4
    web.down.clear()
    (tmp_path / "assets").rmdir()
    assert run("list")[0] == 5
    (tmp_path / "assets").mkdir()
    web.queue["venice_sunset_2k.exr"] = [httpx.Response(200, content=b"x" * 1280) for _ in range(2)]
    assert run("get", "polyhaven:venice_sunset")[0] == 6
    scene = str(tmp_path / "s.blend")
    assert run("import", "polyhaven:venice_sunset", "--into", scene, "--blender", "/no/such/blender")[0] == 7


def test_gc_prints_the_plan_and_warning(run):
    run("get", "polyhaven:venice_sunset")
    code, out, err = run("gc")
    assert code == 0
    assert "would delete" in out
    assert "Nothing was deleted" in out
    assert "missing textures" in err


def test_common_options_work_before_and_after_the_command(run, tmp_path):
    code, out, _ = run("--json", "--app-name", "MyApp", "config")
    settings = json.loads(out)["settings"]
    assert code == 0
    assert settings["app_name"] == {"value": "MyApp", "origin": "argument"}
    assert settings["assets"]["value"] == str(tmp_path / "assets")
    code, out, _ = run("--json", "get", "polyhaven:nope")
    assert (code, json.loads(out)["ok"]) == (3, False)


@pytest.mark.parametrize("argv", [["config", "--js"], ["gc", "--appl"], ["gc", "--incl"]])
def test_shortened_options_are_refused(run, argv):
    assert run(*argv)[0] == 2
