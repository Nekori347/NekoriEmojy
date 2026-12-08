"""Offline final gate for a reviewed, fully uploaded draft; does not call GitHub."""
import argparse
import json
from pathlib import Path
import re
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from services.update_feed import build_latest
from services.update_protocol import MANIFEST, sha256, version_key


def load(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def verify_draft(directory, draft, tag_ref, commit, *, reviewed_commit, reviewed_tree):
    root = Path(directory)
    receipt = load(root / "artifacts.json")
    version = receipt["version"]
    version_key(version)
    tag = f"v{version}"
    if receipt["tag"] != tag:
        raise ValueError("Build receipt tag does not match version")
    for key, expect in (("source_commit", reviewed_commit), ("source_tree", reviewed_tree)):
        if not re.fullmatch(r"[0-9a-f]{40}", expect) or receipt[key] != expect:
            raise ValueError("Build receipt does not match reviewed commit/tree")
    repository = receipt["repository"]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ValueError("Invalid release repository")
    api = f"https://api.github.com/repos/{repository}"
    if (tag_ref.get("ref") != f"refs/tags/{tag}"
            or tag_ref.get("url") != f"{api}/git/refs/tags/{tag}"
            or tag_ref.get("object", {}).get("type") != "commit"
            or tag_ref.get("object", {}).get("sha") != reviewed_commit):
        raise ValueError("Remote lightweight tag is not on the reviewed commit")
    if (commit.get("sha") != reviewed_commit or commit.get("tree", {}).get("sha") != reviewed_tree
            or commit.get("url") != f"{api}/git/commits/{reviewed_commit}"):
        raise ValueError("Remote tagged tree differs from reviewed tree")
    if (type(draft.get("id")) is not int or draft["id"] <= 0
            or draft.get("url") != f"{api}/releases/{draft['id']}"
            or draft.get("tag_name") != tag or draft.get("draft") is not True
            or draft.get("prerelease") is not False or draft.get("published_at") is not None):
        raise ValueError("Release must be the expected unpublished stable draft")
    portable = f"NekoriEmojy-{version}-Windows-Portable.zip"
    expected = {portable, f"NekoriEmojy-Setup-{version}.exe", f"NekoriEmojy-{version}-Source.zip",
                "latest.json", "BUILD_INFO.json", "RELEASE_INFO.json", "SHA256SUMS.txt"}
    local = receipt["files"]
    if set(local) != expected:
        raise ValueError("Reviewed asset names differ from the public release inventory")
    upload = draft.get("assets", [])
    if len(upload) != len(expected) or {item["name"] for item in upload} != expected:
        raise ValueError("Draft assets are incomplete, extra, or duplicated")
    for item in upload:
        name = item["name"]
        path = root / name
        if (not path.is_file() or path.is_symlink() or item["state"] != "uploaded"
                or local[name]["bytes"] != path.stat().st_size or local[name]["sha256"] != sha256(path)
                or item["size"] != local[name]["bytes"] or item.get("digest") != "sha256:" + local[name]["sha256"]):
            raise ValueError("Draft asset does not match reviewed file: " + name)
    latest = load(root / "latest.json")
    if (not isinstance(latest.get("notes"), str) or not latest["notes"].strip()
            or latest != build_latest(repository=repository, version=version, filename=portable,
                                      size=local[portable]["bytes"], sha256=local[portable]["sha256"],
                                      notes=latest["notes"], release_date=latest.get("release_date"))):
        raise ValueError("Static descriptor does not match the reviewed Portable ZIP")
    release_info = load(root / "RELEASE_INFO.json")
    if (release_info["version"] != version or release_info["channel"] != "stable"
            or release_info["release_source_commit"] != reviewed_commit
            or release_info["release_source_tree"] != reviewed_tree
            or release_info["files"] != {name: local[name] for name in expected - {"RELEASE_INFO.json", "SHA256SUMS.txt"}}):
        raise ValueError("Legacy release information disagrees with this distribution")
    sums = (root / "SHA256SUMS.txt").read_text(encoding="ascii").splitlines()
    if sums != [f"{local[name]['sha256']}  {name}" for name in sorted(expected - {"SHA256SUMS.txt"})]:
        raise ValueError("SHA256SUMS.txt disagrees with the reviewed distribution")
    stamp = load(root / "BUILD_INFO.json")
    if any(stamp.get(key) != value for key, value in {
            "version": version, "flavor": "standalone", "source_commit": reviewed_commit,
            "source_tree": reviewed_tree}.items()):
        raise ValueError("Build provenance does not match reviewed stable distribution")
    with zipfile.ZipFile(root / portable) as archive:
        embedded = json.loads(archive.read(MANIFEST))
        if (embedded.get("protocol") != 1 or embedded.get("version") != version
                or embedded.get("flavor") != "standalone"
                or archive.read("BUILD_INFO.json") != (root / "BUILD_INFO.json").read_bytes()):
            raise ValueError("Portable internal manifest or provenance does not match the draft")
    return {"repository": repository, "tag": tag, "release_id": draft["id"],
            "reviewed_commit": reviewed_commit, "reviewed_tree": reviewed_tree,
            "verified_assets": sorted(expected), "ready_to_publish": True,
            "next_step": "Reconfirm this unchanged draft, then publish it explicitly as latest."}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="Verified local build output directory")
    parser.add_argument("--draft-json", type=Path, required=True, help="Captured GitHub draft release object")
    parser.add_argument("--tag-ref-json", type=Path, required=True, help="Captured GitHub tag ref object")
    parser.add_argument("--tag-commit-json", type=Path, required=True, help="Captured GitHub Git commit object")
    parser.add_argument("--reviewed-commit", required=True)
    parser.add_argument("--reviewed-tree", required=True)
    args = parser.parse_args(argv)
    try:
        result = verify_draft(args.output, load(args.draft_json), load(args.tag_ref_json),
                              load(args.tag_commit_json), reviewed_commit=args.reviewed_commit,
                              reviewed_tree=args.reviewed_tree)
    except (KeyError, OSError, TypeError, ValueError, zipfile.BadZipFile) as exc:
        parser.exit(1, f"Draft gate blocked: {exc}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
