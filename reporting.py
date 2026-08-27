"""Excel, PDF and complete report-bundle generation for SolarScanner."""

from __future__ import annotations

import html
import io
import os
import re
import zipfile
from collections import Counter, defaultdict
from datetime import datetime
from typing import Any

import xlsxwriter
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    Flowable,
    KeepTogether,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from database import (
    export_csv_bytes,
    get_all_scans,
    get_all_table_progress,
    get_audit_log,
    get_work_tables,
)
from geo_layout import (
    STATUS_COLORS,
    build_panel_layout,
    map_html_bytes,
    natural_key,
)


def _scope_match(
    row: dict[str, Any],
    park_name: str | None,
    row_num: str | None,
    table_num: str | None,
    only_pending: bool = False,
) -> bool:
    if park_name and row.get("park_name") != park_name:
        return False
    if row_num and row.get("row_num") != row_num:
        return False
    if table_num and row.get("table_num") != table_num:
        return False
    return not (only_pending and int(row.get("is_synced", 0)) != 0)


def _filtered_scans(
    park_name: str | None = None,
    row_num: str | None = None,
    table_num: str | None = None,
    only_pending: bool = False,
) -> list[dict[str, Any]]:
    return [
        row
        for row in get_all_scans()
        if _scope_match(row, park_name, row_num, table_num, only_pending)
    ]


def _filtered_tables(
    park_name: str | None = None,
    row_num: str | None = None,
    table_num: str | None = None,
) -> list[dict[str, Any]]:
    return [
        row
        for row in get_work_tables(park_name)
        if _scope_match(row, park_name, row_num, table_num)
    ]


def scope_label(
    park_name: str | None = None,
    row_num: str | None = None,
    table_num: str | None = None,
) -> str:
    parts = [part for part in (park_name, row_num, table_num) if part]
    return " / ".join(parts) if parts else "All installations"


def _safe_sheet_name(value: str) -> str:
    for char in "[]:*?/\\":
        value = value.replace(char, "-")
    return value[:31] or "Sheet"


def _safe_archive_name(value: str) -> str:
    """Keep user-entered Park/Row/Table names inside the generated ZIP."""
    value = re.sub(r"[^\w.-]+", "_", value, flags=re.UNICODE).strip("._")
    return value[:100] or "installation"


def generate_excel_report_bytes(
    park_name: str | None = None,
    row_num: str | None = None,
    table_num: str | None = None,
    only_pending: bool = False,
) -> bytes:
    scans = _filtered_scans(park_name, row_num, table_num, only_pending)
    tables = _filtered_tables(park_name, row_num, table_num)
    output = io.BytesIO()
    workbook = xlsxwriter.Workbook(
        output,
        {
            "in_memory": True,
            "strings_to_formulas": False,
            "strings_to_urls": False,
        },
    )
    workbook.set_properties(
        {
            "title": f"SolarScanner report - {scope_label(park_name, row_num, table_num)}",
            "subject": "PV panel serial number register",
            "author": "SolarScanner",
            "company": "SolarScanner",
            "comments": "Generated offline by SolarScanner.",
        }
    )

    title_fmt = workbook.add_format(
        {"bold": True, "font_size": 18, "font_color": "#17324D", "align": "center"}
    )
    section_fmt = workbook.add_format(
        {"bold": True, "font_size": 12, "font_color": "#FFFFFF", "bg_color": "#17324D", "border": 1}
    )
    header_fmt = workbook.add_format(
        {
            "bold": True,
            "font_color": "#FFFFFF",
            "bg_color": "#2F75B5",
            "border": 1,
            "align": "center",
        }
    )
    text_fmt = workbook.add_format({"border": 1, "valign": "top"})
    center_fmt = workbook.add_format({"border": 1, "align": "center", "valign": "vcenter"})
    percent_fmt = workbook.add_format({"border": 1, "num_format": "0%", "align": "center"})
    kpi_label = workbook.add_format({"bold": True, "bg_color": "#D9EAF7", "border": 1})
    kpi_value = workbook.add_format({"bold": True, "font_size": 14, "align": "center", "border": 1})

    # Summary
    ws = workbook.add_worksheet("Summary")
    ws.set_column("A:A", 26)
    ws.set_column("B:B", 22)
    ws.merge_range("A1:F1", "SolarScanner Installation Report", title_fmt)
    ws.merge_range(
        "A2:F2",
        scope_label(park_name, row_num, table_num),
        workbook.add_format({"align": "center", "italic": True}),
    )
    ws.write("A4", "Generated", kpi_label)
    ws.write("B4", datetime.now().strftime("%Y-%m-%d %H:%M:%S"), kpi_value)

    status_counts = Counter(row["status"] for row in scans)
    parks = {row["park_name"] for row in scans}
    rows_set = {(row["park_name"], row["row_num"]) for row in scans}
    tables_set = {(row["park_name"], row["row_num"], row["table_num"]) for row in scans}
    expected = sum(int(t["panels_per_level"]) * 2 for t in tables)
    completed = len(scans)
    kpis = [
        ("Parks", len(parks)),
        ("Rows", len(rows_set)),
        ("Tables", len(tables_set)),
        ("Expected positions", expected),
        ("Recorded positions", completed),
        ("Completion", completed / expected if expected else 0),
        ("VALID", status_counts.get("VALID", 0)),
        ("EMPTY", status_counts.get("EMPTY", 0)),
        ("INACCESSIBLE", status_counts.get("INACCESSIBLE", 0)),
        ("DAMAGED LABEL", status_counts.get("DAMAGED_LABEL", 0)),
        ("Panels with notes", sum(1 for r in scans if str(r.get("description", "")).strip())),
        ("Pending sync", sum(1 for r in scans if not int(r.get("is_synced", 0)))),
    ]
    row = 5
    for label, value in kpis:
        ws.write(row, 0, label, kpi_label)
        if label == "Completion":
            ws.write_number(
                row,
                1,
                float(value),
                workbook.add_format(
                    {
                        "bold": True,
                        "font_size": 14,
                        "align": "center",
                        "border": 1,
                        "num_format": "0.0%",
                    }
                ),
            )
        else:
            ws.write(row, 1, value, kpi_value)
        row += 1

    ws.write(row + 1, 0, "Status legend", section_fmt)
    for index, status in enumerate(
        ["VALID", "EMPTY", "INACCESSIBLE", "DAMAGED_LABEL", "UNSCANNED"]
    ):
        ws.write(
            row + 2 + index,
            0,
            status,
            workbook.add_format(
                {"bg_color": STATUS_COLORS[status], "font_color": "#FFFFFF", "border": 1}
            ),
        )

    # Panel Registry
    headers = [
        "ID",
        "Park",
        "Row",
        "Table",
        "Level",
        "Panel",
        "Serial Number",
        "Status",
        "Description / Repair notes",
        "Technician",
        "Device",
        "Entry method",
        "Scanned at",
        "Updated at",
        "Synced",
    ]
    registry = workbook.add_worksheet("Panel Registry")
    registry.freeze_panes(1, 0)
    registry.autofilter(0, 0, max(len(scans), 1), len(headers) - 1)
    for col, header in enumerate(headers):
        registry.write(0, col, header, header_fmt)
    keys = [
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
    for r_idx, scan in enumerate(scans, start=1):
        for c_idx, key in enumerate(keys):
            value = scan.get(key, "")
            fmt = (
                center_fmt
                if key in {"id", "panel_num", "level", "status", "entry_method", "is_synced"}
                else text_fmt
            )
            registry.write(r_idx, c_idx, value, fmt)
    registry.set_column("A:A", 8)
    registry.set_column("B:F", 14)
    registry.set_column("G:G", 24)
    registry.set_column("H:H", 18)
    registry.set_column("I:I", 42)
    registry.set_column("J:L", 18)
    registry.set_column("M:N", 21)
    registry.set_column("O:O", 9)
    if scans:
        status_col = headers.index("Status")
        for status, color in STATUS_COLORS.items():
            registry.conditional_format(
                1,
                status_col,
                len(scans),
                status_col,
                {
                    "type": "text",
                    "criteria": "containing",
                    "value": status,
                    "format": workbook.add_format({"bg_color": color, "font_color": "#FFFFFF"}),
                },
            )

    # Issues
    issues = [s for s in scans if s["status"] != "VALID" or str(s.get("description", "")).strip()]
    issues_ws = workbook.add_worksheet("Issues")
    issue_headers = [
        "Park",
        "Row",
        "Table",
        "Level",
        "Panel",
        "Status",
        "Serial Number",
        "Description / Repair notes",
        "Technician",
        "Timestamp",
    ]
    for col, header in enumerate(issue_headers):
        issues_ws.write(0, col, header, header_fmt)
    issue_keys = [
        "park_name",
        "row_num",
        "table_num",
        "level",
        "panel_num",
        "status",
        "serial_number",
        "description",
        "scanned_by",
        "scanned_at",
    ]
    for r_idx, issue in enumerate(issues, start=1):
        for c_idx, key in enumerate(issue_keys):
            issues_ws.write(
                r_idx,
                c_idx,
                issue.get(key, ""),
                center_fmt if key in {"level", "panel_num", "status"} else text_fmt,
            )
    issues_ws.autofilter(0, 0, max(len(issues), 1), len(issue_headers) - 1)
    issues_ws.freeze_panes(1, 0)
    issues_ws.set_column("A:J", 18)
    issues_ws.set_column("G:G", 24)
    issues_ws.set_column("H:H", 48)

    # Progress
    progress_ws = workbook.add_worksheet("Progress")
    progress_headers = [
        "Park",
        "Row",
        "Table",
        "Panels/level",
        "Expected",
        "Recorded",
        "Completion",
        "VALID",
        "EMPTY",
        "INACCESSIBLE",
        "DAMAGED",
        "NOTES",
    ]
    for col, header in enumerate(progress_headers):
        progress_ws.write(0, col, header, header_fmt)
    progress_by_table = {
        (item["park_name"], item["row_num"], item["table_num"]): item
        for item in get_all_table_progress(park_name)
    }
    for r_idx, meta in enumerate(
        sorted(
            tables,
            key=lambda x: (
                natural_key(x["park_name"]),
                natural_key(x["row_num"]),
                natural_key(x["table_num"]),
            ),
        ),
        start=1,
    ):
        progress = progress_by_table[(meta["park_name"], meta["row_num"], meta["table_num"])]
        values = [
            meta["park_name"],
            meta["row_num"],
            meta["table_num"],
            progress["panels_per_level"],
            progress["expected_total"],
            progress["completed"],
            progress["fraction"],
            progress["status_counts"].get("VALID", 0),
            progress["status_counts"].get("EMPTY", 0),
            progress["status_counts"].get("INACCESSIBLE", 0),
            progress["status_counts"].get("DAMAGED_LABEL", 0),
            progress.get("notes_count", 0),
        ]
        for c_idx, value in enumerate(values):
            fmt = percent_fmt if c_idx == 6 else center_fmt
            progress_ws.write(r_idx, c_idx, value, fmt)
    progress_ws.autofilter(0, 0, max(len(tables), 1), len(progress_headers) - 1)
    progress_ws.freeze_panes(1, 0)
    progress_ws.set_column("A:C", 18)
    progress_ws.set_column("D:L", 14)
    if tables:
        progress_ws.conditional_format(
            1, 6, len(tables), 6, {"type": "data_bar", "bar_color": "#2F75B5"}
        )

    # Coordinates / geographic simulation
    coords_ws = workbook.add_worksheet("Coordinates")
    coord_headers = [
        "Park",
        "Row",
        "Table",
        "Level",
        "Panel",
        "Serial Number",
        "Status",
        "Description / Repair notes",
        "Local X (m)",
        "Local Y (m)",
        "Latitude",
        "Longitude",
        "Azimuth (deg)",
    ]
    for col, header in enumerate(coord_headers):
        coords_ws.write(0, col, header, header_fmt)
    coord_row = 1
    parks_to_export = sorted({t["park_name"] for t in tables}, key=natural_key)
    for park in parks_to_export:
        for panel in build_panel_layout(park):
            if not _scope_match(panel, park_name, row_num, table_num):
                continue
            values = [
                panel["park_name"],
                panel["row_num"],
                panel["table_num"],
                panel["level"],
                panel["panel_num"],
                panel["serial_number"],
                panel["status"],
                panel.get("description", ""),
                panel["local_x_m"],
                panel["local_y_m"],
                panel["latitude"],
                panel["longitude"],
                panel["azimuth_deg"],
            ]
            for c_idx, value in enumerate(values):
                coords_ws.write(
                    coord_row,
                    c_idx,
                    value,
                    center_fmt if c_idx in {3, 4, 6, 8, 9, 10, 11, 12} else text_fmt,
                )
            coord_row += 1
    coords_ws.autofilter(0, 0, max(coord_row - 1, 1), len(coord_headers) - 1)
    coords_ws.freeze_panes(1, 0)
    coords_ws.set_column("A:G", 17)
    coords_ws.set_column("H:H", 42)
    coords_ws.set_column("I:M", 15)

    # Audit Log
    audit_ws = workbook.add_worksheet("Audit Log")
    audit_headers = [
        "ID",
        "Action",
        "Entity",
        "Entity ID",
        "Actor",
        "Device",
        "Created",
        "Old data",
        "New data",
    ]
    for col, header in enumerate(audit_headers):
        audit_ws.write(0, col, header, header_fmt)
    audit_rows = get_audit_log(1000)
    for r_idx, item in enumerate(audit_rows, start=1):
        values = [
            item.get("id"),
            item.get("action"),
            item.get("entity_type"),
            item.get("entity_id"),
            item.get("actor"),
            item.get("device_id"),
            item.get("created_at"),
            item.get("old_data"),
            item.get("new_data"),
        ]
        for c_idx, value in enumerate(values):
            audit_ws.write(r_idx, c_idx, value, text_fmt)
    audit_ws.freeze_panes(1, 0)
    audit_ws.autofilter(0, 0, max(len(audit_rows), 1), len(audit_headers) - 1)
    audit_ws.set_column("A:A", 8)
    audit_ws.set_column("B:G", 18)
    audit_ws.set_column("H:I", 45)

    workbook.close()
    return output.getvalue()


def _register_unicode_font() -> tuple[str, str]:
    candidates = [
        (
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        ),
        ("C:/Windows/Fonts/arial.ttf", "C:/Windows/Fonts/arialbd.ttf"),
        ("/system/fonts/Roboto-Regular.ttf", "/system/fonts/Roboto-Bold.ttf"),
    ]
    for regular, bold in candidates:
        if os.path.exists(regular):
            try:
                pdfmetrics.registerFont(TTFont("SolarUnicode", regular))
                if os.path.exists(bold):
                    pdfmetrics.registerFont(TTFont("SolarUnicodeBold", bold))
                else:
                    pdfmetrics.registerFont(TTFont("SolarUnicodeBold", regular))
                return "SolarUnicode", "SolarUnicodeBold"
            except Exception:
                continue
    return "Helvetica", "Helvetica-Bold"


class LayoutFlowable(Flowable):
    """Labelled panel-status schematic with Upper above Lower."""

    def __init__(self, park_name: str, width: float = 250 * mm, height: float = 130 * mm):
        super().__init__()
        self.park_name = park_name
        self.width = width
        self.height = height
        self.panels = build_panel_layout(park_name)

    def draw(self):
        canvas = self.canv
        if not self.panels:
            canvas.drawString(0, self.height - 12, "No layout data available")
            return
        grouped: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
        for panel in self.panels:
            grouped[str(panel["row_num"])][str(panel["table_num"])].append(panel)

        row_names = sorted(grouped, key=natural_key)
        row_height = self.height / max(len(row_names), 1)
        padding = 4 * mm
        for row_index, row_name in enumerate(row_names):
            tables = sorted(grouped[row_name], key=natural_key)
            counts = [
                max(int(panel["panel_num"]) for panel in grouped[row_name][table_name])
                for table_name in tables
            ]
            logical_width = sum(2.2 + count for count in counts) + max(len(tables) - 1, 0)
            scale = (self.width - 2 * padding) / max(logical_width, 1)
            row_bottom = self.height - (row_index + 1) * row_height
            canvas.setFillColor(colors.HexColor("#17324D"))
            canvas.setFont("Helvetica-Bold", 7)
            canvas.drawString(padding, row_bottom + row_height - 8, str(row_name))
            x = padding
            for table_name, count in zip(tables, counts, strict=True):
                block_width = (2.2 + count) * scale
                block_bottom = row_bottom + 3
                block_height = max(row_height - 14, 12)
                canvas.setFillColor(colors.white)
                canvas.setStrokeColor(colors.HexColor("#C8D2DF"))
                canvas.roundRect(x, block_bottom, block_width, block_height, 3, fill=1, stroke=1)
                canvas.setFillColor(colors.HexColor("#44546A"))
                canvas.setFont("Helvetica", 5.5)
                canvas.drawString(x + 3, block_bottom + block_height - 7, str(table_name))

                level_label_width = min(12 * mm, 2 * scale)
                panel_width = max(min(scale * 0.82, 4.6 * mm), 1.6 * mm)
                panel_height = max(min(block_height * 0.22, 4.5 * mm), 1.7 * mm)
                positions = {
                    (str(panel["level"]), int(panel["panel_num"])): panel
                    for panel in grouped[row_name][table_name]
                }
                for level, y_factor in (("Upper", 0.58), ("Lower", 0.18)):
                    level_y = block_bottom + block_height * y_factor
                    canvas.setFillColor(colors.HexColor("#44546A"))
                    canvas.setFont("Helvetica", 5)
                    canvas.drawString(x + 3, level_y + 2, level)
                    for panel_num in range(1, count + 1):
                        panel = positions[(level, panel_num)]
                        panel_x = x + level_label_width + (panel_num - 1) * scale
                        canvas.setFillColor(
                            colors.HexColor(STATUS_COLORS.get(panel["status"], "#607D8B"))
                        )
                        canvas.setStrokeColor(colors.white)
                        canvas.rect(
                            panel_x,
                            level_y,
                            panel_width,
                            panel_height,
                            fill=1,
                            stroke=1,
                        )
                        if panel_width >= 9:
                            canvas.setFillColor(colors.white)
                            canvas.setFont("Helvetica", 4.5)
                            canvas.drawCentredString(
                                panel_x + panel_width / 2,
                                level_y + panel_height / 2 - 1.5,
                                str(panel_num),
                            )
                x += block_width + scale
        canvas.setStrokeColor(colors.HexColor("#17324D"))
        canvas.rect(0, 0, self.width, self.height, fill=0, stroke=1)


def _pdf_footer(canvas, doc):
    canvas.saveState()
    canvas.setFont("Helvetica", 8)
    canvas.setFillColor(colors.grey)
    canvas.drawString(15 * mm, 10 * mm, "SolarScanner - offline PV serial number report")
    canvas.drawRightString(doc.pagesize[0] - 15 * mm, 10 * mm, f"Page {doc.page}")
    canvas.restoreState()


def generate_pdf_report_bytes(
    park_name: str | None = None,
    row_num: str | None = None,
    table_num: str | None = None,
    only_pending: bool = False,
) -> bytes:
    scans = _filtered_scans(park_name, row_num, table_num, only_pending)
    tables = _filtered_tables(park_name, row_num, table_num)
    regular_font, bold_font = _register_unicode_font()
    output = io.BytesIO()
    doc = SimpleDocTemplate(
        output,
        pagesize=landscape(A4),
        rightMargin=14 * mm,
        leftMargin=14 * mm,
        topMargin=15 * mm,
        bottomMargin=17 * mm,
        title=f"SolarScanner Report - {scope_label(park_name, row_num, table_num)}",
        author="SolarScanner",
    )
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "SolarTitle",
        parent=styles["Title"],
        fontName=bold_font,
        fontSize=20,
        textColor=colors.HexColor("#17324D"),
        alignment=TA_CENTER,
        spaceAfter=8,
    )
    heading = ParagraphStyle(
        "SolarHeading",
        parent=styles["Heading2"],
        fontName=bold_font,
        fontSize=13,
        textColor=colors.HexColor("#17324D"),
        spaceBefore=8,
        spaceAfter=6,
    )
    body = ParagraphStyle(
        "SolarBody", parent=styles["BodyText"], fontName=regular_font, fontSize=8.5, leading=11
    )
    small = ParagraphStyle("SolarSmall", parent=body, fontSize=7, leading=9)
    table_header = ParagraphStyle(
        "SolarTableHeader",
        parent=small,
        fontName=bold_font,
        fontSize=7,
        leading=8,
        textColor=colors.white,
    )
    table_cell = ParagraphStyle(
        "SolarTableCell", parent=small, fontName=regular_font, fontSize=6.5, leading=8
    )

    def pdf_rows(rows: list[list[Any]]) -> list[list[Paragraph]]:
        return [
            [
                Paragraph(
                    html.escape(str(value)).replace("\n", "<br/>"),
                    table_header if row_index == 0 else table_cell,
                )
                for value in row
            ]
            for row_index, row in enumerate(rows)
        ]

    story: list[Any] = [
        Paragraph("SolarScanner Installation Report", title_style),
        Paragraph(
            scope_label(park_name, row_num, table_num),
            ParagraphStyle("Scope", parent=body, alignment=TA_CENTER, fontSize=11),
        ),
        Paragraph(
            f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            ParagraphStyle("Generated", parent=small, alignment=TA_CENTER),
        ),
        Spacer(1, 6 * mm),
    ]

    status_counts = Counter(row["status"] for row in scans)
    expected = sum(int(t["panels_per_level"]) * 2 for t in tables)
    completed = len(scans)
    summary_data = [
        ["Metric", "Value"],
        ["Parks", len({s["park_name"] for s in scans})],
        ["Rows", len({(s["park_name"], s["row_num"]) for s in scans})],
        ["Tables", len({(s["park_name"], s["row_num"], s["table_num"]) for s in scans})],
        ["Expected positions", expected],
        ["Recorded positions", completed],
        ["Completion", f"{(completed / expected * 100):.1f}%" if expected else "0.0%"],
        ["VALID", status_counts.get("VALID", 0)],
        ["EMPTY", status_counts.get("EMPTY", 0)],
        ["INACCESSIBLE", status_counts.get("INACCESSIBLE", 0)],
        ["DAMAGED LABEL", status_counts.get("DAMAGED_LABEL", 0)],
        ["Panels with notes", sum(1 for s in scans if str(s.get("description", "")).strip())],
    ]
    summary_table = Table(pdf_rows(summary_data), colWidths=[70 * mm, 45 * mm], repeatRows=1)
    summary_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#17324D")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), bold_font),
                ("FONTNAME", (0, 1), (-1, -1), regular_font),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
                ("ALIGN", (1, 1), (1, -1), "CENTER"),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F3F6F8")]),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ]
        )
    )
    story.extend([Paragraph("Executive Summary", heading), summary_table, Spacer(1, 5 * mm)])

    # Progress by table
    progress_rows = [["Park", "Row", "Table", "Recorded", "Expected", "%", "Issues", "Notes"]]
    progress_by_table = {
        (item["park_name"], item["row_num"], item["table_num"]): item
        for item in get_all_table_progress(park_name)
    }
    for meta in sorted(
        tables,
        key=lambda x: (
            natural_key(x["park_name"]),
            natural_key(x["row_num"]),
            natural_key(x["table_num"]),
        ),
    ):
        progress = progress_by_table[(meta["park_name"], meta["row_num"], meta["table_num"])]
        issues = (
            progress["status_counts"].get("EMPTY", 0)
            + progress["status_counts"].get("INACCESSIBLE", 0)
            + progress["status_counts"].get("DAMAGED_LABEL", 0)
        )
        progress_rows.append(
            [
                meta["park_name"],
                meta["row_num"],
                meta["table_num"],
                progress["completed"],
                progress["expected_total"],
                f"{progress['fraction'] * 100:.0f}%",
                issues,
                progress.get("notes_count", 0),
            ]
        )
    story.append(Paragraph("Progress by Table", heading))
    progress_table = Table(
        pdf_rows(progress_rows),
        repeatRows=1,
        colWidths=[38 * mm, 36 * mm, 40 * mm, 24 * mm, 24 * mm, 18 * mm, 22 * mm, 22 * mm],
    )
    progress_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#2F75B5")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), bold_font),
                ("FONTNAME", (0, 1), (-1, -1), regular_font),
                ("GRID", (0, 0), (-1, -1), 0.35, colors.grey),
                ("FONTSIZE", (0, 0), (-1, -1), 7),
                ("ALIGN", (3, 1), (-1, -1), "CENTER"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ]
        )
    )
    story.extend([progress_table, Spacer(1, 5 * mm)])

    # Issues list
    issues = [s for s in scans if s["status"] != "VALID" or str(s.get("description", "")).strip()]
    issue_rows = [
        ["Park", "Row", "Table", "Level", "Panel", "Status", "SN", "Description / Repair notes"]
    ]
    for scan in issues:
        issue_rows.append(
            [
                scan["park_name"],
                scan["row_num"],
                scan["table_num"],
                scan["level"],
                scan["panel_num"],
                scan["status"],
                scan["serial_number"] or "-",
                scan.get("description", "") or "-",
            ]
        )
    if len(issue_rows) == 1:
        story.append(
            KeepTogether(
                [
                    Paragraph("Issues and Repair Notes", heading),
                    Paragraph("No issues or repair notes recorded in this scope.", body),
                ]
            )
        )
    else:
        issue_table = Table(
            pdf_rows(issue_rows),
            repeatRows=1,
            colWidths=[28 * mm, 26 * mm, 30 * mm, 18 * mm, 15 * mm, 32 * mm, 42 * mm, 70 * mm],
        )
        issue_table.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#A61B1B")),
                    ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                    ("FONTNAME", (0, 0), (-1, 0), bold_font),
                    ("FONTNAME", (0, 1), (-1, -1), regular_font),
                    ("GRID", (0, 0), (-1, -1), 0.35, colors.grey),
                    ("FONTSIZE", (0, 0), (-1, -1), 7),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ]
            )
        )
        story.append(KeepTogether([Paragraph("Issues and Repair Notes", heading), issue_table]))

    # Layout pages. Use one schematic per park.
    parks = sorted({t["park_name"] for t in tables}, key=natural_key)
    for park in parks:
        story.extend(
            [
                PageBreak(),
                Paragraph(f"Installation Layout - {park}", title_style),
                Paragraph(
                    "Status simulation based on the registered Park/Row/Table structure. "
                    "The accompanying Digital Twin is a simple offline HTML view of the installation.",
                    body,
                ),
                Spacer(1, 3 * mm),
                LayoutFlowable(park, width=250 * mm, height=120 * mm),
                Spacer(1, 4 * mm),
                Paragraph(
                    "Legend: VALID (green), EMPTY (grey), INACCESSIBLE (red), DAMAGED LABEL (yellow), UNSCANNED (blue).",
                    small,
                ),
            ]
        )

    # Full register
    story.extend([PageBreak(), Paragraph("Panel Register", title_style)])
    registry_rows = [
        [
            "Park",
            "Row",
            "Table",
            "Level",
            "Panel",
            "Serial Number",
            "Status",
            "Description / Repair notes",
            "Technician",
            "Timestamp",
        ]
    ]
    for scan in scans:
        registry_rows.append(
            [
                scan["park_name"],
                scan["row_num"],
                scan["table_num"],
                scan["level"],
                scan["panel_num"],
                scan["serial_number"] or "-",
                scan["status"],
                scan.get("description", "") or "-",
                scan["scanned_by"],
                scan["scanned_at"],
            ]
        )
    registry_table = Table(
        pdf_rows(registry_rows),
        repeatRows=1,
        colWidths=[
            22 * mm,
            20 * mm,
            23 * mm,
            15 * mm,
            13 * mm,
            34 * mm,
            25 * mm,
            53 * mm,
            30 * mm,
            34 * mm,
        ],
    )
    registry_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#17324D")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), bold_font),
                ("FONTNAME", (0, 1), (-1, -1), regular_font),
                ("GRID", (0, 0), (-1, -1), 0.3, colors.grey),
                ("FONTSIZE", (0, 0), (-1, -1), 6.2),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F7F7F7")]),
            ]
        )
    )
    story.append(registry_table)

    doc.build(story, onFirstPage=_pdf_footer, onLaterPages=_pdf_footer)
    return output.getvalue()


def generate_report_bundle_bytes(
    park_name: str | None = None,
    row_num: str | None = None,
    table_num: str | None = None,
    only_pending: bool = False,
) -> bytes:
    output = io.BytesIO()
    label = _safe_archive_name(scope_label(park_name, row_num, table_num))
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            f"SolarScanner_{label}.xlsx",
            generate_excel_report_bytes(park_name, row_num, table_num, only_pending),
        )
        archive.writestr(
            f"SolarScanner_{label}.pdf",
            generate_pdf_report_bytes(park_name, row_num, table_num, only_pending),
        )
        archive.writestr(
            f"SolarScanner_{label}.csv",
            export_csv_bytes(park_name, row_num, table_num, only_pending),
        )
        parks = sorted(
            {t["park_name"] for t in _filtered_tables(park_name, row_num, table_num)},
            key=natural_key,
        )
        for park in parks:
            safe_park = _safe_archive_name(park)
            archive.writestr(f"digital-twin/{safe_park}_Digital_Twin.html", map_html_bytes(park))
        archive.writestr(
            "README.txt",
            (
                b"SolarScanner report bundle\n\n"
                b"- CSV: portable raw panel register.\n"
                b"- XLSX: manageable register, filters, issues, progress, coordinates and audit log.\n"
                b"- PDF: formal project report with layout simulation.\n"
                b"- Digital Twin HTML: simple interactive Upper/Lower layout per park.\n"
                b"Open the HTML file directly in Chrome, Edge or another modern browser.\n"
            ),
        )
    return output.getvalue()
