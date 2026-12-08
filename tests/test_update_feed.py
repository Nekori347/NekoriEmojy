
import json
import time
from unittest.mock import patch

import pytest

from services.update_feed import ASSET_NAME, REPOSITORY, build_latest
from services.update_service import API_URL, RELEASES_URL, UpdateFailure, UpdateService


CDN = "https://release-assets.githubusercontent.com/example?temporary=not-saved"
ALIAS = RELEASES_URL + "/latest/download/latest.json"
LATEST = RELEASES_URL + "/latest"


def asset(tag, name="latest.json"):
    return f"{RELEASES_URL}/download/{tag}/{name}"


class Reply:
    def __init__(self, status, *, headers=None, payload=None, body=None):
        self.status_code = status
        self.headers = headers or {}
        self.payload = payload
        self.body = body

    def __enter__(self): return self

    def __exit__(self, *args): pass

    def json(self): return self.payload

    def iter_content(self, chunk_size):
        yield self.body if self.body is not None else json.dumps(self.payload).encode()


def redirect(url):
    return Reply(302, headers={"Location": url})


def descriptor(version):
    return build_latest(repository=REPOSITORY, version=version, filename=ASSET_NAME.format(version=version),
                        size=100, sha256="a" * 64, notes="Release", release_date="2026-12-08")


def drive(routes):
    pending = iter(routes)
    requests = []

    def call(url, **kw):
        expected, value = next(pending)
        assert url == expected
        assert kw.get("allow_redirects") is False
        requests.append((url, kw))
        return value

    return patch("services.update_service.requests.get", side_effect=call), requests


@pytest.fixture
def service(tmp_path):
    (tmp_path / "version.json").write_text('{"version":"0.2.7"}', encoding="utf-8")
    return UpdateService(tmp_path)


def test_200_304_and_changed_tag_have_separate_validators(service):
    tag = "v0.2.9"
    cache = service.discovery_cache
    responder, requests = drive([
        (ALIAS, redirect(asset(tag))), (asset(tag), redirect(CDN)),
        (CDN, Reply(200, headers={"ETag": '"tag-29"'}, payload=descriptor("0.2.9"))),
        (ALIAS, redirect(asset(tag))), (asset(tag), redirect(CDN)), (CDN, Reply(304)),
        (ALIAS, redirect(asset("v0.2.10"))), (asset("v0.2.10"), redirect(CDN)),
        (CDN, Reply(200, payload=descriptor("0.2.10"))),
    ])
    with responder:
        first = service.check()
        assert service.cached_release() == first
        restart = UpdateService(service.root)
        restart.discovery_cache = json.loads(json.dumps(cache))
        assert restart.cached_release() == first
        assert restart.check() == first
        assert restart.check()["version"] == "0.2.10"
        assert "temporary=" not in json.dumps(restart.discovery_cache)
    assert [r[1]["headers"].get("If-None-Match") for r in requests] == [
        None, None, None, None, '"tag-29"', '"tag-29"', None, None, None]


def test_304_without_validated_bound_cache_fails(service):
    tag = "v0.2.9"
    responder, _ = drive([(ALIAS, redirect(asset(tag))), (asset(tag), Reply(304))])
    with responder, pytest.raises(UpdateFailure) as error:
        service.check()
    assert error.value.kind == "discover"


def test_alias_404_requires_public_tag_then_exact_legacy_receipt(service):
    tag = "v0.2.8"
    legacy = dict(version="0.2.8", channel="stable",
                  files={ASSET_NAME.format(version="0.2.8"): {"bytes": 100, "sha256": "a" * 64}})
    responder, requests = drive([
        (ALIAS, Reply(404)), (LATEST, redirect(RELEASES_URL + "/tag/" + tag)),
        (asset(tag), Reply(404)), (asset(tag, "RELEASE_INFO.json"), redirect(CDN)),
        (CDN, Reply(200, payload=legacy)),
    ])
    with responder:
        assert service.check()["version"] == "0.2.8"
    assert len(requests) == 5
    assert API_URL not in [r[0] for r in requests]


def test_legacy_403_backoff_persists_and_skips_rest_not_static(service):
    tag = "v0.2.8"
    legacy_missing = [
        (ALIAS, Reply(404)), (LATEST, redirect(RELEASES_URL + "/tag/" + tag)),
        (asset(tag), Reply(404)), (asset(tag, "RELEASE_INFO.json"), Reply(404)),
    ]
    reset = int(time.time() + 600)
    responder, requests = drive([
        *legacy_missing, (API_URL, Reply(403, headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset)})),
        *legacy_missing,
        (ALIAS, redirect(asset("v0.2.9"))), (asset("v0.2.9"), Reply(200, payload=descriptor("0.2.9"))),
    ])
    with responder:
        with pytest.raises(UpdateFailure) as error:
            service.check()
        assert error.value.retry_at == reset
        restart = UpdateService(service.root)
        restart.discovery_cache = json.loads(json.dumps(service.discovery_cache))
        with pytest.raises(UpdateFailure) as blocked:
            restart.check()
        assert blocked.value.retry_at == reset
        assert restart.check()["version"] == "0.2.9"
    assert [r[0] for r in requests].count(API_URL) == 1


@pytest.mark.parametrize("mode", ["alias_503", "html", "foreign_redirect", "new_missing", "cdn_404", "catalog_404"])
def test_unverified_feed_errors_never_trigger_rest(service, mode):
    tag = "v0.2.9"
    routes = {
        "alias_503": [(ALIAS, Reply(503))],
        "html": [(ALIAS, redirect(asset(tag))), (asset(tag), Reply(200, body=b"<HTML>bad</HTML>"))],
        "foreign_redirect": [(ALIAS, redirect("https://example.org/latest.json"))],
        "new_missing": [(ALIAS, redirect(asset(tag))), (asset(tag), Reply(404))],
        "cdn_404": [(ALIAS, redirect(asset(tag))), (asset(tag), redirect(CDN)), (CDN, Reply(404))],
        "catalog_404": [(ALIAS, Reply(404)), (LATEST, Reply(404))],
    }[mode]
    responder, requests = drive(routes)
    with responder, pytest.raises(UpdateFailure):
        service.check()
    assert API_URL not in [r[0] for r in requests]


def test_last_modified_used_in_absence_of_etag(service):
    tag = "v0.2.9"
    stamp = "Tue, 08 Dec 2026 01:27:12 GMT"
    responder, requests = drive([
        (ALIAS, redirect(asset(tag))), (asset(tag), Reply(200, headers={"Last-Modified": stamp},
                                                          payload=descriptor("0.2.9"))),
        (ALIAS, redirect(asset(tag))), (asset(tag), Reply(304)),
    ])
    with responder:
        assert service.check() == service.check()
    assert requests[-1][1]["headers"]["If-Modified-Since"] == stamp


def test_download_rejects_foreign_redirect_before_requesting_it(service):
    version = "0.2.9"
    url = asset("v" + version, ASSET_NAME.format(version=version))
    responder, requests = drive([(url, redirect("https://example.org/external.zip"))])
    with responder, pytest.raises(UpdateFailure) as failure:
        with service._download_response(dict(version=version, url=url)):
            pytest.fail("foreign download URL must not be opened")
    assert failure.value.kind == "verify"
    assert len(requests) == 1
