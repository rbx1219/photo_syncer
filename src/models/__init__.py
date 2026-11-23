from sqlalchemy import text

from .database import Base, engine
from .photo import Photo
from .album import Album
from .person import Person
from .exist_album import ExistAlbum
from .exist_person import ExistPerson
from .photo_blacklist import PhotoBlacklist
from .uploaded_batches import UploadBatch
from .sync_status import SyncStatus

Base.metadata.create_all(bind=engine)

# create_all 不會替既有的表加欄位；沒有 migration 工具，新欄位在這裡補（重複執行無害）
_ADDED_COLUMNS = {
    "uploaded_batches": [
        "uploaded INTEGER",
        "failed_count INTEGER",
        "error_summary TEXT",
        "failures TEXT",
        "finished_at TIMESTAMP WITH TIME ZONE",
    ],
}
if engine.dialect.name == "postgresql":
    with engine.begin() as conn:
        for table, columns in _ADDED_COLUMNS.items():
            for column in columns:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column}"))
