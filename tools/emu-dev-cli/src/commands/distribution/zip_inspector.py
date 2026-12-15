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

"""ZIP inspection and HTTP Range outer-zip helpers for distribution sizes."""

from __future__ import annotations

import logging
from pathlib import Path
import struct
from typing import Any
import urllib.error
import urllib.parse
import zipfile

from clients.artifact_service import BUILD_API_BASE_URL, HttpStatusError
from core.errors import ExecutionError
from lib.dashboard_ab import AbRestQueryClient as _BaseAbRestQueryClient

LOGGER = logging.getLogger(__name__)

ZIP_EOCD_SIG = b"PK\x05\x06"
ZIP64_EOCD_SIG = b"PK\x06\x06"
ZIP_CD_ENTRY_SIG = b"PK\x01\x02"
ZIP64_EXTRA_HEADER_ID = 0x0001
RANGE_TAIL_BYTES = 65536


def _collect_zip_entries(
    zf: zipfile.ZipFile,
) -> tuple[list[dict[str, Any]], int, int]:
    files: list[dict[str, Any]] = []
    compressed_sum = 0
    uncompressed_sum = 0
    for info in zf.infolist():
        if info.is_dir() or info.filename.endswith("/"):
            continue
        comp = int(info.compress_size)
        uncomp = int(info.file_size)
        files.append({"p": info.filename, "c": comp, "u": uncomp})
        compressed_sum += comp
        uncompressed_sum += uncomp
    files.sort(key=lambda item: item["p"])
    return files, compressed_sum, uncompressed_sum


def inspect_zip_archive(
    zip_path: Path,
) -> tuple[list[dict[str, Any]], int, int]:
    """Reads per-file compressed and uncompressed byte counts from a zip archive."""
    with zipfile.ZipFile(zip_path, "r") as zf:
        return _collect_zip_entries(zf)


def _find_cd_offset_and_size(tail: bytes) -> tuple[int, int] | None:
    """Extracts Central Directory (offset, size) from the tail bytes of a zip archive."""
    eocd_pos = tail.rfind(ZIP_EOCD_SIG)
    if eocd_pos == -1 or eocd_pos + 22 > len(tail):
        return None
    _, _, _, _, _, cd_size, cd_offset, _ = struct.unpack(
        "<4sHHHHIIH", tail[eocd_pos : eocd_pos + 22]
    )
    if cd_offset != 0xFFFFFFFF and cd_size != 0xFFFFFFFF:
        return int(cd_offset), int(cd_size)

    z64_pos = tail.rfind(ZIP64_EOCD_SIG, 0, eocd_pos)
    if z64_pos == -1 or z64_pos + 56 > len(tail):
        return None
    _, _, _, _, _, _, _, _, cd_size64, cd_offset64 = struct.unpack(
        "<4sQHHIIQQQQ", tail[z64_pos : z64_pos + 56]
    )
    return int(cd_offset64), int(cd_size64)


def _parse_zip64_uncompressed_size(extra_bytes: bytes) -> int | None:
    """Extracts the 64-bit uncompressed size field from a ZIP64 extra block."""
    ep = 0
    extra_len = len(extra_bytes)
    while ep + 4 <= extra_len:
        hdr_id, data_sz = struct.unpack("<HH", extra_bytes[ep : ep + 4])
        if hdr_id == ZIP64_EXTRA_HEADER_ID and ep + 12 <= extra_len:
            return int(struct.unpack("<Q", extra_bytes[ep + 4 : ep + 12])[0])
        ep += 4 + data_sz
    return None


def _extract_inner_zip_size_from_cd(
    cd_bytes: bytes, inner_entry_name: str
) -> int | None:
    """Finds an entry's uncompressed byte size inside a ZIP Central Directory buffer."""
    pos = 0
    cd_len = len(cd_bytes)
    while pos + 46 <= cd_len:
        if cd_bytes[pos : pos + 4] != ZIP_CD_ENTRY_SIG:
            break
        _, uncomp_size, fname_len, extra_len, comment_len = struct.unpack(
            "<IIHHH", cd_bytes[pos + 20 : pos + 34]
        )
        fname_start = pos + 46
        fname_end = fname_start + fname_len
        if fname_end > cd_len:
            break
        fname = cd_bytes[fname_start:fname_end].decode("utf-8", errors="replace")
        if fname != inner_entry_name:
            pos = fname_end + extra_len + comment_len
            continue
        if uncomp_size != 0xFFFFFFFF:
            return int(uncomp_size)
        extra = cd_bytes[fname_end : fname_end + extra_len]
        return _parse_zip64_uncompressed_size(extra)
    return None


class AbRestQueryClient(_BaseAbRestQueryClient):
    """Android Build v4 query client with outer-zip HTTP Range inspection."""

    def get_inner_zip_size_via_range(
        self, bid: str, target: str, outer_zip: str, inner_entry_name: str
    ) -> int | None:
        """Reads an inner zip entry's byte size via HTTP Range requests."""
        enc_bid = urllib.parse.quote(str(bid), safe="")
        enc_target = urllib.parse.quote(target, safe="")
        enc_outer = urllib.parse.quote(outer_zip, safe="")
        url = (
            f"{BUILD_API_BASE_URL}/builds/{enc_bid}/{enc_target}/attempts/"
            f"latest/artifacts/{enc_outer}/url?redirect=false"
        )
        try:
            signed_url = self.get_json(url).get("signedUrl")
            if not signed_url:
                return None
            tail = self.get_bytes_range(signed_url, f"bytes=-{RANGE_TAIL_BYTES}")
            cd_loc = _find_cd_offset_and_size(tail)
            if not cd_loc or cd_loc[1] <= 0:
                return None
            cd_offset, cd_size = cd_loc
            cd_bytes = self.get_bytes_range(
                signed_url, f"bytes={cd_offset}-{cd_offset + cd_size - 1}"
            )
            return _extract_inner_zip_size_from_cd(cd_bytes, inner_entry_name)
        except (
            ExecutionError,
            HttpStatusError,
            OSError,
            urllib.error.URLError,
            ValueError,
        ) as exc:
            LOGGER.warning(
                "Skipping Range size probe for %s inside %s on go/ab/%s (%s): %s",
                inner_entry_name,
                outer_zip,
                bid,
                target,
                exc,
            )
            return None
