from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import database
import geo_layout
import reporting


def _seed_installation() -> None:
    database.register_work_table("Park/Unsafe", "Row 1", "Table 1", 2)
    database.save_scan(
        "Park/Unsafe",
        "Row 1",
        "Table 1",
        "Lower",
        1,
        "SN-001",
        description="Replace connector MC4",
    )
    database.save_scan("Park/Unsafe", "Row 1", "Table 1", "Lower", 2, status="EMPTY")
    database.save_scan("Park/Unsafe", "Row 1", "Table 1", "Upper", 1, "SN-003")
    database.save_scan(
        "Park/Unsafe",
        "Row 1",
        "Table 1",
        "Upper",
        2,
        status="INACCESSIBLE",
    )
    database.save_park_layout("Park/Unsafe", 38.0, 23.0, azimuth_deg=90)


def test_reports_and_bundle_are_valid_and_safely_named(clean_database: Path) -> None:
    _seed_installation()
    xlsx = reporting.generate_excel_report_bytes()
    pdf = reporting.generate_pdf_report_bytes()
    bundle = reporting.generate_report_bundle_bytes()

    assert xlsx.startswith(b"PK")
    assert pdf.startswith(b"%PDF")
    with zipfile.ZipFile(io.BytesIO(xlsx)) as workbook:
        workbook_xml = b"".join(workbook.read(name) for name in workbook.namelist())
    assert b"Replace connector MC4" in workbook_xml
    with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
        names = archive.namelist()
        assert any(name.endswith(".csv") for name in names)
        assert any(name.endswith(".xlsx") for name in names)
        assert any(name.endswith(".pdf") for name in names)
        assert all(".." not in name for name in names)
        assert "digital-twin/Park_Unsafe_Digital_Twin.html" in names
        assert not any(name.endswith((".geojson", ".kml")) for name in names)
        csv_name = next(name for name in names if name.endswith(".csv"))
        assert "Replace connector MC4" in archive.read(csv_name).decode("utf-8-sig")


def test_layout_uses_compass_azimuth_and_exports_polygons(clean_database: Path) -> None:
    _seed_installation()
    panels = geo_layout.build_panel_layout("Park/Unsafe")
    first, second = panels[0], panels[1]
    assert second["local_x_m"] > first["local_x_m"]
    assert abs(second["local_y_m"] - first["local_y_m"]) < 0.01

    geojson = json.loads(geo_layout.geojson_bytes("Park/Unsafe"))
    assert geojson["features"][0]["geometry"]["type"] == "Polygon"
    assert geojson["features"][0]["properties"]["description"] == "Replace connector MC4"
    kml = geo_layout.kml_bytes("Park/Unsafe").decode()
    assert "<Polygon>" in kml
    assert "Replace connector MC4" in kml
    html = geo_layout.map_html_bytes("Park/Unsafe").decode()
    assert geo_layout.STATUS_COLORS["VALID"] in html
    assert 'class="panel-card"' in html
    assert 'class="panel-pair"' in html
    assert 'class="table-card"' in html
    assert "showPanelDetails" in html
    assert 'id="detail-notes"' in html
    assert "Upper" in html and "Lower" in html
    assert html.index("Upper") < html.index("Lower")
    assert "leaflet" not in html.casefold()
    assert "https://" not in html


def test_digital_twin_stacks_later_rows_above_and_pairs_panels(
    clean_database: Path,
) -> None:
    database.register_work_table("Park", "Row 1", "Table 1", 2)
    database.register_work_table("Park", "Row 1", "Table 2", 2)
    database.register_work_table("Park", "Row 2", "Table 1", 2)

    html = geo_layout.map_html_bytes("Park").decode()

    assert html.index("Row 2") < html.index("Row 1")
    row_one = html[html.index("Row 1") :]
    assert row_one.index("Table 1") < row_one.index("Table 2")
    assert html.count('class="panel-pair"') == 6
    first_pair = html[html.index('class="panel-pair"') :]
    assert first_pair.index("Upper") < first_pair.index("Lower")


def test_excel_and_html_treat_field_data_as_data(clean_database: Path) -> None:
    database.register_work_table("Park", "Row", "Table", 2)
    database.save_scan("Park", "Row", "Table", "Lower", 1, "=2+2")
    database.save_scan(
        "Park",
        "Row",
        "Table",
        "Lower",
        2,
        "</script><img src=x onerror=alert(1)>",
    )
    database.save_park_layout("Park", 38.0, 23.0)

    xlsx = reporting.generate_excel_report_bytes()
    with zipfile.ZipFile(io.BytesIO(xlsx)) as workbook:
        sheet_xml = b"".join(
            workbook.read(name)
            for name in workbook.namelist()
            if name.startswith("xl/worksheets/sheet")
        )
    assert b"<f>" not in sheet_xml

    html_report = geo_layout.map_html_bytes("Park").decode()
    assert "</script><img" not in html_report
    assert "&lt;/script&gt;&lt;img" in html_report.casefold()
