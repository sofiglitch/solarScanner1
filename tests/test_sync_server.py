from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import sync_server


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(sync_server, "DB_PATH", tmp_path / "central.db")
    monkeypatch.setattr(sync_server, "API_KEY", "test-secret")
    return TestClient(sync_server.app)


def _payload(device: str = "device-1", serial: str = "SN-001") -> dict:
    return {
        "device_id": device,
        "technician": "Tech 1",
        "scans": [
            {
                "id": 1,
                "park_name": "Park",
                "row_num": "Row 1",
                "table_num": "Table 1",
                "level": "Lower",
                "panel_num": 1,
                "serial_number": serial,
                "status": "VALID",
                "description": "Replace connector MC4",
                "entry_method": "SCANNER",
            }
        ],
    }


def test_sync_auth_idempotency_conflicts_and_tombstone(client: TestClient) -> None:
    assert client.post("/api/scans/bulk", json=_payload()).status_code == 401
    headers = {"Authorization": "Bearer test-secret"}

    first = client.post("/api/scans/bulk", json=_payload(), headers=headers)
    assert first.status_code == 200
    assert first.json()["accepted_ids"] == [1]
    stored = client.get("/api/scans", headers=headers).json()
    assert stored[0]["description"] == "Replace connector MC4"

    repeated = client.post("/api/scans/bulk", json=_payload(), headers=headers)
    assert repeated.status_code == 200
    assert repeated.json()["conflict_count"] == 0

    conflict = client.post(
        "/api/scans/bulk",
        json=_payload(device="device-2", serial="SN-OTHER"),
        headers=headers,
    )
    assert conflict.status_code == 200
    assert conflict.json()["accepted_ids"] == []
    assert conflict.json()["conflict_count"] == 1
    assert conflict.json()["conflicts"][0]["type"] == "POSITION_CONFLICT"
    active_after_conflict = client.get("/api/scans", headers=headers).json()
    assert {item["device_id"] for item in active_after_conflict} == {"device-1"}

    serial_conflict_payload = _payload(device="device-3", serial="SN-001")
    serial_conflict_payload["scans"][0]["panel_num"] = 2
    serial_conflict = client.post(
        "/api/scans/bulk",
        json=serial_conflict_payload,
        headers=headers,
    )
    assert serial_conflict.status_code == 200
    assert serial_conflict.json()["accepted_ids"] == []
    assert serial_conflict.json()["conflicts"][0]["type"] == "SERIAL_CONFLICT"

    deleted_payload = _payload()
    deleted_payload["scans"][0]["deleted_at"] = "2026-08-04T12:00:00+00:00"
    deleted = client.post("/api/scans/bulk", json=deleted_payload, headers=headers)
    assert deleted.status_code == 200

    active = client.get("/api/scans", headers=headers).json()
    assert all(item["device_id"] != "device-1" for item in active)
    all_rows = client.get("/api/scans?include_deleted=true", headers=headers).json()
    assert any(item["device_id"] == "device-1" for item in all_rows)


def test_sync_rejects_invalid_payload(client: TestClient) -> None:
    headers = {"Authorization": "Bearer test-secret"}
    invalid = _payload()
    invalid["scans"][0]["panel_num"] = 0
    response = client.post("/api/scans/bulk", json=invalid, headers=headers)
    assert response.status_code == 422

    with_extra_field = _payload()
    with_extra_field["scans"][0]["unexpected"] = "not allowed"
    response = client.post("/api/scans/bulk", json=with_extra_field, headers=headers)
    assert response.status_code == 422

    duplicate_ids = _payload()
    duplicate_ids["scans"].append(dict(duplicate_ids["scans"][0]))
    response = client.post("/api/scans/bulk", json=duplicate_ids, headers=headers)
    assert response.status_code == 422
