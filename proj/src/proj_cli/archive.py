"""Safe ZIP transmittal inspection with zip-slip and zip-bomb guards."""

from __future__ import annotations

import hashlib
import os
import posixpath
import re
import zipfile
from typing import Dict, List, Optional, Set, Tuple

from .paths import SUPPORTED_EXTS, long_path

MAX_ZIP_ENTRIES = 2000
MAX_ZIP_ENTRY_UNCOMPRESSED_BYTES = 100 * 1024 * 1024  # 100 MiB per entry
MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES = 500 * 1024 * 1024  # 500 MiB total archive
MAX_ZIP_COMPRESSION_RATIO = 100.0
_RATIO_MIN_UNCOMPRESSED_BYTES = 64 * 1024  # 64 KiB floor avoids false positives on tiny blank files

_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def validate_zip_entry_name(raw_name: str) -> str:
    """Validate and normalize a ZIP entry path, raising ValueError on zip-slip attempts."""
    if not raw_name or "\x00" in raw_name:
        raise ValueError(f"zip_slip: invalid or null-byte entry name {raw_name!r}")

    norm = raw_name.replace("\\", "/")
    if norm.startswith("/") or norm.startswith("//") or _WIN_DRIVE_RE.match(norm):
        raise ValueError(f"zip_slip: absolute path rejected: {raw_name!r}")

    parts = norm.split("/")
    if any(p == ".." for p in parts):
        raise ValueError(f"zip_slip: parent traversal rejected: {raw_name!r}")

    cleaned = posixpath.normpath(norm).lstrip("./")
    if not cleaned or cleaned == ".." or cleaned.startswith("../") or cleaned.startswith("/"):
        raise ValueError(f"zip_slip: normalized traversal rejected: {raw_name!r}")

    return cleaned


def check_zip_entry_limits(
    info: zipfile.ZipInfo,
    *,
    max_entry_bytes: int = MAX_ZIP_ENTRY_UNCOMPRESSED_BYTES,
    max_ratio: float = MAX_ZIP_COMPRESSION_RATIO,
) -> Optional[str]:
    """Return a rejection reason string if a single ZipInfo violates bomb limits, else None."""
    uncompressed = int(info.file_size or 0)
    compressed = int(info.compress_size or 0)

    if uncompressed < 0 or compressed < 0:
        return "zip_bomb_invalid_size"
    if uncompressed > max_entry_bytes:
        return f"zip_bomb_entry_size: {uncompressed} > {max_entry_bytes}"
    if uncompressed >= _RATIO_MIN_UNCOMPRESSED_BYTES:
        if compressed == 0:
            return f"zip_bomb_ratio: infinite ratio ({uncompressed} bytes / 0 compressed)"
        ratio = uncompressed / float(compressed)
        if ratio > max_ratio:
            return f"zip_bomb_ratio: {ratio:.1f}x > {max_ratio:.1f}x"
    return None


def read_zip_entry_bounded(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    *,
    max_bytes: int = MAX_ZIP_ENTRY_UNCOMPRESSED_BYTES,
    chunk_size: int = 65536,
) -> bytes:
    """Stream-read a ZIP entry enforcing a hard byte cap even if the ZIP header lies."""
    chunks: List[bytes] = []
    total = 0
    with zf.open(info, "r") as stream:
        while True:
            buf = stream.read(chunk_size)
            if not buf:
                break
            total += len(buf)
            if total > max_bytes:
                raise ValueError(f"zip_bomb_stream_limit: {info.filename!r} exceeded {max_bytes} bytes")
            chunks.append(buf)
    return b"".join(chunks)


def inspect_zip_transmittal(
    zip_path: str,
    *,
    supported_exts: Optional[Set[str]] = None,
    max_entries: int = MAX_ZIP_ENTRIES,
    max_entry_bytes: int = MAX_ZIP_ENTRY_UNCOMPRESSED_BYTES,
    max_total_bytes: int = MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES,
    max_ratio: float = MAX_ZIP_COMPRESSION_RATIO,
) -> Tuple[List[Dict[str, object]], List[Dict[str, str]]]:
    """Inspect a .zip archive safely without extracting to disk.

    Returns (accepted_entries, rejected_entries).
    Each accepted entry contains: inner_path, ext, size, sha256, zip_info_name.
    """
    exts = supported_exts if supported_exts is not None else SUPPORTED_EXTS
    accepted: List[Dict[str, object]] = []
    rejected: List[Dict[str, str]] = []

    with zipfile.ZipFile(long_path(zip_path), "r") as zf:
        infos = zf.infolist()
        if len(infos) > max_entries:
            rejected.append(
                {
                    "entry": "<archive>",
                    "reason": f"zip_bomb_entry_count: {len(infos)} > {max_entries}",
                }
            )
            return accepted, rejected

        total_uncompressed = 0
        for info in infos:
            if info.is_dir():
                continue
            try:
                inner_norm = validate_zip_entry_name(info.filename)
            except ValueError as exc:
                rejected.append({"entry": info.filename, "reason": str(exc)})
                continue

            base = posixpath.basename(inner_norm)
            if base.startswith("~$") or base.startswith("."):
                continue

            ext = os.path.splitext(base)[1].lower()
            if ext not in exts:
                continue

            limit_err = check_zip_entry_limits(
                info,
                max_entry_bytes=max_entry_bytes,
                max_ratio=max_ratio,
            )
            if limit_err:
                rejected.append({"entry": inner_norm, "reason": limit_err})
                continue

            total_uncompressed += int(info.file_size or 0)
            if total_uncompressed > max_total_bytes:
                rejected.append(
                    {
                        "entry": inner_norm,
                        "reason": f"zip_bomb_total_size: {total_uncompressed} > {max_total_bytes}",
                    }
                )
                break

            try:
                raw_bytes = read_zip_entry_bounded(zf, info, max_bytes=max_entry_bytes)
            except ValueError as exc:
                rejected.append({"entry": inner_norm, "reason": str(exc)})
                continue

            sha = hashlib.sha256(raw_bytes).hexdigest()
            accepted.append(
                {
                    "inner_path": inner_norm,
                    "zip_info_name": info.filename,
                    "ext": ext,
                    "size": len(raw_bytes),
                    "sha256": sha,
                }
            )

    return accepted, rejected
