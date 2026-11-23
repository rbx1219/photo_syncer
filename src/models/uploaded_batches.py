from sqlalchemy import Column, Integer, Text, DateTime, func
from models.database import Base
from datetime import datetime

class UploadBatch(Base):
    __tablename__ = 'uploaded_batches'

    id = Column(Integer, primary_key=True, autoincrement=True)
    uploaded_by = Column(Text)
    upload_person = Column(Text, default='所有人')
    batch_number = Column(Integer, default=1)
    count = Column(Integer, default=0)  # 要求上傳的張數
    created_at = Column(DateTime(timezone=True), default=datetime.utcnow)
    status = Column(Text, default='pending')
    # 上傳結果：寫進 DB 才不會因為 pod 重啟、log 消失就查不到（見 models/__init__.py 的 ALTER）
    uploaded = Column(Integer)          # 實際進到相簿的張數
    failed_count = Column(Integer)
    error_summary = Column(Text)        # 例如「上傳 逾時（timeout）×17」，或整批失敗的原因
    failures = Column(Text)             # JSON：[[filename, 原因], ...]
    finished_at = Column(DateTime(timezone=True))
