from __future__ import annotations

from pathlib import Path

import pytest

import database


@pytest.fixture
def clean_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_path = tmp_path / "solar_tracker.db"
    monkeypatch.setattr(database, "DB_PATH", str(db_path))
    database.init_db()
    return db_path
