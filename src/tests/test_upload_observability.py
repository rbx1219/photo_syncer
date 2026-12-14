"""背景上傳的失敗處理與告警（fix/upload-observability）。全部 mock，不打外部服務。"""
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

import lib.google as g
import service.upload_service as us
import utils.alert as alert


PHOTOS = [{"id": i, "filename": f"p{i}.jpg"} for i in range(6)]


def run_with_deadline(fn, seconds=20):
    """在 thread 裡跑 fn；超時代表卡死（舊版的問題），直接讓測試失敗。"""
    out = {}

    def target():
        try:
            out["result"] = fn()
        except BaseException as e:  # noqa: BLE001 - 交給呼叫端判斷
            out["error"] = e

    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(seconds)
    assert not t.is_alive(), "run_upload 卡住了"
    if "error" in out:
        raise out["error"]
    return out["result"]


@pytest.fixture
def upload_env(tmp_path):
    with patch.object(us, "DOWNLOAD_DIR", str(tmp_path)), \
         patch.object(us, "get_photos_upload_to_album", return_value={"photos": PHOTOS, "messages": []}), \
         patch.object(us, "download_photo") as dl, \
         patch.object(us, "upload_photo_bytes", side_effect=lambda creds, path: "tok-" + path) as up, \
         patch.object(us, "add_photos_to_album") as add:
        yield dl, up, add


def call_run_upload():
    return us.run_upload("auth", "creds", 1, None, len(PHOTOS), "galbum", "tok")


# ---------- run_upload ----------

def test_download_failure_does_not_hang_and_is_counted(upload_env):
    dl, _, _ = upload_env
    dl.side_effect = lambda auth, p, save_path: (_ for _ in ()).throw(RuntimeError("NAS 500")) if p["id"] == 2 else None
    result = run_with_deadline(call_run_upload)
    assert result["requested"] == 6
    assert result["uploaded"] == 5
    assert result["failed"] == ["p2.jpg"]
    assert result["failures"] == [("p2.jpg", "下載 RuntimeError: NAS 500")]


def test_slow_download_does_not_strand_uploaders(upload_env):
    # 舊版 uploader 在 queue 空 2 秒後就結束；下載比較慢時 photo_queue.join() 會永遠卡住
    dl, _, _ = upload_env
    dl.side_effect = lambda auth, p, save_path: time.sleep(2.5)
    result = run_with_deadline(call_run_upload)
    assert result["uploaded"] == 6 and result["failed"] == []


def test_upload_failure_is_counted(upload_env):
    _, up, _ = upload_env
    def flaky(creds, path):
        if path.endswith("/0_p0.jpg"):
            raise RuntimeError("Upload failed: 429")
        return "t"
    up.side_effect = flaky
    result = run_with_deadline(call_run_upload)
    assert result["uploaded"] == 5 and result["failed"] == ["p0.jpg"]


def test_everything_failing_raises(upload_env):
    dl, _, _ = upload_env
    dl.side_effect = RuntimeError("NAS down")
    with pytest.raises(us.UploadError):
        run_with_deadline(call_run_upload)


def test_add_to_album_failure_raises_instead_of_reporting_zero(upload_env):
    _, _, add = upload_env
    add.side_effect = RuntimeError("Failed to add media items: 500")
    with pytest.raises(us.UploadError) as ei:
        run_with_deadline(call_run_upload)
    assert isinstance(ei.value.__cause__, RuntimeError)
    assert "500" not in str(ei.value)  # 給使用者的訊息不夾帶 API 原始錯誤


def test_no_photos_raises(upload_env):
    with patch.object(us, "get_photos_upload_to_album", return_value={"photos": [], "messages": []}):
        with pytest.raises(us.UploadError):
            call_run_upload()


# ---------- _background_upload：狀態與通知 ----------

@pytest.fixture
def bg_env():
    with patch.object(us, "get_service", return_value=MagicMock()), \
         patch.object(us, "get_or_create_album", return_value="galbum"), \
         patch.object(us, "update_people_list"), \
         patch.object(us, "move_items_to_trash_album", return_value=False), \
         patch.object(us, "update_batch_status"), \
         patch.object(us, "finish_batch") as status, \
         patch.object(us, "notify_line", return_value=True) as line, \
         patch.object(us, "notify_admin") as admin:
        yield status, line, admin


def run_bg():
    us._background_upload("creds", "auth", "tok", "Album", 7, None, 6, time.time(), 42)


def final_status(status_mock):
    call = status_mock.call_args_list[-1]
    return call.args[:2]


def test_success_stays_success_even_if_line_notify_fails(bg_env):
    status, line, admin = bg_env
    line.return_value = False
    with patch.object(us, "run_upload", return_value={"requested": 6, "uploaded": 6, "failed": [], "failures": [], "messages": []}):
        run_bg()
    assert final_status(status) == (42, "success")
    admin.assert_not_called()


def test_partial_failure_is_success_with_warning(bg_env):
    status, line, admin = bg_env
    failures = [("a", "上傳 逾時（timeout）"), ("b", "上傳 逾時（timeout）")]
    with patch.object(us, "run_upload", return_value={"requested": 6, "uploaded": 4, "failed": ["a", "b"], "failures": failures, "messages": []}):
        run_bg()
    assert final_status(status) == (42, "success")
    assert status.call_args.kwargs == {"uploaded": 4, "failures": failures, "error_summary": "上傳 逾時（timeout） ×2"}
    assert "4/6" in line.call_args.args[1] and "逾時" in line.call_args.args[1]
    msg = admin.call_args.args[0]
    assert "上傳 逾時（timeout） ×2" in msg and "uploaded_batches.id = 42" in msg


def test_upload_error_marks_failed_and_alerts_admin(bg_env):
    status, line, admin = bg_env
    with patch.object(us, "run_upload", side_effect=us.UploadError("沒有可上傳的照片")):
        run_bg()
    assert final_status(status) == (42, "failed")
    assert status.call_args.kwargs["error_summary"] == "沒有可上傳的照片"
    assert "沒有可上傳的照片" in line.call_args.args[1]
    assert "第 42 批次" in admin.call_args.args[0]


def test_unexpected_error_marks_failed_and_alerts_admin(bg_env):
    status, _, admin = bg_env
    with patch.object(us, "run_upload", side_effect=KeyError("boom")):
        run_bg()
    assert final_status(status) == (42, "failed")
    assert "KeyError" in admin.call_args.args[0]


def test_oauth_failure_does_not_double_alert(bg_env):
    status, line, admin = bg_env
    with patch.object(us, "get_service", side_effect=g.GoogleAuthError("invalid_grant")):
        run_bg()
    assert final_status(status) == (42, "failed")
    line.assert_called_once()
    admin.assert_not_called()  # lib.google 自己會發（含重新授權步驟）


# ---------- lib.google.authenticate ----------

def test_missing_token_alerts_instead_of_waiting_for_browser(tmp_path):
    with patch.object(g, "TOKEN_PATH", str(tmp_path / "nope.pickle")), \
         patch.object(g, "InstalledAppFlow") as flow, \
         patch.object(g, "notify_admin") as admin:
        with pytest.raises(g.GoogleAuthError):
            g.authenticate()
    flow.from_client_secrets_file.assert_not_called()
    assert admin.call_args.kwargs["dedup_key"] == "google-oauth"
    assert "get_cred.py" in admin.call_args.args[0]


def test_refresh_failure_raises_auth_error():
    creds = MagicMock(expired=True, refresh_token="r")
    creds.refresh.side_effect = RuntimeError("invalid_grant")
    with patch.object(g, "notify_admin") as admin:
        with pytest.raises(g.GoogleAuthError):
            g.get_service(creds)
    admin.assert_called_once()


# ---------- utils.alert ----------

def test_scrub_removes_tokens_and_query_strings():
    raw = ("500 Server Error for url: https://nas:5001/webapi/entry.cgi/a.jpg?SynoToken=SECRET123&x=1 "
           "Authorization: Bearer ya29.ABC-def token=XYZ")
    out = alert.scrub(raw)
    for secret in ("SECRET123", "ya29.ABC-def", "XYZ"):
        assert secret not in out
    assert "https://nas:5001/webapi/entry.cgi/a.jpg" in out


def test_notify_admin_dedups_and_never_raises(monkeypatch):
    alert._last_alert.clear()
    monkeypatch.setenv("TG_URL", "http://tg.invalid/send")
    with patch.object(alert.requests, "post", side_effect=RuntimeError("down")) as post:
        alert.notify_admin("x", dedup_key="k")
        alert.notify_admin("x", dedup_key="k")
    assert post.call_count == 1


# ---------- 2026-11-23 第 145 批：上傳寫入逾時、batchCreate 個別失敗 ----------

def test_summarize_failures_groups_by_reason():
    f = [("a", "上傳 逾時（timeout）"), ("b", "下載 連線中斷（ConnectionError）"), ("c", "上傳 逾時（timeout）")]
    assert us.summarize_failures(f) == "上傳 逾時（timeout） ×2、下載 連線中斷（ConnectionError） ×1"


def test_describe_error_write_timeout():
    e = g.requests.ConnectionError(("Connection aborted.", TimeoutError("The write operation timed out")))
    assert g.describe_error(e) == "逾時（timeout）"
    assert g.describe_error(Exception("Upload failed: 429 - quota")) == "Google 回應 HTTP 429"


def _resp(code, text="tok"):
    r = MagicMock(status_code=code, text=text)
    return r


@pytest.fixture
def photo_file(tmp_path):
    p = tmp_path / "a.jpg"
    p.write_bytes(b"x")
    return str(p)


def test_upload_retries_write_timeout_then_succeeds(photo_file):
    timeout = g.requests.ConnectionError(("Connection aborted.", TimeoutError("The write operation timed out")))
    with patch.object(g.requests, "post", side_effect=[timeout, _resp(503), _resp(200, "tok-a")]) as post, \
         patch.object(g.time, "sleep") as sleep:
        assert g.upload_photo_bytes(MagicMock(token="t"), photo_file) == "tok-a"
    assert post.call_count == 3 and sleep.call_count == 2
    assert post.call_args.kwargs["timeout"][0] >= 60  # 寫入階段用的是第一個值


def test_upload_gives_up_after_attempts(photo_file):
    with patch.object(g.requests, "post", return_value=_resp(429, "quota")) as post, patch.object(g.time, "sleep"):
        with pytest.raises(Exception, match="429"):
            g.upload_photo_bytes(MagicMock(token="t"), photo_file)
    assert post.call_count == g.UPLOAD_ATTEMPTS


def test_upload_does_not_retry_client_error(photo_file):
    with patch.object(g.requests, "post", return_value=_resp(400, "bad")) as post, patch.object(g.time, "sleep"):
        with pytest.raises(Exception, match="400"):
            g.upload_photo_bytes(MagicMock(token="t"), photo_file)
    assert post.call_count == 1


def test_add_photos_reports_per_item_failures():
    body = {"newMediaItemResults": [
        {"uploadToken": "t1", "status": {"message": "Success"}},
        {"uploadToken": "t2", "status": {"code": 3, "message": "Failed: There was an error while trying to create this media item."}},
    ]}
    resp = MagicMock(status_code=200)
    resp.json.return_value = body
    with patch.object(g.requests, "post", return_value=resp):
        failures = g.add_photos_to_album(MagicMock(token="t"), "alb", {"a.jpg": "t1", "b.jpg": "t2"})
    assert failures == [("b.jpg", "加進相簿失敗：Failed: There was an error while trying to create this media item.")]


def test_album_item_failures_reduce_uploaded_count(upload_env):
    _, _, add = upload_env
    add.return_value = [("p3.jpg", "加進相簿失敗：x")]
    result = run_with_deadline(call_run_upload)
    assert result["uploaded"] == 5
    assert result["failures"] == [("p3.jpg", "加進相簿失敗：x")]


def test_duplicate_filenames_do_not_clobber_each_other(upload_env):
    """同一批兩張同名照片（IMG_9776.HEIC 事件）：暫存檔、upload token、Google 檔名各自獨立。"""
    dl, up, add = upload_env
    dupes = [{"id": 7, "filename": "IMG_9776.HEIC"}, {"id": 8, "filename": "IMG_9776.HEIC"}]
    def fake_download(auth, p, save_path):
        open(save_path, "w").write(str(p["id"]))
    dl.side_effect = fake_download
    up.side_effect = lambda creds, path: "tok-" + open(path).read()
    add.return_value = []
    with patch.object(us, "get_photos_upload_to_album", return_value={"photos": dupes, "messages": []}):
        result = run_with_deadline(lambda: us.run_upload("auth", "creds", 1, None, 2, "galbum", "tok"))
    assert result["uploaded"] == 2 and result["failed"] == []
    token_map = add.call_args.args[2]
    assert token_map == {7: "tok-7", 8: "tok-8"}
    assert add.call_args.kwargs["file_names"] == {7: "IMG_9776.HEIC", 8: "IMG_9776.HEIC"}


def test_add_photos_sends_real_file_names():
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"newMediaItemResults": [
        {"uploadToken": "t1", "status": {"message": "Success"}},
        {"uploadToken": "t2", "status": {"code": 3, "message": "bad"}}]}
    with patch.object(g.requests, "post", return_value=resp) as post:
        failures = g.add_photos_to_album(MagicMock(token="t"), "alb", {7: "t1", 8: "t2"},
                                         file_names={7: "IMG_9776.HEIC", 8: "IMG_9776.HEIC"})
    assert failures == [("IMG_9776.HEIC", "加進相簿失敗：bad")]
    sent = post.call_args.kwargs["json"]["newMediaItems"]
    assert [m["simpleMediaItem"]["fileName"] for m in sent] == ["IMG_9776.HEIC", "IMG_9776.HEIC"]


def test_all_album_items_failing_raises(upload_env):
    _, _, add = upload_env
    add.return_value = [(p["filename"], "加進相簿失敗：x") for p in PHOTOS]
    with pytest.raises(us.UploadError, match="加進相簿失敗"):
        run_with_deadline(call_run_upload)
