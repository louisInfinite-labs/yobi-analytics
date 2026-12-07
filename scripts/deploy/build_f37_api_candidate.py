"""Build the F37 candidate for the EXISTING API Lambda on top of its live package. Local only: nothing is downloaded, uploaded or deployed.

    python scripts/deploy/build_f37_api_candidate.py <live api.zip> <out dir>

The live package is the base, so its code, dependencies and certificate bundle are kept as they are. Two files change by INSERTION ONLY
(`api/api_handler.py`: the public GET route; `api/read_api.py`: the On this day read) and no file is added. The repository's other F37 changes to existing
responses are deliberately not taken. Aborts unless the base is the expected live package, every existing line survives, every other entry is identical and
the patched handler equals the repository's.

Writes <out>/api-f37-candidate.zip, <out>/api-f37.patch, <out>/summary.json and the first-party trees <out>/trees/{live,candidate}.
"""

from __future__ import annotations

import argparse
import base64
import difflib
import hashlib
import json
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
LIVE_SHA = "pL09eMM8LKAeCR8FQplB6EGBHt9RGX5KV55VK+lNsIA="  # yobi-analytics-api, read 2026-11-26; update only after a new comparison with the live package
APP_PACKAGES = {"analytics", "api", "collection", "notifications", "ops", "search", "stores", "tracking"}
EDITED = ("api/api_handler.py", "api/read_api.py")
ROUTE_ANCHOR = '    "GET /creators/{creatorId}/videos/search": _handle_get_creator_video_search,\n'


def sha(data: bytes) -> str:
    """Lambda's CodeSha256 form."""
    return base64.b64encode(hashlib.sha256(data).digest()).decode()


def source(name: str) -> str:
    """A file of this checkout with LF line endings."""
    return (REPO / "src" / name).read_text(encoding="utf-8").replace("\r\n", "\n")


def between(text: str, start: str, end: str) -> str:
    """The part of `text` from `start` up to (not including) `end`."""
    begin = text.index(start)
    return text[begin:text.index(end, begin)]


def insert(text: str, anchor: str, addition: str, *, after: bool) -> str:
    """`addition` next to the one occurrence of `anchor`."""
    if text.count(anchor) != 1:
        raise SystemExit(f"anchor not unique in the live file: {anchor!r}")
    return text.replace(anchor, anchor + addition if after else addition + anchor)


def edits() -> dict[str, list[tuple[str, str, bool]]]:
    """Per live file: (anchor, text taken from this checkout, insert after the anchor)."""
    handler = source("api/api_handler.py")
    function = between(handler, "def _handle_get_creator_videos_on_this_day(", "def _handle_get_oshi_status(")
    route = between(handler, '    "GET /creators/{creatorId}/videos/on-this-day": ', '    "GET /creators/{creatorId}/oshi-status": ')
    block = between(source("api/read_api.py"), '# F37 "On this day"', "def parse_search_query(")
    return {
        "api/api_handler.py": [("def _handle_get_oshi_status(", function, False), (ROUTE_ANCHOR, route, True)],
        "api/read_api.py": [("def parse_search_query(", block, False)],
    }


def entry_like(template: zipfile.ZipInfo, name: str) -> zipfile.ZipInfo:
    """A zip entry carrying the template's date and file mode."""
    entry = zipfile.ZipInfo(name, template.date_time)
    entry.compress_type, entry.external_attr, entry.create_system = zipfile.ZIP_DEFLATED, template.external_attr, template.create_system
    return entry


def build(live_zip: Path, out: Path) -> dict:
    """Write the candidate and return its summary."""
    if sha(live_zip.read_bytes()) != LIVE_SHA:
        raise SystemExit("the base is not the live package this change was verified against: compare again before building")
    out.mkdir(parents=True, exist_ok=True)
    archive = out / "api-f37-candidate.zip"
    patch: list[str] = []
    with zipfile.ZipFile(live_zip) as live:
        names = [info.filename for info in live.infolist()]
        changed = {}
        for name, changes in edits().items():
            raw = live.read(name)
            old = raw.decode("utf-8").replace("\r\n", "\n")
            new = old
            for anchor, addition, after in changes:
                new = insert(new, anchor, addition, after=after)
            tags = {tag for tag, *_ in difflib.SequenceMatcher(a=old.splitlines(), b=new.splitlines(), autojunk=False).get_opcodes()}
            if not tags <= {"equal", "insert"}:
                raise SystemExit(f"{name}: a live line would change")
            patch += difflib.unified_diff(old.splitlines(True), new.splitlines(True), f"live/{name}", f"candidate/{name}")
            changed[name] = (new.replace("\n", "\r\n") if b"\r\n" in raw else new).encode("utf-8")
        if changed["api/api_handler.py"].decode("utf-8").replace("\r\n", "\n") != source("api/api_handler.py"):
            raise SystemExit("the patched live handler differs from this checkout's handler: review what else changed")
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as result:
            for info in live.infolist():
                result.writestr(entry_like(info, info.filename), changed.get(info.filename, live.read(info)))
        with zipfile.ZipFile(archive) as built:
            if built.testzip() is not None or sorted(built.namelist()) != sorted(names):
                raise SystemExit("the archive is damaged or its entry list differs from the live package")
            differing = sorted(name for name in names if built.read(name) != live.read(name))
            if differing != sorted(EDITED) or any(built.getinfo(n).external_attr != live.getinfo(n).external_attr for n in names):
                raise SystemExit(f"unexpected differences from the live package: {differing}")
            bundles = [name for name in names if name.endswith("cacert.pem")]
            certificates = {name: hashlib.sha256(built.read(name)).hexdigest()[:16] for name in bundles}
            certifi = sorted({name.split("/")[0] for name in names if name.startswith("certifi-")})
            first_party = [n for n in names if (n.split("/")[0] in APP_PACKAGES or n == "creators.json" or ("/" not in n and (REPO / "src" / n).exists()))
                           and not n.endswith((".pyc", "/"))]
            for variant, package in (("live", live), ("candidate", built)):
                for name in first_party:
                    target = out / "trees" / variant / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(package.read(name))

    (out / "api-f37.patch").write_bytes("".join(patch).encode("utf-8"))
    summary = {
        "live": {"sha256": LIVE_SHA, "bytes": live_zip.stat().st_size, "entries": len(names)},
        "candidate": {"sha256": sha(archive.read_bytes()), "bytes": archive.stat().st_size},
        "editedByInsertionOnly": sorted(changed), "added": [], "unchangedEntries": len(names) - len(changed),
        "certifi": certifi, "certificateBundlesIdenticalToLive": certificates, "firstPartyFilesInTrees": len(first_party),
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    return summary


def main(argv: list[str] | None = None) -> int:
    """Command line entry."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("live_zip", type=Path)
    parser.add_argument("out", type=Path)
    arguments = parser.parse_args(argv)
    print(json.dumps(build(arguments.live_zip, arguments.out), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
