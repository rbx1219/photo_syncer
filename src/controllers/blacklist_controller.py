import ipaddress
import logging
import os

from flask import Flask, Response, request, jsonify, Blueprint
from models.photo_blacklist import PhotoBlacklist
from models.photo import Photo
from sqlalchemy.sql import func
from models.database import SessionLocal
from config.config import Config
from lib import synology_thumb

# 對外的 nginx-proxy（.163）：從它轉進來的請求不給縮圖（照片內容不對外；admin-ui 在叢集內，不受影響）
PROXY_IPS = {ip for ip in os.getenv("PROXY_IPS", "192.168.50.163").split(",") if ip}

black_bp = Blueprint('black', __name__)

@black_bp.route('/blacklist_photo', methods=['POST'])
def blacklist_photo():
    data = request.get_json()
    photo_id = data.get('photo_id')
    reason = data.get('reason', '')

    if not photo_id:
        return jsonify({"error": "photo_id is required"}), 400

    db = SessionLocal()

    # 正確查詢方式：使用 session 來查
    existing = db.query(PhotoBlacklist).filter_by(photo_id=photo_id).first()
    if existing:
        db.close()
        return jsonify({"error": "photo_id already in blacklist"}), 400

    # 新增黑名單紀錄
    new_entry = PhotoBlacklist(photo_id=photo_id, reason=reason)
    db.add(new_entry)
    db.commit()
    db.close()

    return jsonify({"message": "Photo blacklisted successfully"}), 200

@black_bp.route('/blacklist', methods=['GET'])
def get_blacklist():
    db = SessionLocal()
    try:
        # records = db.query(PhotoBlacklist).all()
        query = (
            db.query(Photo)
            .join(PhotoBlacklist, PhotoBlacklist.photo_id == Photo.item_id)
            # .filter(~Photo.item_id.in_(db.query(PhotoBlacklist.photo_id)))
            # .filter(ExistPerson.person_id == person_id)
            .order_by(PhotoBlacklist.id.desc())          # 最近加的在前（原本是 random）
        )

        records = query.all()
        result = [{"photo_id": record.item_id, "url": Config.ALBUM_URL, "filename": record.filename,
                   "shooting_time": record.shooting_time.isoformat() if record.shooting_time else None}
                  for record in records]
        return jsonify(result), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        db.close()

@black_bp.route('/remove_blacklist', methods=['POST'])
def remove_blacklist():
    data = request.get_json()
    photo_id = data.get('photo_id')

    if not photo_id:
        return jsonify({"error": "photo_id is required"}), 400

    db = SessionLocal()

    # 正確查詢方式：使用 session 來查
    existing = db.query(PhotoBlacklist).filter_by(photo_id=photo_id).first()
    if not existing:
        db.close()
        return jsonify({"error": "photo_id not found in blacklist"}), 404

    # 刪除黑名單紀錄
    db.delete(existing)
    db.commit()
    db.close()

    return jsonify({"message": "Photo removed from blacklist successfully"}), 200

@black_bp.route('/blacklist/thumb/<int:photo_id>', methods=['GET'])
def blacklist_thumb(photo_id):
    """黑名單照片的縮圖（admin-ui 黑名單頁用）。只給黑名單裡的；從 .163 nginx（外網）來的一律 403。"""
    if request.remote_addr in PROXY_IPS:
        return jsonify({"error": "forbidden"}), 403
    db = SessionLocal()
    try:
        if not db.query(PhotoBlacklist).filter_by(photo_id=photo_id).first():
            return jsonify({"error": "不在黑名單裡"}), 404
    finally:
        db.close()
    size = request.args.get("size", "sm")
    try:
        data = synology_thumb.get_thumbnail(photo_id, size)
    except LookupError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        logging.error("黑名單縮圖失敗 %s: %s", photo_id, e)
        return jsonify({"error": f"{type(e).__name__}: {e}"}), 502
    return Response(data, mimetype="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})
