"""run_tool.wait_for_db：新 pod 啟動時 NetworkPolicy 還沒套用，DB 會短暫 Connection refused。"""
import socket
from unittest.mock import MagicMock, patch

import pytest

import run_tool


def test_no_pg_host_does_not_wait(monkeypatch):
    monkeypatch.delenv("PG_HOST", raising=False)
    with patch.object(socket, "create_connection") as conn:
        run_tool.wait_for_db()
    conn.assert_not_called()


def test_retries_until_db_reachable(monkeypatch):
    monkeypatch.setenv("PG_HOST", "photo-db-svc")
    refused = ConnectionRefusedError(111, "Connection refused")
    with patch.object(socket, "create_connection", side_effect=[refused, refused, MagicMock()]) as conn, \
         patch.object(run_tool.time, "sleep"):
        run_tool.wait_for_db(timeout=60)
    assert conn.call_count == 3
    assert conn.call_args.args[0] == ("photo-db-svc", 5432)


def test_gives_up_after_timeout(monkeypatch):
    monkeypatch.setenv("PG_HOST", "photo-db-svc")
    with patch.object(socket, "create_connection", side_effect=ConnectionRefusedError(111, "refused")), \
         patch.object(run_tool.time, "sleep"):
        with pytest.raises(ConnectionError, match="連不上 DB"):
            run_tool.wait_for_db(timeout=0)


def test_db_unreachable_fails_job_and_alerts(monkeypatch):
    monkeypatch.setattr(run_tool.sys, "argv", ["run_tool.py", "tools/photo_sync.py"])
    with patch.object(run_tool, "wait_for_db", side_effect=ConnectionError("連不上 DB")), \
         patch.object(run_tool, "notify") as notify, \
         patch.object(run_tool.runpy, "run_path") as run:
        with pytest.raises(SystemExit) as e:
            run_tool.main()
    assert e.value.code == 1
    run.assert_not_called()
    assert "連不上 DB" in notify.call_args.args[0]
