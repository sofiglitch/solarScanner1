"""Optional barcode decoder used by the mobile camera screen.

The guaranteed field workflow remains manual entry or a Bluetooth/USB scanner.
If zxing-cpp is installed for the target platform, captured camera photos can
also be decoded locally without internet.
"""

from __future__ import annotations

import io
from importlib.util import find_spec
from typing import Any

from PIL import Image


def decoder_available() -> bool:
    if find_spec("zxingcpp") is not None:
        return True
    return find_spec("cv2") is not None


def decode_barcode_bytes(data: bytes) -> tuple[str | None, str]:
    if not data:
        return None, "The captured image is empty."

    zxing_error = ""
    try:
        import zxingcpp  # type: ignore

        image = Image.open(io.BytesIO(data)).convert("RGB")
        results: list[Any] = list(zxingcpp.read_barcodes(image))
        if results:
            text = str(results[0].text).strip()
            if text:
                return text, f"Detected {getattr(results[0], 'format', 'barcode')}"
    except ImportError:
        zxing_error = "zxing-cpp is not installed; using the QR fallback."
    except Exception as exc:
        zxing_error = f"Primary barcode decoder failed: {exc}"

    # OpenCV publishes Android-compatible builds through Flet's mobile package
    # workflow. It gives the offline Android app a reliable QR fallback even
    # when the broader zxing-cpp desktop decoder is unavailable.
    try:
        import cv2
        import numpy as np

        encoded = np.frombuffer(data, dtype=np.uint8)
        image = cv2.imdecode(encoded, cv2.IMREAD_COLOR)
        if image is None:
            return None, "The captured image could not be opened."

        detector = cv2.QRCodeDetector()
        if hasattr(detector, "detectAndDecodeMulti"):
            detected, values, _, _ = detector.detectAndDecodeMulti(image)
            if detected:
                for value in values:
                    text = str(value).strip()
                    if text:
                        return text, "Detected QR code"
        value, _, _ = detector.detectAndDecode(image)
        text = str(value).strip()
        if text:
            return text, "Detected QR code"
    except ImportError:
        return None, (
            "No local barcode decoder is installed. Use a Bluetooth/USB scanner "
            "or install requirements-camera.txt."
        )
    except Exception as exc:
        detail = f"QR decoding failed: {exc}"
        if zxing_error:
            detail = f"{zxing_error} {detail}"
        return None, detail

    return None, "No barcode or QR code was detected. Move closer and improve lighting."
