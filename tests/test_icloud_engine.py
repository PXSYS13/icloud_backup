"""Адаптер к icloudpd с настоящей библиотекой и поддельным сервером Apple (без сети)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
import requests

from icloud_engine import EngineError, ICloudPdEngine

APPLE_ID = "ivan@example.com"


def _response(status: int, body: object, url: str) -> requests.Response:
    r = requests.Response()
    r.status_code = status
    r.url = url
    r.headers["Content-Type"] = "application/json"
    r._content = (body if isinstance(body, str) else json.dumps(body)).encode("utf-8")
    r.request = requests.Request("POST", url).prepare()
    return r


@pytest.fixture
def apple(monkeypatch):
    """Подменяет сетевой запрос requests: answer(url, headers) → (код, тело)."""
    fake = SimpleNamespace(calls=[], answer=lambda url, headers: (404, {}))

    def request(self, method, url, **kwargs):
        headers = dict(kwargs.get("headers") or {})
        fake.calls.append((method, url, headers))
        return _response(*fake.answer(url, headers), url)

    monkeypatch.setattr(requests.Session, "request", request)
    monkeypatch.setattr("time.sleep", lambda s: None)
    return fake


def _signin(status_with_header: int, body: object):
    """Как настоящий Apple с декабря 2026: без X-Apple-Frame-Id вход получает 503."""
    def answer(url, headers):
        if url.endswith("/signin/init"):
            if not headers.get("X-Apple-Frame-Id"):
                return 503, "<html>503 Service Temporarily Unavailable</html>"
            return status_with_header, body
        return 404, {}
    return answer


def test_signin_sends_frame_id(tmp_path, apple):
    # 401 приходит только тем, кто прошёл проверку заголовка: значит, вход дошёл до пароля
    apple.answer = _signin(401, {"serviceErrors": [{"code": "-20101", "message": "wrong"}]})
    with pytest.raises(EngineError) as e:
        ICloudPdEngine(tmp_path).login(APPLE_ID, "secret-password")
    assert e.value.kind == "auth"
    init = [h for _, url, h in apple.calls if url.endswith("/signin/init")]
    assert init and all(h["X-Apple-Frame-Id"] == h["X-Apple-OAuth-State"] for h in init)


@pytest.mark.parametrize("status", [400, 409, 502])
def test_refused_signin_does_not_blame_password(tmp_path, apple, status):
    apple.answer = _signin(status, {"serviceErrors": [{"code": "-1", "message": "refused"}]})
    with pytest.raises(EngineError) as e:
        ICloudPdEngine(tmp_path).login(APPLE_ID, "secret-password")
    assert e.value.kind == "apple"
    assert "Пароль здесь ни при чём" in e.value.text


def test_signin_503_is_apple_outage(tmp_path, apple):
    apple.answer = lambda url, headers: (503, "<html>503</html>")
    with pytest.raises(EngineError) as e:
        ICloudPdEngine(tmp_path).login(APPLE_ID, "secret-password")
    assert e.value.kind == "apple"


def test_restore_without_session_is_quiet(tmp_path, apple):
    engine = ICloudPdEngine(tmp_path)
    engine._write_account(APPLE_ID)
    assert engine.restore() is False
    assert not [url for _, url, _ in apple.calls if "signin" in url]


def test_reauthenticate_without_password_means_expired(tmp_path):
    """icloudpd 1.36 без пароля бросает FailedLogin — это истёкшая сессия, а не пароль."""
    from pyicloud_ipd.exceptions import PyiCloudFailedLoginException

    def authenticate():
        raise PyiCloudFailedLoginException("no password was provided")

    engine = ICloudPdEngine(tmp_path)
    engine._icloud = SimpleNamespace(_validate_token=dict, authenticate=authenticate, data={})
    engine._state = "ok"
    with pytest.raises(EngineError) as e:
        engine.reauthenticate()
    assert e.value.kind == "expired"
    assert engine.account()["state"] == "none"


# ── медиатека ──

MASTER = {
    "recordName": "master-1", "recordType": "CPLMaster",
    "fields": {
        "filenameEnc": {"type": "STRING", "value": "IMG_0001.HEIC"},
        "itemType": {"value": "public.heic"},
        "resOriginalFileType": {"value": "public.heic"},
        "resOriginalRes": {"value": {"size": 7, "fileChecksum": "sum", "downloadURL": "https://cvws.icloud-content.com/a"}},
        "resOriginalVidComplFileType": {"value": "com.apple.quicktime-movie"},
        "resOriginalVidComplRes": {"value": {"size": 3, "fileChecksum": "mov", "downloadURL": "https://cvws.icloud-content.com/b"}},
    },
}
ASSET = {
    "recordName": "asset-1", "recordType": "CPLAsset",
    "fields": {"masterRef": {"value": {"recordName": "master-1"}}, "assetDate": {"value": 1700000000000}},
}


class FakeCloud:
    """Сервис фото: отвечает на проверку индексации, счётчик и список."""

    def __init__(self, states):
        self.states = list(states)
        self.checks = 0

    def post(self, url, data=None, headers=None):
        body = json.loads(data)
        if body.get("query", {}).get("recordType") == "CheckIndexingState":
            self.checks += 1
            state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
            out = {"records": [{"recordType": "CheckIndexingState", "fields": {"state": {"value": state}}}]}
        elif "batch" in body:
            out = {"batch": [{"records": [{"fields": {"itemCount": {"value": 1}}}]}]}
        else:
            rank = [f["fieldValue"]["value"] for f in body["query"]["filterBy"] if f["fieldName"] == "startRank"][0]
            out = {"records": [MASTER, ASSET] if rank == 0 else []}
        return SimpleNamespace(json=lambda: out, ok=True)


def _engine_with(tmp_path, cloud):
    from pyicloud_ipd.services.photos import PhotosService

    engine = ICloudPdEngine(tmp_path)
    service = PhotosService("https://ck.example", cloud, {}, check_indexing_state=False)
    engine._icloud = SimpleNamespace(photos=service)
    engine._state = "ok"
    return engine


def test_listing_waits_for_indexing_and_maps_live_photo(tmp_path, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    cloud = FakeCloud(["RUNNING", "FINISHED"])
    engine = _engine_with(tmp_path, cloud)
    assert engine.count() == 1
    [item] = list(engine.iter_items())
    assert cloud.checks == 2  # дождались FINISHED и больше не спрашивали
    assert (item.id, item.filename, item.kind, item.size) == ("master-1", "IMG_0001.HEIC", "live", 7)
    assert (item.live_filename, item.live_size) == ("IMG_0001.MOV", 3)
    assert item.created_ts == 1700000000


def test_unfinished_indexing_is_an_error_not_a_short_list(tmp_path, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    engine = _engine_with(tmp_path, FakeCloud(["RUNNING"]))
    with pytest.raises(EngineError) as e:
        engine.count()
    assert e.value.kind == "apple"
    assert "индексирует" in e.value.text


def test_open_stream_asks_for_the_rest_of_the_file(tmp_path):
    seen = {}
    session = SimpleNamespace(get=lambda url, headers=None, stream=None: seen.update(url=url, headers=headers))
    engine = ICloudPdEngine(tmp_path)
    engine._icloud = SimpleNamespace(photos=SimpleNamespace(session=session, ensure_indexing_checked=lambda: None))
    engine._state = "ok"
    engine.open_stream("https://cvws.icloud-content.com/a", 5)
    assert seen["headers"]["Range"] == "bytes=5-"
