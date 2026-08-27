from __future__ import annotations

import io

import qrcode

from barcode_decoder import decode_barcode_bytes


def test_qr_code_is_decoded_offline() -> None:
    image = qrcode.make("PV-SERIAL-12345")
    output = io.BytesIO()
    image.save(output, format="PNG")

    value, detail = decode_barcode_bytes(output.getvalue())

    assert value == "PV-SERIAL-12345"
    assert "Detected" in detail


def test_empty_camera_image_has_clear_error() -> None:
    value, detail = decode_barcode_bytes(b"")
    assert value is None
    assert "empty" in detail.lower()
