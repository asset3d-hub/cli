# Changelog

This project follows [Semantic Versioning](https://semver.org).

## 0.1.1 (2026-12-23)

- `sync` downloads up to 4 files per source at once, and restores the rest if a plugin's source isn't installed.
- `import --object` refuses an object that is linked from another file. It used to report success without effect.
- Ctrl-C works while waiting for another command that is downloading the same asset, and the wait is announced.
- `--json` and the other common options also work before the command.
- Shortened options, such as `--js` for `--json`, are no longer accepted.
- One broken item no longer makes a source's whole catalogue unusable, and a wrong clock can't stop its refresh.
- Versions of an ambientCG asset can't mix in one folder if its download links stop showing the version.
- Commands no longer fail if another one removes a folder while they look through the library.
- Folders that can't be written are reported before anything is downloaded.
- `~` works in every way of setting the Blender path.
- File names that Windows can't use safely are refused.
- The package includes its type hints, and requires httpx older than 1.0.

## 0.1.0 (2026-12-23)

First version.

- Search Poly Haven and ambientCG together, from a local copy of their catalogues.
- Download HDRIs, materials and models into one shared library, with resume, retries and checksums.
- Add assets to Blender 5 scenes without opening Blender's window.
- Project lockfile, `sync`, generated credits, and a cleanup command that only deletes with `--apply`.
- JSON output and fixed exit codes for every command, and a Python library.
- Sources and engines are plugins.
- Tested with Blender 5.3.1 on Linux.
