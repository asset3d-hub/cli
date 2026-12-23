# File formats, version 1

The files asset3d-hub writes. Examples come from live Poly Haven and ambientCG responses (2026-12-23).
Values in angle brackets are computed after download.

## 1. Storage

Two areas, each with a configurable path:

| Area | Holds | Default |
|---|---|---|
| `essentials` | config, SQLite index, cached catalogues, project locks | platform dirs (XDG on Linux), local disk |
| `assets` | every downloaded asset | platform data dir; can be on another disk |

```
<assets>/polyhaven/material/aerial_asphalt_01/cdf3c8f091b3/
    asset.json                      manifest (section 2)
    files/
        textures/aerial_asphalt_01_diff_1k.jpg
        textures/aerial_asphalt_01_nor_gl_1k.exr
```

- The last folder is the **revision**: the first 12 characters of Poly Haven's `files_hash`, or the suffix of
  ambientCG's download folder (`2Cvx59s7` in `Facade021A_2Cvx59s7`). If the source
  updates an asset, it lands in a new folder, so existing scenes don't change.
- `.asset3d-hub/` at the top of `assets` holds locks, unfinished downloads and lists of assets that running
  commands are using.
- Resolutions and formats are added to the same revision folder as they are fetched.
- `files/` keeps the relative paths that `.gltf` and `.blend` files expect.
- The SQLite index can be rebuilt by scanning the `asset.json` files.
- If the assets disk is not mounted, commands fail with a clear error. They never treat assets as deleted.

## 2. Asset manifest: `asset.json`

```json
{
  "schema": "asset3d-hub/asset@1",
  "id": "polyhaven:aerial_asphalt_01",
  "revision": "cdf3c8f091b3",
  "type": "material",
  "name": "Aerial Asphalt 01",
  "tags": ["road", "flat", "cracked"],
  "source_url": "https://polyhaven.com/a/aerial_asphalt_01",
  "license": {
    "spdx": "CC0-1.0",
    "url": "https://polyhaven.com/license",
    "attribution_required": false,
    "attribution": "Aerial Asphalt 01 by Rob Tuytel, Poly Haven (CC0)"
  },
  "authors": [{"name": "Rob Tuytel", "role": "All"}],
  "size_m": [30.0, 30.0],
  "files": [
    {
      "path": "textures/aerial_asphalt_01_diff_1k.jpg",
      "url": "https://dl.polyhaven.org/file/ph-assets/Textures/jpg/1k/aerial_asphalt_01/aerial_asphalt_01_diff_1k.jpg",
      "bytes": 635143,
      "sha256": "<sha256>",
      "role": "base_color",
      "color_space": "srgb",
      "resolution": "1k",
      "format": "jpg"
    },
    {
      "path": "textures/aerial_asphalt_01_nor_gl_1k.exr",
      "url": "https://dl.polyhaven.org/file/ph-assets/Textures/exr/1k/aerial_asphalt_01/aerial_asphalt_01_nor_gl_1k.exr",
      "bytes": 1682254,
      "sha256": "<sha256>",
      "role": "normal",
      "normal_convention": "opengl",
      "color_space": "linear",
      "resolution": "1k",
      "format": "exr"
    }
  ]
}
```

A file taken from an ambientCG zip also records which member it was:

```json
{
  "path": "Facade021A_1K-JPG_Color.jpg",
  "url": "https://ambientcg.com/get?file=Facade021A_1K-JPG.zip",
  "archive_member": "Facade021A_1K-JPG_Color.jpg",
  "bytes": 977456,
  "sha256": "<sha256>",
  "role": "base_color",
  "color_space": "srgb",
  "resolution": "1k",
  "format": "jpg"
}
```

**Checksums:** every file gets a SHA-256 computed after download. Poly Haven also publishes an MD5, which is
checked during download. ambientCG publishes none, so its zip is checked by size and zip CRC.

**Archives (optional field):** for sources that ship zips, `archives` records what each zip contained, so that
asking for the same thing again needs no download:

```json
"archives": {
  "https://ambientcg.com/get?file=Facade021A_1K-JPG.zip": {
    "bytes": 5683438,
    "members": ["Facade021A_1K-JPG_Color.jpg", "Facade021A_1K-JPG_Roughness.jpg"]
  }
}
```

`files` lists only what is on disk. `asset3d-hub get --json` returns this plus an `absolute_path` for each file,
the asset's `directory`, and `selected`, which maps each role that the request matched to its absolute path.

**Types:** `hdri`, `material`, `model`.

**Roles**

| Role | Poly Haven key | ambientCG file suffix |
|---|---|---|
| `base_color` | `Diffuse` | `Color` |
| `roughness` | `Rough` | `Roughness` |
| `metallic` | `Metal` | `Metalness` |
| `normal` | `nor_gl`, `nor_dx` | `NormalGL`, `NormalDX` |
| `height` | `Displacement` | `Displacement` |
| `ambient_occlusion` | `AO` | `AmbientOcclusion` |
| `opacity`, `emission` | when present | `Opacity`, `Emission` |
| `packed_arm` | `arm` (AO, roughness, metallic in R, G, B) | none |
| `environment` | `hdri` | `HDR` |
| `scene` | the `.gltf` entry file of a model | the `.usdc` entry file of a model |
| `dependency` | anything the entry file needs | same |
| `other` | unrecognised maps; original name kept in `source_key` | same |

`base_color` and `emission` are sRGB; the other material maps are linear. Blender uses the OpenGL normal map;
`nor_dx` / `NormalDX` are for engines such as Unreal.

**Models use the source's own scene file, not separate map roles:** glTF from Poly Haven, USD from ambientCG.
Poly Haven models can have several materials with irregular map names (`cart_diff`, `01_rough`, `mask02`), so
rebuilding their materials ourselves would be unreliable. ambientCG models also record their quality level as
`"variant": "SQ"`.

**Units:** metres. Poly Haven reports millimetres and ambientCG centimetres, so each provider converts.
ambientCG uses 0 for unknown, which becomes `null`. The engine's importer handles axis changes.

## 3. Lockfile: `asset3d-hub.lock.json`

Lives in the project and is meant to be committed. `import` and `get --project` add to it.
`asset3d-hub sync` re-downloads any listed file that is missing, for example after a cleanup.

```json
{
  "schema": "asset3d-hub/lock@1",
  "assets": [
    {
      "id": "polyhaven:aerial_asphalt_01",
      "revision": "cdf3c8f091b3",
      "type": "material",
      "license": "CC0-1.0",
      "attribution": "Aerial Asphalt 01 by Rob Tuytel, Poly Haven (CC0)",
      "files": [
        {
          "path": "textures/aerial_asphalt_01_diff_1k.jpg",
          "url": "https://dl.polyhaven.org/file/ph-assets/Textures/jpg/1k/aerial_asphalt_01/aerial_asphalt_01_diff_1k.jpg",
          "bytes": 635143,
          "sha256": "<sha256>"
        }
      ]
    }
  ]
}
```

- Files from an ambientCG zip also have `archive_member`, as in the manifest.
- An asset can appear once per revision, because older scenes keep using the older files.
- No absolute paths or machine details, so it is portable and safe to commit.
- `CREDITS.md` is generated from it.
- If the source has replaced a file, the checksum won't match. `sync` restores everything else, then reports it
  and fails, rather than silently using the new version. `sync --drop-replaced` removes such versions from the
  lockfile.

## 4. Cleanup

Manual only. `asset3d-hub gc` prints what would be deleted, which known projects use it, and:

> Scenes that use these files will show missing textures until you run `asset3d-hub sync`.
> Projects it doesn't know about, such as those of other users or machines, can't be checked.

Nothing is deleted without `--apply`.

## 5. Prior art

Role names were compared with the [AssetFetch spec](https://github.com/AssetFetch/spec) (MIT). It has
separate `normal+y` / `normal-y` map types where we use one role plus `normal_convention`. Like ours, its
dimensions are in metres and its licences are SPDX ids. AssetFetch describes how a server offers assets, not
a local library or lockfile, so it could be added later as a provider.
