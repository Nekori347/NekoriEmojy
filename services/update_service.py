"""GitHub release checks and staged downloads; callers own scheduling."""
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from urllib.parse import urljoin, urlsplit
import uuid
import zipfile

import requests

from services.update_protocol import (
    MANIFEST, atomic_json, child, read_manifest, safe_name, sha256, version_key,
)

from services.update_feed import (
    ASSET_NAME, LAST_LEGACY, LATEST_ASSET, LEGACY_ASSET, MAX_DOWNLOAD, MAX_FEED_BYTES,
    REPOSITORY, legacy_latest, release_details, validate_latest,
)

RELEASES_URL = "https://github.com/Nekori347/NekoriEmojy/releases"
API_URL = "https://api.github.com/repos/Nekori347/NekoriEmojy/releases/latest"
MAX_EXTRACTED = 8 * 1024 ** 3


def install_root():
    frozen = getattr(sys, "frozen", False) or globals().get("__compiled__")
    base = Path(sys.executable).resolve().parent if frozen else Path(__file__).resolve().parent.parent
    if base.name.lower() == "bin" and (base.parent / "version.json").is_file():
        return base.parent
    return base


def current_version(root=None):
    try:
        version = json.loads(((root or install_root()) / "version.json").read_text(encoding="utf-8"))["version"]
        version_key(version)
        return version
    except (OSError, ValueError, KeyError):
        return "unknown"


class Cancelled(Exception):
    pass


class UpdateFailure(ValueError):
    def __init__(self, kind, message, retry_at=None, *, release=None):
        super().__init__(message)
        self.kind = kind
        self.retry_at = retry_at
        self.release = release


_REDIRECT = {301, 302, 303, 307, 308}
_CDN_HOSTS = {"release-assets.githubusercontent.com", "objects.githubusercontent.com"}
_USER_AGENT = "NekoriEmojy-Updater"
_TIMEOUT = (8, 15)


def _https_host(value):
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.port not in (None, 443) or parsed.fragment):
        raise ValueError("Unexpected update URL")
    return parsed.hostname


def _retry_at(response, now):
    headers = response.headers
    reset = headers.get("X-RateLimit-Reset") if headers.get("X-RateLimit-Remaining") == "0" else None
    delay = headers.get("Retry-After")
    values = []
    if reset:
        try:
            stamp = int(reset)
            if 0 < stamp < 2 ** 63:
                values.append(stamp)
        except (TypeError, ValueError):
            pass
    if delay:
        try:
            values.append(now + max(0, int(delay)))
        except (TypeError, ValueError, OverflowError):
            try:
                when = parsedate_to_datetime(delay)
                if when.tzinfo is not None:
                    values.append(when.timestamp())
            except (TypeError, ValueError, OverflowError):
                pass
    if response.status_code == 429 or reset or delay or headers.get("X-RateLimit-Remaining") == "0":
        return max(now + 60, *values) if values else now + 3600
    # GitHub secondary throttling may be a 403 without rate headers.
    if response.status_code == 403:
        return now + 3600
    return None


class UpdateService:
    def __init__(self, root=None, *, repository=None, asset_name=None, channel='stable'):
        self.root = Path(root or install_root()).resolve()
        self.cancel = threading.Event()
        self.attempt = None
        self.helper = None
        self.channel = channel
        self.channel_available = channel == "stable" and (repository is None or bool(repository))
        self.releases_url = f'https://github.com/{repository}/releases' if repository else RELEASES_URL if repository is None else ''
        self.api_url = f'https://api.github.com/repos/{repository}/releases/latest' if repository else API_URL if repository is None else ''
        self.asset_name = asset_name or ASSET_NAME
        self.repository = REPOSITORY if repository is None else repository
        self.discovery_cache = {}
        self.last_check_kind = None

    @property
    def workspace(self):
        path = self.root / ".update"
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
            raise ValueError("Update directory cannot be a link")
        path.mkdir(exist_ok=True)
        return path

    def _cancelled(self):
        if self.cancel.is_set():
            raise Cancelled()

    @property
    def _cache_key(self):
        return [self.channel, self.releases_url, self.asset_name]

    def _ensure_cache_source(self):
        if self.discovery_cache.get("source") != self._cache_key:
            self.discovery_cache.clear()
            self.discovery_cache["source"] = self._cache_key

    def _cached_descriptor(self, tag=None, filename=None):
        if self.discovery_cache.get("source") != self._cache_key:
            return None
        row = self.discovery_cache.get("static")
        if not isinstance(row, dict):
            return None
        cached_tag, cached_filename = row.get("tag"), row.get("asset")
        if (tag is not None and cached_tag != tag) or (filename is not None and cached_filename != filename):
            return None
        if not isinstance(cached_tag, str) or cached_filename not in (LATEST_ASSET, LEGACY_ASSET):
            return None
        try:
            return validate_latest(row["descriptor"], repository=self.repository, tag=cached_tag)
        except (TypeError, KeyError, ValueError, OverflowError):
            return None

    def cached_release(self):
        descriptor = self._cached_descriptor()
        if descriptor is None:
            return None
        try:
            if version_key(descriptor["version"]) > version_key(current_version(self.root)):
                return release_details(descriptor)
        except (TypeError, ValueError):
            pass
        return None

    def _get(self, url, **options):
        self._cancelled()
        return requests.get(url, timeout=_TIMEOUT, allow_redirects=False, **options)

    def _release_url(self, tag, filename):
        return f"{self.releases_url}/download/{tag}/{filename}"

    def _tag_from_url(self, value, suffix=None):
        prefix = self.releases_url + ("/tag/" if suffix is None else "/download/")
        if not value.startswith(prefix) or _https_host(value) != "github.com":
            raise ValueError("Unexpected release redirect")
        target = value[len(prefix):]
        if suffix is not None:
            tag, sep, name = target.partition("/")
            if not sep or name != suffix:
                raise ValueError("Unexpected release asset redirect")
        else:
            tag = target
        if len(tag) > 33 or not tag.startswith("v"):
            raise ValueError("Invalid stable release tag")
        version_key(tag)
        return tag

    def _limit_failure(self, response, *, rest=False):
        when = _retry_at(response, time.time())
        if when is not None:
            key = "rest_retry_at" if rest else "static_retry_at"
            self.discovery_cache[key] = when
            raise UpdateFailure("discover", "Release check temporarily limited; retry later.", when)
        raise UpdateFailure("discover", f"Release information could not be retrieved (HTTP {response.status_code}).")

    def _resolve_latest(self):
        headers = {"User-Agent": _USER_AGENT}
        alias = f"{self.releases_url}/latest/download/{LATEST_ASSET}"
        with self._get(alias, headers=headers, stream=True) as response:
            if response.status_code in _REDIRECT:
                return self._tag_from_url(urljoin(alias, response.headers.get("Location", "")), LATEST_ASSET)
            if response.status_code != 404:
                self._limit_failure(response)
        # GitHub sometimes returns a bare 404 for the missing alias asset.
        # A verified latest tag *and* an exact canonical 404 are still required.
        listing = f"{self.releases_url}/latest"
        with self._get(listing, headers=headers, stream=True) as response:
            if response.status_code in _REDIRECT:
                return self._tag_from_url(urljoin(listing, response.headers.get("Location", "")))
            self._limit_failure(response)

    @staticmethod
    def _validated_header(value):
        if isinstance(value, str) and 0 < len(value) <= 512 and all(32 <= ord(c) < 127 for c in value):
            return value
        return None

    def _manifest_response(self, response, tag, filename, cached, sent_condition, *, canonical):
        if response.status_code == 404 and canonical:
            return None
        if response.status_code == 304:
            if not cached or not sent_condition:
                raise UpdateFailure("discover", "Release server returned an unverified cached reply.")
            return cached
        if response.status_code != 200:
            self._limit_failure(response)
        payload = bytearray()
        for chunk in response.iter_content(16384):
            self._cancelled()
            if len(payload) + len(chunk) > MAX_FEED_BYTES:
                raise ValueError("Release manifest is too large")
            payload.extend(chunk)
        document = json.loads(payload)
        if filename == LEGACY_ASSET:
            descriptor = legacy_latest(document, repository=self.repository, tag=tag)
        else:
            descriptor = validate_latest(document, repository=self.repository, tag=tag)
        self.discovery_cache["static"] = dict(tag=tag, asset=filename, descriptor=descriptor,
                                               etag=self._validated_header(response.headers.get("ETag")),
                                               modified=self._validated_header(response.headers.get("Last-Modified")))
        return descriptor

    def _fetch_manifest(self, tag, filename):
        canonical = self._release_url(tag, filename)
        cached = self._cached_descriptor(tag, filename)
        headers = {"User-Agent": _USER_AGENT, "Accept": "application/json, application/octet-stream"}
        if cached:
            row = self.discovery_cache["static"]
            etag = self._validated_header(row.get("etag"))
            modified = self._validated_header(row.get("modified"))
            if etag:
                headers["If-None-Match"] = etag
            elif modified:
                headers["If-Modified-Since"] = modified
        sent_condition = "If-None-Match" in headers or "If-Modified-Since" in headers
        with self._get(canonical, headers=headers, stream=True) as response:
            if response.status_code not in _REDIRECT:
                return self._manifest_response(response, tag, filename, cached, sent_condition, canonical=True)
            cdn = urljoin(canonical, response.headers.get("Location", ""))
            if _https_host(cdn) not in _CDN_HOSTS:
                raise ValueError("Unexpected release CDN redirect")
        with self._get(cdn, headers=headers, stream=True) as response:
            return self._manifest_response(response, tag, filename, cached, sent_condition, canonical=False)

    def _deadline(self, field):
        value = self.discovery_cache.get(field)
        if type(value) in (int, float) and time.time() < value < 2 ** 63:
            raise UpdateFailure("discover", "Release check temporarily limited; retry later.", value)

    def check(self):
        self.last_check_status = "error"
        self.last_check_kind = None
        self._cancelled()
        if not self.channel_available:
            self.last_check_status = "unavailable"
            return None
        self._ensure_cache_source()
        try:
            self._deadline("static_retry_at")
            tag = self._resolve_latest()
            current = version_key(current_version(self.root))
            legacy = version_key(tag) <= LAST_LEGACY
            descriptor = self._fetch_manifest(tag, LATEST_ASSET)
            if descriptor is None and legacy:
                descriptor = self._fetch_manifest(tag, LEGACY_ASSET)
                if descriptor is None:
                    self.discovery_cache.pop("static_retry_at", None)
                    return self._check_legacy_api(tag, current)
            if descriptor is None:
                raise UpdateFailure("discover", "The stable release manifest is temporarily unavailable.")
            self.discovery_cache.pop("static_retry_at", None)
            if version_key(tag) <= current:
                self.last_check_status = "current"
                return None
            self.last_check_status = "available"
            return release_details(descriptor)
        except UpdateFailure as error:
            self.last_check_kind = error.kind
            raise
        except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError, OverflowError) as error:
            self.last_check_kind = "discover"
            raise UpdateFailure("discover", "The stable release information could not be verified.") from error

    def _check_legacy_api(self, tag, current):
        self._deadline("rest_retry_at")
        with self._get(self.api_url, headers={"User-Agent": _USER_AGENT, "Accept": "application/vnd.github+json"}) as response:
            if response.status_code != 200:
                self._limit_failure(response, rest=True)
            release = response.json()
        self._cancelled()
        if not release or release.get("draft") or release.get("prerelease") or release.get("tag_name") != tag:
            raise UpdateFailure("discover", "The stable release changed while checking. Try again later.")
        self.discovery_cache.pop("rest_retry_at", None)
        if version_key(tag) <= current:
            self.last_check_status = "current"
            return None
        version = tag[1:]
        filename = self.asset_name.format(version=version)
        assets = [a for a in release.get("assets", []) if a["name"] == filename and a.get("state") == "uploaded"]
        if not assets and self.asset_name.startswith("NekoriEmojy"):
            self.last_check_status = "available"
            return dict(version=version, notes=release.get("body") or "", date=release.get("published_at", ""),
                        size=0, manual_only=True)
        if len(assets) != 1:
            raise UpdateFailure("asset", "The stable release does not contain a usable update package.")
        asset = assets[0]
        digest = asset.get("digest") or ""
        url = self._release_url(tag, filename)
        if (not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
                or asset["browser_download_url"] != url or type(asset["size"]) is not int
                or not 0 < asset["size"] <= MAX_DOWNLOAD):
            raise UpdateFailure("asset", "The stable release package could not be verified.")
        self.last_check_status = "available"
        return dict(version=version, notes=release.get("body") or "", date=release.get("published_at", ""),
                    size=asset["size"], url=url, sha256=digest[7:])

    def ready(self):
        # Local inspection only; called when the user opens the update dialog.
        if not (self.root / ".update" / "ready.json").is_file():
            return None
        path = self.workspace / "ready.json"
        if not path.is_file():
            return None
        item = json.loads(path.read_text(encoding="utf-8"))
        safe_name(item["directory"])
        if "/" in item["directory"] or not item["directory"].startswith("stage-"):
            raise ValueError("Invalid staged directory")
        if version_key(item["version"]) <= version_key(current_version(self.root)):
            return None
        return item

    def download(self, release, progress):
        try:
            return self._download(release, progress)
        except UpdateFailure:
            raise
        except requests.RequestException as error:
            raise UpdateFailure("download", "The update download failed; try again.") from error
        except OSError as error:
            raise UpdateFailure("download", "The update package could not be saved or opened.") from error
        except (ValueError, zipfile.BadZipFile) as error:
            raise UpdateFailure("verify", "The update package could not be verified.") from error

    @contextmanager
    def _download_response(self, release):
        version = release["version"]
        version_key(version)
        canonical = self._release_url("v" + version, self.asset_name.format(version=version))
        if release["url"] != canonical or _https_host(canonical) != "github.com":
            raise UpdateFailure("verify", "The update package URL could not be verified.")
        headers = {"User-Agent": _USER_AGENT}
        with self._get(canonical, headers=headers, stream=True) as response:
            if response.status_code not in _REDIRECT:
                yield response
                return
            cdn = urljoin(canonical, response.headers.get("Location", ""))
            if _https_host(cdn) not in _CDN_HOSTS:
                raise UpdateFailure("verify", "The update CDN redirect could not be verified.")
        with self._get(cdn, headers=headers, stream=True) as response:
            if response.status_code in _REDIRECT:
                raise UpdateFailure("verify", "The update CDN returned an unexpected redirect.")
            yield response

    def _download(self, release, progress):
        self._cancelled()
        local = read_manifest(self.root)
        work = self.workspace
        directory = "stage-" + uuid.uuid4().hex
        stage = work / directory
        archive = work / (directory + ".zip.part")
        stage.mkdir()
        completed = False
        try:
            if shutil.disk_usage(work).free < release["size"] * 2:
                raise OSError("Insufficient disk space")
            received = 0
            with self._download_response(release) as response:
                if response.status_code == 404:
                    raise UpdateFailure("asset", "The update package is not currently available.")
                if response.status_code != 200:
                    response.raise_for_status()
                    raise UpdateFailure("download", "The update server returned an unexpected response.")
                with archive.open("wb") as output:
                    for block in response.iter_content(256 * 1024):
                        self._cancelled()
                        received += len(block)
                        if received > release["size"]:
                            raise ValueError("Download exceeds expected size")
                        output.write(block)
                        progress(min(95, int(received * 95 / release["size"])))
            self._cancelled()
            if received != release["size"] or sha256(archive) != release["sha256"]:
                raise ValueError("Download SHA-256/size verification failed")
            self.extract(archive, stage)
            incoming = read_manifest(stage, verify=True)
            if incoming["version"] != release["version"] or incoming["flavor"] != local["flavor"]:
                raise ValueError("Release version or package type does not match this installation")
            self._cancelled()
            item = {"version": release["version"], "directory": directory}
            previous = self.ready()
            atomic_json(work / "ready.json", item)
            completed = True
            if previous and previous["directory"] != directory:
                previous_stage = child(work, previous["directory"])
                if previous_stage.is_dir():
                    shutil.rmtree(previous_stage, ignore_errors=True)
            progress(100)
            return item
        finally:
            archive.unlink(missing_ok=True)
            if not completed:
                shutil.rmtree(stage)

    def extract(self, archive, stage):
        with zipfile.ZipFile(archive) as package:
            entries = [i for i in package.infolist() if not i.is_dir()]
            if len(entries) > 30001 or sum(i.file_size for i in entries) > MAX_EXTRACTED:
                raise ValueError("Update archive is too large")
            # Accept flat zip or exactly one enclosing directory.
            manifests = [i.filename for i in entries if i.filename == MANIFEST or i.filename.endswith("/" + MANIFEST)]
            if len(manifests) != 1:
                raise ValueError("Missing or ambiguous release manifest")
            prefix = manifests[0][:-len(MANIFEST)]
            if prefix:
                safe_name(prefix.rstrip("/"))
            seen = set()
            needed = sum(i.file_size for i in entries)
            if shutil.disk_usage(stage).free < needed * 2 + 64 * 1024 ** 2:
                raise OSError("Insufficient space to unpack and back up update")
            for entry in entries:
                self._cancelled()
                if not entry.filename.startswith(prefix):
                    raise ValueError("File outside package root")
                name = entry.filename[len(prefix):]
                target = child(stage, name)
                if name.casefold() in seen or stat.S_ISLNK(entry.external_attr >> 16):
                    raise ValueError("Duplicate or linked archive entry")
                seen.add(name.casefold())
                target.parent.mkdir(parents=True, exist_ok=True)
                with package.open(entry) as source, target.open("wb") as output:
                    while True:
                        self._cancelled()
                        block = source.read(1024 * 1024)
                        if not block:
                            break
                        output.write(block)
            manifest = read_manifest(stage, verify=True)
            if seen != {n.casefold() for n in manifest["files"]} | {MANIFEST}:
                raise ValueError("Archive contains files not owned by the release manifest")

    def launch_installer(self):
        if self.helper is not None and self.helper.poll() is None:
            raise RuntimeError("The previous updater has not exited yet; retry later")
        item = self.ready()
        if not item:
            raise ValueError("No prepared update")
        stage = child(self.workspace, item["directory"])
        incoming = read_manifest(stage, verify=True)
        local = read_manifest(self.root)
        if incoming["flavor"] != local["flavor"] or incoming["version"] != item["version"]:
            raise ValueError("Prepared package mismatch")
        helper = self.workspace / "NekoriEmojyUpdater.exe"
        shutil.copy2(child(self.root, "NekoriEmojyUpdater.exe"), helper)
        # Never execute an updater copied from the downloaded package before installation.
        if sha256(helper) != local["files"]["NekoriEmojyUpdater.exe"]:
            raise ValueError("Installed updater verification failed")
        self._cancelled()
        self.attempt = uuid.uuid4().hex
        handshake = self.workspace / "installer-ready"
        handshake.unlink(missing_ok=True)
        process = subprocess.Popen([str(helper), "--root", str(self.root), "--pid", str(os.getpid()), "--attempt", self.attempt], cwd=str(self.workspace))
        self.helper = process
        import time
        for _ in range(200):
            if self.cancel.is_set():
                self.cancel_install()
            status = self.install_status()
            if status.get('state') in {'failed', 'cancelled'}:
                raise RuntimeError(status.get('error') or 'Update cancelled')
            if status.get('state') == 'waiting_parent' and handshake.is_file():
                return self.attempt
            if process.poll() is not None:
                break
            time.sleep(0.1)
        self.cancel_install()
        raise RuntimeError("Updater did not become ready; application remains open")

    def cancel_install(self):
        if self.attempt:
            (self.workspace / ('cancel-' + self.attempt)).touch()

    def install_status(self):
        if not self.attempt:
            return {}
        try:
            state = json.loads((self.workspace / 'installer-status.json').read_text('utf-8'))
            if state.get('attempt') == self.attempt:
                return state
        except (OSError, ValueError):
            pass
        if self.helper is None:
            return {'state': 'failed', 'error': 'Updater could not start'}
        if self.helper is not None and self.helper.poll() is not None:
            return {'state': 'failed', 'error': 'Updater exited before completing the handoff'}
        return {}
