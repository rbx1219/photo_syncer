from unittest.mock import patch, MagicMock

import pytest
from flask import Flask

import controllers.blacklist_controller as bc
import lib.synology_thumb as st


@pytest.fixture
def client():
    app = Flask(__name__)
    app.register_blueprint(bc.black_bp)
    return app.test_client()


def _db(in_blacklist):
    db = MagicMock()
    db.query.return_value.filter_by.return_value.first.return_value = object() if in_blacklist else None
    return db


def test_thumb_from_external_proxy_is_forbidden(client):
    r = client.get("/blacklist/thumb/1", environ_base={"REMOTE_ADDR": "192.168.50.163"})
    assert r.status_code == 403


def test_thumb_only_for_blacklisted(client):
    with patch.object(bc, "SessionLocal", return_value=_db(False)):
        r = client.get("/blacklist/thumb/1", environ_base={"REMOTE_ADDR": "10.42.0.5"})
    assert r.status_code == 404


def test_thumb_returns_jpeg(client):
    with patch.object(bc, "SessionLocal", return_value=_db(True)), \
         patch.object(st, "get_thumbnail", return_value=b"\xff\xd8jpeg") as g:
        r = client.get("/blacklist/thumb/7?size=m", environ_base={"REMOTE_ADDR": "10.42.0.5"})
    assert r.status_code == 200 and r.mimetype == "image/jpeg" and r.data == b"\xff\xd8jpeg"
    g.assert_called_once_with(7, "m")


def test_get_thumbnail_relogins_once_and_caches():
    st._cache.clear()
    st._token = "old"
    calls = {"fetch": 0}

    def fetch(item_id, size):
        calls["fetch"] += 1
        if calls["fetch"] == 1:
            raise PermissionError("expired")
        return b"img"

    with patch.object(st, "_login") as login, patch.object(st, "_fetch", side_effect=fetch):
        assert st.get_thumbnail(5) == b"img"
        assert st.get_thumbnail(5) == b"img"          # 第二次走快取
    assert login.call_count == 1 and calls["fetch"] == 2
