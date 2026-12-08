"""Canonical stable update descriptor shared by the release builder and client."""
import datetime as dt
import re

from services.update_protocol import safe_name, version_key

REPOSITORY = "Nekori347/NekoriEmojy"
LATEST_ASSET = "latest.json"
LEGACY_ASSET = "RELEASE_INFO.json"
LAST_LEGACY = (0, 2, 8)
ASSET_NAME = "NekoriEmojy-{version}-Windows-Portable.zip"
MAX_DOWNLOAD = 2 * 1024 ** 3
MAX_FEED_BYTES = 256 * 1024
MAX_NOTES_CHARS = 32000


def build_latest(*, repository, version, filename, size, sha256, notes="", release_date=None):
    """Return the runtime descriptor for exactly one verified Windows ZIP."""
    if not isinstance(repository, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", repository, flags=re.ASCII):
        raise ValueError("Invalid update repository")
    if any(part in {".", ".."} for part in repository.split("/")):
        raise ValueError("Invalid update repository")
    if not isinstance(version, str) or len(version) > 32 or version.startswith("v"):
        raise ValueError("Invalid release version")
    version_key(version)
    if filename != ASSET_NAME.format(version=version) or safe_name(filename).name != filename:
        raise ValueError("Unexpected update asset name")
    if type(size) is not int or not 0 < size <= MAX_DOWNLOAD:
        raise ValueError("Invalid update asset size")
    if not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise ValueError("Invalid update asset digest")
    if not isinstance(notes, str) or len(notes) > MAX_NOTES_CHARS:
        raise ValueError("Invalid release notes")
    tag = "v" + version
    asset = dict(name=filename, url=f"https://github.com/{repository}/releases/download/{tag}/{filename}",
                 size=size, sha256=sha256, platform="win-x64", flavor="standalone")
    descriptor = dict(schema=1, channel="stable", version=version, tag=tag, notes=notes, asset=asset)
    if release_date is not None:
        if not isinstance(release_date, str) or dt.date.fromisoformat(release_date).isoformat() != release_date:
            raise ValueError("Invalid release date")
        descriptor["release_date"] = release_date
    return descriptor


def validate_latest(descriptor, *, repository, tag):
    if not isinstance(descriptor, dict) or type(descriptor.get("schema")) is not int or descriptor["schema"] != 1:
        raise ValueError("Unsupported update manifest")
    if descriptor.get("channel") != "stable" or descriptor.get("tag") != tag:
        raise ValueError("Update channel or release tag mismatch")
    asset = descriptor["asset"]
    expected = build_latest(repository=repository, version=descriptor["version"], filename=asset["name"],
                            size=asset["size"], sha256=asset["sha256"], notes=descriptor.get("notes", ""),
                            release_date=descriptor.get("release_date"))
    if expected["tag"] != tag or any(asset.get(k) != v for k, v in expected["asset"].items()):
        raise ValueError("Update manifest does not match the public release")
    return expected


def legacy_latest(descriptor, *, repository, tag):
    """Convert a same-tag 0.2.8 or older release receipt without lowering ZIP verification."""
    version = tag[1:]
    if descriptor.get("version") != version or descriptor.get("channel") != "stable":
        raise ValueError("Legacy release receipt does not match its tag")
    filename = ASSET_NAME.format(version=version)
    asset = descriptor["files"][filename]
    return build_latest(repository=repository, version=version, filename=filename,
                        size=asset["bytes"], sha256=asset["sha256"])


def release_details(descriptor):
    asset = descriptor["asset"]
    return dict(version=descriptor["version"], notes=descriptor["notes"], date=descriptor.get("release_date", ""),
                size=asset["size"], url=asset["url"], sha256=asset["sha256"])
