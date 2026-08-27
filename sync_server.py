"""Minimal central sync server for SolarScanner.

Run separately on an office/server computer:
    python -m pip install -r requirements-server.txt
    uvicorn sync_server:app --host 0.0.0.0 --port 8000

Then set the mobile app endpoint to:
    http://SERVER_IP:8000/api/scans/bulk

For production, place this behind HTTPS, authentication and a managed database.
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

DB_PATH = Path(os.getenv("SOLARSCANNER_CENTRAL_DB", Path(__file__).with_name("central_scans.db")))
API_KEY = os.getenv("SOLARSCANNER_API_KEY", "").strip()
app = FastAPI(title="SolarScanner Sync API", version="1.0.0")


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class ScanItem(StrictModel):
    id: int = Field(gt=0)
    park_name: str = Field(min_length=1, max_length=200)
    row_num: str = Field(min_length=1, max_length=200)
    table_num: str = Field(min_length=1, max_length=200)
    level: Literal["Lower", "Upper"]
    panel_num: int = Field(gt=0)
    serial_number: str = Field(default="", max_length=500)
    status: Literal["VALID", "EMPTY", "INACCESSIBLE", "DAMAGED_LABEL"]
    description: str = Field(default="", max_length=2000)
    scanned_by: str = Field(default="", max_length=200)
    entry_method: Literal["SCANNER", "MANUAL", "CAMERA", "STATUS_BUTTON"] = "MANUAL"
    scanned_at: str = Field(default="", max_length=50)
    updated_at: str = Field(default="", max_length=50)
    deleted_at: str | None = Field(default=None, max_length=50)

    @model_validator(mode="after")
    def validate_serial(self) -> ScanItem:
        self.park_name = self.park_name.strip()
        self.row_num = self.row_num.strip()
        self.table_num = self.table_num.strip()
        self.serial_number = self.serial_number.strip().upper()
        self.description = self.description.strip()
        if not self.park_name or not self.row_num or not self.table_num:
            raise ValueError("Park, Row and Table must not be blank")
        if self.status == "VALID" and not self.serial_number and not self.deleted_at:
            raise ValueError("VALID scans require a serial_number")
        if self.status in {"EMPTY", "INACCESSIBLE"}:
            self.serial_number = ""
        return self


class SyncPayload(StrictModel):
    device_id: str = Field(min_length=1, max_length=200)
    technician: str = Field(default="", max_length=200)
    sent_at: str = Field(default="", max_length=50)
    scans: list[ScanItem] = Field(max_length=500)

    @model_validator(mode="after")
    def validate_unique_local_ids(self) -> SyncPayload:
        local_ids = [scan.id for scan in self.scans]
        if len(local_ids) != len(set(local_ids)):
            raise ValueError("A sync batch must not contain duplicate local IDs")
        return self


def require_api_key(authorization: str | None = Header(default=None)) -> None:
    """Require a bearer token only when SOLARSCANNER_API_KEY is configured."""
    if not API_KEY:
        return
    expected = f"Bearer {API_KEY}"
    if authorization is None or not secrets.compare_digest(authorization, expected):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS scans (
            remote_id INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id TEXT NOT NULL,
            local_id INTEGER NOT NULL,
            park_name TEXT NOT NULL,
            row_num TEXT NOT NULL,
            table_num TEXT NOT NULL,
            level TEXT NOT NULL,
            panel_num INTEGER NOT NULL,
            serial_number TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            scanned_by TEXT NOT NULL DEFAULT '',
            entry_method TEXT NOT NULL DEFAULT '',
            scanned_at TEXT,
            updated_at TEXT,
            deleted_at TEXT,
            received_at TEXT NOT NULL,
            raw_json TEXT NOT NULL,
            UNIQUE(device_id, local_id)
        )
        """
    )
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(scans)")}
    if "deleted_at" not in columns:
        conn.execute("ALTER TABLE scans ADD COLUMN deleted_at TEXT")
    if "description" not in columns:
        conn.execute("ALTER TABLE scans ADD COLUMN description TEXT NOT NULL DEFAULT ''")
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_central_position
        ON scans(park_name, row_num, table_num, level, panel_num)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_central_serial
        ON scans(serial_number)
        """
    )
    conn.commit()
    return conn


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "time": datetime.now(timezone.utc).isoformat()}


@app.post("/api/scans/bulk", dependencies=[Depends(require_api_key)])
def receive_scans(payload: SyncPayload) -> dict[str, Any]:
    if not payload.scans:
        return {"accepted_ids": [], "count": 0, "conflicts": [], "conflict_count": 0}

    conn = connect()
    accepted: list[int] = []
    conflicts: list[dict[str, Any]] = []
    now = datetime.now(timezone.utc).isoformat()
    try:
        conn.execute("BEGIN IMMEDIATE")
        for scan in payload.scans:
            local_id = scan.id
            scan_data = scan.model_dump(mode="json")
            scan_conflicts: list[dict[str, Any]] = []
            if not scan.deleted_at:
                position_conflicts = conn.execute(
                    """
                    SELECT device_id, local_id, serial_number, status
                    FROM scans
                    WHERE device_id != ? AND park_name = ? AND row_num = ?
                      AND table_num = ? AND level = ? AND panel_num = ?
                      AND deleted_at IS NULL
                    """,
                    (
                        payload.device_id,
                        scan.park_name,
                        scan.row_num,
                        scan.table_num,
                        scan.level,
                        scan.panel_num,
                    ),
                ).fetchall()
                for conflict in position_conflicts:
                    scan_conflicts.append(
                        {
                            "type": "POSITION_CONFLICT",
                            "local_id": local_id,
                            "other_device_id": conflict["device_id"],
                            "other_local_id": conflict["local_id"],
                            "position": {
                                "park_name": scan.park_name,
                                "row_num": scan.row_num,
                                "table_num": scan.table_num,
                                "level": scan.level,
                                "panel_num": scan.panel_num,
                            },
                        }
                    )
                if scan.serial_number:
                    serial_conflicts = conn.execute(
                        """
                        SELECT device_id, local_id, park_name, row_num, table_num,
                               level, panel_num
                        FROM scans
                        WHERE device_id != ? AND UPPER(serial_number) = ?
                          AND deleted_at IS NULL
                          AND NOT (
                            park_name = ? AND row_num = ? AND table_num = ?
                            AND level = ? AND panel_num = ?
                          )
                        """,
                        (
                            payload.device_id,
                            scan.serial_number,
                            scan.park_name,
                            scan.row_num,
                            scan.table_num,
                            scan.level,
                            scan.panel_num,
                        ),
                    ).fetchall()
                    for conflict in serial_conflicts:
                        scan_conflicts.append(
                            {
                                "type": "SERIAL_CONFLICT",
                                "local_id": local_id,
                                "other_device_id": conflict["device_id"],
                                "other_local_id": conflict["local_id"],
                                "serial_number": scan.serial_number,
                            }
                        )
            if scan_conflicts:
                conflicts.extend(scan_conflicts)
                continue
            conn.execute(
                """
                INSERT INTO scans (
                    device_id, local_id, park_name, row_num, table_num, level,
                    panel_num, serial_number, status, description, scanned_by, entry_method,
                    scanned_at, updated_at, deleted_at, received_at, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(device_id, local_id) DO UPDATE SET
                    park_name=excluded.park_name,
                    row_num=excluded.row_num,
                    table_num=excluded.table_num,
                    level=excluded.level,
                    panel_num=excluded.panel_num,
                    serial_number=excluded.serial_number,
                    status=excluded.status,
                    description=excluded.description,
                    scanned_by=excluded.scanned_by,
                    entry_method=excluded.entry_method,
                    scanned_at=excluded.scanned_at,
                    updated_at=excluded.updated_at,
                    deleted_at=excluded.deleted_at,
                    received_at=excluded.received_at,
                    raw_json=excluded.raw_json
                """,
                (
                    payload.device_id,
                    local_id,
                    scan.park_name,
                    scan.row_num,
                    scan.table_num,
                    scan.level,
                    scan.panel_num,
                    scan.serial_number,
                    scan.status,
                    scan.description,
                    scan.scanned_by or payload.technician,
                    scan.entry_method,
                    scan.scanned_at,
                    scan.updated_at,
                    scan.deleted_at,
                    now,
                    json.dumps(scan_data, ensure_ascii=False, default=str),
                ),
            )
            accepted.append(local_id)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {
        "accepted_ids": accepted,
        "count": len(accepted),
        "conflicts": conflicts,
        "conflict_count": len(conflicts),
    }


@app.get("/api/scans", dependencies=[Depends(require_api_key)])
def list_scans(limit: int = 1000, include_deleted: bool = False) -> list[dict[str, Any]]:
    conn = connect()
    where = "" if include_deleted else "WHERE deleted_at IS NULL"
    rows = conn.execute(
        f"SELECT * FROM scans {where} ORDER BY remote_id DESC LIMIT ?",
        (min(max(limit, 1), 5000),),
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]
