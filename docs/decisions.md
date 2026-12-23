# Decisions

Choices made while building v0.1 that the design left open. Newest last.

| # | Decision | Why |
|---|---|---|
| 1 | `essentials` is one folder, `<user data>/asset3d-hub/essentials`, holding `config.json`, `index.sqlite3`, `cache/` and `locks/`. `assets` defaults to its sibling | One path to move, and one to back up |
| 2 | The config is JSON | Python can read TOML but not write it |
| 3 | `config set essentials DIR` stores the new path in the config at the default location, and copies the other settings along | Something has to say where the folder went |
| 4 | `<assets>/.asset3d-hub/` holds locks and unfinished downloads. If the index knows assets but this folder is gone, commands exit with code 5 | An unmounted disk often leaves an empty mount point behind |
| 5 | Unfinished downloads have a fixed folder per asset | A later run, not just a retry, can resume them |
| 6 | The manifest has an optional `archives` field listing each zip's members | Otherwise, asking for a map that a zip doesn't have would download it every time |
| 7 | Lockfile entries from zips include `archive_member` | `sync` needs it |
| 8 | `get` asks Poly Haven's `/info/<id>` for the revision when it fetches a file list, and caches the list per revision | The catalogue can be a day old, and a revision's files must match its name |
| 9 | If a download doesn't match the size or MD5 that was listed, the listing is fetched again, once | The usual cause is an asset updated since the listing was cached |
| 10 | If ambientCG can't be reached, `get` uses a local copy when it has one, with a warning | Rendering shouldn't depend on the network |
| 11 | A missing default resolution falls back to the closest one with a warning; a resolution you asked for never does | Defaults should work, and requests should be exact |
| 12 | `--maps` replaces the default list. `default` and `all` can be used in it, and `normal_dx` names the DirectX map | You can ask for just one map |
| 13 | `get --json` returns the whole manifest, plus `selected` for what the request matched | A folder can hold several resolutions, and callers want one path per role |
| 14 | Poly Haven resolutions in search results are worked out from the largest size | The catalogue doesn't list them. `get` uses the real list |
| 15 | ambientCG assets are credited to "ambientCG" | Its API names no authors |
| 16 | `CREDITS.md` has a generated section between markers; everything else is kept | The project may already have one |
| 17 | New scenes start empty, without the default cube, light and camera | They would have to be deleted anyway |
| 18 | Poly Haven EXR colour maps are treated as sRGB | Checked: their values equal the JPG's. Blender assumes linear, so the adapter sets it |
| 19 | The glTF importer's image packing is turned off, and texture paths are absolute | Scenes refer to the library. Packed images would be copies |
| 20 | Importing the same material or HDRI files again reuses the existing one; models are added again | Two chairs are normal, two copies of one material are clutter |
| 21 | The backup is `scene.blend.bak`, and holds the version before the last import | Backups don't pile up |
| 22 | `gc --partial` handles only unfinished downloads and can't be combined with asset options | One plan, one meaning |
| 23 | `gc` remembers what a project used even if its folder is gone | The folder may be on another disk. `--include-used` overrides it |
| 24 | `sync` downloads a file again if it is damaged, but stops if the library's intact copy differs from the lockfile | A lockfile from someone else must not change files that other projects use |
| 25 | `sync` accepts only URLs that belong to the asset, and symlinked project files are refused | Lockfiles come with projects from other people |
| 26 | The download limit of 4 per source applies to each process | Coordinating between processes isn't worth it yet |
| 27 | Equally good search matches alternate between sources, each in its own order of popularity | ambientCG has dozens of assets named "Wood"; otherwise they fill the first page |
| 28 | Blender is started without any active Python virtual environment | A Blender built against the system's Python adopts it and loses numpy, which breaks glTF import |
| 29 | Running commands list the assets they work with in `<assets>/.asset3d-hub/in-use/`, each list under a lock | `gc` must not delete an asset between its download and the moment the lockfile lists it. The lock ends with the process, so a crash can't block `gc` |
| 30 | `config set essentials` also carries over the index | It is the only record of which projects use which assets, and `gc` relies on it |
| 31 | `reindex` moves a damaged index aside and warns, and no other command does so | Replacing it loses the record of projects, so that shouldn't happen unnoticed |
| 32 | Poly Haven materials with several colour versions and no `Diffuse` use the first version, with a warning | 6 of 877 materials are like this, and would otherwise import without any colour |
| 33 | `sync` restores what it can before it fails, and only `--drop-replaced` removes versions the source no longer has | One replaced asset must not block the others, and losing a version should be a choice |
| 34 | What an import replaces in a scene (the world, an object's materials) gets a fake user | Blender doesn't save what nothing uses, so it would be lost |
| 35 | `import` refuses a scene that is a symbolic link, and names the real file | Blender would replace the link with a new file, and following it could change a file outside the project |
| 36 | Moving `essentials` takes the current settings along, replacing any in the target, with a warning | Moving back would otherwise bring back old settings |
| 37 | New folders in `assets` get the group of the `assets` folder | Otherwise sharing works only if the folder has the setgid bit |
| 38 | Options can't be shortened | A new option could otherwise change what an existing script does |
| 39 | A catalogue leaves out broken items, unless more than one in ten is broken | One bad item shouldn't disable a source, but a changed format should be reported |
| 40 | `import --object` refuses linked objects | Blender changes them in memory but doesn't save that |
