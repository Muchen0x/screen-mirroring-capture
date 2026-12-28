"""SQLite (WAL mode) persistence repository for capture & recording history."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

log = logging.getLogger(__name__)

_STANDARD_COLUMNS = frozenset(
    {
        "id",
        "time",
        "url",
        "duration",
        "video_codec",
        "resolution",
        "fps",
        "audio_codec",
        "bitrate",
        "recorded",
        "output",
        "remark",
    }
)


class HistoryRepository:
    """Thread-safe SQLite WAL repository for capture history with one-time JSON migration."""

    def __init__(self, db_path: Path, *, max_records: int = 1000) -> None:
        self._db_path = Path(db_path)
        self._max_records = max(1, int(max_records))
        self._lock = threading.RLock()
        self._initialized = False

    @property
    def db_path(self) -> Path:
        return self._db_path

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(str(self._db_path), timeout=5.0, check_same_thread=False)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000;")
            if not self._initialized:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS capture_history (
                        id          INTEGER PRIMARY KEY AUTOINCREMENT,
                        time        TEXT NOT NULL,
                        url         TEXT NOT NULL,
                        duration    TEXT NOT NULL DEFAULT '未知',
                        video_codec TEXT NOT NULL DEFAULT '',
                        resolution  TEXT NOT NULL DEFAULT '',
                        fps         TEXT NOT NULL DEFAULT '',
                        audio_codec TEXT NOT NULL DEFAULT '',
                        bitrate     TEXT NOT NULL DEFAULT '',
                        recorded    INTEGER NOT NULL DEFAULT 0,
                        output      TEXT,
                        remark      TEXT NOT NULL DEFAULT '',
                        extra_json  TEXT NOT NULL DEFAULT '{}'
                    );
                    """
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_history_url ON capture_history(url);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_history_recorded ON capture_history(recorded);")
                conn.commit()
                self._initialized = True
            yield conn

    def close(self) -> None:
        """No-op: connections are scoped per operation so Windows temp dirs & backups never hit file locks."""
        return

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        rec: dict[str, Any] = {}
        raw_extra = row["extra_json"]
        if raw_extra:
            try:
                parsed = json.loads(raw_extra)
                if isinstance(parsed, dict):
                    rec.update(parsed)
            except Exception:
                pass
        rec.update(
            {
                "id": int(row["id"]),
                "time": str(row["time"] or ""),
                "url": str(row["url"] or ""),
                "duration": str(row["duration"] or "未知"),
                "video_codec": str(row["video_codec"] or ""),
                "resolution": str(row["resolution"] or ""),
                "fps": str(row["fps"] or ""),
                "audio_codec": str(row["audio_codec"] or ""),
                "bitrate": str(row["bitrate"] or ""),
                "recorded": bool(row["recorded"]),
                "output": row["output"],
                "remark": str(row["remark"] or ""),
            }
        )
        return rec

    @staticmethod
    def _dict_to_params(record: dict[str, Any], *, include_id: bool) -> tuple[Any, ...]:
        extra = {k: v for k, v in record.items() if k not in _STANDARD_COLUMNS}
        extra_json = json.dumps(extra, ensure_ascii=False) if extra else "{}"
        base = (
            str(record.get("time") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
            str(record.get("url") or ""),
            str(record.get("duration") or "未知"),
            str(record.get("video_codec") or ""),
            str(record.get("resolution") or ""),
            str(record.get("fps") or ""),
            str(record.get("audio_codec") or ""),
            str(record.get("bitrate") or ""),
            1 if record.get("recorded") else 0,
            record.get("output"),
            str(record.get("remark") or ""),
            extra_json,
        )
        if include_id:
            return (int(record["id"]), *base)
        return base

    def _trim_locked(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            DELETE FROM capture_history
            WHERE id NOT IN (
                SELECT id FROM capture_history ORDER BY id DESC LIMIT ?
            );
            """,
            (self._max_records,),
        )

    def migrate_from_json(self, json_path: Path) -> int:
        """Import records from a legacy history.json into an empty SQLite DB and keep a .migrated.bak backup."""
        with self._lock:
            if not json_path.is_file():
                return 0
            with self._session() as conn:
                count_row = conn.execute("SELECT COUNT(*) AS cnt FROM capture_history;").fetchone()
                if count_row is not None and int(count_row["cnt"]) > 0:
                    return 0
                try:
                    raw = json.loads(json_path.read_text(encoding="utf-8"))
                    records = raw.get("records", []) if isinstance(raw, dict) else []
                    if not isinstance(records, list):
                        return 0
                except Exception:
                    log.warning("Failed to read legacy history JSON %s during migration", json_path, exc_info=True)
                    return 0

                imported = 0
                with conn:
                    for rec in records[-self._max_records :]:
                        if not isinstance(rec, dict) or not rec.get("url"):
                            continue
                        rec_id = rec.get("id")
                        if isinstance(rec_id, int) and rec_id > 0:
                            conn.execute(
                                """
                                INSERT OR REPLACE INTO capture_history
                                (id, time, url, duration, video_codec, resolution, fps, audio_codec, bitrate, recorded, output, remark, extra_json)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                                """,
                                self._dict_to_params(rec, include_id=True),
                            )
                        else:
                            conn.execute(
                                """
                                INSERT INTO capture_history
                                (time, url, duration, video_codec, resolution, fps, audio_codec, bitrate, recorded, output, remark, extra_json)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                                """,
                                self._dict_to_params(rec, include_id=False),
                            )
                        imported += 1
                    self._trim_locked(conn)

            # Preserve legacy JSON safely as backup so migration does not run twice.
            bak = json_path.with_name(f"{json_path.name}.migrated.bak")
            try:
                if not bak.exists():
                    json_path.replace(bak)
                else:
                    json_path.unlink(missing_ok=True)
            except OSError:
                log.debug("Could not rename migrated history JSON %s", json_path, exc_info=True)
            log.info("已将 %d 条历史记录迁移至 SQLite (%s)", imported, self._db_path.name)
            return imported

    def list_records(self) -> list[dict[str, Any]]:
        with self._lock:
            with self._session() as conn:
                rows = conn.execute("SELECT * FROM capture_history ORDER BY id ASC;").fetchall()
                return [self._row_to_dict(r) for r in rows]

    def add_record(self, url: str, info: dict[str, Any], remark: str = "") -> dict[str, Any]:
        with self._lock:
            record: dict[str, Any] = {
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "url": url,
                "duration": info.get("duration", "未知"),
                "video_codec": info.get("video_codec", ""),
                "resolution": info.get("resolution", ""),
                "fps": info.get("fps", ""),
                "audio_codec": info.get("audio_codec", ""),
                "bitrate": info.get("bitrate", ""),
                "recorded": False,
                "output": None,
                "remark": remark,
            }
            with self._session() as conn:
                with conn:
                    cur = conn.execute(
                        """
                        INSERT INTO capture_history
                        (time, url, duration, video_codec, resolution, fps, audio_codec, bitrate, recorded, output, remark, extra_json)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        self._dict_to_params(record, include_id=False),
                    )
                    row_id = int(cur.lastrowid or 0)
                    self._trim_locked(conn)
            record["id"] = row_id
            return record

    def mark_recorded(self, url: str, output_path: str) -> dict[str, Any]:
        with self._lock:
            with self._session() as conn:
                unrec = conn.execute(
                    "SELECT * FROM capture_history WHERE url = ? AND recorded = 0 ORDER BY id DESC LIMIT 1;",
                    (url,),
                ).fetchone()
                if unrec is not None:
                    row_id = int(unrec["id"])
                    with conn:
                        conn.execute(
                            "UPDATE capture_history SET recorded = 1, output = ? WHERE id = ?;",
                            (output_path, row_id),
                        )
                    updated = self._row_to_dict(unrec)
                    updated["recorded"] = True
                    updated["output"] = output_path
                    return updated

                latest = conn.execute(
                    "SELECT * FROM capture_history WHERE url = ? ORDER BY id DESC LIMIT 1;",
                    (url,),
                ).fetchone()
                base = self._row_to_dict(latest) if latest is not None else {}
                new_rec: dict[str, Any] = {
                    **base,
                    "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "url": url,
                    "duration": base.get("duration", "未知"),
                    "video_codec": base.get("video_codec", ""),
                    "resolution": base.get("resolution", ""),
                    "fps": base.get("fps", ""),
                    "audio_codec": base.get("audio_codec", ""),
                    "bitrate": base.get("bitrate", ""),
                    "recorded": True,
                    "output": output_path,
                    "remark": base.get("remark", ""),
                }
                new_rec.pop("id", None)
                with conn:
                    cur = conn.execute(
                        """
                        INSERT INTO capture_history
                        (time, url, duration, video_codec, resolution, fps, audio_codec, bitrate, recorded, output, remark, extra_json)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        self._dict_to_params(new_rec, include_id=False),
                    )
                    new_rec["id"] = int(cur.lastrowid or 0)
                    self._trim_locked(conn)
                return new_rec

    def update_record(self, record_id: int, fields: dict[str, Any]) -> bool:
        with self._lock:
            with self._session() as conn:
                existing = conn.execute("SELECT * FROM capture_history WHERE id = ?;", (record_id,)).fetchone()
                if existing is None:
                    return False
                merged = self._row_to_dict(existing)
                merged.update(fields)
                merged["id"] = record_id
                params = self._dict_to_params(merged, include_id=False)
                with conn:
                    conn.execute(
                        """
                        UPDATE capture_history
                        SET time=?, url=?, duration=?, video_codec=?, resolution=?, fps=?,
                            audio_codec=?, bitrate=?, recorded=?, output=?, remark=?, extra_json=?
                        WHERE id=?;
                        """,
                        (*params, record_id),
                    )
                return True

    def delete_record(self, record_id: int) -> bool:
        with self._lock:
            with self._session() as conn:
                with conn:
                    cur = conn.execute("DELETE FROM capture_history WHERE id = ?;", (record_id,))
                return cur.rowcount > 0

    def replace_all(self, records: list[dict[str, Any]]) -> None:
        with self._lock:
            trimmed = records[-self._max_records :]
            with self._session() as conn:
                with conn:
                    conn.execute("DELETE FROM capture_history;")
                    for rec in trimmed:
                        if not isinstance(rec, dict):
                            continue
                        rec_id = rec.get("id")
                        if isinstance(rec_id, int) and rec_id > 0:
                            conn.execute(
                                """
                                INSERT OR REPLACE INTO capture_history
                                (id, time, url, duration, video_codec, resolution, fps, audio_codec, bitrate, recorded, output, remark, extra_json)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                                """,
                                self._dict_to_params(rec, include_id=True),
                            )
                        else:
                            conn.execute(
                                """
                                INSERT INTO capture_history
                                (time, url, duration, video_codec, resolution, fps, audio_codec, bitrate, recorded, output, remark, extra_json)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                                """,
                                self._dict_to_params(rec, include_id=False),
                            )
