"""An offline copy of both sources: recorded API answers, plus made-up file contents."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from asset3d_hub import Hub
from asset3d_hub import http as http_module

RECORDED = Path(__file__).parent / "recorded"
SUFFIXES = {"Facade021A": "2Cvx59s7", "Rock064": "Rk64abcd", "DayEnvironmentHDRI001": "M8nXAhWO"}
SUFFIXES |= {"3DApple001": "osEYNxn5", "3DBread001": "Brd00001"}
MAPS = ("Color", "Roughness", "Metalness", "NormalGL", "NormalDX", "Displacement", "AmbientOcclusion")


def recorded(name: str) -> dict:
    return json.loads((RECORDED / f"{name}.json").read_text("utf-8"))


class FakeWeb:
    """Serves both sources. Tests change its attributes to simulate updates and failures."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.version = {}  # asset name -> text mixed into its contents and revision
        self.down: set[str] = set()  # hosts that fail
        self.hide_suffix = False
        self.zip_override: dict[str, bytes] = {}
        self.queue: dict[str, list[httpx.Response]] = {}  # url substring -> answers to give first

    def content(self, url: str, name: str) -> bytes:
        seed = f"{url}{self.version.get(name, '')}".encode()
        return hashlib.sha256(seed).digest() * 40

    def zip(self, file: str) -> bytes:
        if file in self.zip_override:
            return self.zip_override[file]
        stem = file.removesuffix(".zip")
        name, variant = stem.split("_")
        members = [f"{stem}.usdc", f"{stem}.blend", f"{name}.png"]
        if "JPG" in variant or "PNG" in variant:
            extension = variant.rpartition("-")[2].lower()
            members += [f"{stem}_{m}.{extension}" for m in MAPS]
        else:
            members += [f"{stem}_HDR.exr", f"{stem}_TONEMAPPED.jpg"]
        return make_zip({m: self.content(m, name) for m in members})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        for key, answers in self.queue.items():
            if key in url and answers:
                return answers.pop(0)
        if request.url.host in self.down:
            raise httpx.ConnectError("no route to host")
        match request.url.host:
            case "api.polyhaven.com":
                return self._polyhaven(request)
            case "dl.polyhaven.org":
                name = next((n for n in self.version if n in url), "")
                return ranged(request, self.content(url, name))
            case "ambientcg.com":
                return self._ambientcg(request)
            case "acg-download.example":
                return ranged(request, self.zip(url.rpartition("/")[2]))
        return httpx.Response(404)

    def _polyhaven(self, request: httpx.Request) -> httpx.Response:
        kind, _, name = request.url.path.strip("/").partition("/")
        if kind == "assets":
            return httpx.Response(200, json=recorded(f"polyhaven_{request.url.params['t']}"))
        if kind == "info":
            for group in ("hdris", "textures", "models"):
                if item := recorded(f"polyhaven_{group}").get(name):
                    if name in self.version:
                        item["files_hash"] = hashlib.sha1(self.version[name].encode()).hexdigest()
                    return httpx.Response(200, json=item)
        if kind == "files" and (RECORDED / f"polyhaven_files_{name}.json").exists():
            files = recorded(f"polyhaven_files_{name}")
            self._rewrite(files, name)
            return httpx.Response(200, json=files)
        return httpx.Response(404, text="No asset")

    def _rewrite(self, node: dict, name: str) -> None:
        """Give each recorded file the size and MD5 of the made-up contents."""
        if "url" in node:
            data = self.content(node["url"], name)
            node["size"], node["md5"] = len(data), hashlib.md5(data).hexdigest()
        for value in node.values():
            if isinstance(value, dict):
                self._rewrite(value, name)

    def _ambientcg(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/get":
            file = parse_qs(urlsplit(str(request.url)).query)["file"][0]
            name = file.split("_")[0]
            folder = name if self.hide_suffix else f"{name}_{self.version.get(name, SUFFIXES[name])}"
            return httpx.Response(302, headers={"location": f"https://acg-download.example/{folder}/{file}"})
        page = recorded("ambientcg_assets")
        if wanted := request.url.params.get("id"):
            page["assets"] = [a for a in page["assets"] if a["id"] == wanted]
        for asset in page["assets"]:
            for item in asset["downloads"]:
                item["size"] = len(self.zip(item["url"].rpartition("=")[2]))
        return httpx.Response(200, json=page)

    def downloads(self) -> list[str]:
        hosts = ("dl.polyhaven.org", "acg-download.example")
        return [str(r.url) for r in self.requests if r.url.host in hosts]


def make_zip(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in members.items():
            archive.writestr(zipfile.ZipInfo(name), data)
    return buffer.getvalue()


def ranged(request: httpx.Request, data: bytes) -> httpx.Response:
    header = request.headers.get("range")
    if not header:
        return httpx.Response(200, content=data)
    start = int(header.removeprefix("bytes=").rstrip("-"))
    if start >= len(data):
        return httpx.Response(416)
    headers = {"content-range": f"bytes {start}-{len(data) - 1}/{len(data)}"}
    return httpx.Response(206, content=data[start:], headers=headers)


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point every default at a temporary folder, so no test can touch a real library."""
    for key in ("ESSENTIALS", "ASSETS", "BLENDER", "APP_NAME"):
        monkeypatch.delenv(f"ASSET3D_HUB_{key}", raising=False)
    base = tmp_path / "default"
    monkeypatch.setattr("asset3d_hub.config._default_base", lambda: base)
    monkeypatch.setattr(http_module.Http.__init__, "__defaults__", (None, None, lambda seconds: None))


@pytest.fixture
def web() -> FakeWeb:
    return FakeWeb()


@pytest.fixture
def make_hub(tmp_path: Path, web: FakeWeb):
    hubs = []
    assets = tmp_path / "assets"
    assets.mkdir()

    def make(**kwargs) -> Hub:
        options = {"essentials": tmp_path / "essentials", "assets": assets, **kwargs}
        hubs.append(Hub(transport=httpx.MockTransport(web), **options))
        return hubs[-1]

    yield make
    for hub in hubs:
        hub.close()


@pytest.fixture
def hub(make_hub) -> Hub:
    return make_hub()


@pytest.fixture
def project(tmp_path: Path) -> Path:
    folder = tmp_path / "project"
    folder.mkdir()
    return folder
