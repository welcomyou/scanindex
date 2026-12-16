"""VERSIONINFO cho ScanIndex.exe (tab "Details" của Properties file).

Trước đây exe không mang CompanyName / ProductName / FileVersion, nên
Properties của file không hiện tên sản phẩm hay số phiên bản.
``Lightweight_OCR.spec`` dùng :func:`build_version_info` để nhúng resource này
lúc build.

Chưa có chứng thư ký số: ``CompanyName`` / ``LegalCopyright`` chỉ được ghi khi
người build đặt biến môi trường ``SCANINDEX_PUBLISHER`` / ``SCANINDEX_COPYRIGHT``
— không tự bịa tên đơn vị.
"""
from __future__ import annotations

import os
import re

PRODUCT_NAME = "ScanIndex"
ENV_PUBLISHER = "SCANINDEX_PUBLISHER"
ENV_COPYRIGHT = "SCANINDEX_COPYRIGHT"


def file_version_tuple(version: str) -> tuple[int, int, int, int]:
    """``"1.1.29"`` → ``(1, 1, 29, 0)``; ``"1.1.29+3.a3f8c0e"`` → ``(1, 1, 29, 0)``.

    Phần cố định (FixedFileInfo) chỉ nhận 4 số; build metadata sau ``+`` bị bỏ.
    """
    parts = [int(n) for n in re.findall(r"\d+", version.split("+", 1)[0])[:4]]
    if not parts:
        return (0, 0, 0, 0)
    if len(parts) == 3:
        parts.append(0)
    parts += [0] * (4 - len(parts))
    return (parts[0], parts[1], parts[2], parts[3])


def string_fields(version: str) -> list[tuple[str, str]]:
    """Các trường text của VERSIONINFO, theo thứ tự ổn định."""
    fields = [
        ("ProductName", PRODUCT_NAME),
        ("FileDescription", PRODUCT_NAME),
        ("FileVersion", version),
        ("ProductVersion", version),
        ("InternalName", PRODUCT_NAME),
        ("OriginalFilename", PRODUCT_NAME + ".exe"),
    ]
    company = os.environ.get(ENV_PUBLISHER, "").strip()
    copyright_ = os.environ.get(ENV_COPYRIGHT, "").strip()
    if company:
        fields.append(("CompanyName", company))
    if copyright_:
        fields.append(("LegalCopyright", copyright_))
    return fields


def build_version_info(version: str):
    """Trả ``VSVersionInfo`` của PyInstaller — truyền thẳng vào ``EXE(version=...)``."""
    from PyInstaller.utils.win32 import versioninfo as vi

    filevers = file_version_tuple(version)
    return vi.VSVersionInfo(
        ffi=vi.FixedFileInfo(
            filevers=filevers,
            prodvers=filevers,
            mask=0x3F,
            flags=0x0,
            OS=0x40004,      # VOS_NT_WINDOWS32
            fileType=0x1,    # VFT_APP
            subtype=0x0,
            date=(0, 0),
        ),
        kids=[
            vi.StringFileInfo([
                vi.StringTable(
                    "040904B0",   # English (US) + Unicode
                    [vi.StringStruct(name, value) for name, value in string_fields(version)],
                )
            ]),
            vi.VarFileInfo([vi.VarStruct("Translation", [1033, 1200])]),
        ],
    )
