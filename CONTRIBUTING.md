# Contributing

```bash
uv sync
uv run pytest
uv run ruff check . && uv run ruff format .
```

Tests are offline and use temporary folders. They replay API answers from `tests/recorded`. The Blender tests run
only if `blender` is on `PATH`.

## Where things are

| File | Job |
|---|---|
| `hub.py` | Every command, as a method that returns JSON-ready data |
| `cli.py` | Arguments and text output, nothing else |
| `providers/` | One file per source |
| `engines/` | `blender.py` starts Blender; `blender_adapter.py` runs inside it and may use only Blender's own Python |
| `catalog.py`, `storage.py`, `index.py`, `lockfile.py`, `credits.py`, `http.py`, `config.py` | What the names say |

## Adding a source or engine

Implement the protocol in `providers/base.py` or `engines/base.py` and register the class in your own package:

```toml
[project.entry-points."asset3d_hub.providers"]
mysource = "my_package:MySource"
```

For a source, use the name in the class's `name` attribute as the entry point's name too. It is the prefix of the
source's asset ids.

## Releasing

Set the version in `src/asset3d_hub/__init__.py` and the date in `CHANGELOG.md`, commit, and wait for CI. Then
`git tag v0.1.0 && git push origin v0.1.0`. `release.yml` tests, builds and publishes to PyPI. A version can't be
uploaded twice, even after deleting it.

## Rules

- Keep it small. Prefer fewer options and fewer dependencies (permissive licences only).
- Never delete or overwrite a user's files without being asked.
- Treat everything that is downloaded, and every lockfile, as untrusted.
- Changes to [file formats](docs/formats.md) must stay readable by older versions, or raise the version number.
- Record design choices in [docs/decisions.md](docs/decisions.md).
- Never send personal details to a source.
