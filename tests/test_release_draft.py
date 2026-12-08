import json
from pathlib import Path
import zipfile

import pytest

from scripts.build_distribution import write_release_assets
from scripts.verify_release_draft import verify_draft
from services.update_protocol import MANIFEST, atomic_json, sha256


COMMIT = "1" * 40
TREE = "2" * 40
VERSION = "0.2.9"
TAG = "v" + VERSION
REPO = "Nekori347/NekoriEmojy"
API = f"https://api.github.com/repos/{REPO}"
PORTABLE = f"NekoriEmojy-{VERSION}-Windows-Portable.zip"


@pytest.fixture
def bundle(tmp_path):
    stage = tmp_path / "application"
    stage.mkdir()
    output = tmp_path / "packages"
    output.mkdir()
    stamp = {"version": VERSION, "flavor": "standalone", "source_commit": COMMIT, "source_tree": TREE}
    atomic_json(stage / "BUILD_INFO.json", stamp)
    atomic_json(stage / "version.json", {"version": VERSION, "channel": "stable",
                "update_repository": REPO, "update_asset": "NekoriEmojy-{version}-Windows-Portable.zip"})
    manifest = {"protocol": 1, "version": VERSION, "flavor": "standalone"}
    with zipfile.ZipFile(output / PORTABLE, "w") as archive:
        archive.write(stage / "BUILD_INFO.json", "BUILD_INFO.json")
        archive.writestr(MANIFEST, json.dumps(manifest))
    (output / f"NekoriEmojy-{VERSION}-Source.zip").write_bytes(b"source fixture")
    (output / f"NekoriEmojy-Setup-{VERSION}.exe").write_bytes(b"setup fixture")
    return stage, output


def capture(bundle, *, date=None):
    stage, output = bundle
    inventory = write_release_assets(output, stage, output / PORTABLE, notes="Reviewed public notes",
                                     release_date=date, source_commit=COMMIT, source_tree=TREE)
    atomic_json(output / "artifacts.json", {"repository": REPO, "source_commit": COMMIT, "source_tree": TREE,
                "version": VERSION, "tag": TAG, "files": inventory})
    release = {"id": 10, "url": f"{API}/releases/10", "tag_name": TAG, "draft": True,
               "prerelease": False, "published_at": None, "assets": [
                   {"name": name, "size": info["bytes"], "digest": "sha256:" + info["sha256"], "state": "uploaded"}
                   for name, info in inventory.items()
               ]}
    tag = {"ref": f"refs/tags/{TAG}", "url": f"{API}/git/refs/tags/{TAG}",
           "object": {"type": "commit", "sha": COMMIT}}
    commit = {"sha": COMMIT, "tree": {"sha": TREE}, "url": f"{API}/git/commits/{COMMIT}"}
    return output, release, tag, commit


def validate(args):
    return verify_draft(*args, reviewed_commit=COMMIT, reviewed_tree=TREE)


def test_build_emits_update_descriptor_and_checksums_for_exact_portable(bundle):
    output, *rest = capture(bundle, date="2026-12-08")
    manifest = json.loads((output / "latest.json").read_text(encoding="utf-8"))
    assert manifest["tag"] == TAG and manifest["release_date"] == "2026-12-08"
    assert manifest["notes"] == "Reviewed public notes"
    assert manifest["asset"]["name"] == PORTABLE
    assert manifest["asset"]["size"] == (output / PORTABLE).stat().st_size
    assert manifest["asset"]["sha256"] == sha256(output / PORTABLE)
    assert manifest["asset"]["url"] == f"https://github.com/{REPO}/releases/download/{TAG}/{PORTABLE}"
    assert "latest.json" in (output / "SHA256SUMS.txt").read_text(encoding="ascii")
    assert validate((output, *rest))["ready_to_publish"] is True


def test_unknown_release_date_is_not_invented(bundle):
    output, *rest = capture(bundle)
    assert "release_date" not in json.loads((output / "latest.json").read_text(encoding="utf-8"))
    assert validate((output, *rest))["ready_to_publish"] is True


@pytest.mark.parametrize(("mutation", "error"), [
    ("missing", "incomplete"), ("not_uploaded", "does not match"), ("digest", "does not match"),
    ("untagged", "reviewed commit"), ("tree", "tagged tree"), ("published", "unpublished stable draft"),
    ("local_corruption", "does not match"),
])
def test_dry_run_never_approves_a_changed_or_incomplete_draft(bundle, mutation, error):
    output, release, tag, commit = capture(bundle)
    if mutation == "missing":
        release["assets"].pop()
    elif mutation == "not_uploaded":
        release["assets"][0]["state"] = "new"
    elif mutation == "digest":
        release["assets"][0]["digest"] = "sha256:" + "f" * 64
    elif mutation == "untagged":
        tag["object"]["sha"] = "a" * 40
    elif mutation == "tree":
        commit["tree"]["sha"] = "a" * 40
    elif mutation == "published":
        release["draft"] = False
    else:
        (output / "latest.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match=error):
        validate((output, release, tag, commit))
