"""SolarScanner - offline-first Flet εφαρμογή πεδίου.

Κύρια χαρακτηριστικά:
- Wizard Park -> Row -> Table -> panels -> level
- Lower/Upper scanning με auto-next και previous
- VALID / EMPTY / INACCESSIBLE / DAMAGED_LABEL
- Persistent resume μετά από κλείσιμο της εφαρμογής
- Lobby tree = ιστορικό + progress
- Search, edit, delete, Excel/PDF reports, SQLite backup
- Simple offline Interactive Digital Twin in a browser-friendly HTML file
- Technician/device settings, audit log, camera-ready scanning and HTTP sync
"""

from __future__ import annotations

import asyncio
import json
import platform
import socket
import threading
import urllib.error
import urllib.request
import uuid
import webbrowser
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import flet as ft

try:
    import flet_camera as fc
except Exception:  # Camera is supported on Android/iOS/Web, not desktop.
    fc = None

try:
    import flet_permission_handler as fph
except Exception:
    fph = None

from barcode_decoder import decode_barcode_bytes, decoder_available
from database import (
    backup_database_bytes,
    check_duplicate,
    clear_active_session,
    default_export_name,
    delete_scan,
    export_csv_bytes,
    get_all_settings,
    get_all_table_progress,
    get_audit_log,
    get_parks,
    get_pending_scans,
    get_pending_sync_count,
    get_scan_at_position,
    get_scan_by_id,
    get_scan_count,
    get_scans_for_table,
    get_table_progress,
    get_work_tables,
    import_work_tables_csv,
    init_db,
    load_active_session,
    mark_scans_synced,
    register_work_table,
    rename_park,
    rename_row,
    rename_table,
    save_active_session,
    save_scan,
    search_scans,
    set_setting,
    update_scan_record,
)
from geo_layout import (
    STATUS_COLORS,
    build_panel_layout,
    map_html_bytes,
    natural_key,
)
from reporting import (
    generate_excel_report_bytes,
    generate_pdf_report_bytes,
    generate_report_bundle_bytes,
    scope_label,
)

VALID_STATUSES = ["VALID", "EMPTY", "INACCESSIBLE", "DAMAGED_LABEL"]
ENTRY_METHODS = ["SCANNER", "MANUAL", "CAMERA", "STATUS_BUTTON"]
SCAN_DIRECTION = "East → West"


def main(page: ft.Page):
    # --------------------------------------------------
    # ΒΑΣΙΚΕΣ ΡΥΘΜΙΣΕΙΣ
    # --------------------------------------------------
    page.title = "SolarScanner"
    page.scroll = ft.ScrollMode.AUTO
    page.padding = 16
    page.horizontal_alignment = ft.CrossAxisAlignment.CENTER
    init_db()

    # Haptic feedback είναι προαιρετικό, ώστε να μην σπάσει σε παλιότερο Flet.
    haptic = ft.HapticFeedback() if hasattr(ft, "HapticFeedback") else None
    permission_handler = fph.PermissionHandler() if fph is not None else None

    settings = get_all_settings()
    default_device = f"{platform.node() or 'device'}-{uuid.getnode():x}"
    technician = settings.get("technician", "Tech_1")
    device_id = settings.get("device_id", default_device)
    sync_endpoint = settings.get("sync_endpoint", "")
    sync_api_key = settings.get("sync_api_key", "")

    # --------------------------------------------------
    # STATE ΤΡΕΧΟΥΣΑΣ ΕΡΓΑΣΙΑΣ
    # --------------------------------------------------
    setup_data: dict[str, Any] = {
        "park_name": "",
        "row_num": "",
        "table_num": "",
        "panels_per_level": 0,
        "level": "Lower",
    }

    scan_state: dict[str, Any] = {
        "level_order": ["Lower", "Upper"],
        "level_index": 0,
        "current_panel": 1,
        "active": False,
        "screen": "scanning",
    }

    saved_session = load_active_session()
    if saved_session:
        for key in setup_data:
            if key in saved_session:
                setup_data[key] = saved_session[key]
        for key in scan_state:
            if key in saved_session:
                scan_state[key] = saved_session[key]
        try:
            setup_data["panels_per_level"] = int(setup_data["panels_per_level"])
            scan_state["level_index"] = int(scan_state["level_index"])
            scan_state["current_panel"] = int(scan_state["current_panel"])
            valid_resume = (
                bool(setup_data["park_name"])
                and bool(setup_data["row_num"])
                and bool(setup_data["table_num"])
                and setup_data["panels_per_level"] > 0
                and scan_state["level_order"] == ["Lower", "Upper"]
                and scan_state["level_index"] in (0, 1)
                and 1 <= scan_state["current_panel"] <= setup_data["panels_per_level"]
            )
        except (TypeError, ValueError):
            valid_resume = False
        if not valid_resume:
            clear_active_session()
            setup_data.update(
                park_name="",
                row_num="",
                table_num="",
                panels_per_level=0,
                level="Lower",
            )
            scan_state.update(
                level_order=["Lower", "Upper"],
                level_index=0,
                current_panel=1,
                active=False,
                screen="scanning",
            )

    def current_level() -> str:
        return scan_state["level_order"][scan_state["level_index"]]

    def session_payload() -> dict[str, Any]:
        persistent_scan_state = {
            key: scan_state[key]
            for key in ("level_order", "level_index", "current_panel", "active", "screen")
        }
        return {
            **setup_data,
            **persistent_scan_state,
            "technician": technician,
            "device_id": device_id,
        }

    def persist_session(screen: str | None = None) -> None:
        if screen:
            scan_state["screen"] = screen
        if scan_state["active"]:
            save_active_session(session_payload())

    def reset_setup(clear_session: bool = True) -> None:
        setup_data.update(
            park_name="",
            row_num="",
            table_num="",
            panels_per_level=0,
            level="Lower",
        )
        scan_state.update(
            level_order=["Lower", "Upper"],
            level_index=0,
            current_panel=1,
            active=False,
            screen="scanning",
        )
        if clear_session:
            clear_active_session()

    # --------------------------------------------------
    # ΜΙΚΡΑ UI HELPERS
    # --------------------------------------------------
    def page_shell(title: str, controls: list[ft.Control], width: int = 560) -> None:
        page.clean()
        page.add(
            ft.SafeArea(
                content=ft.Container(
                    width=width,
                    padding=16,
                    content=ft.Column(
                        controls=[
                            ft.Text(
                                title,
                                size=28,
                                weight=ft.FontWeight.BOLD,
                                text_align=ft.TextAlign.CENTER,
                            ),
                            *controls,
                        ],
                        spacing=14,
                        horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                )
            )
        )

    def section_card(
        title: str,
        controls: list[ft.Control],
        subtitle: str = "",
        bgcolor: str = "#F7F9FC",
    ) -> ft.Container:
        headings: list[ft.Control] = [
            ft.Text(title, size=18, weight=ft.FontWeight.BOLD, color="#17324D")
        ]
        if subtitle:
            headings.append(ft.Text(subtitle, size=12, color="#44546A"))
        return ft.Container(
            padding=16,
            bgcolor=bgcolor,
            border=ft.Border.all(1),
            border_radius=12,
            content=ft.Column(
                [*headings, *controls],
                spacing=10,
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            ),
        )

    def show_snack(message: str) -> None:
        if hasattr(page, "show_dialog"):
            page.show_dialog(ft.SnackBar(ft.Text(message)))

    async def feedback(success: bool = True) -> None:
        if haptic is None:
            return
        try:
            if success:
                await haptic.light_impact()
            else:
                await haptic.vibrate()
        except Exception:
            pass

    def run_feedback(success: bool = True) -> None:
        if haptic is not None and hasattr(page, "run_task"):
            page.run_task(feedback, success)

    async def save_bytes_dialog(data: bytes, filename: str, extension: str) -> str | None:
        picker = ft.FilePicker()
        return await picker.save_file(
            file_name=filename,
            file_type=ft.FilePickerFileType.CUSTOM,
            allowed_extensions=[extension],
            src_bytes=data,
        )

    def _scope_prefix(
        park_name: str | None = None,
        row_num: str | None = None,
        table_num: str | None = None,
        suffix: str = "",
    ) -> str:
        parts = ["SolarScanner"] + [p for p in (park_name, row_num, table_num) if p]
        if suffix:
            parts.append(suffix)
        return "_".join(str(part).replace(" ", "_") for part in parts)

    def report_handler(
        report_type: str,
        park_name: str | None = None,
        row_num: str | None = None,
        table_num: str | None = None,
        only_pending: bool = False,
        return_to: Callable | None = None,
    ) -> Callable:
        async def do_export(e):
            try:
                if report_type == "xlsx":
                    data = await asyncio.to_thread(
                        generate_excel_report_bytes, park_name, row_num, table_num, only_pending
                    )
                    extension = "xlsx"
                elif report_type == "pdf":
                    data = await asyncio.to_thread(
                        generate_pdf_report_bytes, park_name, row_num, table_num, only_pending
                    )
                    extension = "pdf"
                elif report_type == "csv":
                    data = await asyncio.to_thread(
                        export_csv_bytes, park_name, row_num, table_num, only_pending
                    )
                    extension = "csv"
                else:
                    data = await asyncio.to_thread(
                        generate_report_bundle_bytes, park_name, row_num, table_num, only_pending
                    )
                    extension = "zip"
                filename = default_export_name(
                    _scope_prefix(
                        park_name,
                        row_num,
                        table_num,
                        "pending"
                        if only_pending
                        else ("report" if extension != "zip" else "complete"),
                    ),
                    extension,
                )
                saved = await save_bytes_dialog(data, filename, extension)
                message = (
                    f"✅ {extension.upper()} αποθηκεύτηκε: {saved}"
                    if saved
                    else "Η αποθήκευση ακυρώθηκε."
                )
                if return_to:
                    return_to(message)
                else:
                    show_lobby(message)
            except Exception as exc:
                message = f"⚠️ Αποτυχία report: {exc}"
                if return_to:
                    return_to(message)
                else:
                    show_lobby(message)

        return do_export

    def digital_twin_export_handler(park_name: str, return_to: Callable | None = None):
        async def do_export(e):
            try:
                data, extension = map_html_bytes(park_name), "html"
                filename = default_export_name(
                    _scope_prefix(park_name, suffix="digital_twin"), extension
                )
                saved = await save_bytes_dialog(data, filename, extension)
                message = (
                    f"✅ Digital Twin αποθηκεύτηκε: {saved}" if saved else "Η αποθήκευση ακυρώθηκε."
                )
                if return_to:
                    return_to(message)
                else:
                    show_lobby(message)
            except Exception as exc:
                message = f"⚠️ Αποτυχία Digital Twin export: {exc}"
                if return_to:
                    return_to(message)
                else:
                    show_lobby(message)

        return do_export

    async def backup_click(e):
        try:
            data = await asyncio.to_thread(backup_database_bytes)
            filename = default_export_name("SolarScanner_backup", "db")
            saved = await save_bytes_dialog(data, filename, "db")
            show_lobby(f"✅ Backup αποθηκεύτηκε: {saved}" if saved else "Η αποθήκευση ακυρώθηκε.")
        except Exception as exc:
            show_lobby(f"⚠️ Αποτυχία backup: {exc}")

    def show_report_center(
        park_name: str | None = None,
        row_num: str | None = None,
        table_num: str | None = None,
        message_text: str = "",
        only_pending: bool = False,
    ):
        label = scope_label(park_name, row_num, table_num)

        def refresh(message: str = ""):
            show_report_center(park_name, row_num, table_num, message, only_pending)

        page_shell(
            "Reports & Final Export",
            [
                section_card(
                    "Επιλεγμένο πεδίο",
                    [ft.Text(label, size=17, weight=ft.FontWeight.BOLD)],
                    "Όλα τα αρχεία που θα δημιουργηθούν αφορούν αυτή την επιλογή.",
                    "#EEF5FB",
                ),
                ft.Text(message_text, text_align=ft.TextAlign.CENTER),
                section_card(
                    "Δεδομένα και έλεγχος",
                    [
                        ft.Button(
                            "CSV register (.csv)",
                            icon=ft.Icons.TABLE_ROWS,
                            on_click=report_handler(
                                "csv", park_name, row_num, table_num, only_pending, refresh
                            ),
                            width=390,
                        ),
                        ft.Button(
                            "Excel report (.xlsx)",
                            icon=ft.Icons.TABLE_VIEW,
                            on_click=report_handler(
                                "xlsx", park_name, row_num, table_num, only_pending, refresh
                            ),
                            width=390,
                        ),
                    ],
                    "Για φιλτράρισμα, διορθώσεις, παρατηρήσεις και αναλυτικό έλεγχο.",
                ),
                section_card(
                    "Παράδοση έργου",
                    [
                        ft.Button(
                            "PDF report (.pdf)",
                            icon=ft.Icons.PICTURE_AS_PDF,
                            on_click=report_handler(
                                "pdf", park_name, row_num, table_num, only_pending, refresh
                            ),
                            width=390,
                        ),
                        ft.Button(
                            "Complete report package (.zip)",
                            icon=ft.Icons.FOLDER_ZIP,
                            on_click=report_handler(
                                "zip", park_name, row_num, table_num, only_pending, refresh
                            ),
                            width=390,
                        ),
                    ],
                    "Το ZIP περιλαμβάνει Excel, PDF, CSV και το απλό Interactive Digital Twin.",
                    "#F2F7F3",
                ),
                ft.Text(
                    "Το geographic layout είναι αυτόματο schematic/digital twin. Για survey-grade "
                    "θέσεις χρειάζονται coordinates από CAD, orthomosaic ή τοπογραφικό.",
                    size=12,
                    text_align=ft.TextAlign.CENTER,
                ),
                ft.Button("Πίσω στο Lobby", on_click=lambda e: show_lobby()),
            ],
            width=520,
        )

    def _layout_preview_controls(park_name: str) -> list[ft.Control]:
        panels = build_panel_layout(park_name)
        grouped: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
        for panel in panels:
            grouped[panel["row_num"]][panel["table_num"]].append(panel)
        controls: list[ft.Control] = []
        for row_index, row_name in enumerate(sorted(grouped, key=natural_key, reverse=True)):
            table_cards: list[ft.Control] = []
            for table_name in sorted(grouped[row_name], key=natural_key):
                table_panels = grouped[row_name][table_name]
                panel_map = {
                    (panel["level"], int(panel["panel_num"])): panel for panel in table_panels
                }
                panel_numbers = sorted({int(panel["panel_num"]) for panel in table_panels})
                panel_pairs: list[ft.Control] = []
                for panel_num in panel_numbers[:120]:
                    pair_controls: list[ft.Control] = [
                        ft.Text(
                            f"Panel {panel_num}",
                            size=9,
                            weight=ft.FontWeight.BOLD,
                            text_align=ft.TextAlign.CENTER,
                        )
                    ]
                    for level in ("Upper", "Lower"):
                        panel = panel_map.get((level, panel_num))
                        if panel is None:
                            continue
                        pair_controls.append(
                            ft.Container(
                                width=64,
                                height=48,
                                bgcolor=panel["color"],
                                border_radius=6,
                                alignment=ft.Alignment.CENTER,
                                content=ft.Text(
                                    level,
                                    size=9,
                                    weight=ft.FontWeight.BOLD,
                                    color=ft.Colors.WHITE,
                                ),
                                tooltip=(
                                    f"{level} Panel {panel_num} · "
                                    f"{panel['serial_number'] or panel['status']} · "
                                    f"{panel.get('description') or 'Χωρίς παρατηρήσεις'}"
                                ),
                            )
                        )
                    panel_pairs.append(ft.Column(pair_controls, spacing=3))
                table_cards.append(
                    ft.Container(
                        padding=10,
                        border=ft.Border.all(1),
                        border_radius=8,
                        content=ft.Column(
                            [
                                ft.Text(table_name, weight=ft.FontWeight.BOLD),
                                ft.Row(
                                    panel_pairs,
                                    spacing=5,
                                    scroll=ft.ScrollMode.AUTO,
                                ),
                            ],
                            spacing=7,
                        ),
                    )
                )
            controls.append(
                ft.Container(
                    padding=12,
                    bgcolor="#E4EEF5",
                    border_radius=10,
                    content=ft.Column(
                        [
                            ft.Row(
                                [
                                    ft.Text(row_name, size=17, weight=ft.FontWeight.BOLD),
                                    ft.Text(
                                        "Επάνω φυσική σειρά"
                                        if row_index == 0
                                        else (
                                            "Πρώτη φυσική σειρά · επόμενη ↑"
                                            if row_index == len(grouped) - 1
                                            else "Επόμενη σειρά ↑"
                                        ),
                                        size=11,
                                        color="#557083",
                                    ),
                                ],
                                alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                            ),
                            ft.Row(
                                table_cards,
                                spacing=12,
                                scroll=ft.ScrollMode.AUTO,
                            ),
                        ],
                        spacing=8,
                    ),
                )
            )
        return controls or [ft.Text("Δεν υπάρχει ακόμη δομή για αυτό το Park.")]

    def show_layout_center(park_name: str | None = None, message_text: str = ""):
        parks = get_parks()
        if not parks:
            page_shell(
                "Installation Layout",
                [
                    ft.Text("Δεν υπάρχει Park. Δημιούργησε πρώτα μία καταγραφή."),
                    ft.Button("Lobby", on_click=lambda e: show_lobby()),
                ],
            )
            return
        selected_park = park_name if park_name in parks else parks[0]

        park_dropdown = ft.Dropdown(
            label="Park",
            value=selected_park,
            width=380,
            options=[ft.DropdownOption(key=p, text=p) for p in parks],
        )
        message = ft.Text(message_text, text_align=ft.TextAlign.CENTER)

        park_dropdown.on_select = lambda e: show_layout_center(park_dropdown.value)

        page_shell(
            "Interactive Digital Twin",
            [
                park_dropdown,
                section_card(
                    "Απλή διαδραστική κάτοψη",
                    [
                        ft.Button(
                            "Αποθήκευση Digital Twin (.html)",
                            icon=ft.Icons.DOWNLOAD,
                            on_click=digital_twin_export_handler(
                                selected_park,
                                lambda m: show_layout_center(selected_park, m),
                            ),
                        ),
                    ],
                    "Ανοίγει με διπλό κλικ σε Chrome ή Edge, ακόμη και χωρίς internet. "
                    "Δεν χρειάζεται QGIS ή άλλη ειδική εφαρμογή.",
                    "#EEF5FB",
                ),
                message,
                section_card(
                    "Πώς διαβάζεται",
                    [
                        ft.Text(
                            "Κάθε Panel εμφανίζεται ως δυάδα: Upper επάνω και Lower κάτω. "
                            "Τα τραπέζια της ίδιας σειράς είναι δίπλα-δίπλα και η επόμενη "
                            "φυσική σειρά τοποθετείται από πάνω."
                        )
                    ],
                    "Πάτησε ένα panel μέσα στο αρχείο για Serial, Status και Description.",
                ),
                ft.Text(
                    "Preview — ζευγάρια Upper / Lower",
                    size=21,
                    weight=ft.FontWeight.BOLD,
                ),
                *_layout_preview_controls(selected_park),
                ft.Row(
                    [
                        ft.Container(width=14, height=14, bgcolor=STATUS_COLORS["VALID"]),
                        ft.Text("VALID"),
                        ft.Container(width=14, height=14, bgcolor=STATUS_COLORS["EMPTY"]),
                        ft.Text("EMPTY"),
                        ft.Container(width=14, height=14, bgcolor=STATUS_COLORS["INACCESSIBLE"]),
                        ft.Text("INACCESSIBLE"),
                        ft.Container(width=14, height=14, bgcolor=STATUS_COLORS["DAMAGED_LABEL"]),
                        ft.Text("DAMAGED"),
                        ft.Container(width=14, height=14, bgcolor=STATUS_COLORS["UNSCANNED"]),
                        ft.Text("UNSCANNED"),
                    ],
                    alignment=ft.MainAxisAlignment.CENTER,
                    wrap=True,
                ),
                ft.Button("Πίσω στο Lobby", on_click=lambda e: show_lobby()),
            ],
            width=900,
        )

    # --------------------------------------------------
    # SETTINGS / ΤΕΧΝΙΚΟΣ / DEVICE
    # --------------------------------------------------
    def show_settings(message_text: str = ""):
        nonlocal technician, device_id, sync_endpoint, sync_api_key

        tech_field = ft.TextField(label="Technician ID", value=technician, width=380)
        device_field = ft.TextField(label="Device ID", value=device_id, width=380)
        endpoint_field = ft.TextField(
            label="Sync endpoint (πλήρες URL)",
            value=sync_endpoint,
            hint_text="π.χ. https://server.gr/api/scans/bulk",
            width=380,
        )
        api_key_field = ft.TextField(
            label="Sync API key (προαιρετικό)",
            value=sync_api_key,
            password=True,
            can_reveal_password=True,
            width=380,
        )
        message = ft.Text(message_text, text_align=ft.TextAlign.CENTER)

        def save_settings_click(e):
            nonlocal technician, device_id, sync_endpoint, sync_api_key
            new_tech = tech_field.value.strip()
            new_device = device_field.value.strip()
            if not new_tech or not new_device:
                message.value = "⚠️ Technician και Device ID δεν μπορούν να είναι κενά."
                page.update()
                return
            technician = new_tech
            device_id = new_device
            sync_endpoint = endpoint_field.value.strip()
            sync_api_key = api_key_field.value.strip()
            set_setting("technician", technician)
            set_setting("device_id", device_id)
            set_setting("sync_endpoint", sync_endpoint)
            set_setting("sync_api_key", sync_api_key)
            message.value = "✅ Οι ρυθμίσεις αποθηκεύτηκαν."
            page.update()

        page_shell(
            "Ρυθμίσεις",
            [
                ft.Text(
                    "Τα στοιχεία αυτά αποθηκεύονται σε κάθε scan και βοηθούν στο merge/sync.",
                    text_align=ft.TextAlign.CENTER,
                ),
                tech_field,
                device_field,
                endpoint_field,
                api_key_field,
                ft.Button("Αποθήκευση", icon=ft.Icons.SAVE, on_click=save_settings_click),
                ft.Button("Πίσω στο Lobby", on_click=lambda e: show_lobby()),
                message,
            ],
            width=480,
        )

    # --------------------------------------------------
    # SYNC CENTER
    # --------------------------------------------------
    def _post_pending(endpoint: str) -> tuple[bool, str, list[int]]:
        pending = get_pending_scans()
        if not pending:
            return True, "Δεν υπάρχουν εγγραφές για συγχρονισμό.", []
        payload = json.dumps(
            {
                "device_id": device_id,
                "technician": technician,
                "sent_at": datetime.now().isoformat(),
                "scans": pending,
            },
            ensure_ascii=False,
            default=str,
        ).encode("utf-8")
        request = urllib.request.Request(
            endpoint,
            data=payload,
            headers={
                "Content-Type": "application/json",
                **({"Authorization": f"Bearer {sync_api_key}"} if sync_api_key else {}),
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                if 200 <= response.status < 300:
                    body = response.read()
                    if not body:
                        return False, "Ο server επέστρεψε κενή απάντηση χωρίς accepted_ids.", []
                    try:
                        response_payload = json.loads(body.decode("utf-8"))
                        raw_accepted = response_payload["accepted_ids"]
                        if not isinstance(raw_accepted, list):
                            raise TypeError("accepted_ids is not a list")
                        pending_ids = {int(scan["id"]) for scan in pending}
                        accepted = list(dict.fromkeys(int(scan_id) for scan_id in raw_accepted))
                        if any(scan_id not in pending_ids for scan_id in accepted):
                            raise ValueError("accepted_ids contains an unknown local ID")
                        conflict_count = int(response_payload.get("conflict_count", 0))
                    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                        return False, f"Μη έγκυρη απάντηση sync server: {exc}", []
                    detail = f"Server response: {response.status} · accepted {len(accepted)}"
                    if conflict_count:
                        detail += f" · ⚠️ conflicts {conflict_count}"
                    return True, detail, accepted
                return False, f"Server response: {response.status}", []
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read().decode("utf-8")
            except Exception:
                detail = str(exc)
            return False, f"Server response: {exc.code} · {detail}", []
        except urllib.error.URLError as exc:
            return False, f"Αποτυχία σύνδεσης: {exc}", []
        except Exception as exc:
            return False, f"Σφάλμα sync: {exc}", []

    def show_sync_center(message_text: str = ""):
        pending_count = get_pending_sync_count()
        status = ft.Text(message_text, text_align=ft.TextAlign.CENTER)

        async def sync_now(e):
            if not sync_endpoint:
                status.value = "⚠️ Βάλε πρώτα Sync endpoint στις Ρυθμίσεις."
                page.update()
                return
            status.value = "Γίνεται συγχρονισμός..."
            page.update()
            ok, message, ids = await asyncio.to_thread(_post_pending, sync_endpoint)
            if ok and ids:
                mark_scans_synced(ids)
            show_sync_center(("✅ " if ok else "⚠️ ") + message)

        page_shell(
            "Sync Center",
            [
                ft.Text(f"Εγγραφές που περιμένουν sync: {pending_count}", size=18),
                ft.Text(
                    f"Endpoint: {sync_endpoint or 'Δεν έχει οριστεί'}",
                    text_align=ft.TextAlign.CENTER,
                ),
                ft.Button("Sync now", icon=ft.Icons.SYNC, on_click=sync_now),
                ft.Button(
                    "Pending Excel/PDF report",
                    icon=ft.Icons.DOWNLOAD,
                    on_click=lambda e: show_report_center(only_pending=True),
                ),
                ft.Button("Ρυθμίσεις", on_click=lambda e: show_settings()),
                ft.Button("Πίσω στο Lobby", on_click=lambda e: show_lobby()),
                status,
            ],
            width=480,
        )

    # --------------------------------------------------
    # AUDIT LOG
    # --------------------------------------------------
    def show_audit_log():
        rows = get_audit_log(150)
        controls: list[ft.Control] = []
        for row in rows:
            controls.append(
                ft.ExpansionTile(
                    title=f"{row['created_at']} — {row['action']}",
                    subtitle=f"{row['entity_type']} {row['entity_id']} · {row['actor']}",
                    controls=[
                        ft.Text(f"Before: {row['old_data']}", selectable=True),
                        ft.Text(f"After: {row['new_data']}", selectable=True),
                    ],
                )
            )
        if not controls:
            controls = [ft.Text("Δεν υπάρχουν ακόμη αλλαγές στο audit log.")]
        page_shell(
            "Audit Log",
            [
                ft.Text("Καταγράφει δημιουργίες, edits, renames και deletions."),
                ft.Button("Πίσω στο Lobby", on_click=lambda e: show_lobby()),
                *controls,
            ],
            width=700,
        )

    # --------------------------------------------------
    # STRUCTURE IMPORT
    # --------------------------------------------------
    def show_structure_import(message_text: str = ""):
        status = ft.Text(message_text, text_align=ft.TextAlign.CENTER)

        async def download_template(e):
            template = (
                "park_name,row_num,table_num,panels_per_level\n"
                "Park_A,Row_01,Table_01,15\n"
                "Park_A,Row_01,Table_02,15\n"
            ).encode("utf-8-sig")
            saved = await save_bytes_dialog(template, "SolarScanner_structure_template.csv", "csv")
            show_structure_import(
                f"✅ Template αποθηκεύτηκε: {saved}" if saved else "Η αποθήκευση ακυρώθηκε."
            )

        async def import_csv(e):
            picker = ft.FilePicker()
            files = await picker.pick_files(
                dialog_title="Επιλογή SolarScanner structure CSV",
                file_type=ft.FilePickerFileType.CUSTOM,
                allowed_extensions=["csv"],
                allow_multiple=False,
                with_data=True,
            )
            if not files:
                status.value = "Η εισαγωγή ακυρώθηκε."
                page.update()
                return
            selected = files[0]
            try:
                file_bytes = selected.bytes
                if file_bytes is None and selected.path:
                    file_bytes = await asyncio.to_thread(Path(selected.path).read_bytes)
                if not file_bytes:
                    raise ValueError("Δεν ήταν δυνατή η ανάγνωση του αρχείου.")
                count = await asyncio.to_thread(
                    import_work_tables_csv, file_bytes, technician, device_id
                )
                show_lobby(f"✅ Εισήχθη δομή για {count} Tables.")
            except (OSError, ValueError) as exc:
                status.value = f"⚠️ Αποτυχία import: {exc}"
                page.update()

        page_shell(
            "Import εγκατάστασης",
            [
                ft.Text(
                    "Φόρτωσε γνωστή δομή πριν από το πεδίο. Το CSV χρειάζεται "
                    "τις στήλες park_name, row_num, table_num και panels_per_level.",
                    text_align=ft.TextAlign.CENTER,
                ),
                ft.Button(
                    "Λήψη CSV template",
                    icon=ft.Icons.DOWNLOAD,
                    on_click=download_template,
                ),
                ft.Button(
                    "Επιλογή και import CSV",
                    icon=ft.Icons.UPLOAD_FILE,
                    on_click=import_csv,
                ),
                status,
                ft.Button("Πίσω στο Lobby", on_click=lambda e: show_lobby()),
            ],
            width=520,
        )

    # --------------------------------------------------
    # WIZARD SETUP
    # --------------------------------------------------
    def show_step(
        step_number: int,
        title: str,
        description: str,
        input_control: ft.Control,
        next_function: Callable,
        back_function: Callable | None = None,
        next_text: str = "Συνέχεια",
    ):
        buttons: list[ft.Control] = []
        if back_function:
            buttons.append(ft.Button("Πίσω", on_click=lambda e: back_function()))
        buttons.append(ft.Button(next_text, on_click=next_function))
        page_shell(
            title,
            [
                ft.Text(f"Βήμα {step_number} από 4"),
                ft.Text(description, text_align=ft.TextAlign.CENTER),
                input_control,
                ft.Row(buttons, alignment=ft.MainAxisAlignment.CENTER, wrap=True),
                ft.Button("Lobby", on_click=lambda e: show_lobby()),
            ],
            width=460,
        )

    def show_park_step():
        known_parks = get_parks()
        selected_value = setup_data["park_name"] if setup_data["park_name"] in known_parks else None
        selector = ft.Dropdown(
            label="Υπάρχον Park",
            value=selected_value,
            options=[ft.DropdownOption(key=park, text=park) for park in known_parks],
            width=350,
        )
        field = ft.TextField(
            label="Ή νέο Park",
            hint_text="π.χ. Park_A",
            value="" if selected_value else setup_data["park_name"],
            width=350,
        )

        def save(e):
            value = field.value.strip() or (selector.value or "").strip()
            if not value:
                field.error_text = "Συμπλήρωσε το όνομα του πάρκου."
                page.update()
                return
            setup_data["park_name"] = value
            show_row_step()

        show_step(
            1,
            "Επιλογή πάρκου",
            "Διάλεξε imported Park ή γράψε ένα νέο.",
            ft.Column([selector, field], horizontal_alignment=ft.CrossAxisAlignment.CENTER),
            save,
        )

    def show_row_step():
        known_rows = sorted(
            {table["row_num"] for table in get_work_tables(setup_data["park_name"])},
            key=natural_key,
        )
        selected_value = setup_data["row_num"] if setup_data["row_num"] in known_rows else None
        selector = ft.Dropdown(
            label="Υπάρχουσα Row",
            value=selected_value,
            options=[ft.DropdownOption(key=row, text=row) for row in known_rows],
            width=350,
        )
        field = ft.TextField(
            label="Ή νέα Row",
            hint_text="π.χ. Row_01",
            value="" if selected_value else setup_data["row_num"],
            width=350,
        )

        def save(e):
            value = field.value.strip() or (selector.value or "").strip()
            if not value:
                field.error_text = "Συμπλήρωσε τη σειρά."
                page.update()
                return
            setup_data["row_num"] = value
            show_table_step()

        show_step(
            2,
            "Επιλογή σειράς",
            f"Πάρκο: {setup_data['park_name']}\nΣε ποια σειρά θα γίνει η καταγραφή;",
            ft.Column([selector, field], horizontal_alignment=ft.CrossAxisAlignment.CENTER),
            save,
            show_park_step,
        )

    def show_table_step():
        known_tables = [
            table
            for table in get_work_tables(setup_data["park_name"])
            if table["row_num"] == setup_data["row_num"]
        ]
        known_tables.sort(key=lambda table: natural_key(table["table_num"]))
        known_names = [table["table_num"] for table in known_tables]
        selected_value = setup_data["table_num"] if setup_data["table_num"] in known_names else None
        selector = ft.Dropdown(
            label="Υπάρχον Table",
            value=selected_value,
            options=[ft.DropdownOption(key=name, text=name) for name in known_names],
            width=350,
        )
        field = ft.TextField(
            label="Ή νέο Table",
            hint_text="π.χ. Table_01",
            value="" if selected_value else setup_data["table_num"],
            width=350,
        )

        def save(e):
            value = field.value.strip() or (selector.value or "").strip()
            if not value:
                field.error_text = "Συμπλήρωσε το τραπέζι."
                page.update()
                return
            setup_data["table_num"] = value
            selected_meta = next(
                (table for table in known_tables if table["table_num"] == value),
                None,
            )
            if selected_meta is not None:
                setup_data["panels_per_level"] = int(selected_meta["panels_per_level"])
            show_panels_step()

        show_step(
            3,
            "Επιλογή τραπεζιού",
            f"{setup_data['park_name']} / {setup_data['row_num']}",
            ft.Column([selector, field], horizontal_alignment=ft.CrossAxisAlignment.CENTER),
            save,
            show_row_step,
        )

    def show_panels_step():
        previous = str(setup_data["panels_per_level"]) if setup_data["panels_per_level"] else ""
        field = ft.TextField(
            label="Panels ανά επίπεδο",
            hint_text="π.χ. 15",
            value=previous,
            keyboard_type=ft.KeyboardType.NUMBER,
            width=350,
        )

        def save(e):
            value = field.value.strip()
            if not value.isdigit() or int(value) <= 0:
                field.error_text = "Γράψε έναν ακέραιο μεγαλύτερο από 0."
                page.update()
                return
            setup_data["panels_per_level"] = int(value)
            setup_data["level"] = "Lower"
            show_confirmation()

        show_step(
            4,
            "Αριθμός panels",
            "Ο ίδιος αριθμός θα χρησιμοποιηθεί για Lower και Upper. "
            f"Η αρίθμηση 1→N ακολουθεί {SCAN_DIRECTION}.",
            field,
            save,
            show_table_step,
        )

    def show_confirmation():
        total = setup_data["panels_per_level"] * 2
        message = ft.Text(text_align=ft.TextAlign.CENTER)

        def start(e):
            setup_data["level"] = "Lower"
            scan_state.update(
                level_order=["Lower", "Upper"],
                level_index=0,
                current_panel=1,
                active=True,
                screen="scanning",
            )
            try:
                register_work_table(
                    setup_data["park_name"],
                    setup_data["row_num"],
                    setup_data["table_num"],
                    setup_data["panels_per_level"],
                    technician,
                    device_id,
                )
            except ValueError as exc:
                scan_state["active"] = False
                message.value = f"⚠️ {exc}"
                page.update()
                return
            persist_session("scanning")
            show_scan_page()

        page_shell(
            "Έλεγχος στοιχείων",
            [
                ft.Text(
                    f"Πάρκο: {setup_data['park_name']}\n"
                    f"Σειρά: {setup_data['row_num']}\n"
                    f"Τραπέζι: {setup_data['table_num']}\n"
                    f"Panels ανά επίπεδο: {setup_data['panels_per_level']}\n"
                    f"Σύνολο: {total}\n"
                    "Σειρά επιπέδων: Lower 1→N, μετά Upper 1→N\n"
                    f"Κατεύθυνση: {SCAN_DIRECTION}\n"
                    f"Τεχνικός: {technician}",
                    size=18,
                    text_align=ft.TextAlign.CENTER,
                ),
                ft.Row(
                    [
                        ft.Button("Πίσω", on_click=lambda e: show_panels_step()),
                        ft.Button("Έναρξη σάρωσης", icon=ft.Icons.PLAY_ARROW, on_click=start),
                    ],
                    alignment=ft.MainAxisAlignment.CENTER,
                    wrap=True,
                ),
                message,
                ft.Button("Lobby", on_click=lambda e: show_lobby()),
            ],
            width=470,
        )

    # --------------------------------------------------
    # SCANNING
    # --------------------------------------------------
    def show_camera_scanner(e=None):
        supported_platforms = {
            getattr(ft.PagePlatform, "ANDROID", None),
            getattr(ft.PagePlatform, "IOS", None),
        }
        if fc is None or (not page.web and page.platform not in supported_platforms):
            message = (
                "Η live camera λειτουργεί σε Android/iOS/Web. Στα Windows χρησιμοποίησε "
                "χειροκίνητη εισαγωγή ή Bluetooth/USB scanner που γράφει σαν πληκτρολόγιο."
            )
            show_scan_page(message)
            return

        status = ft.Text("Αρχικοποίηση κάμερας...", text_align=ft.TextAlign.CENTER)
        preview = fc.Camera(
            expand=True,
            preview_enabled=True,
            content=ft.Container(
                alignment=ft.Alignment.CENTER,
                content=ft.Icon(ft.Icons.CENTER_FOCUS_STRONG, color=ft.Colors.WHITE_70, size=55),
            ),
        )

        async def initialize_camera():
            try:
                if permission_handler is not None:
                    permission_status = await permission_handler.request(fph.Permission.CAMERA)
                    if permission_status not in {
                        fph.PermissionStatus.GRANTED,
                        fph.PermissionStatus.LIMITED,
                    }:
                        status.value = (
                            "Δεν δόθηκε άδεια κάμερας. Ενεργοποίησέ την από τις "
                            "ρυθμίσεις της συσκευής."
                        )
                        page.update()
                        return
                cameras = await preview.get_available_cameras()
                if not cameras:
                    status.value = "Δεν βρέθηκε διαθέσιμη κάμερα."
                    page.update()
                    return
                camera = next(
                    (c for c in cameras if "back" in str(getattr(c, "lens_direction", "")).lower()),
                    cameras[0],
                )
                await preview.initialize(
                    description=camera,
                    resolution_preset=fc.ResolutionPreset.HIGH,
                    enable_audio=False,
                    image_format_group=fc.ImageFormatGroup.JPEG,
                )
                status.value = (
                    "Κάμερα έτοιμη. Τοποθέτησε το barcode καθαρά στο κέντρο και πάτησε Scan."
                    if decoder_available()
                    else "Κάμερα έτοιμη, αλλά ο optional barcode decoder δεν είναι εγκατεστημένος."
                )
                page.update()
            except Exception as exc:
                status.value = f"Αποτυχία κάμερας: {exc}"
                page.update()

        async def capture_and_decode(e):
            try:
                status.value = "Λήψη και ανάγνωση barcode..."
                page.update()
                data = await preview.take_picture()
                code, detail = await asyncio.to_thread(decode_barcode_bytes, data)
                if code:
                    scan_state["camera_code"] = code.strip().upper()
                    scan_state["camera_method"] = "CAMERA"
                    show_scan_page(f"📷 {detail}: {code}")
                else:
                    status.value = detail
                    page.update()
            except Exception as exc:
                status.value = f"Αποτυχία λήψης: {exc}"
                page.update()

        page_shell(
            "Camera Barcode Scan",
            [
                ft.Container(
                    height=360, width=440, clip_behavior=ft.ClipBehavior.HARD_EDGE, content=preview
                ),
                status,
                ft.Button(
                    "Scan barcode",
                    icon=ft.Icons.QR_CODE_SCANNER,
                    on_click=capture_and_decode,
                    width=360,
                ),
                ft.Button("Πίσω στη χειροκίνητη εισαγωγή", on_click=lambda e: show_scan_page()),
            ],
            width=500,
        )
        if hasattr(page, "run_task"):
            page.run_task(initialize_camera)

    def show_scan_page(message_text: str = ""):
        scan_state["active"] = True
        persist_session("scanning")

        level = current_level()
        panel_num = int(scan_state["current_panel"])
        panels_per_level = int(setup_data["panels_per_level"])
        existing = get_scan_at_position(
            setup_data["park_name"],
            setup_data["row_num"],
            setup_data["table_num"],
            level,
            panel_num,
        )

        camera_code = scan_state.pop("camera_code", "")
        camera_method = scan_state.pop("camera_method", "")
        existing_serial = camera_code or (existing["serial_number"] if existing else "")
        existing_status = existing["status"] if existing else "VALID"
        existing_description = existing.get("description", "") if existing else ""
        existing_method = camera_method or (
            existing.get("entry_method", "MANUAL") if existing else "SCANNER"
        )

        serial_field = ft.TextField(
            label="Serial Number",
            hint_text="Scanner ή χειροκίνητη πληκτρολόγηση",
            value=existing_serial,
            autofocus=True,
            width=370,
        )
        description_field = ft.TextField(
            label="Description / Παρατηρήσεις",
            hint_text="Πρόβλημα που εντοπίστηκε ή διόρθωση που απαιτείται",
            value=existing_description,
            multiline=True,
            min_lines=2,
            max_lines=4,
            max_length=2000,
            width=370,
        )
        method_dropdown = ft.Dropdown(
            label="Τρόπος εισαγωγής",
            value=existing_method if existing_method in ENTRY_METHODS else "MANUAL",
            width=370,
            options=[ft.DropdownOption(key=m, text=m) for m in ["SCANNER", "MANUAL", "CAMERA"]],
        )
        message = ft.Text(message_text, text_align=ft.TextAlign.CENTER)

        progress = get_table_progress(
            setup_data["park_name"], setup_data["row_num"], setup_data["table_num"]
        )
        saved_in_level = progress["lower"] if level == "Lower" else progress["upper"]
        total_saved = progress["completed"]
        expected_total = max(progress["expected_total"], panels_per_level * 2)

        def move_next(last_label: str):
            if panel_num < panels_per_level:
                scan_state["current_panel"] = panel_num + 1
                persist_session("scanning")
                show_scan_page(f"✅ {last_label}")
                return
            if scan_state["level_index"] == 0:
                show_level_complete(last_label)
                return
            show_table_complete(last_label)

        def save_with_status(status: str, require_serial: bool, entry_method: str | None = None):
            serial_number = serial_field.value.strip().upper()
            if require_serial and not serial_number:
                serial_field.error_text = "Χρειάζεται Serial Number."
                run_feedback(False)
                page.update()
                return

            serial_to_store = serial_number if status in ("VALID", "DAMAGED_LABEL") else ""
            existing_id = existing["id"] if existing else None
            if serial_to_store and check_duplicate(serial_to_store, exclude_id=existing_id):
                serial_field.error_text = "Το Serial Number υπάρχει ήδη σε άλλη θέση."
                run_feedback(False)
                page.update()
                return

            serial_field.error_text = None
            method = entry_method or method_dropdown.value or "MANUAL"
            try:
                _, was_updated = save_scan(
                    park_name=setup_data["park_name"],
                    row_num=setup_data["row_num"],
                    table_num=setup_data["table_num"],
                    level=level,
                    panel_num=panel_num,
                    serial_number=serial_to_store,
                    status=status,
                    scanned_by=technician,
                    device_id=device_id,
                    entry_method=method,
                    description=description_field.value,
                )
            except (ValueError, OSError) as exc:
                if "παρατηρήσεις" in str(exc).casefold():
                    description_field.error_text = str(exc)
                else:
                    serial_field.error_text = str(exc)
                run_feedback(False)
                page.update()
                return
            run_feedback(True)
            action = "Ενημερώθηκε" if was_updated else "Αποθηκεύτηκε"
            label = serial_number or status
            move_next(f"{action}: {label}")

        def save_valid(e):
            save_with_status("VALID", True)

        def save_empty(e):
            save_with_status("EMPTY", False, "STATUS_BUTTON")

        def save_inaccessible(e):
            save_with_status("INACCESSIBLE", False, "STATUS_BUTTON")

        def save_damaged(e):
            save_with_status("DAMAGED_LABEL", False, "STATUS_BUTTON")

        def go_previous(e):
            if scan_state["current_panel"] > 1:
                scan_state["current_panel"] -= 1
            elif scan_state["level_index"] > 0:
                scan_state["level_index"] -= 1
                scan_state["current_panel"] = panels_per_level
            else:
                show_confirmation()
                return
            persist_session("scanning")
            show_scan_page("⬅️ Προηγούμενη θέση")

        serial_field.on_submit = save_valid

        status_note = ""
        if existing:
            status_note = f"Ήδη καταχωρημένο: {existing_status}. Η αποθήκευση θα κάνει update."

        page_shell(
            f"{level} Panel {panel_num}",
            [
                ft.Row(
                    [
                        ft.Button("Προηγούμενο", icon=ft.Icons.ARROW_BACK, on_click=go_previous),
                        ft.Button(
                            "Lobby", icon=ft.Icons.ACCOUNT_TREE, on_click=lambda e: show_lobby()
                        ),
                    ],
                    alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                    wrap=True,
                ),
                ft.Text(
                    f"{setup_data['park_name']} / {setup_data['row_num']} / {setup_data['table_num']}",
                    text_align=ft.TextAlign.CENTER,
                ),
                ft.Text(f"Τρέχον επίπεδο: {panel_num} από {panels_per_level}"),
                ft.Text(f"Κατεύθυνση Panel 1→N: {SCAN_DIRECTION}"),
                ft.ProgressBar(value=min(panel_num / panels_per_level, 1.0), width=370),
                ft.Text(f"Αποθηκευμένα στο {level}: {saved_in_level}/{panels_per_level}"),
                ft.Text(f"Σύνολο τραπεζιού: {total_saved}/{expected_total}"),
                ft.ProgressBar(
                    value=min(total_saved / expected_total, 1.0) if expected_total else 0,
                    width=370,
                ),
                serial_field,
                description_field,
                method_dropdown,
                ft.Button(
                    "Καταχώρηση VALID",
                    icon=ft.Icons.SAVE,
                    on_click=save_valid,
                    width=370,
                ),
                ft.Row(
                    [
                        ft.Button("EMPTY", on_click=save_empty),
                        ft.Button("INACCESSIBLE", on_click=save_inaccessible),
                    ],
                    alignment=ft.MainAxisAlignment.CENTER,
                    wrap=True,
                ),
                ft.Row(
                    [
                        ft.Button("DAMAGED LABEL", on_click=save_damaged),
                        ft.Button("Κάμερα", icon=ft.Icons.CAMERA_ALT, on_click=show_camera_scanner),
                    ],
                    alignment=ft.MainAxisAlignment.CENTER,
                    wrap=True,
                ),
                ft.Text(status_note, text_align=ft.TextAlign.CENTER),
                message,
            ],
            width=500,
        )

    def show_level_complete(last_label: str = ""):
        scan_state["active"] = True
        persist_session("level_complete")
        completed = current_level()
        next_level = scan_state["level_order"][1]

        def continue_next(e):
            scan_state["level_index"] = 1
            scan_state["current_panel"] = 1
            persist_session("scanning")
            show_scan_page(f"Ξεκίνησε το {next_level}.")

        page_shell(
            f"Ολοκληρώθηκε το {completed}",
            [
                ft.Icon(ft.Icons.CHECK_CIRCLE, size=70),
                ft.Text(f"Τελευταία καταχώρηση: {last_label}"),
                ft.Button(
                    f"Συνέχεια στο {next_level}",
                    icon=ft.Icons.ARROW_FORWARD,
                    on_click=continue_next,
                    width=360,
                ),
                ft.Button("Προηγούμενο panel", on_click=lambda e: show_scan_page()),
                ft.Button("Lobby", on_click=lambda e: show_lobby()),
            ],
            width=470,
        )

    def show_table_complete(last_label: str = ""):
        scan_state["active"] = True
        persist_session("table_complete")

        def new_table(e):
            clear_active_session()
            scan_state.update(active=False, level_index=0, current_panel=1, screen="scanning")
            setup_data["table_num"] = ""
            setup_data["level"] = "Lower"
            show_table_step()

        def new_row(e):
            clear_active_session()
            scan_state.update(active=False, level_index=0, current_panel=1, screen="scanning")
            setup_data["row_num"] = ""
            setup_data["table_num"] = ""
            setup_data["level"] = "Lower"
            show_row_step()

        def new_park(e):
            reset_setup()
            show_park_step()

        def finish(e):
            reset_setup()
            show_lobby("✅ Η εργασία ολοκληρώθηκε και το resume καθαρίστηκε.")

        def return_last(e):
            scan_state["level_index"] = 1
            scan_state["current_panel"] = setup_data["panels_per_level"]
            persist_session("scanning")
            show_scan_page("⬅️ Τελευταίο panel")

        page_shell(
            "Το τραπέζι ολοκληρώθηκε",
            [
                ft.Icon(ft.Icons.TASK_ALT, size=75),
                ft.Text(
                    f"{setup_data['park_name']} / {setup_data['row_num']} / {setup_data['table_num']}\n"
                    f"Τελευταία καταχώρηση: {last_label}",
                    text_align=ft.TextAlign.CENTER,
                ),
                ft.Button("Νέο Table", on_click=new_table, width=340),
                ft.Button("Νέα Row", on_click=new_row, width=340),
                ft.Button("Νέο Park", on_click=new_park, width=340),
                ft.Button("Ολοκλήρωση εργασίας", on_click=finish, width=340),
                ft.Button("Προηγούμενο panel", on_click=return_last),
                ft.Button("Lobby", on_click=lambda e: show_lobby()),
            ],
            width=480,
        )

    # --------------------------------------------------
    # EDITS
    # --------------------------------------------------
    def show_name_edit(kind: str, park_name: str, row_name: str = "", table_name: str = ""):
        old_value = park_name if kind == "park" else row_name if kind == "row" else table_name
        field = ft.TextField(label="Νέο όνομα", value=old_value, width=370)
        message = ft.Text(text_align=ft.TextAlign.CENTER)

        def save(e):
            value = field.value.strip()
            if kind == "park":
                ok, msg = rename_park(park_name, value, technician, device_id)
            elif kind == "row":
                ok, msg = rename_row(park_name, row_name, value, technician, device_id)
            else:
                ok, msg = rename_table(
                    park_name, row_name, table_name, value, technician, device_id
                )
            if ok:
                show_lobby("✅ " + msg)
            else:
                message.value = "⚠️ " + msg
                page.update()

        page_shell(
            f"Edit {kind.title()}",
            [
                ft.Text(f"Τρέχουσα τιμή: {old_value}"),
                field,
                ft.Button("Αποθήκευση", icon=ft.Icons.SAVE, on_click=save),
                ft.Button("Ακύρωση", on_click=lambda e: show_lobby()),
                message,
            ],
            width=460,
        )

    def show_scan_edit(scan_id: int):
        scan = get_scan_by_id(scan_id)
        if not scan:
            show_lobby("⚠️ Η εγγραφή δεν βρέθηκε.")
            return

        park_field = ft.TextField(label="Park", value=scan["park_name"], width=380)
        row_field = ft.TextField(label="Row", value=scan["row_num"], width=380)
        table_field = ft.TextField(label="Table", value=scan["table_num"], width=380)
        level_field = ft.Dropdown(
            label="Level",
            value=scan["level"],
            width=380,
            options=[
                ft.DropdownOption(key="Lower", text="Lower"),
                ft.DropdownOption(key="Upper", text="Upper"),
            ],
        )
        panel_field = ft.TextField(
            label="Panel number",
            value=str(scan["panel_num"]),
            keyboard_type=ft.KeyboardType.NUMBER,
            width=380,
        )
        serial_field = ft.TextField(label="Serial Number", value=scan["serial_number"], width=380)
        description_field = ft.TextField(
            label="Description / Παρατηρήσεις",
            hint_text="Πρόβλημα ή απαιτούμενη διόρθωση",
            value=scan.get("description", ""),
            multiline=True,
            min_lines=3,
            max_lines=6,
            max_length=2000,
            width=380,
        )
        status_field = ft.Dropdown(
            label="Status",
            value=scan["status"],
            width=380,
            options=[ft.DropdownOption(key=s, text=s) for s in VALID_STATUSES],
        )
        method_field = ft.Dropdown(
            label="Entry method",
            value=(
                scan.get("entry_method", "MANUAL")
                if scan.get("entry_method", "MANUAL") in ENTRY_METHODS
                else "MANUAL"
            ),
            width=380,
            options=[ft.DropdownOption(key=m, text=m) for m in ENTRY_METHODS],
        )
        message = ft.Text(text_align=ft.TextAlign.CENTER)

        def save(e):
            panel_text = panel_field.value.strip()
            if not panel_text.isdigit() or int(panel_text) <= 0:
                message.value = "⚠️ Το panel number πρέπει να είναι θετικός ακέραιος."
                page.update()
                return
            serial = serial_field.value.strip().upper()
            if status_field.value == "VALID" and not serial:
                message.value = "⚠️ Το VALID χρειάζεται Serial Number."
                page.update()
                return
            ok, msg = update_scan_record(
                scan_id=scan_id,
                park_name=park_field.value.strip(),
                row_num=row_field.value.strip(),
                table_num=table_field.value.strip(),
                level=level_field.value,
                panel_num=int(panel_text),
                serial_number=serial,
                status=status_field.value,
                scanned_by=technician,
                device_id=device_id,
                entry_method=method_field.value,
                description=description_field.value,
            )
            if ok:
                show_lobby("✅ " + msg)
            else:
                message.value = "⚠️ " + msg
                page.update()

        def confirm_delete(e):
            def do_delete(ev):
                if hasattr(page, "pop_dialog"):
                    page.pop_dialog()
                ok, msg = delete_scan(scan_id, technician, device_id)
                show_lobby(("✅ " if ok else "⚠️ ") + msg)

            if hasattr(page, "show_dialog"):
                dialog = ft.AlertDialog(
                    title=ft.Text("Διαγραφή panel;"),
                    content=ft.Text("Η ενέργεια θα καταγραφεί στο audit log."),
                    actions=[
                        ft.Button(
                            "Ακύρωση",
                            on_click=lambda ev: (
                                page.pop_dialog() if hasattr(page, "pop_dialog") else None
                            ),
                        ),
                        ft.Button("Διαγραφή", on_click=do_delete),
                    ],
                )
                page.show_dialog(dialog)
            else:
                do_delete(e)

        page_shell(
            "Edit Panel",
            [
                park_field,
                row_field,
                table_field,
                level_field,
                panel_field,
                serial_field,
                description_field,
                status_field,
                method_field,
                ft.Row(
                    [
                        ft.Button("Αποθήκευση", icon=ft.Icons.SAVE, on_click=save),
                        ft.Button("Διαγραφή", icon=ft.Icons.DELETE, on_click=confirm_delete),
                    ],
                    alignment=ft.MainAxisAlignment.CENTER,
                    wrap=True,
                ),
                ft.Button("Ακύρωση", on_click=lambda e: show_lobby()),
                message,
            ],
            width=500,
        )

    # --------------------------------------------------
    # LOBBY / TREE / SEARCH / EXPORT
    # --------------------------------------------------
    def show_table_details(
        park_name: str,
        row_name: str,
        table_name: str,
        page_number: int = 0,
    ):
        progress = get_table_progress(park_name, row_name, table_name)
        scans = get_scans_for_table(
            park_name,
            row_name,
            table_name,
            limit=max(progress["expected_total"], 1),
        )
        level_sections: list[ft.Control] = []
        for level in ("Upper", "Lower"):
            level_scans = sorted(
                (scan for scan in scans if scan["level"] == level),
                key=lambda scan: scan["panel_num"],
            )
            cards: list[ft.Control] = []
            for scan in level_scans:
                display_value = scan["serial_number"] or scan["status"]
                description = scan.get("description", "").strip()
                cards.append(
                    ft.Container(
                        width=330,
                        padding=12,
                        bgcolor="#FFFFFF",
                        border=ft.Border.all(1),
                        border_radius=10,
                        content=ft.Column(
                            [
                                ft.Row(
                                    [
                                        ft.Text(
                                            f"Panel {scan['panel_num']}",
                                            weight=ft.FontWeight.BOLD,
                                        ),
                                        ft.Text(scan["status"], color="#17324D"),
                                    ],
                                    alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                                ),
                                ft.Text(display_value),
                                ft.Text(
                                    description or "Χωρίς παρατηρήσεις",
                                    size=12,
                                    color="#A61B1B" if description else "#6B7785",
                                ),
                                ft.Text(
                                    f"{scan['scanned_by']} · {scan.get('entry_method', '')} · "
                                    f"{scan['scanned_at']}",
                                    size=10,
                                    color="#6B7785",
                                ),
                                ft.Button(
                                    "Edit",
                                    icon=ft.Icons.EDIT,
                                    on_click=lambda e, sid=scan["id"]: show_scan_edit(sid),
                                ),
                            ],
                            spacing=6,
                        ),
                    )
                )
            level_sections.append(
                section_card(
                    level,
                    [
                        ft.Row(cards, wrap=True, spacing=10, run_spacing=10)
                        if cards
                        else ft.Text("Δεν υπάρχουν ακόμη καταχωρημένα panels.")
                    ],
                    "Επάνω σειρά" if level == "Upper" else "Κάτω σειρά",
                    "#EEF5FB" if level == "Upper" else "#F5F7FA",
                )
            )

        page_shell(
            f"{park_name} / {row_name} / {table_name}",
            [
                ft.Text(
                    f"Καταχωρημένα {progress['completed']}/{progress['expected_total']} · "
                    f"Παρατηρήσεις {progress.get('notes_count', 0)}"
                ),
                ft.ProgressBar(value=min(progress["fraction"], 1.0)),
                *level_sections,
                ft.Row(
                    [
                        ft.Button(
                            "Table Report",
                            icon=ft.Icons.DESCRIPTION,
                            on_click=lambda e: show_report_center(park_name, row_name, table_name),
                        ),
                        ft.Button("Πίσω στο Lobby", on_click=lambda e: show_lobby()),
                    ],
                    alignment=ft.MainAxisAlignment.CENTER,
                    wrap=True,
                ),
            ],
            width=760,
        )

    def build_tree(
        matching_table_keys: set[tuple[str, str, str]] | None = None,
    ) -> list[ft.Control]:
        progress_rows = get_all_table_progress()
        if matching_table_keys is not None:
            progress_rows = [
                item
                for item in progress_rows
                if (item["park_name"], item["row_num"], item["table_num"]) in matching_table_keys
            ]

        tree: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
        for progress in progress_rows:
            tree[progress["park_name"]][progress["row_num"]].append(progress)

        park_tiles: list[ft.Control] = []
        for park_name in sorted(tree, key=natural_key):
            row_tiles: list[ft.Control] = []
            park_completed = 0
            park_expected = 0
            for row_name in sorted(tree[park_name], key=natural_key):
                table_tiles: list[ft.Control] = []
                row_completed = 0
                row_expected = 0
                for progress in sorted(
                    tree[park_name][row_name],
                    key=lambda item: natural_key(item["table_num"]),
                ):
                    table_name = progress["table_num"]
                    row_completed += progress["completed"]
                    row_expected += progress["expected_total"]
                    issues = progress["status_counts"].get("INACCESSIBLE", 0) + progress[
                        "status_counts"
                    ].get("DAMAGED_LABEL", 0)
                    percent = round(progress["fraction"] * 100)
                    table_tiles.append(
                        ft.ExpansionTile(
                            title=(
                                f"Table: {table_name} — {progress['completed']}/"
                                f"{progress['expected_total']} ({percent}%)"
                            ),
                            subtitle=(
                                f"VALID {progress['status_counts'].get('VALID', 0)} · "
                                f"EMPTY {progress['status_counts'].get('EMPTY', 0)} · "
                                f"Issues {issues} · Notes {progress.get('notes_count', 0)}"
                            ),
                            controls=[
                                ft.ProgressBar(value=min(progress["fraction"], 1.0)),
                                ft.Row(
                                    [
                                        ft.Button(
                                            "Προβολή panels",
                                            icon=ft.Icons.VIEW_LIST,
                                            on_click=lambda e, p=park_name, r=row_name, t=table_name: (
                                                show_table_details(p, r, t)
                                            ),
                                        ),
                                        ft.Button(
                                            "Edit Table",
                                            icon=ft.Icons.EDIT,
                                            on_click=lambda e, p=park_name, r=row_name, t=table_name: (
                                                show_name_edit("table", p, r, t)
                                            ),
                                        ),
                                        ft.Button(
                                            "Table Report",
                                            icon=ft.Icons.DESCRIPTION,
                                            on_click=lambda e, p=park_name, r=row_name, t=table_name: (
                                                show_report_center(p, r, t)
                                            ),
                                        ),
                                    ],
                                    wrap=True,
                                ),
                            ],
                        )
                    )

                park_completed += row_completed
                park_expected += row_expected
                row_tiles.append(
                    ft.ExpansionTile(
                        title=f"Row: {row_name} — {row_completed}/{row_expected}",
                        controls=[
                            ft.Row(
                                [
                                    ft.Button(
                                        "Edit Row",
                                        icon=ft.Icons.EDIT,
                                        on_click=lambda e, p=park_name, r=row_name: show_name_edit(
                                            "row", p, r
                                        ),
                                    ),
                                    ft.Button(
                                        "Row Report",
                                        icon=ft.Icons.DESCRIPTION,
                                        on_click=lambda e, p=park_name, r=row_name: (
                                            show_report_center(p, r)
                                        ),
                                    ),
                                ],
                                wrap=True,
                            ),
                            *table_tiles,
                        ],
                    )
                )

            park_tiles.append(
                ft.ExpansionTile(
                    title=f"Park: {park_name} — {park_completed}/{park_expected}",
                    controls=[
                        ft.Row(
                            [
                                ft.Button(
                                    "Edit Park",
                                    icon=ft.Icons.EDIT,
                                    on_click=lambda e, p=park_name: show_name_edit("park", p),
                                ),
                                ft.Button(
                                    "Park Report",
                                    icon=ft.Icons.DESCRIPTION,
                                    on_click=lambda e, p=park_name: show_report_center(p),
                                ),
                                ft.Button(
                                    "Layout",
                                    icon=ft.Icons.MAP,
                                    on_click=lambda e, p=park_name: show_layout_center(p),
                                ),
                            ],
                            wrap=True,
                        ),
                        *row_tiles,
                    ],
                )
            )
        return park_tiles

    def continue_current(e):
        if not scan_state["active"]:
            show_lobby("Δεν υπάρχει ενεργή εργασία.")
            return
        screen = scan_state.get("screen", "scanning")
        if screen == "level_complete":
            show_level_complete()
        elif screen == "table_complete":
            show_table_complete()
        else:
            show_scan_page()

    def show_lobby(message_text: str = "", query: str = "", notes_only: bool = False):
        # Ξαναφορτώνουμε το session ώστε να λειτουργεί και μετά από restart.
        stored = load_active_session()
        if stored:
            for key in setup_data:
                if key in stored:
                    setup_data[key] = stored[key]
            for key in scan_state:
                if key in stored:
                    scan_state[key] = stored[key]

        matching_table_keys: set[tuple[str, str, str]] | None = None
        matching_scans: list[dict[str, Any]] = []
        if query or notes_only:
            matching_scans = search_scans(query)
            if notes_only:
                matching_scans = [
                    scan for scan in matching_scans if str(scan.get("description", "")).strip()
                ]
            matching_table_keys = {
                (scan["park_name"], scan["row_num"], scan["table_num"]) for scan in matching_scans
            }
        tree_controls = build_tree(matching_table_keys)
        search_field = ft.TextField(
            label="Αναζήτηση",
            hint_text="SN, Park, Row, Table, Status, Technician ή Description",
            value=query,
            width=390,
        )
        search_filter = ft.Dropdown(
            label="Φίλτρο",
            value="NOTES" if notes_only else "ALL",
            width=210,
            options=[
                ft.DropdownOption(key="ALL", text="Όλα τα panels"),
                ft.DropdownOption(key="NOTES", text="Μόνο με παρατηρήσεις"),
            ],
        )

        def search_click(e):
            show_lobby(
                query=search_field.value.strip(),
                notes_only=search_filter.value == "NOTES",
            )

        search_field.on_submit = search_click

        top_buttons: list[ft.Control] = [
            ft.Button(
                "Νέα καταγραφή",
                icon=ft.Icons.ADD,
                on_click=lambda e: (reset_setup(), show_park_step()),
            )
        ]
        if scan_state["active"] and setup_data["park_name"]:
            top_buttons.insert(
                0,
                ft.Button(
                    "Συνέχεια scanning",
                    icon=ft.Icons.PLAY_ARROW,
                    on_click=continue_current,
                ),
            )

        if not tree_controls:
            tree_controls = [
                ft.Container(
                    padding=24,
                    content=ft.Text(
                        "Δεν βρέθηκαν καταγραφές.",
                        text_align=ft.TextAlign.CENTER,
                    ),
                )
            ]

        search_result_controls: list[ft.Control] = []
        if query or notes_only:
            result_tiles: list[ft.Control] = []
            for scan in matching_scans[:50]:
                description = str(scan.get("description", "")).strip()
                result_tiles.append(
                    ft.ListTile(
                        title=ft.Text(
                            f"{scan['park_name']} / {scan['row_num']} / {scan['table_num']} · "
                            f"{scan['level']} Panel {scan['panel_num']}"
                        ),
                        subtitle=ft.Text(
                            f"{scan['serial_number'] or scan['status']}"
                            + (f"\n{description}" if description else "\nΧωρίς παρατηρήσεις")
                        ),
                        trailing=ft.Button(
                            "Edit",
                            icon=ft.Icons.EDIT,
                            on_click=lambda e, sid=scan["id"]: show_scan_edit(sid),
                        ),
                    )
                )
            if not result_tiles:
                result_tiles = [ft.Text("Δεν βρέθηκαν panels με αυτά τα κριτήρια.")]
            search_result_controls.append(
                section_card(
                    f"Αποτελέσματα ({len(matching_scans)})",
                    result_tiles,
                    "Εμφανίζονται έως 50 αποτελέσματα. Πάτησε Edit για αλλαγή παρατηρήσεων.",
                    "#FFF8E8" if notes_only else "#F7F9FC",
                )
            )

        pending = get_pending_sync_count()
        page_shell(
            "SolarScanner Lobby",
            [
                ft.Text(
                    f"Σύνολο θέσεων: {get_scan_count()} · Pending sync: {pending} · Technician: {technician}",
                    text_align=ft.TextAlign.CENTER,
                ),
                ft.Text(message_text, text_align=ft.TextAlign.CENTER),
                ft.Row(top_buttons, alignment=ft.MainAxisAlignment.CENTER, wrap=True),
                section_card(
                    "Αναζήτηση panels",
                    [
                        ft.Row(
                            [search_field, search_filter],
                            alignment=ft.MainAxisAlignment.CENTER,
                            wrap=True,
                        ),
                        ft.Row(
                            [
                                ft.Button("Search", icon=ft.Icons.SEARCH, on_click=search_click),
                                ft.Button("Clear", on_click=lambda e: show_lobby()),
                            ],
                            alignment=ft.MainAxisAlignment.CENTER,
                        ),
                    ],
                    "Αναζήτησε και μέσα στις παρατηρήσεις ή δείξε μόνο panels που θέλουν έλεγχο.",
                ),
                *search_result_controls,
                section_card(
                    "Εργαλεία έργου",
                    [
                        ft.Row(
                            [
                                ft.Button(
                                    "Reports",
                                    icon=ft.Icons.DESCRIPTION,
                                    on_click=lambda e: show_report_center(),
                                ),
                                ft.Button(
                                    "Import Structure",
                                    icon=ft.Icons.UPLOAD_FILE,
                                    on_click=lambda e: show_structure_import(),
                                ),
                                ft.Button(
                                    "Digital Twin",
                                    icon=ft.Icons.MAP,
                                    on_click=lambda e: show_layout_center(),
                                ),
                                ft.Button("Backup DB", icon=ft.Icons.BACKUP, on_click=backup_click),
                                ft.Button(
                                    "Sync",
                                    icon=ft.Icons.SYNC,
                                    on_click=lambda e: show_sync_center(),
                                ),
                                ft.Button(
                                    "Settings",
                                    icon=ft.Icons.SETTINGS,
                                    on_click=lambda e: show_settings(),
                                ),
                                ft.Button(
                                    "Audit",
                                    icon=ft.Icons.HISTORY,
                                    on_click=lambda e: show_audit_log(),
                                ),
                            ],
                            alignment=ft.MainAxisAlignment.CENTER,
                            wrap=True,
                        )
                    ],
                    "Reports, layout, backup, συγχρονισμός και ρυθμίσεις.",
                ),
                ft.Divider(),
                *tree_controls,
            ],
            width=760,
        )

    # Εκκίνηση από Lobby.
    show_lobby()


def run_app() -> None:
    """Run a packaged build as a reliable local browser application.

    PyInstaller is treated as an embedded Flet runtime, so the normal desktop
    view does not launch its own window. A local-only web server gives the same
    interface and works on Windows without Python or an internet connection.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = int(probe.getsockname()[1])

    timer = threading.Timer(
        1.5,
        lambda: webbrowser.open(f"http://127.0.0.1:{port}"),
    )
    timer.daemon = True
    timer.start()
    ft.run(
        main,
        host="127.0.0.1",
        port=port,
        view=ft.AppView.WEB_BROWSER,
    )


if __name__ == "__main__":
    run_app()
