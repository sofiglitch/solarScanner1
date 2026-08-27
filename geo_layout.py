"""Geographic/schematic layout helpers for SolarScanner.

The app stores one geographic reference point per park and can automatically
place Rows, Tables and Panels in a local metric coordinate system. The output
is intended as an editable digital-twin starting point, not a survey-grade
replacement for CAD/GIS or a drone orthomosaic.
"""

from __future__ import annotations

import html
import json
import math
import re
from collections import defaultdict
from typing import Any
from xml.sax.saxutils import escape

from database import get_all_scans, get_park_layout, get_work_tables

STATUS_COLORS = {
    "VALID": "#2E7D32",
    "EMPTY": "#9E9E9E",
    "INACCESSIBLE": "#C62828",
    "DAMAGED_LABEL": "#F9A825",
    "UNSCANNED": "#90CAF9",
}


def natural_key(value: Any) -> list[Any]:
    """Sort names such as Row_2 before Row_10."""
    parts = re.split(r"(\d+)", str(value))
    return [int(part) if part.isdigit() else part.casefold() for part in parts]


def _rotate(along: float, across: float, azimuth_deg: float) -> tuple[float, float]:
    """Map table-local coordinates to east/north using a compass azimuth.

    ``along`` follows the panel sequence. An azimuth of 0° points north and
    90° points east. ``across`` points to the right of the sequence direction.
    """
    angle = math.radians(azimuth_deg)
    rotated_east = along * math.sin(angle) + across * math.cos(angle)
    rotated_north = along * math.cos(angle) - across * math.sin(angle)
    return rotated_east, rotated_north


def _local_to_geo(
    origin_lat: float | None,
    origin_lon: float | None,
    east_m: float,
    north_m: float,
) -> tuple[float | None, float | None]:
    if origin_lat is None or origin_lon is None:
        return None, None
    lat = origin_lat + north_m / 111_320.0
    lon_scale = 111_320.0 * max(math.cos(math.radians(origin_lat)), 0.01)
    lon = origin_lon + east_m / lon_scale
    return lat, lon


def _panel_polygon(
    center_east: float,
    center_north: float,
    width_m: float,
    height_m: float,
    azimuth_deg: float,
    origin_lat: float | None,
    origin_lon: float | None,
) -> list[list[float]] | None:
    corners: list[list[float]] = []
    for dx, dy in [
        (-width_m / 2, -height_m / 2),
        (width_m / 2, -height_m / 2),
        (width_m / 2, height_m / 2),
        (-width_m / 2, height_m / 2),
        (-width_m / 2, -height_m / 2),
    ]:
        east_offset, north_offset = _rotate(dx, dy, azimuth_deg)
        lat, lon = _local_to_geo(
            origin_lat,
            origin_lon,
            center_east + east_offset,
            center_north + north_offset,
        )
        if lat is None or lon is None:
            return None
        corners.append([lon, lat])
    return corners


def build_panel_layout(park_name: str) -> list[dict[str, Any]]:
    """Return one record for every expected panel position in a park.

    If exact table coordinates are not provided, positions are generated from
    natural Row/Table ordering and the park spacing settings.
    """
    layout = get_park_layout(park_name)
    tables = [t for t in get_work_tables(park_name) if t["park_name"] == park_name]
    scans = [s for s in get_all_scans() if s["park_name"] == park_name]
    scan_map = {(s["row_num"], s["table_num"], s["level"], int(s["panel_num"])): s for s in scans}

    rows: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for table in tables:
        rows[table["row_num"]].append(table)

    panel_width = float(layout["panel_width_m"])
    panel_height = float(layout["panel_height_m"])
    panel_gap = float(layout["panel_gap_m"])
    level_gap = float(layout["level_gap_m"])
    row_spacing = float(layout["row_spacing_m"])
    table_spacing = float(layout["table_spacing_m"])
    park_azimuth = float(layout["azimuth_deg"])
    origin_lat = layout.get("origin_lat")
    origin_lon = layout.get("origin_lon")

    result: list[dict[str, Any]] = []
    current_across = 0.0

    for row_index, row_name in enumerate(sorted(rows, key=natural_key), start=1):
        row_tables = sorted(rows[row_name], key=lambda t: natural_key(t["table_num"]))
        current_along = 0.0
        max_table_depth = panel_height * 2 + level_gap

        for table_index, table in enumerate(row_tables, start=1):
            panels_per_level = int(table["panels_per_level"])
            table_width = panels_per_level * panel_width + max(panels_per_level - 1, 0) * panel_gap
            table_azimuth = (
                float(table["azimuth_deg"])
                if table.get("azimuth_deg") is not None
                else park_azimuth
            )
            automatic_x, automatic_y = _rotate(current_along, current_across, park_azimuth)
            base_x = (
                float(table["origin_x_m"]) if table.get("origin_x_m") is not None else automatic_x
            )
            base_y = (
                float(table["origin_y_m"]) if table.get("origin_y_m") is not None else automatic_y
            )

            for level_index, level in enumerate(("Lower", "Upper")):
                for panel_num in range(1, panels_per_level + 1):
                    along = (panel_num - 0.5) * panel_width + (panel_num - 1) * panel_gap
                    across = (level_index + 0.5) * panel_height + level_index * level_gap
                    east_offset, north_offset = _rotate(along, across, table_azimuth)
                    center_east = base_x + east_offset
                    center_north = base_y + north_offset
                    latitude, longitude = _local_to_geo(
                        origin_lat, origin_lon, center_east, center_north
                    )
                    scan = scan_map.get((row_name, table["table_num"], level, panel_num))
                    status = scan["status"] if scan else "UNSCANNED"
                    serial = scan["serial_number"] if scan else ""
                    polygon = _panel_polygon(
                        center_east,
                        center_north,
                        panel_width,
                        panel_height,
                        table_azimuth,
                        origin_lat,
                        origin_lon,
                    )
                    result.append(
                        {
                            "park_name": park_name,
                            "row_num": row_name,
                            "table_num": table["table_num"],
                            "level": level,
                            "panel_num": panel_num,
                            "serial_number": serial,
                            "status": status,
                            "description": scan.get("description", "") if scan else "",
                            "scanned_by": scan.get("scanned_by", "") if scan else "",
                            "scanned_at": scan.get("scanned_at", "") if scan else "",
                            "row_index": row_index,
                            "table_index": table_index,
                            "local_x_m": round(center_east, 3),
                            "local_y_m": round(center_north, 3),
                            "latitude": round(latitude, 8) if latitude is not None else None,
                            "longitude": round(longitude, 8) if longitude is not None else None,
                            "azimuth_deg": table_azimuth,
                            "panel_width_m": panel_width,
                            "panel_height_m": panel_height,
                            "polygon": polygon,
                            "color": STATUS_COLORS.get(status, "#607D8B"),
                        }
                    )

            current_along += table_width + table_spacing
        current_across += max_table_depth + row_spacing

    return result


def geojson_bytes(park_name: str) -> bytes:
    features = []
    for panel in build_panel_layout(park_name):
        geometry: dict[str, Any]
        if panel["polygon"]:
            geometry = {"type": "Polygon", "coordinates": [panel["polygon"]]}
        elif panel["latitude"] is not None and panel["longitude"] is not None:
            geometry = {
                "type": "Point",
                "coordinates": [panel["longitude"], panel["latitude"]],
            }
        else:
            # Local-only layout. GeoJSON still carries coordinates in a custom
            # local engineering coordinate system.
            geometry = {
                "type": "Point",
                "coordinates": [panel["local_x_m"], panel["local_y_m"]],
            }
        props = {k: v for k, v in panel.items() if k not in {"polygon", "color"}}
        props["marker-color"] = panel["color"]
        features.append({"type": "Feature", "geometry": geometry, "properties": props})
    payload = {
        "type": "FeatureCollection",
        "name": f"SolarScanner_{park_name}",
        "crs_note": (
            "WGS84 geographic coordinates when park origin is configured; "
            "otherwise local metres (x=east, y=north)."
        ),
        "features": features,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")


def kml_bytes(park_name: str) -> bytes:
    panels = [p for p in build_panel_layout(park_name) if p["latitude"] is not None]
    placemarks: list[str] = []
    for p in panels:
        name = escape(f"{p['row_num']} / {p['table_num']} / {p['level']} / Panel {p['panel_num']}")
        description = escape(
            f"SN: {p['serial_number'] or '-'} | Status: {p['status']} | "
            f"Technician: {p['scanned_by'] or '-'} | Notes: {p['description'] or '-'}"
        )
        polygon = p.get("polygon")
        geometry = (
            "<Polygon><outerBoundaryIs><LinearRing><coordinates>"
            + " ".join(f"{lon},{lat},0" for lon, lat in polygon)
            + "</coordinates></LinearRing></outerBoundaryIs></Polygon>"
            if polygon
            else f"<Point><coordinates>{p['longitude']},{p['latitude']},0</coordinates></Point>"
        )
        kml_color = f"aa{p['color'][5:7]}{p['color'][3:5]}{p['color'][1:3]}"
        placemarks.append(
            f"""
            <Placemark>
              <name>{name}</name>
              <description>{description}</description>
              <Style>
                <IconStyle><color>{kml_color}</color></IconStyle>
                <LineStyle><color>{kml_color}</color><width>1</width></LineStyle>
                <PolyStyle><color>{kml_color}</color></PolyStyle>
              </Style>
              {geometry}
            </Placemark>
            """
        )
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2">
<Document>
<name>{escape(park_name)}</name>
{"".join(placemarks)}
</Document>
</kml>
"""
    return xml.encode("utf-8")


def _schematic_svg(panels: list[dict[str, Any]]) -> str:
    """Render a labelled table schematic with Upper above Lower."""
    grouped: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for panel in panels:
        grouped[str(panel["row_num"])][str(panel["table_num"])].append(panel)

    margin = 24
    label_width = 58
    panel_step = 34
    panel_width = 30
    panel_height = 22
    table_gap = 28
    row_height = 126
    row_widths: list[int] = []
    for row_name in sorted(grouped, key=natural_key):
        row_width = margin
        for table_name in sorted(grouped[row_name], key=natural_key):
            panel_count = max(int(panel["panel_num"]) for panel in grouped[row_name][table_name])
            row_width += label_width + panel_count * panel_step + table_gap
        row_widths.append(row_width + margin)

    width = max(row_widths, default=900)
    height = max(margin * 2 + len(grouped) * row_height, 240)
    elements: list[str] = [
        '<rect width="100%" height="100%" fill="#f7f9fc"/>',
        "<style>.label{font:600 13px Arial;fill:#17324d}.small{font:11px Arial;fill:#44546a}"
        ".num{font:10px Arial;fill:white;text-anchor:middle;dominant-baseline:middle}</style>",
    ]
    y = margin
    for row_name in sorted(grouped, key=natural_key):
        elements.append(
            f'<text class="label" x="{margin}" y="{y + 14}">{html.escape(row_name)}</text>'
        )
        x = margin
        table_top = y + 22
        for table_name in sorted(grouped[row_name], key=natural_key):
            table_panels = grouped[row_name][table_name]
            panel_map = {
                (str(panel["level"]), int(panel["panel_num"])): panel for panel in table_panels
            }
            panel_count = max(int(panel["panel_num"]) for panel in table_panels)
            block_width = label_width + panel_count * panel_step
            elements.append(
                f'<rect x="{x}" y="{table_top}" width="{block_width}" height="82" '
                'rx="8" fill="white" stroke="#c8d2df"/>'
            )
            elements.append(
                f'<text class="small" x="{x + 8}" y="{table_top + 15}">'
                f"{html.escape(table_name)}</text>"
            )
            for level, level_y in (("Upper", table_top + 24), ("Lower", table_top + 52)):
                elements.append(
                    f'<text class="small" x="{x + 8}" y="{level_y + 15}">{level}</text>'
                )
                for panel_num in range(1, panel_count + 1):
                    panel = panel_map[(level, panel_num)]
                    panel_x = x + label_width + (panel_num - 1) * panel_step
                    tooltip = html.escape(
                        f"{row_name} / {table_name} / {level} Panel {panel_num} / "
                        f"{panel['status']} / {panel['description'] or 'No notes'}"
                    )
                    elements.append(
                        f'<g><rect x="{panel_x}" y="{level_y}" width="{panel_width}" '
                        f'height="{panel_height}" rx="3" fill="{panel["color"]}">'
                        f'<title>{tooltip}</title></rect><text class="num" '
                        f'x="{panel_x + panel_width / 2}" y="{level_y + panel_height / 2}">'
                        f"{panel_num}</text></g>"
                    )
            x += block_width + table_gap
        y += row_height
    return (
        f'<svg viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="SolarScanner Upper and Lower table layout" '
        f'style="width:100%;height:100%;background:#f7f9fc">{"".join(elements)}</svg>'
    )


def _schematic_html(panels: list[dict[str, Any]]) -> str:
    """Render a simple digital twin that mirrors the physical installation.

    Panels with the same number are presented as an Upper/Lower pair. Tables
    in the same physical row stay next to each other, while later rows are
    rendered above earlier rows so the page reads like a field plan.
    """
    grouped: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for panel in panels:
        grouped[str(panel["row_num"])][str(panel["table_num"])].append(panel)

    rows_html: list[str] = []
    ordered_rows = sorted(grouped, key=natural_key, reverse=True)
    for row_position, row_name in enumerate(ordered_rows):
        tables_html: list[str] = []
        for table_name in sorted(grouped[row_name], key=natural_key):
            table_panels = grouped[row_name][table_name]
            panel_map = {
                (str(panel["level"]), int(panel["panel_num"])): panel for panel in table_panels
            }
            panel_numbers = sorted({int(panel["panel_num"]) for panel in table_panels})
            pairs_html: list[str] = []
            for panel_num in panel_numbers:
                buttons_html: list[str] = []
                for level in ("Upper", "Lower"):
                    panel = panel_map.get((level, panel_num))
                    if panel is None:
                        continue
                    status = str(panel["status"])
                    display_status = status.replace("_", " ")
                    serial = str(panel.get("serial_number") or "-")
                    description = str(panel.get("description") or "-")
                    attrs = {
                        "position": (
                            f"{panel['park_name']} / {row_name} / {table_name} / "
                            f"{level} / Panel {panel['panel_num']}"
                        ),
                        "serial": serial,
                        "status": display_status,
                        "notes": description,
                        "technician": str(panel.get("scanned_by") or "-"),
                        "timestamp": str(panel.get("scanned_at") or "-"),
                    }
                    data_attrs = " ".join(
                        f'data-{key}="{html.escape(value, quote=True)}"'
                        for key, value in attrs.items()
                    )
                    tooltip = html.escape(
                        f"{attrs['position']} | SN: {serial} | Status: {display_status} | "
                        f"Notes: {description}",
                        quote=True,
                    )
                    buttons_html.append(
                        f'<button type="button" class="panel-card" data-raw-status="{status}" '
                        f'style="--panel-color:{panel["color"]}" {data_attrs} '
                        f'title="{tooltip}" onclick="showPanelDetails(this)">'
                        f'<span class="panel-level">{level}</span>'
                        f'<span class="panel-status">{html.escape(display_status)}</span>'
                        "</button>"
                    )
                pairs_html.append(
                    '<div class="panel-pair">'
                    f'<span class="pair-number">Panel {panel_num}</span>'
                    f"{''.join(buttons_html)}"
                    "</div>"
                )
            tables_html.append(
                '<article class="table-card">'
                '<div class="table-heading">'
                f"<h3>{html.escape(table_name)}</h3>"
                f"<span>{len(panel_numbers)} δυάδες panel</span>"
                "</div>"
                f'<div class="pair-track">{"".join(pairs_html)}</div>'
                "</article>"
            )
        if row_position == 0:
            direction_hint = '<span class="row-direction">Επάνω φυσική σειρά</span>'
        elif row_position == len(ordered_rows) - 1:
            direction_hint = '<span class="row-direction">Πρώτη φυσική σειρά · επόμενη ↑</span>'
        else:
            direction_hint = '<span class="row-direction">Επόμενη σειρά ↑</span>'
        rows_html.append(
            '<section class="row-lane">'
            '<div class="row-heading">'
            f"<h2>{html.escape(row_name)}</h2>{direction_hint}"
            "</div>"
            f'<div class="table-track">{"".join(tables_html)}</div>'
            "</section>"
        )

    empty = '<p class="empty-layout">Δεν υπάρχει ακόμη δομή panel.</p>'
    return (
        '<div class="schematic-layout">'
        '<aside id="panel-details" class="panel-details">'
        "<strong>Στοιχεία panel</strong>"
        '<span id="detail-position">Πάτησε ένα Upper ή Lower panel για να δεις τα στοιχεία του.</span>'
        '<span><b>Serial:</b> <span id="detail-serial">-</span></span>'
        '<span><b>Status:</b> <span id="detail-status">-</span></span>'
        '<span><b>Description:</b> <span id="detail-notes">-</span></span>'
        '<span><b>Technician:</b> <span id="detail-technician">-</span></span>'
        '<span><b>Timestamp:</b> <span id="detail-timestamp">-</span></span>'
        "</aside>"
        f'<main class="layout-rows">{"".join(rows_html) if rows_html else empty}</main>'
        "</div>"
    )


def map_html_bytes(park_name: str) -> bytes:
    """Return a standalone Interactive Digital Twin HTML file.

    The export intentionally avoids GIS formats, online map libraries and
    external assets. It opens directly in any modern browser, even offline.
    """
    panels = build_panel_layout(park_name)
    schematic_cards = _schematic_html(panels)

    page = f"""<!doctype html>
<html lang="el">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>SolarScanner Digital Twin - {html.escape(park_name)}</title>
<style>
*{{box-sizing:border-box}}
body{{font-family:Inter,Segoe UI,Arial,sans-serif;margin:0;background:#edf3f7;color:#17324d}}
header{{padding:20px 24px;background:#17324d;color:white}}
header h1{{margin:0 0 5px;font-size:24px}}
header p{{margin:0;color:#d8e6f2}}
.toolbar{{position:sticky;top:0;z-index:20;display:flex;align-items:center;gap:12px;flex-wrap:wrap;padding:12px 20px;background:white;border-bottom:1px solid #cbd8e3;box-shadow:0 2px 8px rgba(23,50,77,.08)}}
.toolbar input{{min-width:260px;flex:1;max-width:520px;padding:10px 12px;border:1px solid #aebdca;border-radius:8px;font-size:14px}}
.orientation{{font-size:13px;font-weight:700;color:#506779}}
.schematic-layout{{padding:18px}}
.panel-details{{display:grid;grid-template-columns:130px minmax(220px,2fr) repeat(5,minmax(90px,1fr));gap:8px 14px;padding:14px 16px;margin-bottom:16px;background:white;border:1px solid #c8d5e0;border-radius:12px;box-shadow:0 4px 16px rgba(23,50,77,.08)}}
.panel-details strong{{font-size:18px}}
.layout-rows{{display:flex;flex-direction:column;gap:22px;min-width:0}}
.row-lane{{background:#dfeaf2;border:2px solid #b9cbd9;border-radius:15px;padding:14px;overflow-x:auto}}
.row-heading{{position:sticky;left:0;display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:12px}}
.row-heading h2{{margin:0;font-size:20px}}
.row-direction{{font-size:12px;font-weight:700;color:#557083}}
.table-track{{display:flex;align-items:flex-start;gap:18px;width:max-content;min-width:100%}}
.table-card{{background:white;border:1px solid #b9c8d4;border-radius:12px;padding:12px;box-shadow:0 3px 10px rgba(23,50,77,.07)}}
.table-heading{{display:flex;justify-content:space-between;align-items:center;gap:18px;margin-bottom:10px}}
.table-heading h3{{margin:0;font-size:17px}}
.table-heading span{{font-size:11px;color:#637282}}
.pair-track{{display:flex;gap:7px}}
.panel-pair{{width:82px;display:grid;grid-template-rows:22px 64px 64px;gap:5px;padding:5px;background:#eef3f6;border-radius:8px}}
.pair-number{{font-size:11px;font-weight:800;text-align:center;color:#536879}}
.panel-card{{width:72px;height:64px;border:2px solid transparent;border-left:7px solid var(--panel-color);border-radius:8px;background:#fff;color:#17324d;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:4px;cursor:pointer;box-shadow:0 2px 6px rgba(23,50,77,.08);transition:.15s ease}}
.panel-card:hover,.panel-card.selected{{border-color:var(--panel-color);transform:translateY(-1px)}}
.panel-level{{font-size:13px;font-weight:800}}
.panel-status{{font-size:10px;font-weight:700;white-space:nowrap}}
.panel-card.filtered-out{{opacity:.12}}
.empty-layout{{padding:30px;text-align:center;background:white;border-radius:12px}}
.legend{{display:flex;align-items:center;gap:5px;flex-wrap:wrap;font-size:12px}}
.swatch{{display:inline-block;width:11px;height:11px;margin:0 3px 0 8px}}
@media(max-width:800px){{.schematic-layout{{padding:10px}}.panel-details{{grid-template-columns:1fr 1fr}}.toolbar{{padding:10px}}.toolbar input{{min-width:180px}}}}
@media print{{.toolbar{{position:static}}.row-lane{{overflow:visible;break-inside:avoid}}.table-track{{width:auto;flex-wrap:wrap}}}}
</style>
</head>
<body>
<header><h1>SolarScanner · Διαδραστικό Digital Twin</h1><p>{html.escape(park_name)} · Κάθε Upper/Lower είναι μία δυάδα · Οι επόμενες σειρές εμφανίζονται από πάνω</p></header>
<div class="toolbar">
  <input id="panel-search" type="search" placeholder="Αναζήτηση serial, θέσης, status ή description..." oninput="filterPanels(this.value)">
  <span class="orientation">ΕΠΟΜΕΝΗ ΣΕΙΡΑ ↑</span>
  <div class="legend"><span class="swatch" style="background:{STATUS_COLORS["VALID"]}"></span>VALID <span class="swatch" style="background:{STATUS_COLORS["EMPTY"]}"></span>EMPTY <span class="swatch" style="background:{STATUS_COLORS["INACCESSIBLE"]}"></span>INACCESSIBLE <span class="swatch" style="background:{STATUS_COLORS["DAMAGED_LABEL"]}"></span>DAMAGED <span class="swatch" style="background:{STATUS_COLORS["UNSCANNED"]}"></span>UNSCANNED</div>
</div>
{schematic_cards}
<script>
function showPanelDetails(button) {{
  for (const panel of document.querySelectorAll('.panel-card')) panel.classList.remove('selected');
  button.classList.add('selected');
  const fields = ['position', 'serial', 'status', 'notes', 'technician', 'timestamp'];
  for (const field of fields) {{
    const target = document.getElementById(`detail-${{field}}`);
    if (target) target.textContent = button.dataset[field] || '-';
  }}
}}
function filterPanels(query) {{
  const needle = query.trim().toLocaleLowerCase();
  for (const panel of document.querySelectorAll('.panel-card')) {{
    const searchable = [panel.dataset.position, panel.dataset.serial, panel.dataset.status,
      panel.dataset.notes, panel.dataset.technician].join(' ').toLocaleLowerCase();
    panel.classList.toggle('filtered-out', Boolean(needle) && !searchable.includes(needle));
  }}
}}
</script>
</body>
</html>"""
    return page.encode("utf-8")
