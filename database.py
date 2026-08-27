"""SQLite layer για το SolarScanner.

Η βάση παραμένει offline-first. Το init_db() κάνει ασφαλείς migrations,
οπότε μπορείς να κρατήσεις το παλιό solar_tracker.db χωρίς να χαθούν δεδομένα.
"""

from __future__ import annotations

import csv
import io
import json
import math
import os
import sqlite3
import sys
import tempfile
from datetime import datetime
from typing import Any


# Στο Android το Flet ορίζει durable app storage. Στο packaged Windows app
# χρησιμοποιούμε LocalAppData ώστε η βάση να μην γράφεται μέσα στο Program Files
# ή στον προσωρινό φάκελο του PyInstaller.
def _app_data_dir() -> str:
    flet_storage = os.getenv("FLET_APP_STORAGE_DATA")
    if flet_storage:
        return flet_storage
    if getattr(sys, "frozen", False):
        local_app_data = os.getenv("LOCALAPPDATA")
        if local_app_data:
            packaged_storage = os.path.join(local_app_data, "SolarScanner")
            os.makedirs(packaged_storage, exist_ok=True)
            return packaged_storage
    return os.getcwd()


APP_DATA_DIR = _app_data_dir()
DB_PATH = os.path.join(APP_DATA_DIR, "solar_tracker.db")

ALLOWED_LEVELS = {"Lower", "Upper"}
ALLOWED_STATUSES = {"VALID", "EMPTY", "INACCESSIBLE", "DAMAGED_LABEL"}
ALLOWED_ENTRY_METHODS = {"SCANNER", "MANUAL", "CAMERA", "STATUS_BUTTON"}
MAX_DESCRIPTION_LENGTH = 2000


def _validate_label(value: str, label: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError(f"Το {label} δεν μπορεί να είναι κενό.")
    if len(value) > 200:
        raise ValueError(f"Το {label} δεν μπορεί να ξεπερνά τους 200 χαρακτήρες.")
    if not value.isprintable():
        raise ValueError(f"Το {label} περιέχει μη εκτυπώσιμους χαρακτήρες.")
    return value


def _normalise_description(value: str) -> str:
    """Validate free-form field notes while allowing normal line breaks."""
    value = (value or "").strip()
    if len(value) > MAX_DESCRIPTION_LENGTH:
        raise ValueError(
            f"Οι παρατηρήσεις δεν μπορούν να ξεπερνούν τους {MAX_DESCRIPTION_LENGTH} χαρακτήρες."
        )
    if any(not char.isprintable() and char not in "\r\n\t" for char in value):
        raise ValueError("Οι παρατηρήσεις περιέχουν μη επιτρεπτούς χαρακτήρες.")
    return value


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def _normalise_scan_values(
    park_name: str,
    row_num: str,
    table_num: str,
    level: str,
    panel_num: int,
    serial_number: str,
    status: str,
    entry_method: str,
) -> tuple[str, str, str, str, int, str, str, str]:
    park_name = _validate_label(park_name, "Park")
    row_num = _validate_label(row_num, "Row")
    table_num = _validate_label(table_num, "Table")
    level = level.strip().title()
    status = status.strip().upper()
    entry_method = entry_method.strip().upper()
    serial_number = serial_number.strip().upper()

    if level not in ALLOWED_LEVELS:
        raise ValueError("Το level πρέπει να είναι Lower ή Upper.")
    if not isinstance(panel_num, int) or isinstance(panel_num, bool) or panel_num <= 0:
        raise ValueError("Το panel number πρέπει να είναι θετικός ακέραιος.")
    if status not in ALLOWED_STATUSES:
        raise ValueError(f"Μη υποστηριζόμενο status: {status}")
    if entry_method not in ALLOWED_ENTRY_METHODS:
        raise ValueError(f"Μη υποστηριζόμενος τρόπος εισαγωγής: {entry_method}")
    if status == "VALID" and not serial_number:
        raise ValueError("Το VALID panel χρειάζεται Serial Number.")
    if len(serial_number) > 500:
        raise ValueError("Το Serial Number δεν μπορεί να ξεπερνά τους 500 χαρακτήρες.")
    if serial_number and not serial_number.isprintable():
        raise ValueError("Το Serial Number περιέχει μη εκτυπώσιμους χαρακτήρες.")
    if status in {"EMPTY", "INACCESSIBLE"}:
        serial_number = ""

    return (
        park_name,
        row_num,
        table_num,
        level,
        panel_num,
        serial_number,
        status,
        entry_method,
    )


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def _ensure_column(conn: sqlite3.Connection, table: str, definition: str) -> None:
    name = definition.split()[0]
    if name not in _columns(conn, table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")


def _audit(
    conn: sqlite3.Connection,
    action: str,
    entity_type: str,
    entity_id: str = "",
    old_data: dict[str, Any] | None = None,
    new_data: dict[str, Any] | None = None,
    actor: str = "",
    device_id: str = "",
) -> None:
    conn.execute(
        """
        INSERT INTO audit_log (
            action, entity_type, entity_id, old_data, new_data, actor, device_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            action,
            entity_type,
            entity_id,
            json.dumps(old_data or {}, ensure_ascii=False, default=str),
            json.dumps(new_data or {}, ensure_ascii=False, default=str),
            actor,
            device_id,
        ),
    )


def _deduplicate_active_scans(conn: sqlite3.Connection) -> int:
    """Soft-delete legacy duplicates while preserving and auditing every row.

    Rows are considered newest-first. A row remains active only when neither
    its physical position nor its non-empty serial has already been retained.
    """
    rows = conn.execute(
        """
        SELECT * FROM scans
        WHERE deleted_at IS NULL
        ORDER BY id DESC
        """
    ).fetchall()
    seen_positions: set[tuple[str, str, str, str, int]] = set()
    seen_serials: set[str] = set()
    duplicate_count = 0
    for row in rows:
        position = (
            str(row["park_name"]),
            str(row["row_num"]),
            str(row["table_num"]),
            str(row["level"]),
            int(row["panel_num"]),
        )
        serial = str(row["serial_number"] or "").strip().upper()
        reason = ""
        if position in seen_positions:
            reason = "DUPLICATE_POSITION"
        elif serial and serial in seen_serials:
            reason = "DUPLICATE_SERIAL"

        if reason:
            old_data = dict(row)
            conn.execute(
                """
                UPDATE scans
                SET deleted_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP,
                    is_synced = 0
                WHERE id = ?
                """,
                (row["id"],),
            )
            new_row = conn.execute("SELECT * FROM scans WHERE id = ?", (row["id"],)).fetchone()
            _audit(
                conn,
                "MIGRATION_SOFT_DELETE_DUPLICATE",
                "scan",
                str(row["id"]),
                old_data=old_data,
                new_data={"reason": reason, **(dict(new_row) if new_row else {})},
                actor="system-migration",
            )
            duplicate_count += 1
            continue

        seen_positions.add(position)
        if serial:
            seen_serials.add(serial)
    return duplicate_count


def init_db() -> None:
    """Δημιουργεί/αναβαθμίζει όλους τους πίνακες χωρίς διαγραφή δεδομένων."""
    os.makedirs(APP_DATA_DIR, exist_ok=True)
    conn = _connect()

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS scans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            park_name TEXT NOT NULL,
            row_num TEXT NOT NULL,
            table_num TEXT NOT NULL,
            level TEXT NOT NULL,
            panel_num INTEGER NOT NULL,
            serial_number TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'VALID',
            scanned_by TEXT NOT NULL DEFAULT 'Tech_1',
            scanned_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            is_synced INTEGER NOT NULL DEFAULT 0
        )
        """
    )

    # Migrations για βάσεις που δημιουργήθηκαν από προηγούμενη έκδοση.
    _ensure_column(conn, "scans", "device_id TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "scans", "entry_method TEXT NOT NULL DEFAULT 'MANUAL'")
    _ensure_column(conn, "scans", "description TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "scans", "updated_at TIMESTAMP")
    _ensure_column(conn, "scans", "deleted_at TIMESTAMP")
    conn.execute(
        "UPDATE scans SET updated_at = COALESCE(updated_at, scanned_at, CURRENT_TIMESTAMP)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS work_tables (
            park_name TEXT NOT NULL,
            row_num TEXT NOT NULL,
            table_num TEXT NOT NULL,
            panels_per_level INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (park_name, row_num, table_num)
        )
        """
    )

    # Optional engineering/GIS coordinates for each table. NULL means
    # that SolarScanner should auto-place the table from Row/Table ordering.
    _ensure_column(conn, "work_tables", "row_order INTEGER")
    _ensure_column(conn, "work_tables", "table_order INTEGER")
    _ensure_column(conn, "work_tables", "origin_x_m REAL")
    _ensure_column(conn, "work_tables", "origin_y_m REAL")
    _ensure_column(conn, "work_tables", "azimuth_deg REAL")

    # Παλιά databases είχαν μόνο scans. Ανακατασκευάζουμε με ασφάλεια τη δομή
    # ώστε progress/layout/reporting να δουλεύουν μετά το migration.
    conn.execute(
        """
        INSERT OR IGNORE INTO work_tables (
            park_name, row_num, table_num, panels_per_level
        )
        SELECT park_name, row_num, table_num, MAX(panel_num)
        FROM scans
        WHERE deleted_at IS NULL
        GROUP BY park_name, row_num, table_num
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS park_layout (
            park_name TEXT PRIMARY KEY,
            origin_lat REAL,
            origin_lon REAL,
            azimuth_deg REAL NOT NULL DEFAULT 90.0,
            row_spacing_m REAL NOT NULL DEFAULT 8.0,
            table_spacing_m REAL NOT NULL DEFAULT 2.0,
            panel_width_m REAL NOT NULL DEFAULT 1.134,
            panel_height_m REAL NOT NULL DEFAULT 2.278,
            panel_gap_m REAL NOT NULL DEFAULT 0.02,
            level_gap_m REAL NOT NULL DEFAULT 0.10,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS app_state (
            state_key TEXT PRIMARY KEY,
            state_json TEXT NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS settings (
            setting_key TEXT PRIMARY KEY,
            setting_value TEXT NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            action TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            entity_id TEXT NOT NULL DEFAULT '',
            old_data TEXT NOT NULL DEFAULT '{}',
            new_data TEXT NOT NULL DEFAULT '{}',
            actor TEXT NOT NULL DEFAULT '',
            device_id TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )

    _deduplicate_active_scans(conn)

    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_scans_position
        ON scans (park_name, row_num, table_num, level, panel_num)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_scans_serial
        ON scans (serial_number)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_scans_sync
        ON scans (is_synced)
        """
    )
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_scans_unique_position
        ON scans (park_name, row_num, table_num, level, panel_num)
        WHERE deleted_at IS NULL
        """
    )
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_scans_unique_serial
        ON scans (UPPER(serial_number))
        WHERE deleted_at IS NULL AND serial_number != ''
        """
    )

    conn.execute("PRAGMA user_version = 3")
    conn.commit()
    conn.close()


def check_duplicate(serial_number: str, exclude_id: int | None = None) -> bool:
    serial_number = serial_number.strip().upper()
    if not serial_number:
        return False

    conn = _connect()
    if exclude_id is None:
        row = conn.execute(
            """
            SELECT id FROM scans
            WHERE UPPER(serial_number) = ? AND serial_number != ''
              AND deleted_at IS NULL
            LIMIT 1
            """,
            (serial_number,),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT id FROM scans
            WHERE UPPER(serial_number) = ? AND serial_number != '' AND id != ?
              AND deleted_at IS NULL
            LIMIT 1
            """,
            (serial_number, exclude_id),
        ).fetchone()
    conn.close()
    return row is not None


def register_work_table(
    park_name: str,
    row_num: str,
    table_num: str,
    panels_per_level: int,
    actor: str = "",
    device_id: str = "",
) -> None:
    park_name = _validate_label(park_name, "Park")
    row_num = _validate_label(row_num, "Row")
    table_num = _validate_label(table_num, "Table")
    if (
        not isinstance(panels_per_level, int)
        or isinstance(panels_per_level, bool)
        or panels_per_level <= 0
    ):
        raise ValueError("Τα panels ανά επίπεδο πρέπει να είναι θετικός ακέραιος.")
    conn = _connect()
    conn.execute("BEGIN IMMEDIATE")
    existing = conn.execute(
        """
        SELECT * FROM work_tables
        WHERE park_name = ? AND row_num = ? AND table_num = ?
        """,
        (park_name, row_num, table_num),
    ).fetchone()
    max_panel = conn.execute(
        """
        SELECT MAX(panel_num) AS maximum FROM scans
        WHERE park_name = ? AND row_num = ? AND table_num = ?
          AND deleted_at IS NULL
        """,
        (park_name, row_num, table_num),
    ).fetchone()["maximum"]
    if max_panel is not None and panels_per_level < int(max_panel):
        conn.close()
        raise ValueError(
            f"Υπάρχει ήδη καταχώρηση έως το Panel {max_panel}. "
            "Δεν μπορείς να ορίσεις μικρότερο πλήθος."
        )
    conn.execute(
        """
        INSERT INTO work_tables (park_name, row_num, table_num, panels_per_level)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(park_name, row_num, table_num)
        DO UPDATE SET panels_per_level = excluded.panels_per_level,
                      updated_at = CURRENT_TIMESTAMP
        """,
        (park_name, row_num, table_num, panels_per_level),
    )
    current = conn.execute(
        """
        SELECT * FROM work_tables
        WHERE park_name = ? AND row_num = ? AND table_num = ?
        """,
        (park_name, row_num, table_num),
    ).fetchone()
    _audit(
        conn,
        "UPDATE_TABLE_STRUCTURE" if existing else "CREATE_TABLE_STRUCTURE",
        "work_table",
        f"{park_name}/{row_num}/{table_num}",
        old_data=dict(existing) if existing else {},
        new_data=dict(current) if current else {},
        actor=actor,
        device_id=device_id,
    )
    conn.commit()
    conn.close()


def import_work_tables_csv(
    data: bytes,
    actor: str = "",
    device_id: str = "",
) -> int:
    """Atomically import Park/Row/Table structure from a UTF-8 CSV file."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("Το CSV πρέπει να είναι αποθηκευμένο ως UTF-8.") from exc
    if not text.strip():
        raise ValueError("Το CSV είναι κενό.")

    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    reader = csv.DictReader(io.StringIO(text), dialect=dialect)
    required = {"park_name", "row_num", "table_num", "panels_per_level"}
    fieldnames = {str(name).strip() for name in (reader.fieldnames or [])}
    missing = sorted(required - fieldnames)
    if missing:
        raise ValueError(f"Λείπουν στήλες από το CSV: {', '.join(missing)}")

    parsed: list[tuple[str, str, str, int]] = []
    seen: set[tuple[str, str, str]] = set()
    for line_number, row in enumerate(reader, start=2):
        normalised_row = {str(key).strip(): value for key, value in row.items()}
        try:
            park_name = _validate_label(str(normalised_row.get("park_name", "")), "Park")
            row_num = _validate_label(str(normalised_row.get("row_num", "")), "Row")
            table_num = _validate_label(str(normalised_row.get("table_num", "")), "Table")
        except ValueError as exc:
            raise ValueError(f"Γραμμή {line_number}: {exc}") from exc
        panels_text = str(normalised_row.get("panels_per_level", "")).strip()
        if not panels_text.isdigit() or int(panels_text) <= 0:
            raise ValueError(
                f"Γραμμή {line_number}: panels_per_level πρέπει να είναι θετικός ακέραιος."
            )
        key = (park_name, row_num, table_num)
        if key in seen:
            raise ValueError(
                f"Γραμμή {line_number}: διπλό Table {park_name}/{row_num}/{table_num}."
            )
        seen.add(key)
        parsed.append((*key, int(panels_text)))
    if not parsed:
        raise ValueError("Το CSV δεν περιέχει γραμμές δομής.")

    conn = _connect()
    conn.execute("BEGIN IMMEDIATE")
    try:
        for park_name, row_num, table_num, panels_per_level in parsed:
            maximum = conn.execute(
                """
                SELECT MAX(panel_num) AS maximum FROM scans
                WHERE park_name = ? AND row_num = ? AND table_num = ?
                  AND deleted_at IS NULL
                """,
                (park_name, row_num, table_num),
            ).fetchone()["maximum"]
            if maximum is not None and panels_per_level < int(maximum):
                raise ValueError(f"{park_name}/{row_num}/{table_num}: υπάρχει ήδη Panel {maximum}.")
            conn.execute(
                """
                INSERT INTO work_tables (
                    park_name, row_num, table_num, panels_per_level
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(park_name, row_num, table_num) DO UPDATE SET
                    panels_per_level = excluded.panels_per_level,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (park_name, row_num, table_num, panels_per_level),
            )
        _audit(
            conn,
            "IMPORT_STRUCTURE",
            "work_table",
            entity_id="csv",
            new_data={"table_count": len(parsed)},
            actor=actor,
            device_id=device_id,
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return len(parsed)


def get_scan_at_position(
    park_name: str,
    row_num: str,
    table_num: str,
    level: str,
    panel_num: int,
) -> dict[str, Any] | None:
    conn = _connect()
    row = conn.execute(
        """
        SELECT * FROM scans
        WHERE park_name = ? AND row_num = ? AND table_num = ?
          AND level = ? AND panel_num = ? AND deleted_at IS NULL
        ORDER BY id DESC LIMIT 1
        """,
        (park_name, row_num, table_num, level, panel_num),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def save_scan(
    park_name: str,
    row_num: str,
    table_num: str,
    level: str,
    panel_num: int,
    serial_number: str = "",
    status: str = "VALID",
    scanned_by: str = "Tech_1",
    device_id: str = "",
    entry_method: str = "MANUAL",
    description: str = "",
) -> tuple[int, bool]:
    """Upsert μίας φυσικής θέσης. Επιστρέφει (id, was_updated)."""
    (
        park_name,
        row_num,
        table_num,
        level,
        panel_num,
        serial_number,
        status,
        entry_method,
    ) = _normalise_scan_values(
        park_name,
        row_num,
        table_num,
        level,
        panel_num,
        serial_number,
        status,
        entry_method,
    )
    description = _normalise_description(description)

    conn = _connect()
    conn.execute("BEGIN IMMEDIATE")
    table_meta = conn.execute(
        """
        SELECT panels_per_level FROM work_tables
        WHERE park_name = ? AND row_num = ? AND table_num = ?
        """,
        (park_name, row_num, table_num),
    ).fetchone()
    if table_meta is not None and panel_num > int(table_meta["panels_per_level"]):
        conn.rollback()
        conn.close()
        raise ValueError(
            f"Το Panel {panel_num} ξεπερνά το δηλωμένο πλήθος "
            f"{table_meta['panels_per_level']} για αυτό το Table."
        )
    if serial_number:
        duplicate = conn.execute(
            """
            SELECT id FROM scans
            WHERE UPPER(serial_number) = ? AND serial_number != ''
              AND deleted_at IS NULL
              AND NOT (
                  park_name = ? AND row_num = ? AND table_num = ?
                  AND level = ? AND panel_num = ?
              )
            LIMIT 1
            """,
            (serial_number, park_name, row_num, table_num, level, panel_num),
        ).fetchone()
        if duplicate:
            conn.rollback()
            conn.close()
            raise ValueError("Το Serial Number υπάρχει ήδη σε άλλη θέση.")

    existing = conn.execute(
        """
        SELECT * FROM scans
        WHERE park_name = ? AND row_num = ? AND table_num = ?
          AND level = ? AND panel_num = ?
        ORDER BY (deleted_at IS NULL) DESC, id DESC LIMIT 1
        """,
        (park_name, row_num, table_num, level, panel_num),
    ).fetchone()

    old_data = dict(existing) if existing else None

    if existing:
        scan_id = int(existing["id"])
        conn.execute(
            """
            UPDATE scans
            SET serial_number = ?, status = ?, scanned_by = ?, device_id = ?,
                entry_method = ?, description = ?, scanned_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP, deleted_at = NULL, is_synced = 0
            WHERE id = ?
            """,
            (
                serial_number,
                status,
                scanned_by,
                device_id,
                entry_method,
                description,
                scan_id,
            ),
        )
        was_updated = True
        action = "UPDATE_SCAN"
    else:
        cur = conn.execute(
            """
            INSERT INTO scans (
                park_name, row_num, table_num, level, panel_num,
                serial_number, status, scanned_by, device_id, entry_method, description
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                park_name,
                row_num,
                table_num,
                level,
                panel_num,
                serial_number,
                status,
                scanned_by,
                device_id,
                entry_method,
                description,
            ),
        )
        scan_id = int(cur.lastrowid)
        was_updated = False
        action = "CREATE_SCAN"

    new_row = conn.execute("SELECT * FROM scans WHERE id = ?", (scan_id,)).fetchone()
    _audit(
        conn,
        action,
        "scan",
        str(scan_id),
        old_data=old_data,
        new_data=dict(new_row) if new_row else {},
        actor=scanned_by,
        device_id=device_id,
    )
    conn.commit()
    conn.close()
    return scan_id, was_updated


def get_all_scans() -> list[dict[str, Any]]:
    conn = _connect()
    rows = conn.execute(
        """
        SELECT s.*
        FROM scans AS s
        INNER JOIN (
            SELECT MAX(id) AS latest_id
            FROM scans
            WHERE deleted_at IS NULL
            GROUP BY park_name, row_num, table_num, level, panel_num
        ) AS latest ON s.id = latest.latest_id
        ORDER BY s.park_name, s.row_num, s.table_num,
                 CASE s.level WHEN 'Lower' THEN 0 ELSE 1 END,
                 s.panel_num
        """
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def search_scans(query: str) -> list[dict[str, Any]]:
    query = query.strip().casefold()
    rows = get_all_scans()
    if not query:
        return rows
    fields = (
        "serial_number",
        "park_name",
        "row_num",
        "table_num",
        "status",
        "scanned_by",
        "device_id",
        "entry_method",
        "description",
    )
    return [
        row for row in rows if any(query in str(row.get(field, "")).casefold() for field in fields)
    ]


def get_scan_by_id(scan_id: int) -> dict[str, Any] | None:
    conn = _connect()
    row = conn.execute("SELECT * FROM scans WHERE id = ?", (scan_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def update_scan_record(
    scan_id: int,
    park_name: str,
    row_num: str,
    table_num: str,
    level: str,
    panel_num: int,
    serial_number: str,
    status: str,
    scanned_by: str = "",
    device_id: str = "",
    entry_method: str = "MANUAL",
    description: str = "",
) -> tuple[bool, str]:
    try:
        (
            park_name,
            row_num,
            table_num,
            level,
            panel_num,
            serial_number,
            status,
            entry_method,
        ) = _normalise_scan_values(
            park_name,
            row_num,
            table_num,
            level,
            panel_num,
            serial_number,
            status,
            entry_method,
        )
        description = _normalise_description(description)
    except ValueError as exc:
        return False, str(exc)

    conn = _connect()
    conn.execute("BEGIN IMMEDIATE")
    old = conn.execute("SELECT * FROM scans WHERE id = ?", (scan_id,)).fetchone()
    if old is None:
        conn.close()
        return False, "Η εγγραφή δεν βρέθηκε."

    table_meta = conn.execute(
        """
        SELECT panels_per_level FROM work_tables
        WHERE park_name = ? AND row_num = ? AND table_num = ?
        """,
        (park_name, row_num, table_num),
    ).fetchone()
    if table_meta is not None and panel_num > int(table_meta["panels_per_level"]):
        conn.close()
        return (
            False,
            f"Το Panel {panel_num} ξεπερνά το δηλωμένο πλήθος "
            f"{table_meta['panels_per_level']} για αυτό το Table.",
        )

    if serial_number:
        duplicate = conn.execute(
            """
            SELECT id FROM scans
            WHERE UPPER(serial_number) = ? AND serial_number != '' AND id != ?
              AND deleted_at IS NULL
            LIMIT 1
            """,
            (serial_number, scan_id),
        ).fetchone()
        if duplicate:
            conn.close()
            return False, "Το Serial Number υπάρχει ήδη σε άλλη θέση."

    position_conflict = conn.execute(
        """
        SELECT id FROM scans
        WHERE park_name = ? AND row_num = ? AND table_num = ?
          AND level = ? AND panel_num = ? AND id != ? AND deleted_at IS NULL
        LIMIT 1
        """,
        (park_name, row_num, table_num, level, panel_num, scan_id),
    ).fetchone()
    if position_conflict:
        conn.close()
        return False, "Υπάρχει ήδη καταγραφή σε αυτή τη φυσική θέση."

    actor = scanned_by or old["scanned_by"]
    dev = device_id or old["device_id"]
    method = entry_method or old["entry_method"]

    conn.execute(
        """
        UPDATE scans
        SET park_name = ?, row_num = ?, table_num = ?, level = ?, panel_num = ?,
            serial_number = ?, status = ?, scanned_by = ?, device_id = ?,
            entry_method = ?, description = ?, updated_at = CURRENT_TIMESTAMP,
            deleted_at = NULL, is_synced = 0
        WHERE id = ?
        """,
        (
            park_name,
            row_num,
            table_num,
            level,
            panel_num,
            serial_number,
            status,
            actor,
            dev,
            method,
            description,
            scan_id,
        ),
    )
    new = conn.execute("SELECT * FROM scans WHERE id = ?", (scan_id,)).fetchone()
    _audit(
        conn,
        "EDIT_SCAN",
        "scan",
        str(scan_id),
        old_data=dict(old),
        new_data=dict(new) if new else {},
        actor=actor,
        device_id=dev,
    )
    conn.commit()
    conn.close()
    return True, "Η εγγραφή ενημερώθηκε."


def delete_scan(scan_id: int, actor: str = "", device_id: str = "") -> tuple[bool, str]:
    conn = _connect()
    old = conn.execute("SELECT * FROM scans WHERE id = ?", (scan_id,)).fetchone()
    if old is None:
        conn.close()
        return False, "Η εγγραφή δεν βρέθηκε."
    if old["deleted_at"] is not None:
        conn.close()
        return False, "Η εγγραφή έχει ήδη διαγραφεί."
    conn.execute(
        """
        UPDATE scans
        SET deleted_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP, is_synced = 0
        WHERE id = ?
        """,
        (scan_id,),
    )
    new = conn.execute("SELECT * FROM scans WHERE id = ?", (scan_id,)).fetchone()
    _audit(
        conn,
        "DELETE_SCAN",
        "scan",
        str(scan_id),
        old_data=dict(old),
        new_data=dict(new) if new else {},
        actor=actor,
        device_id=device_id,
    )
    conn.commit()
    conn.close()
    return True, "Η εγγραφή διαγράφηκε και θα συγχρονιστεί ως tombstone."


def _rename_common(
    where_sql: str,
    where_params: tuple[Any, ...],
    set_sql: str,
    set_params: tuple[Any, ...],
    entity_type: str,
    entity_id: str,
    actor: str = "",
    device_id: str = "",
) -> tuple[bool, str]:
    conn = _connect()
    before = [
        dict(r)
        for r in conn.execute(
            f"SELECT * FROM scans WHERE ({where_sql}) AND deleted_at IS NULL",
            where_params,
        )
    ]
    if not before:
        conn.close()
        return False, "Δεν βρέθηκαν εγγραφές."
    cur = conn.execute(
        f"""
        UPDATE scans
        SET {set_sql}, updated_at = CURRENT_TIMESTAMP, is_synced = 0
        WHERE ({where_sql}) AND deleted_at IS NULL
        """,
        set_params + where_params,
    )
    _audit(
        conn,
        f"RENAME_{entity_type.upper()}",
        entity_type,
        entity_id,
        old_data={"affected": before},
        new_data={"changed_rows": cur.rowcount, "set": set_sql},
        actor=actor,
        device_id=device_id,
    )
    conn.commit()
    conn.close()
    return True, f"Ενημερώθηκαν {cur.rowcount} εγγραφές."


def rename_park(
    old_name: str, new_name: str, actor: str = "", device_id: str = ""
) -> tuple[bool, str]:
    old_name = old_name.strip()
    try:
        new_name = _validate_label(new_name, "όνομα")
    except ValueError as exc:
        return False, str(exc)
    if old_name == new_name:
        return True, "Δεν έγινε αλλαγή."
    conn = _connect()
    conn.execute("BEGIN IMMEDIATE")
    exists = conn.execute(
        """
        SELECT 1 FROM work_tables WHERE park_name = ?
        UNION ALL
        SELECT 1 FROM scans WHERE park_name = ? AND deleted_at IS NULL
        LIMIT 1
        """,
        (old_name, old_name),
    ).fetchone()
    if not exists:
        conn.close()
        return False, "Δεν βρέθηκε το Park."
    conflict = conn.execute(
        """
        SELECT 1 FROM work_tables WHERE park_name = ?
        UNION ALL
        SELECT 1 FROM scans WHERE park_name = ? AND deleted_at IS NULL
        UNION ALL
        SELECT 1 FROM park_layout WHERE park_name = ?
        LIMIT 1
        """,
        (new_name, new_name, new_name),
    ).fetchone()
    if conflict:
        conn.close()
        return False, "Υπάρχει ήδη Park με αυτό το όνομα."
    scans_changed = conn.execute(
        """
        UPDATE scans SET park_name = ?, updated_at = CURRENT_TIMESTAMP, is_synced = 0
        WHERE park_name = ? AND deleted_at IS NULL
        """,
        (new_name, old_name),
    ).rowcount
    tables_changed = conn.execute(
        "UPDATE work_tables SET park_name = ? WHERE park_name = ?",
        (new_name, old_name),
    ).rowcount
    conn.execute(
        "UPDATE park_layout SET park_name = ? WHERE park_name = ?",
        (new_name, old_name),
    )
    _audit(
        conn,
        "RENAME_PARK",
        "park",
        old_name,
        old_data={"name": old_name},
        new_data={
            "name": new_name,
            "scans_changed": scans_changed,
            "tables_changed": tables_changed,
        },
        actor=actor,
        device_id=device_id,
    )
    conn.commit()
    conn.close()
    return True, f"Το Park μετονομάστηκε σε {new_name}."


def rename_row(
    park_name: str,
    old_name: str,
    new_name: str,
    actor: str = "",
    device_id: str = "",
) -> tuple[bool, str]:
    old_name = old_name.strip()
    try:
        new_name = _validate_label(new_name, "όνομα")
    except ValueError as exc:
        return False, str(exc)
    if old_name == new_name:
        return True, "Δεν έγινε αλλαγή."
    conn = _connect()
    conn.execute("BEGIN IMMEDIATE")
    exists = conn.execute(
        """
        SELECT 1 FROM work_tables WHERE park_name = ? AND row_num = ?
        UNION ALL
        SELECT 1 FROM scans
        WHERE park_name = ? AND row_num = ? AND deleted_at IS NULL
        LIMIT 1
        """,
        (park_name, old_name, park_name, old_name),
    ).fetchone()
    if not exists:
        conn.close()
        return False, "Δεν βρέθηκε η Row."
    conflict = conn.execute(
        """
        SELECT 1 FROM work_tables WHERE park_name = ? AND row_num = ?
        UNION ALL
        SELECT 1 FROM scans
        WHERE park_name = ? AND row_num = ? AND deleted_at IS NULL
        LIMIT 1
        """,
        (park_name, new_name, park_name, new_name),
    ).fetchone()
    if conflict:
        conn.close()
        return False, "Υπάρχει ήδη Row με αυτό το όνομα στο Park."
    scans_changed = conn.execute(
        """
        UPDATE scans SET row_num = ?, updated_at = CURRENT_TIMESTAMP, is_synced = 0
        WHERE park_name = ? AND row_num = ? AND deleted_at IS NULL
        """,
        (new_name, park_name, old_name),
    ).rowcount
    tables_changed = conn.execute(
        "UPDATE work_tables SET row_num = ? WHERE park_name = ? AND row_num = ?",
        (new_name, park_name, old_name),
    ).rowcount
    _audit(
        conn,
        "RENAME_ROW",
        "row",
        f"{park_name}/{old_name}",
        old_data={"name": old_name},
        new_data={
            "name": new_name,
            "scans_changed": scans_changed,
            "tables_changed": tables_changed,
        },
        actor=actor,
        device_id=device_id,
    )
    conn.commit()
    conn.close()
    return True, f"Η Row μετονομάστηκε σε {new_name}."


def rename_table(
    park_name: str,
    row_num: str,
    old_name: str,
    new_name: str,
    actor: str = "",
    device_id: str = "",
) -> tuple[bool, str]:
    old_name = old_name.strip()
    try:
        new_name = _validate_label(new_name, "όνομα")
    except ValueError as exc:
        return False, str(exc)
    if old_name == new_name:
        return True, "Δεν έγινε αλλαγή."
    conn = _connect()
    conn.execute("BEGIN IMMEDIATE")
    exists = conn.execute(
        """
        SELECT 1 FROM work_tables
        WHERE park_name = ? AND row_num = ? AND table_num = ?
        UNION ALL
        SELECT 1 FROM scans
        WHERE park_name = ? AND row_num = ? AND table_num = ?
          AND deleted_at IS NULL
        LIMIT 1
        """,
        (park_name, row_num, old_name, park_name, row_num, old_name),
    ).fetchone()
    if not exists:
        conn.close()
        return False, "Δεν βρέθηκε το Table."
    conflict = conn.execute(
        """
        SELECT 1 FROM work_tables
        WHERE park_name = ? AND row_num = ? AND table_num = ?
        UNION ALL
        SELECT 1 FROM scans
        WHERE park_name = ? AND row_num = ? AND table_num = ?
          AND deleted_at IS NULL
        LIMIT 1
        """,
        (park_name, row_num, new_name, park_name, row_num, new_name),
    ).fetchone()
    if conflict:
        conn.close()
        return False, "Υπάρχει ήδη Table με αυτό το όνομα στη Row."
    scans_changed = conn.execute(
        """
        UPDATE scans SET table_num = ?, updated_at = CURRENT_TIMESTAMP, is_synced = 0
        WHERE park_name = ? AND row_num = ? AND table_num = ?
          AND deleted_at IS NULL
        """,
        (new_name, park_name, row_num, old_name),
    ).rowcount
    tables_changed = conn.execute(
        """
        UPDATE work_tables SET table_num = ?
        WHERE park_name = ? AND row_num = ? AND table_num = ?
        """,
        (new_name, park_name, row_num, old_name),
    ).rowcount
    _audit(
        conn,
        "RENAME_TABLE",
        "table",
        f"{park_name}/{row_num}/{old_name}",
        old_data={"name": old_name},
        new_data={
            "name": new_name,
            "scans_changed": scans_changed,
            "tables_changed": tables_changed,
        },
        actor=actor,
        device_id=device_id,
    )
    conn.commit()
    conn.close()
    return True, f"Το Table μετονομάστηκε σε {new_name}."


def get_work_tables(park_name: str | None = None) -> list[dict[str, Any]]:
    """Return registered table structures, including optional layout overrides."""
    conn = _connect()
    if park_name:
        rows = conn.execute(
            """
            SELECT * FROM work_tables
            WHERE park_name = ?
            ORDER BY row_num, table_num
            """,
            (park_name,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM work_tables ORDER BY park_name, row_num, table_num"
        ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_scans_for_table(
    park_name: str,
    row_num: str,
    table_num: str,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Return a bounded page of active scans for a single physical table."""
    limit = min(max(int(limit), 1), 500)
    offset = max(int(offset), 0)
    conn = _connect()
    rows = conn.execute(
        """
        SELECT * FROM scans
        WHERE park_name = ? AND row_num = ? AND table_num = ?
          AND deleted_at IS NULL
        ORDER BY CASE level WHEN 'Lower' THEN 0 ELSE 1 END, panel_num
        LIMIT ? OFFSET ?
        """,
        (park_name, row_num, table_num, limit, offset),
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_scan_count() -> int:
    conn = _connect()
    count = conn.execute("SELECT COUNT(*) AS c FROM scans WHERE deleted_at IS NULL").fetchone()["c"]
    conn.close()
    return int(count)


def get_all_table_progress(park_name: str | None = None) -> list[dict[str, Any]]:
    """Return table metadata and progress in one query for a scalable lobby/report."""
    params: tuple[Any, ...] = ()
    park_filter = ""
    if park_name:
        park_filter = "WHERE wt.park_name = ?"
        params = (park_name,)
    conn = _connect()
    rows = conn.execute(
        f"""
        SELECT
            wt.*,
            COUNT(s.id) AS completed,
            SUM(CASE WHEN s.level = 'Lower' THEN 1 ELSE 0 END) AS lower_count,
            SUM(CASE WHEN s.level = 'Upper' THEN 1 ELSE 0 END) AS upper_count,
            SUM(CASE WHEN s.status = 'VALID' THEN 1 ELSE 0 END) AS valid_count,
            SUM(CASE WHEN s.status = 'EMPTY' THEN 1 ELSE 0 END) AS empty_count,
            SUM(CASE WHEN s.status = 'INACCESSIBLE' THEN 1 ELSE 0 END) AS inaccessible_count,
            SUM(CASE WHEN s.status = 'DAMAGED_LABEL' THEN 1 ELSE 0 END) AS damaged_count,
            SUM(CASE WHEN TRIM(COALESCE(s.description, '')) != '' THEN 1 ELSE 0 END) AS notes_count
        FROM work_tables AS wt
        LEFT JOIN scans AS s
          ON s.park_name = wt.park_name
         AND s.row_num = wt.row_num
         AND s.table_num = wt.table_num
         AND s.deleted_at IS NULL
        {park_filter}
        GROUP BY wt.park_name, wt.row_num, wt.table_num
        ORDER BY wt.park_name, wt.row_num, wt.table_num
        """,
        params,
    ).fetchall()
    conn.close()

    result: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        expected = int(item["panels_per_level"]) * 2
        completed = int(item["completed"] or 0)
        item["expected_total"] = expected
        item["fraction"] = completed / expected if expected else 0.0
        item["status_counts"] = {
            "VALID": int(item.pop("valid_count") or 0),
            "EMPTY": int(item.pop("empty_count") or 0),
            "INACCESSIBLE": int(item.pop("inaccessible_count") or 0),
            "DAMAGED_LABEL": int(item.pop("damaged_count") or 0),
        }
        item["lower"] = int(item.pop("lower_count") or 0)
        item["upper"] = int(item.pop("upper_count") or 0)
        item["notes_count"] = int(item.pop("notes_count") or 0)
        result.append(item)
    return result


def get_parks() -> list[str]:
    conn = _connect()
    rows = conn.execute(
        """
        SELECT park_name FROM work_tables
        UNION
        SELECT park_name FROM scans WHERE deleted_at IS NULL
        ORDER BY park_name
        """
    ).fetchall()
    conn.close()
    return [str(row["park_name"]) for row in rows]


def get_park_layout(park_name: str) -> dict[str, Any]:
    """Return layout settings, supplying safe defaults for a new park."""
    defaults: dict[str, Any] = {
        "park_name": park_name,
        "origin_lat": None,
        "origin_lon": None,
        "azimuth_deg": 90.0,
        "row_spacing_m": 8.0,
        "table_spacing_m": 2.0,
        "panel_width_m": 1.134,
        "panel_height_m": 2.278,
        "panel_gap_m": 0.02,
        "level_gap_m": 0.10,
    }
    conn = _connect()
    row = conn.execute("SELECT * FROM park_layout WHERE park_name = ?", (park_name,)).fetchone()
    conn.close()
    if row:
        defaults.update(dict(row))
    return defaults


def save_park_layout(
    park_name: str,
    origin_lat: float | None,
    origin_lon: float | None,
    azimuth_deg: float = 90.0,
    row_spacing_m: float = 8.0,
    table_spacing_m: float = 2.0,
    panel_width_m: float = 1.134,
    panel_height_m: float = 2.278,
    panel_gap_m: float = 0.02,
    level_gap_m: float = 0.10,
    actor: str = "",
    device_id: str = "",
) -> None:
    park_name = _validate_label(park_name, "Park")
    if (origin_lat is None) != (origin_lon is None):
        raise ValueError("Latitude και longitude πρέπει να ορίζονται μαζί.")
    if origin_lat is not None and (not math.isfinite(origin_lat) or not -90 <= origin_lat <= 90):
        raise ValueError("Το latitude πρέπει να είναι από -90 έως 90.")
    if origin_lon is not None and (not math.isfinite(origin_lon) or not -180 <= origin_lon <= 180):
        raise ValueError("Το longitude πρέπει να είναι από -180 έως 180.")
    dimensions = {
        "row_spacing_m": row_spacing_m,
        "table_spacing_m": table_spacing_m,
        "panel_width_m": panel_width_m,
        "panel_height_m": panel_height_m,
        "panel_gap_m": panel_gap_m,
        "level_gap_m": level_gap_m,
    }
    if any(not math.isfinite(value) or value <= 0 for value in dimensions.values()):
        raise ValueError("Όλες οι αποστάσεις και διαστάσεις πρέπει να είναι θετικές.")
    if not math.isfinite(azimuth_deg):
        raise ValueError("Το azimuth πρέπει να είναι έγκυρος αριθμός.")
    azimuth_deg %= 360
    conn = _connect()
    old = conn.execute("SELECT * FROM park_layout WHERE park_name = ?", (park_name,)).fetchone()
    conn.execute(
        """
        INSERT INTO park_layout (
            park_name, origin_lat, origin_lon, azimuth_deg, row_spacing_m,
            table_spacing_m, panel_width_m, panel_height_m, panel_gap_m, level_gap_m
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(park_name) DO UPDATE SET
            origin_lat = excluded.origin_lat,
            origin_lon = excluded.origin_lon,
            azimuth_deg = excluded.azimuth_deg,
            row_spacing_m = excluded.row_spacing_m,
            table_spacing_m = excluded.table_spacing_m,
            panel_width_m = excluded.panel_width_m,
            panel_height_m = excluded.panel_height_m,
            panel_gap_m = excluded.panel_gap_m,
            level_gap_m = excluded.level_gap_m,
            updated_at = CURRENT_TIMESTAMP
        """,
        (
            park_name,
            origin_lat,
            origin_lon,
            azimuth_deg,
            row_spacing_m,
            table_spacing_m,
            panel_width_m,
            panel_height_m,
            panel_gap_m,
            level_gap_m,
        ),
    )
    new = conn.execute("SELECT * FROM park_layout WHERE park_name = ?", (park_name,)).fetchone()
    _audit(
        conn,
        "UPDATE_LAYOUT",
        "park_layout",
        park_name,
        old_data=dict(old) if old else {},
        new_data=dict(new) if new else {},
        actor=actor,
        device_id=device_id,
    )
    conn.commit()
    conn.close()


def save_table_layout(
    park_name: str,
    row_num: str,
    table_num: str,
    origin_x_m: float | None,
    origin_y_m: float | None,
    azimuth_deg: float | None,
    row_order: int | None = None,
    table_order: int | None = None,
) -> None:
    conn = _connect()
    conn.execute(
        """
        UPDATE work_tables
        SET origin_x_m = ?, origin_y_m = ?, azimuth_deg = ?,
            row_order = ?, table_order = ?, updated_at = CURRENT_TIMESTAMP
        WHERE park_name = ? AND row_num = ? AND table_num = ?
        """,
        (
            origin_x_m,
            origin_y_m,
            azimuth_deg,
            row_order,
            table_order,
            park_name,
            row_num,
            table_num,
        ),
    )
    conn.commit()
    conn.close()


def get_table_progress(park_name: str, row_num: str, table_num: str) -> dict[str, Any]:
    conn = _connect()
    row = conn.execute(
        """
        SELECT
            wt.panels_per_level,
            COUNT(s.id) AS completed,
            SUM(CASE WHEN s.level = 'Lower' THEN 1 ELSE 0 END) AS lower_count,
            SUM(CASE WHEN s.level = 'Upper' THEN 1 ELSE 0 END) AS upper_count,
            SUM(CASE WHEN s.status = 'VALID' THEN 1 ELSE 0 END) AS valid_count,
            SUM(CASE WHEN s.status = 'EMPTY' THEN 1 ELSE 0 END) AS empty_count,
            SUM(CASE WHEN s.status = 'INACCESSIBLE' THEN 1 ELSE 0 END) AS inaccessible_count,
            SUM(CASE WHEN s.status = 'DAMAGED_LABEL' THEN 1 ELSE 0 END) AS damaged_count,
            SUM(CASE WHEN TRIM(COALESCE(s.description, '')) != '' THEN 1 ELSE 0 END) AS notes_count
        FROM work_tables AS wt
        LEFT JOIN scans AS s
          ON s.park_name = wt.park_name
         AND s.row_num = wt.row_num
         AND s.table_num = wt.table_num
         AND s.deleted_at IS NULL
        WHERE wt.park_name = ? AND wt.row_num = ? AND wt.table_num = ?
        GROUP BY wt.park_name, wt.row_num, wt.table_num
        """,
        (park_name, row_num, table_num),
    ).fetchone()
    conn.close()

    if row is None:
        return {
            "panels_per_level": 0,
            "expected_total": 0,
            "completed": 0,
            "lower": 0,
            "upper": 0,
            "fraction": 0.0,
            "status_counts": {},
            "notes_count": 0,
        }

    panels_per_level = int(row["panels_per_level"])
    expected_total = panels_per_level * 2
    completed = int(row["completed"] or 0)
    status_counts = {
        "VALID": int(row["valid_count"] or 0),
        "EMPTY": int(row["empty_count"] or 0),
        "INACCESSIBLE": int(row["inaccessible_count"] or 0),
        "DAMAGED_LABEL": int(row["damaged_count"] or 0),
    }

    return {
        "panels_per_level": panels_per_level,
        "expected_total": expected_total,
        "completed": completed,
        "lower": int(row["lower_count"] or 0),
        "upper": int(row["upper_count"] or 0),
        "fraction": (completed / expected_total) if expected_total else 0.0,
        "status_counts": status_counts,
        "notes_count": int(row["notes_count"] or 0),
    }


def save_active_session(state: dict[str, Any]) -> None:
    conn = _connect()
    conn.execute(
        """
        INSERT INTO app_state (state_key, state_json)
        VALUES ('active_session', ?)
        ON CONFLICT(state_key)
        DO UPDATE SET state_json = excluded.state_json,
                      updated_at = CURRENT_TIMESTAMP
        """,
        (json.dumps(state, ensure_ascii=False),),
    )
    conn.commit()
    conn.close()


def load_active_session() -> dict[str, Any] | None:
    conn = _connect()
    row = conn.execute(
        "SELECT state_json FROM app_state WHERE state_key = 'active_session'"
    ).fetchone()
    conn.close()
    if not row:
        return None
    try:
        return json.loads(row["state_json"])
    except json.JSONDecodeError:
        return None


def clear_active_session() -> None:
    conn = _connect()
    conn.execute("DELETE FROM app_state WHERE state_key = 'active_session'")
    conn.commit()
    conn.close()


def set_setting(key: str, value: str) -> None:
    conn = _connect()
    conn.execute(
        """
        INSERT INTO settings (setting_key, setting_value)
        VALUES (?, ?)
        ON CONFLICT(setting_key)
        DO UPDATE SET setting_value = excluded.setting_value,
                      updated_at = CURRENT_TIMESTAMP
        """,
        (key, value),
    )
    conn.commit()
    conn.close()


def get_setting(key: str, default: str = "") -> str:
    conn = _connect()
    row = conn.execute(
        "SELECT setting_value FROM settings WHERE setting_key = ?",
        (key,),
    ).fetchone()
    conn.close()
    return row["setting_value"] if row else default


def get_all_settings() -> dict[str, str]:
    conn = _connect()
    rows = conn.execute("SELECT setting_key, setting_value FROM settings").fetchall()
    conn.close()
    return {row["setting_key"]: row["setting_value"] for row in rows}


def get_pending_sync_count() -> int:
    conn = _connect()
    count = conn.execute("SELECT COUNT(*) AS c FROM scans WHERE is_synced = 0").fetchone()["c"]
    conn.close()
    return int(count)


def get_pending_scans(limit: int = 500) -> list[dict[str, Any]]:
    limit = min(max(int(limit), 1), 500)
    conn = _connect()
    rows = conn.execute(
        "SELECT * FROM scans WHERE is_synced = 0 ORDER BY id LIMIT ?", (limit,)
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def mark_scans_synced(scan_ids: list[int]) -> None:
    if not scan_ids:
        return
    placeholders = ",".join("?" for _ in scan_ids)
    conn = _connect()
    conn.execute(
        f"UPDATE scans SET is_synced = 1 WHERE id IN ({placeholders})",
        tuple(scan_ids),
    )
    conn.commit()
    conn.close()


def get_audit_log(limit: int = 100) -> list[dict[str, Any]]:
    conn = _connect()
    rows = conn.execute(
        "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def export_csv_bytes(
    park_name: str | None = None,
    row_num: str | None = None,
    table_num: str | None = None,
    only_pending: bool = False,
) -> bytes:
    clauses: list[str] = []
    params: list[Any] = []
    if park_name:
        clauses.append("park_name = ?")
        params.append(park_name)
    if row_num:
        clauses.append("row_num = ?")
        params.append(row_num)
    if table_num:
        clauses.append("table_num = ?")
        params.append(table_num)
    if only_pending:
        clauses.append("is_synced = 0")
    clauses.append("deleted_at IS NULL")

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    conn = _connect()
    rows = conn.execute(
        f"""
        WITH latest AS (
            SELECT MAX(id) AS latest_id
            FROM scans
            WHERE deleted_at IS NULL
            GROUP BY park_name, row_num, table_num, level, panel_num
        )
        SELECT s.id, s.park_name, s.row_num, s.table_num, s.level, s.panel_num,
               s.serial_number, s.status, s.description, s.scanned_by, s.device_id, s.entry_method,
               s.scanned_at, s.updated_at, s.is_synced
        FROM scans AS s
        INNER JOIN latest ON s.id = latest.latest_id
        {where.replace("park_name", "s.park_name").replace("row_num", "s.row_num").replace("table_num", "s.table_num").replace("is_synced", "s.is_synced")}
        ORDER BY s.park_name, s.row_num, s.table_num,
                 CASE s.level WHEN 'Lower' THEN 0 ELSE 1 END, s.panel_num
        """,
        tuple(params),
    ).fetchall()
    conn.close()

    output = io.StringIO()
    writer = csv.writer(output)
    headers = [
        "id",
        "park_name",
        "row_num",
        "table_num",
        "level",
        "panel_num",
        "serial_number",
        "status",
        "description",
        "scanned_by",
        "device_id",
        "entry_method",
        "scanned_at",
        "updated_at",
        "is_synced",
    ]
    writer.writerow(headers)
    for row in rows:
        writer.writerow([row[h] for h in headers])
    return output.getvalue().encode("utf-8-sig")


def backup_database_bytes() -> bytes:
    """Δημιουργεί συνεπές SQLite backup και επιστρέφει τα bytes του αρχείου."""
    source = _connect()
    fd, temp_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        with sqlite3.connect(temp_path) as destination:
            source.backup(destination)
        source.close()
        with open(temp_path, "rb") as file:
            return file.read()
    finally:
        source.close()
        if os.path.exists(temp_path):
            os.remove(temp_path)


def default_export_name(prefix: str, extension: str) -> str:
    prefix = (
        "".join(char if char.isalnum() or char in {"-", "_"} else "_" for char in prefix).strip("_")
        or "SolarScanner"
    )
    extension = "".join(char for char in extension.lower() if char.isalnum()) or "dat"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"{prefix}_{stamp}.{extension}"
