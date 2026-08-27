from __future__ import annotations

from pathlib import Path

import flet as ft

import database
import Main


class FakePage:
    def __init__(self) -> None:
        self.controls: list[ft.Control] = []
        self.title = ""
        self.scroll = None
        self.padding = None
        self.horizontal_alignment = None

    def clean(self) -> None:
        self.controls.clear()

    def add(self, *controls: ft.Control) -> None:
        self.controls.extend(controls)


def _walk_controls(control: ft.Control):
    yield control
    content = getattr(control, "content", None)
    if isinstance(content, ft.Control):
        yield from _walk_controls(content)
    for child in getattr(control, "controls", []) or []:
        yield from _walk_controls(child)


def test_main_builds_lobby_without_runtime_error(clean_database: Path) -> None:
    database.register_work_table("Park", "Row 1", "Table 1", 15)
    database.save_scan("Park", "Row 1", "Table 1", "Lower", 1, "SN-001")
    page = FakePage()
    Main.main(page)  # type: ignore[arg-type]

    assert page.title == "SolarScanner"
    assert len(page.controls) == 1
    safe_area = page.controls[0]
    assert isinstance(safe_area, ft.SafeArea)
    assert isinstance(safe_area.content, ft.Container)
    assert isinstance(safe_area.content.content, ft.Column)
    heading = safe_area.content.content.controls[0]
    assert isinstance(heading, ft.Text)
    assert heading.value == "SolarScanner Lobby"


def test_legacy_upper_first_session_is_rejected(clean_database: Path) -> None:
    database.save_active_session(
        {
            "park_name": "Park",
            "row_num": "Row 1",
            "table_num": "Table 1",
            "panels_per_level": 15,
            "level": "Upper",
            "level_order": ["Upper", "Lower"],
            "level_index": 0,
            "current_panel": 1,
            "active": True,
            "screen": "scanning",
        }
    )

    Main.main(FakePage())  # type: ignore[arg-type]

    assert database.load_active_session() is None


def test_layout_screen_builds_upper_lower_preview(clean_database: Path) -> None:
    database.register_work_table("Park", "Row 1", "Table 1", 2)
    database.save_scan(
        "Park",
        "Row 1",
        "Table 1",
        "Upper",
        1,
        "SN-UPPER",
        description="Check cable",
    )
    page = FakePage()
    Main.main(page)  # type: ignore[arg-type]

    layout_button = next(
        control
        for control in _walk_controls(page.controls[0])
        if isinstance(control, ft.Button) and control.content == "Digital Twin"
    )
    layout_button.on_click(None)

    heading = page.controls[0].content.content.controls[0]
    assert heading.value == "Interactive Digital Twin"
    visible_text = [
        control.value
        for control in _walk_controls(page.controls[0])
        if isinstance(control, ft.Text)
    ]
    assert "Upper" in visible_text
    assert "Lower" in visible_text
