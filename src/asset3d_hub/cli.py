"""The command line: a thin layer over :class:`asset3d_hub.Hub`."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from collections.abc import Callable
from datetime import datetime
from typing import Any, NoReturn

from . import __version__
from .errors import HubError, UsageError
from .hub import Hub, human_bytes
from .models import MAP_CHOICES, TYPES

EXIT_CODES = """\
exit codes:
  0 ok                 1 unexpected error      2 bad usage
  3 not found          4 source or network     5 assets folder unavailable
  6 checksum mismatch  7 engine failure        8 source needs setup (reserved)
"""


class _Parser(argparse.ArgumentParser):
    def __init__(self, **kwargs: Any) -> None:
        # Without shortened options, adding an option later can't change what an existing script does.
        super().__init__(**{"allow_abbrev": False, **kwargs})

    def error(self, message: str) -> NoReturn:
        raise UsageError(f"{message} (see {self.prog} --help)")


def _common_options(**kwargs: Any) -> argparse.ArgumentParser:
    common = _Parser(add_help=False, **kwargs)
    group = common.add_argument_group("common options")
    group.add_argument(
        "--json", action="store_const", const=True, help="print one JSON object, also for errors"
    )
    group.add_argument("--essentials", metavar="DIR", help="folder for config, index and caches")
    group.add_argument("--assets", metavar="DIR", help="folder for downloaded assets")
    group.add_argument("--blender", metavar="PATH", help="Blender executable")
    group.add_argument("--app-name", metavar="NAME", help="your product's name, sent to sources")
    return common


def build_parser() -> argparse.ArgumentParser:
    # These work before and after the command. After it they have no default, which would undo the one before.
    common = _common_options(argument_default=argparse.SUPPRESS)
    parser = _Parser(
        parents=[_common_options()],
        prog="asset3d-hub",
        description="Search Poly Haven and ambientCG, download assets into one library, use them in Blender.",
        epilog=EXIT_CODES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"asset3d-hub {__version__}")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def add(name: str, help: str) -> argparse.ArgumentParser:
        return commands.add_parser(name, help=help, description=help, parents=[common])

    p = add("search", "search every source at once")
    p.add_argument("query", nargs="*", help="words to look for; none lists the most popular assets")
    p.add_argument("--type", choices=TYPES)
    p.add_argument("--source", metavar="NAME", help="only this source")
    p.add_argument("--limit", type=int, default=20, metavar="N", help="default: 20")
    p.add_argument("--refresh", action="store_true", help="fetch the catalogues again first")

    p = add("get", "download assets into the library")
    p.add_argument("ids", nargs="+", metavar="ID")
    p.add_argument("--res", metavar="2k", help="default: 2k")
    p.add_argument("--format", metavar="F", help="jpg, png or exr for materials; exr or hdr for HDRIs")
    p.add_argument(
        "--maps", metavar="ROLE,...", help=f"material maps: default, all, {', '.join(MAP_CHOICES)}"
    )
    p.add_argument("--project", metavar="DIR", help="also add them to this project's lockfile and credits")

    p = add("import", "download assets and add them to a Blender scene")
    p.add_argument("ids", nargs="+", metavar="ID")
    p.add_argument("--into", required=True, metavar="scene.blend", help="created if it doesn't exist")
    p.add_argument("--res", metavar="2k", help="default: 2k")
    p.add_argument("--object", metavar="NAME", help="assign the material to this object")
    p.add_argument("--project", metavar="DIR", help="default: the scene's folder")

    add("list", "show what is in the library")

    p = add("sync", "restore missing files listed in a project's lockfile")
    p.add_argument("--project", default=".", metavar="DIR", help="default: the current folder")
    p.add_argument(
        "--drop-replaced",
        action="store_true",
        help="remove versions the source no longer has from the lockfile",
    )

    p = add("credits", "write CREDITS.md from a project's lockfile")
    p.add_argument("--project", default=".", metavar="DIR", help="default: the current folder")

    p = add("gc", "show what could be deleted; deletes only with --apply")
    p.add_argument("--unused-for", metavar="30d", help="only assets not used for this long (h, d or w)")
    p.add_argument("--id", metavar="ID", help="only this asset")
    p.add_argument("--partial", action="store_true", help="only unfinished downloads")
    p.add_argument("--include-used", action="store_true", help="also assets that known projects use")
    p.add_argument("--apply", action="store_true", help="really delete")

    add("reindex", "rebuild the index from the files on disk")

    p = add("config", "show or change settings")
    p.add_argument("action", nargs="?", choices=("get", "set"), default="get")
    p.add_argument("key", nargs="?", metavar="KEY", help="essentials, assets, blender or app_name")
    p.add_argument("value", nargs="?", metavar="VALUE", help='"" restores the default')

    add("providers", "show the sources")
    return parser


def _run(hub: Hub, args: argparse.Namespace) -> dict[str, Any]:
    match args.command:
        case "search":
            query = " ".join(args.query)
            return hub.search(
                query, type=args.type, source=args.source, limit=args.limit, refresh=args.refresh
            )
        case "get":
            maps = args.maps.split(",") if args.maps is not None else None
            return hub.get(args.ids, res=args.res, format=args.format, maps=maps, project=args.project)
        case "import":
            return hub.import_assets(
                args.ids, args.into, res=args.res, object=args.object, project=args.project
            )
        case "list":
            return hub.list()
        case "sync":
            return hub.sync(args.project, drop_replaced=args.drop_replaced)
        case "credits":
            return hub.credits(args.project)
        case "gc":
            return hub.gc(
                unused_for=args.unused_for,
                id=args.id,
                partial=args.partial,
                include_used=args.include_used,
                apply=args.apply,
            )
        case "reindex":
            return hub.reindex()
        case "config":
            return _config(hub, args)
        case _:
            return hub.providers()


def _config(hub: Hub, args: argparse.Namespace) -> dict[str, Any]:
    if args.action == "set":
        if args.key is None or args.value is None:
            raise UsageError("config set needs a KEY and a VALUE.")
        return hub.config_set(args.key, args.value)
    if args.value is not None:
        raise UsageError("config get takes only a KEY.")
    out = hub.config()
    if args.key:
        if args.key not in out["settings"]:
            raise UsageError(f"Unknown setting {args.key!r}.", choices=list(out["settings"]))
        out["settings"] = {args.key: out["settings"][args.key]}
    return out


# Text output


def _print_search(out: dict[str, Any]) -> None:
    for item in out["results"]:
        print(f"{item['id']:<44} {item['type']:<9} {','.join(item['resolutions']):<18} {item['name']}")
    print(f"{len(out['results'])} results" if out["results"] else "Nothing found.")
    _print_source_credits(out["results"])


def _print_get(out: dict[str, Any]) -> None:
    for asset in out["assets"]:
        print(f"{asset['id']}  {asset['directory']}")
        for role, path in asset["selected"].items():
            print(f"  {role:<18} {path}")
    print(f"Downloaded {human_bytes(out['downloaded_bytes'])}")
    if "lockfile" in out:
        print(f"Updated {out['lockfile']} and CREDITS.md")


def _print_import(out: dict[str, Any]) -> None:
    print(f"Saved {out['scene']}")
    if out["backup"]:
        print(f"Backup {out['backup']}")
    for kind, names in out["created"].items():
        if names:
            print(f"  new {kind}: {', '.join(names)}")
    print(f"Downloaded {human_bytes(out['downloaded_bytes'])}; updated {out['lockfile']} and CREDITS.md")


def _print_list(out: dict[str, Any]) -> None:
    for a in out["assets"]:
        size = human_bytes(a["bytes"])
        print(f"{a['id']:<44} {a['type']:<9} {','.join(a['resolutions']):<12} {size:>9}  {a['path']}")
    print(f"{len(out['assets'])} assets, {human_bytes(out['bytes'])}")


def _print_sync(out: dict[str, Any]) -> None:
    for item in out["restored"]:
        print(f"restored {item['id']}  {item['path']}")
    for item in out["dropped"]:
        print(f"dropped {item['id']} {item['revision']} from the lockfile")
    print(
        f"Checked {out['checked_files']} files, restored {len(out['restored'])}, "
        f"downloaded {human_bytes(out['downloaded_bytes'])}"
    )


def _print_gc(out: dict[str, Any]) -> None:
    verb = "deleted" if out["applied"] else "would delete"
    for item in out["delete"]:
        print(f"{verb}  {human_bytes(item['bytes']):>9}  {item['path']}")
        for project in item.get("used_by", []):
            print(f"  used by {project}")
    for item in out["skipped"]:
        print(f"keep  {human_bytes(item['bytes']):>9}  {item['path']}  ({item['reason']})")
        for project in item.get("used_by", []):
            print(f"  used by {project}")
    print(f"{'Freed' if out['applied'] else 'Would free'} {human_bytes(out['freed_bytes'])}")
    if not out["applied"] and out["delete"]:
        print("Nothing was deleted. Add --apply to delete.")


def _print_config(out: dict[str, Any]) -> None:
    for key, item in out["settings"].items():
        print(f"{key:<11} {item['value'] or '(not set)'}  [{item['origin']}]")


def _print_providers(out: dict[str, Any]) -> None:
    for item in out["providers"]:
        fetched = item["catalog_fetched_at"]
        when = f"{datetime.fromtimestamp(fetched):%Y-%m-%d %H:%M}" if fetched else "not fetched yet"
        print(f"{item['name']:<12} {item['label']:<12} catalogue: {when}")
    _print_source_credits(out["providers"])


def _print_source_credits(items: list[dict[str, Any]]) -> None:
    for text in dict.fromkeys(i["source_credit"] for i in items if i.get("source_credit")):
        print(text)


_PRINTERS: dict[str, Callable[[dict[str, Any]], None]] = {
    "search": _print_search,
    "get": _print_get,
    "import": _print_import,
    "list": _print_list,
    "sync": _print_sync,
    "credits": lambda out: print(f"Wrote {out['credits']} with {len(out['assets'])} assets"),
    "gc": _print_gc,
    "reindex": lambda out: print(f"Indexed {out['assets']} assets in {out['path']}"),
    "config": _print_config,
    "providers": _print_providers,
}


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, ValueError):  # Windows consoles may not default to UTF-8
            stream.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    as_json = "--json" in argv
    try:
        args = build_parser().parse_args(argv)
        as_json = bool(args.json)
        with Hub(
            essentials=args.essentials,
            assets=args.assets,
            blender=args.blender,
            app_name=args.app_name,
            progress=None if as_json else lambda message: print(message, file=sys.stderr),
        ) as hub:
            out = _run(hub, args)
    except HubError as exc:
        return _fail(exc, as_json)
    except KeyboardInterrupt:
        return _fail(HubError("Interrupted."), as_json)
    except Exception as exc:
        return _fail(HubError(f"Unexpected error: {type(exc).__name__}: {exc}"), as_json)
    try:
        if as_json:
            print(json.dumps({"ok": True, **out}, indent=2, ensure_ascii=False))
        else:
            _PRINTERS[args.command](out)
        sys.stdout.flush()
    except BrokenPipeError:  # the reader, such as head, has seen enough
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    if not as_json:
        for warning in out.get("warnings", []):
            print(f"warning: {warning}", file=sys.stderr)
    return 0


def _fail(error: HubError, as_json: bool) -> int:
    if as_json:
        print(json.dumps({"ok": False, "error": error.to_dict()}, indent=2, ensure_ascii=False))
        return error.exit_code
    print(f"error: {error.message}", file=sys.stderr)
    for key in ("available", "choices"):
        if key in error.details:
            print(f"  {key}: {', '.join(error.details[key])}", file=sys.stderr)
    for line in error.details.get("log", []):
        print(f"  {line}", file=sys.stderr)
    return error.exit_code


if __name__ == "__main__":
    sys.exit(main())
