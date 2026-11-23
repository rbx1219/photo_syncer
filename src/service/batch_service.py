import json
from datetime import datetime, timezone

from models import UploadBatch
from models.database import SessionLocal
from service.user_service import get_user_info_service
from lib.google import authenticate
from lib.synology import get_person, login
import logging
import traceback

logging.basicConfig(filename="error.log", level=logging.ERROR, format="%(asctime)s - %(levelname)s - %(message)s")

def get_next_batch_number(db, username):
    last_batch = db.query(UploadBatch).filter(UploadBatch.uploaded_by == username)\
                                        .order_by(UploadBatch.batch_number.desc())\
                                        .first()
    if last_batch is None:
        next_batch_num = 1
    else:
        next_batch_num = last_batch.batch_number + 1
    return next_batch_num

def create_new_batch(auth, person_id=None, num_photos=None):
    """建立 pending 批次。

    upload_person / count 記的是「這次」要上傳的人物與張數。舊版用 exist_person_photos 裡
    最新一筆的人物、以及該表總筆數，所以第 145 批（暖 200 張）被記成「玄 402 張」。
    """
    db = SessionLocal()
    try:
        creds = authenticate()
        user_info = get_user_info_service(creds)
        user_name = user_info.get('name')
        if not user_name:
            raise ValueError("使用者名稱為空")

        person_name = get_person_name(auth, person_id) if person_id else '所有人'
        if not person_name:
            person_name = '未知'

        next_batch_num = get_next_batch_number(db, user_name)
        new_batch = UploadBatch(
            uploaded_by=user_name,
            batch_number=next_batch_num,
            count=int(num_photos) if num_photos else 0,
            upload_person=person_name,
            status="pending"
        )
        db.add(new_batch)
        db.commit()
        db.refresh(new_batch)
        logging.info("建立第 %s 批次（id %s）：%s 上傳 %s %s 張", next_batch_num, new_batch.id, user_name, person_name, new_batch.count)
        return new_batch
    except Exception as e:
        db.rollback()
        logging.error(f"建立新批次失敗: {e}")
        logging.error(traceback.format_exc())
        return None
    finally:
        db.close()

def update_batch_status(batch_id: int, status: str) -> bool:
    db = SessionLocal()
    try:
        batch = db.query(UploadBatch).filter(UploadBatch.id == batch_id).first()
        if not batch:
            logging.warning(f"找不到批次 ID {batch_id}，無法更新狀態")
            return False

        batch.status = status
        db.commit()
        logging.info(f"已將批次 ID {batch_id} 狀態更新為 {status}")
        return True
    except Exception as e:
        db.rollback()
        logging.error(f"更新批次狀態失敗：{e}")
        return False
    finally:
        db.close()  # ✅ 不要忘了關閉 session，避免 connection pool 滿

def finish_batch(batch_id, status, uploaded=None, failures=None, error_summary=None) -> bool:
    """寫入最終狀態與結果（成功張數、每張失敗的原因），之後不靠 log 也查得到。"""
    db = SessionLocal()
    try:
        batch = db.query(UploadBatch).filter(UploadBatch.id == batch_id).first()
        if not batch:
            logging.warning(f"找不到批次 ID {batch_id}，無法寫入結果")
            return False
        failures = failures or []
        batch.status = status
        batch.uploaded = uploaded
        batch.failed_count = len(failures)
        batch.error_summary = error_summary
        batch.failures = json.dumps(failures, ensure_ascii=False) if failures else None
        batch.finished_at = datetime.now(timezone.utc)
        db.commit()
        return True
    except Exception as e:
        db.rollback()
        logging.error(f"寫入批次結果失敗：{e}")
        return False
    finally:
        db.close()

def get_person_name(auth, person_id):
    try:
        person_data = get_person(auth, person_id)
        logging.error(f"取得 Person 資料: {person_data}")

        # 不檢查 'data'，改檢查 'list'
        if not person_data or 'list' not in person_data:
            raise ValueError("回傳資料缺少 'list' 欄位")

        if not person_data['list']:
            raise ValueError("'list' 是空的")

        name = person_data['list'][0].get('name')
        if not name:
            raise ValueError("回傳資料中 'name' 為空或不存在")

        return name

    except Exception as e:
        logging.error(f"取得 Person 名稱失敗: {e}")
        return '未知'
