# Copyright 2026 The Android Open Source Project
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Image validation and header dimension parsers for `lib.snipit`."""

from __future__ import annotations

import math
import os
import struct

MIN_SCALE_FACTOR = 1.0
MAX_HEADER_READ_BYTES = 65536

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_MIN_HEADER_LEN = 24
GIF87A_SIGNATURE = b"GIF87a"
GIF89A_SIGNATURE = b"GIF89a"
GIF_MIN_HEADER_LEN = 10
RIFF_SIGNATURE = b"RIFF"
WEBP_SIGNATURE = b"WEBP"
WEBP_MIN_HEADER_LEN = 30
WEBP_VP8X_CHUNK = b"VP8X"
WEBP_VP8_CHUNK = b"VP8 "
WEBP_VP8L_CHUNK = b"VP8L"
WEBP_VP8_START_CODE = b"\x9d\x01\x2a"
WEBP_VP8L_SIGNATURE_BYTE = 0x2F
WEBP_DIM_MASK_14BIT = 0x3FFF
WEBP_DIM_MASK_16BIT = 0x3FFF
JPEG_SOI_MARKER = b"\xff\xd8"
JPEG_MARKER_PREFIX = 0xFF
JPEG_EOI_MARKER = 0xD9
JPEG_SOS_MARKER = 0xDA
JPEG_SOF_MARKERS: frozenset[int] = frozenset(
    {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
)

SUPPORTED_IMAGE_MIMES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

VIDEO_EXTENSIONS: frozenset[str] = frozenset({".mp4", ".webm", ".mov"})


def validate_scale_factor(device_scale_factor: float) -> float:
    """Validates `--device-scale-factor` and returns a finite float >= 1.0."""
    if not math.isfinite(device_scale_factor) or device_scale_factor < MIN_SCALE_FACTOR:
        raise ValueError(
            f"Invalid --device-scale-factor '{device_scale_factor}'. "
            "Provide a finite number >= 1.0 (e.g., 1 for 1x displays or 2 for 2x HiDPI captures)."
        )
    return float(device_scale_factor)


def display_px(px: int, scale: float) -> int:
    """Converts an image dimension from device pixels to CSS display pixels."""
    if scale <= MIN_SCALE_FACTOR:
        return px
    return max(1, int(round(px / scale)))


def detect_image_mime(image_path: str) -> str:
    """Validates a local image file extension and returns its MIME type."""
    ext = os.path.splitext(image_path)[1].lower()
    mime_type = SUPPORTED_IMAGE_MIMES.get(ext)
    if mime_type:
        return mime_type

    supported = ", ".join(sorted(SUPPORTED_IMAGE_MIMES.keys()))
    video_hint = (
        " Use `emu-dev-cli screencast` to upload video recordings."
        if ext in VIDEO_EXTENSIONS
        else ""
    )
    raise ValueError(
        f"Unsupported image extension '{ext or '<none>'}' for '{image_path}'. "
        f"Provide a static image in one of the supported formats: {supported}.{video_hint}"
    )


def validate_image_file(image_path: str) -> tuple[str, str, int]:
    """Resolves `image_path` and returns `(abs_path, mime_type, size_bytes)`."""
    abs_path = os.path.abspath(os.path.expanduser(image_path))
    if not os.path.exists(abs_path):
        raise FileNotFoundError(
            f"Image file not found at '{abs_path}'. Verify the path exists and retry."
        )
    if not os.path.isfile(abs_path):
        raise ValueError(
            f"Image path '{abs_path}' is not a regular file. "
            "Pass a .png, .jpg, .jpeg, .webp, or .gif image file."
        )
    size_bytes = os.path.getsize(abs_path)
    if size_bytes <= 0:
        raise ValueError(
            f"Image file '{abs_path}' is empty (0 bytes). "
            "Provide a non-empty .png, .jpg, .jpeg, .webp, or .gif screenshot."
        )
    mime_type = detect_image_mime(abs_path)
    return abs_path, mime_type, size_bytes


def _parse_png_dimensions(header: bytes) -> tuple[int, int] | None:
    if len(header) < PNG_MIN_HEADER_LEN or not header.startswith(PNG_SIGNATURE):
        return None
    if header[12:16] != b"IHDR":
        return None
    width, height = struct.unpack(">II", header[16:24])
    return (width, height) if width > 0 and height > 0 else None


def _parse_gif_dimensions(header: bytes) -> tuple[int, int] | None:
    if len(header) < GIF_MIN_HEADER_LEN:
        return None
    if not (header.startswith(GIF87A_SIGNATURE) or header.startswith(GIF89A_SIGNATURE)):
        return None
    width, height = struct.unpack("<HH", header[6:10])
    return (width, height) if width > 0 and height > 0 else None


def _parse_webp_dimensions(header: bytes) -> tuple[int, int] | None:
    if (
        len(header) < WEBP_MIN_HEADER_LEN
        or header[:4] != RIFF_SIGNATURE
        or header[8:12] != WEBP_SIGNATURE
    ):
        return None
    chunk = header[12:16]
    if chunk == WEBP_VP8X_CHUNK:
        width = 1 + int.from_bytes(header[24:27], "little")
        height = 1 + int.from_bytes(header[27:30], "little")
        return (width, height) if width > 0 and height > 0 else None
    if chunk == WEBP_VP8_CHUNK and header[23:26] == WEBP_VP8_START_CODE:
        raw_w, raw_h = struct.unpack("<HH", header[26:30])
        width = raw_w & WEBP_DIM_MASK_16BIT
        height = raw_h & WEBP_DIM_MASK_16BIT
        return (width, height) if width > 0 and height > 0 else None
    if chunk == WEBP_VP8L_CHUNK and header[20] == WEBP_VP8L_SIGNATURE_BYTE:
        bits = struct.unpack("<I", header[21:25])[0]
        width = (bits & WEBP_DIM_MASK_14BIT) + 1
        height = ((bits >> 14) & WEBP_DIM_MASK_14BIT) + 1
        return (width, height) if width > 0 and height > 0 else None
    return None


def _parse_jpeg_dimensions(header: bytes) -> tuple[int, int] | None:
    if len(header) < 4 or not header.startswith(JPEG_SOI_MARKER):
        return None
    idx = 2
    limit = len(header)
    while idx + 4 <= limit:
        if header[idx] != JPEG_MARKER_PREFIX:
            idx += 1
            continue
        while idx < limit and header[idx] == JPEG_MARKER_PREFIX:
            idx += 1
        if idx >= limit:
            return None
        marker = header[idx]
        idx += 1
        if marker in (JPEG_EOI_MARKER, JPEG_SOS_MARKER):
            return None
        if marker == 0x00 or (0xD0 <= marker <= 0xD7):
            continue
        if idx + 2 > limit:
            return None
        seg_len = struct.unpack(">H", header[idx : idx + 2])[0]
        if seg_len < 2 or idx + seg_len > limit:
            return None
        if marker in JPEG_SOF_MARKERS and seg_len >= 7:
            height, width = struct.unpack(">HH", header[idx + 3 : idx + 7])
            return (width, height) if width > 0 and height > 0 else None
        idx += seg_len
    return None


def detect_image_dimensions(image_path: str) -> tuple[int, int] | None:
    """Reads image header bytes to extract `(width, height)`, or None if unknown."""
    try:
        with open(image_path, "rb") as fh:
            header = fh.read(MAX_HEADER_READ_BYTES)
    except OSError:
        return None

    for parser in (
        _parse_png_dimensions,
        _parse_gif_dimensions,
        _parse_webp_dimensions,
        _parse_jpeg_dimensions,
    ):
        dims = parser(header)
        if dims is not None:
            return dims
    return None
