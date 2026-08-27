from __future__ import annotations

import csv
import io
import sqlite3
from pathlib import Path

import pytest

import database


def test_upsert_duplicate_progress_and_soft_delete(clean_database: Path) -> None:
    database.register_work_table("Park A", "Row 1", "Table 1", 2, "Tech A", "phone-1")

    scan_id, updated = database.save_scan(
        "Park A",
        "Row 1",
        "Table 1",
        "Lower",
        1,
        " sn-001 ",
        scanned_by="Tech A",
        device_id="phone-1",
        entry_method="SCANNER",
    )
    assert updated is False
    same_id, updated = database.save_scan(
        "Park A",
        "Row 1",
        "Table 1",
        "Lower",
        1,
        "SN-001-EDITED",
        scanned_by="Tech A",
        device_id="phone-1",
    )
    assert (same_id, updated) == (scan_id, True)

    with pytest.raises(ValueError, match="υπάρχει ήδη"):
        database.save_scan("Park A", "Row 1", "Table 1", "Lower", 2, "sn-001-edited")

    database.save_scan("Park A", "Row 1", "Table 1", "Lower", 2, status="EMPTY")
    progress = database.get_table_progress("Park A", "Row 1", "Table 1")
    assert progress["completed"] == 2
    assert progress["expected_total"] == 4
    assert progress["fraction"] == 0.5
    assert progress["status_counts"]["EMPTY"] == 1

    ok, message = database.delete_scan(scan_id, "Tech A", "phone-1")
    assert ok is True
    assert "tombstone" in message
    assert database.get_scan_by_id(scan_id)["deleted_at"] is not None
    assert database.get_scan_count() == 1
    assert {row["id"] for row in database.get_pending_scans()} == {scan_id, 2}


def test_structure_renames_are_transactional_and_work_without_scans(
    clean_database: Path,
) -> None:
    database.register_work_table("Park", "Row", "Table", 4)
    assert database.rename_table("Park", "Row", "Table", "Table 02")[0]
    assert database.rename_row("Park", "Row", "Row 02")[0]
    assert database.rename_park("Park", "Park 02")[0]

    tables = database.get_work_tables()
    assert len(tables) == 1
    assert tables[0]["park_name"] == "Park 02"
    assert tables[0]["row_num"] == "Row 02"
    assert tables[0]["table_num"] == "Table 02"


def test_old_database_is_migrated_without_losing_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "old.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE scans (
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
    conn.execute(
        """
        INSERT INTO scans (
            park_name, row_num, table_num, level, panel_num, serial_number
        ) VALUES ('Legacy Park', 'Row 1', 'Table 1', 'Lower', 3, 'LEGACY-SN')
        """
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(database, "DB_PATH", str(db_path))
    database.init_db()

    assert database.get_scan_count() == 1
    table = database.get_work_tables()[0]
    assert table["panels_per_level"] == 3
    migrated = database.get_all_scans()[0]
    assert migrated["serial_number"] == "LEGACY-SN"
    assert migrated["description"] == ""
    assert "deleted_at" in migrated


def test_structure_csv_import_is_atomic(clean_database: Path) -> None:
    valid = (
        b"park_name;row_num;table_num;panels_per_level\n"
        b"Park A;Row 1;Table 1;15\n"
        b"Park A;Row 1;Table 2;16\n"
    )
    assert database.import_work_tables_csv(valid, "Tech", "device") == 2
    assert len(database.get_work_tables()) == 2

    invalid = (
        b"park_name,row_num,table_num,panels_per_level\n"
        b"Park B,Row 1,Table 1,12\n"
        b"Park B,Row 1,Table 2,not-a-number\n"
    )
    with pytest.raises(ValueError, match="θετικός ακέραιος"):
        database.import_work_tables_csv(invalid)
    assert all(row["park_name"] != "Park B" for row in database.get_work_tables())


def test_migration_soft_deletes_and_audits_legacy_duplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "duplicates.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE scans (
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
    conn.executemany(
        """
        INSERT INTO scans (
            park_name, row_num, table_num, level, panel_num, serial_number
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            ("Park", "Row", "Table", "Lower", 1, "SERIAL-A"),
            ("Park", "Row", "Table", "Lower", 1, "SERIAL-B"),
            ("Park", "Row", "Table", "Lower", 2, "SERIAL-B"),
        ],
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(database, "DB_PATH", str(db_path))
    database.init_db()

    assert database.get_scan_count() == 2
    conn = sqlite3.connect(db_path)
    tombstones = conn.execute("SELECT COUNT(*) FROM scans WHERE deleted_at IS NOT NULL").fetchone()[
        0
    ]
    audit_count = conn.execute(
        "SELECT COUNT(*) FROM audit_log WHERE action = 'MIGRATION_SOFT_DELETE_DUPLICATE'"
    ).fetchone()[0]
    indexes = {row[1] for row in conn.execute("PRAGMA index_list(scans)")}
    conn.close()
    assert tombstones == 1
    assert audit_count == 1
    assert {"idx_scans_unique_position", "idx_scans_unique_serial"} <= indexes


def test_validation_and_safe_export_name(clean_database: Path) -> None:
    with pytest.raises(ValueError, match="μη εκτυπώσιμους"):
        database.save_scan("Park", "Row", "Table", "Lower", 1, "SN\nBAD")
    with pytest.raises(ValueError, match="latitude"):
        database.save_park_layout("Park", 91.0, 23.0)
    database.register_work_table("Park", "Row", "Table", 2)
    with pytest.raises(ValueError, match="ξεπερνά"):
        database.save_scan("Park", "Row", "Table", "Lower", 3, "SN-003")
    export_name = database.default_export_name("../unsafe", "../../exe")
    assert export_name.endswith(".exe")
    assert "/" not in export_name and "\\" not in export_name and ".." not in export_name


def test_panel_description_is_searchable_editable_and_exported(clean_database: Path) -> None:
    database.register_work_table("Park", "Row", "Table", 2)
    scan_id, _ = database.save_scan(
        "Park",
        "Row",
        "Table",
        "Lower",
        1,
        "SN-001",
        description="Σπασμένο connector MC4 — απαιτείται αντικατάσταση.",
    )

    assert database.search_scans("connector")[0]["id"] == scan_id
    assert database.get_table_progress("Park", "Row", "Table")["notes_count"] == 1

    ok, _ = database.update_scan_record(
        scan_id,
        "Park",
        "Row",
        "Table",
        "Lower",
        1,
        "SN-001",
        "VALID",
        description="Ο connector αντικαταστάθηκε.",
    )
    assert ok is True
    assert database.get_scan_by_id(scan_id)["description"] == "Ο connector αντικαταστάθηκε."

    rows = list(csv.DictReader(io.StringIO(database.export_csv_bytes().decode("utf-8-sig"))))
    assert rows[0]["description"] == "Ο connector αντικαταστάθηκε."

    with pytest.raises(ValueError, match="2000"):
        database.save_scan("Park", "Row", "Table", "Lower", 2, "SN-002", description="x" * 2001)
