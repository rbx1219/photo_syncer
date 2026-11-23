from flask import Blueprint, request, jsonify
import json

from models import UploadBatch
from models.database import SessionLocal

batch_bp = Blueprint('batch_bp', __name__)

@batch_bp.route('/upload_batches', methods=['GET'])
def get_upload_batches():
    db = SessionLocal()
    try:
        new_batches = db.query(UploadBatch).order_by(UploadBatch.id.desc()).all()

        if not new_batches:
            return jsonify({"error": "No upload batches found"}), 404

        result = [{
            "batch_number": new_batch.batch_number,
            "name": new_batch.uploaded_by,
            "upload_person": new_batch.upload_person,
            "num_photos": new_batch.count,
            "id": new_batch.id,
            "status": new_batch.status,
            "created_at": new_batch.created_at.isoformat() if new_batch.created_at else None,
            "finished_at": new_batch.finished_at.isoformat() if new_batch.finished_at else None,
            "uploaded": new_batch.uploaded,
            "failed_count": new_batch.failed_count,
            "error_summary": new_batch.error_summary,
            "failures": json.loads(new_batch.failures) if new_batch.failures else [],
        } for new_batch in new_batches]

        return jsonify(result)
    finally:
        db.close()
