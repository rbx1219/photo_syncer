"""批次結果寫進 DB（pod 重啟、log 消失後仍查得到失敗原因）。離線用 SQLite 跑。"""
import json
from unittest.mock import patch

import service.batch_service as bs
from models import UploadBatch
from models.database import SessionLocal


def _new_batch(person_id="13437", num_photos=200):
    with patch.object(bs, "authenticate"), \
         patch.object(bs, "get_user_info_service", return_value={"name": "tester"}), \
         patch.object(bs, "get_person", return_value={"list": [{"name": "暖"}]}) as gp:
        batch = bs.create_new_batch("auth", person_id, num_photos)
    return batch, gp


def test_new_batch_records_this_upload_person_and_count():
    batch, gp = _new_batch()
    assert batch.upload_person == "暖" and batch.count == 200 and batch.status == "pending"
    gp.assert_called_once_with("auth", "13437")


def test_finish_batch_stores_failures():
    batch, _ = _new_batch()
    failures = [("a.jpg", "上傳 逾時（timeout）")]
    assert bs.finish_batch(batch.id, "success", uploaded=199, failures=failures, error_summary="上傳 逾時（timeout） ×1")
    db = SessionLocal()
    try:
        row = db.get(UploadBatch, batch.id)
        assert (row.status, row.uploaded, row.failed_count) == ("success", 199, 1)
        assert json.loads(row.failures) == [["a.jpg", "上傳 逾時（timeout）"]]
        assert row.finished_at is not None
    finally:
        db.close()


def test_finish_batch_unknown_id():
    assert bs.finish_batch(999999, "failed") is False
