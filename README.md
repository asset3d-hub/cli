# asset3d-hub

Search [Poly Haven](https://polyhaven.com) and [ambientCG](https://ambientcg.com) together, download the assets you
pick into one shared library, and use them in rendered Blender scenes, all from the terminal.

Made for people, for coding agents such as Claude Code and Codex, and for programs that build scenes. There is no
GUI, no API key and no manual file handling. It never calls an LLM.

- **One search** over thousands of free HDRIs, materials and models.
- **One library** for all your projects. Nothing is downloaded twice or copied into projects.
- **Ready-made scenes:** materials, lighting and models are set up in Blender for you.
- **Reproducible:** a lockfile with checksums restores exactly the same files on another machine.
- **Credits** are written for you.

## Quickstart (60 seconds)

You need Python 3.11 or newer, and [Blender](https://www.blender.org) 5.0 or newer for `import`.

```bash
uv tool install asset3d-hub        # or: pipx install asset3d-hub

asset3d-hub search "wooden chair" --type model
asset3d-hub import polyhaven:venice_sunset ambientcg:PavingStones036 polyhaven:WoodenChair_01 --into scene.blend
```

`scene.blend` now has the lighting, the material and the chair. [docs/agents.md](https://github.com/asset3d-hub/cli/blob/main/docs/agents.md) has a short script
that adds a ground and a camera and renders it.

**Using a coding agent?** Point it at [docs/agents.md](https://github.com/asset3d-hub/cli/blob/main/docs/agents.md), for example from your `CLAUDE.md` or
`AGENTS.md`.

## Commands

| Command | What it does |
|---|---|
| `search "mossy rock" [--type hdri\|material\|model] [--source NAME] [--limit N] [--refresh]` | Search both sources |
| `get ID... [--res 2k] [--format F] [--maps ROLE,...] [--project DIR]` | Download into the library |
| `import ID... --into scene.blend [--res 2k] [--object NAME] [--project DIR]` | Download and add to a Blender scene |
| `list` | Show the library |
| `sync [--project DIR] [--drop-replaced]` | Restore missing files from a project's lockfile |
| `credits [--project DIR]` | Write `CREDITS.md` |
| `gc [--unused-for 30d] [--id ID] [--partial] [--include-used] [--apply]` | Show what could be deleted; delete with `--apply` |
| `reindex` | Rebuild the index from the files on disk |
| `config [get\|set KEY VALUE]` | Show or change settings |
| `providers` | Show the sources |

Every command takes `--json`. Exit codes are listed in `asset3d-hub --help`.

## Where things go

| Setting | Holds | Default on Linux |
|---|---|---|
| `essentials` | config, index and caches; keep it on a fast local disk | `~/.local/share/asset3d-hub/essentials` |
| `assets` | everything you download; can be on another disk | `~/.local/share/asset3d-hub/assets` |

```bash
asset3d-hub config set assets /big/disk/assets3d
```

The folder has to exist. To share it, make it writable for a Unix group that everyone is in. If its disk isn't mounted, commands stop instead of
starting an empty library. Settings also come from options (`--assets`) and environment variables
(`ASSET3D_HUB_ASSETS`). The others are `blender` (the program to run) and `app_name`.

## From Python

```python
from asset3d_hub import Hub, HubError

with Hub(app_name="MyApp/1.0", assets="/srv/tenant-1/assets", essentials="/srv/tenant-1/essentials") as hub:
    found = hub.search("mossy rock", type="material")["results"]
    hub.get(found[0]["id"], res="1k", project="my_project")
    hub.import_assets([r["id"] for r in found[:2]], into="my_project/scene.blend")
    hub.sync("my_project")
    hub.credits("my_project")
```

Methods return the same data as `--json` and raise `HubError` subclasses. A `Hub` holds no global state, so one process
can use several, each with its own paths. Folders you name yourself must exist, except `essentials`.

## Building a product with it?

- **You must visibly show "Powered by Poly Haven"** wherever your product shows content from the live Poly Haven API,
  such as search results. JSON output has the text in `source_credit` for each asset it applies to. Don't imply that
  Poly Haven endorses you. See their [API terms](https://github.com/Poly-Haven/Public-API/blob/master/ToS.md).
- **Set `app_name`** so that sources can see which product is calling.
- ambientCG publishes no terms for its API. Consider asking them before you ship.
- The assets from both sources are CC0: free to use, change and sell, with no credit required.

## More

[File formats](https://github.com/asset3d-hub/cli/blob/main/docs/formats.md) · [Decisions](https://github.com/asset3d-hub/cli/blob/main/docs/decisions.md) · [Contributing](https://github.com/asset3d-hub/cli/blob/main/CONTRIBUTING.md) ·
[Changelog](https://github.com/asset3d-hub/cli/blob/main/CHANGELOG.md)

MIT licence. Not affiliated with Poly Haven, ambientCG or the Blender Foundation.
