"""ArchiveSession — shared state for the 3-step archive workflow.

Holds:
  - Identity codes (Mã định danh, Mã phông, Mục lục, Hồ sơ) entered once
    when the user enters Step 1 in a fresh app session.
  - The dropped source PDF + cut points + derived segments for Step 1.
  - The OCR page cache so segments fed into Step 2 can skip re-OCR.

Lifetime: one instance per app run, owned by `ArchiveContainer`. A new
`session_id` is minted each time the user re-enters Step 1 with a different
source PDF so on-disk temp folders never collide between runs.
"""
from __future__ import annotations

import logging
import os
import io
import json
import secrets
import threading
from datetime import datetime
from dataclasses import dataclass, field, replace
from typing import Optional

from scanindex.core.canonical_io import read_zstd_json_bounded
from scanindex.core.digitization.dossier_model import (
    DossierState,
    DocumentState,
    document_doc_dict,
)
from scanindex.infra import slow_delete

logger = logging.getLogger(__name__)

# Decompressed cap for ONE cached page's OCR/KIE JSON (matches the request:
# 256 MB, same cap as the canonical sidecar). A real single-page entry lands
# well under a few MB, so this bounds only a corrupted/tampered cache file.
_MAX_PAGE_CACHE_JSON = 256 * 1024 * 1024


def _new_session_id() -> str:
    """`YYYYMMDD_HHMMSS_xxxx` — local timestamp + 4 hex chars to avoid
    collision when the user re-picks within the same second."""
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"{ts}_{secrets.token_hex(2)}"


_STALE_TEMP_PREFIXES = ("archive_", "secret_scan_")


def cleanup_stale_temp_dirs() -> int:
    """Remove stale session temp dirs left behind by previous app runs.

    Targets every `./temp/<prefix>*` for prefixes in `_STALE_TEMP_PREFIXES` —
    currently archive sessions (Số hóa lưu trữ) and secret-file-scan runs.
    Best-effort; goes through ``slow_delete`` because a crashed session can
    hold thousands of page-cache files, and deleting that many files in one
    burst right at launch can get the app blocked. With the "Giới hạn tốc
    độ thao tác file" switch ON the tree is renamed to trash and deleted in
    the background, so launch is not blocked; with the switch OFF (default)
    deletion runs synchronously at full speed and this call waits until the
    dirs are gone. Returns the number of dirs gone after the call.
    """
    base = os.path.join(os.getcwd(), "temp")
    # Rác còn sót từ lần chạy trước (app đóng giữa chừng khi janitor đang xóa).
    slow_delete.resume_trash_roots()
    if not os.path.isdir(base):
        return 0
    removed = 0
    try:
        entries = os.listdir(base)
    except OSError:
        return 0
    for name in entries:
        if not any(name.startswith(p) for p in _STALE_TEMP_PREFIXES):
            continue
        path = os.path.join(base, name)
        if not os.path.isdir(path):
            continue
        # Tên thư mục theo session_id là duy nhất, không tái sử dụng → dời
        # không được (còn handle mở) thì janitor xóa những gì có ở nền.
        if slow_delete.rmtree_async(path, inplace_fallback=True):
            removed += 1
    return removed


@dataclass
class IdentityCodes:
    """Information collected per dossier when entering Step 1.

    Two modes:
      - **Structured** (default): user fills the 4 archive codes; the
        output filename follows the `<MãĐD>-<MãPhông>-<MụcLục>-<HồSơ>-<STT>.pdf`
        convention required by the government archive standard.
      - **Unstructured** (`is_unstructured=True`): user only supplies a
        free-text `title` (≤1000 chars). The 4 codes are auto-generated
        deterministically from a session-scoped seed so the dossier still
        has a stable composite key in Kho but doesn't pretend to follow
        the archive code system.

    The trailing fields cover the dossier-level metadata required by
    the official "Hồ sơ" sheet — retention / physical state / term flow
    into the exported MetaDuLieu.xlsx, as do `so_luong_to` /
    `so_luong_trang` (operator-typed, blank = auto). `chuyen_de` and
    `chu_thich` are kept for in-app display + Kho persistence only
    (not in the HSLTCQ schema).
    """
    ma_dinh_danh: str = ""      # Mã định danh đơn vị lưu trữ
    ma_phong: str = ""          # Mã phông
    muc_luc: str = ""           # Số Mục lục (2 chars)
    ho_so: str = ""             # Số Hồ sơ (≤5 chars)
    ten_phong: str = ""         # Tên phông (≤1000 chars; for Excel display)
    ten_muc_luc: str = ""       # Tên mục lục (≤1000 chars; for Excel display)
    title: str = ""             # Tên hồ sơ (free text, ≤1000 chars)
    is_unstructured: bool = False
    thoi_han_bao_quan: str = "" # Thời hạn bảo quản (Vĩnh viễn / N năm)
    tinh_trang_vat_ly: str = "" # Tình trạng vật lý (Tốt / Bình thường / Hỏng)
    nhiem_ky: str = ""          # Nhiệm kỳ
    chuyen_de: str = ""         # Chuyên đề (≤1000 chars; not in xlsx)
    chu_thich: str = ""         # Chú thích (≤1000 chars; not in xlsx)
    # Dossier-level page/sheet counts. Stored as strings to match the
    # reference workbook's text-typed columns. Blank = let PMKhoSohoa /
    # the page-scan fallback decide (build_hoso_row fills Số lượng trang
    # from the scanned-page total when so_luong_trang is empty).
    so_luong_to: str = ""       # Số lượng tờ (operator-typed; PMKhoSohoa SoLuongTo)
    so_luong_trang: str = ""    # Số lượng trang override (PMKhoSohoa SoLuongTrang)

    def is_complete(self) -> bool:
        if self.is_unstructured:
            # In unstructured mode the codes are auto-filled; only `title`
            # is user-mandatory (validation happens in the dialog).
            return bool(self.title and self.ma_dinh_danh and self.ma_phong
                        and self.muc_luc and self.ho_so)
        return bool(self.ma_dinh_danh and self.ma_phong
                    and self.muc_luc and self.ho_so)

    def make_segment_name(self, stt: int) -> str:
        """Build `<MãĐD>-<MãPhông>-<MụcLục>-<HồSơ>-<STT>.pdf`."""
        return (f"{self.ma_dinh_danh}-{self.ma_phong}-"
                f"{self.muc_luc}-{self.ho_so}-{stt:03d}.pdf")

    @classmethod
    def auto_unstructured(cls, title: str, seed: str) -> "IdentityCodes":
        """Build a IdentityCodes for unstructured mode where the 4 codes
        are derived from `seed` (typically the session_id). Same seed →
        same codes, so re-importing is idempotent."""
        import hashlib
        h = hashlib.sha256(seed.encode("utf-8")).hexdigest()
        return cls(
            ma_dinh_danh="UNSTRUCT",
            ma_phong=h[:8].upper(),
            muc_luc="00",
            ho_so=h[8:13].upper(),
            ten_phong="",
            ten_muc_luc="",
            title=title.strip()[:1000],
            is_unstructured=True,
        )

    def completed_autofill(self, seed: str) -> "IdentityCodes":
        """Bản sao với các mã THIẾU được điền tự sinh từ `seed` — chuyển
        vào Kho không còn bị chặn khi thiếu mã định danh (nới lỏng 1.1.17).
        Cơ chế sinh GIỐNG auto_unstructured: cùng seed → cùng mã nên nhập
        lại vào Kho vẫn khớp khóa composite. Mã người dùng đã nhập được
        GIỮ NGUYÊN, chỉ điền vào chỗ trống; `seed` nên khác nhau theo hồ
        sơ (ví dụ session_id + dossier id) để các hồ sơ không dính trùng
        mã sinh tự động."""
        if self.is_complete():
            return self
        import hashlib
        h = hashlib.sha256(seed.encode("utf-8")).hexdigest()
        filled = replace(
            self,
            ma_dinh_danh=self.ma_dinh_danh or "UNSTRUCT",
            ma_phong=self.ma_phong or h[:8].upper(),
            muc_luc=self.muc_luc or "00",
            ho_so=self.ho_so or h[8:13].upper(),
        )
        if not filled.title:
            filled.title = f"Hồ sơ {filled.ho_so}"
        return filled


@dataclass
class Segment:
    """One contiguous range of source pages destined to become one output PDF."""
    start_page: int          # inclusive, 0-based
    end_page: int            # inclusive, 0-based
    name: str = ""           # generated via IdentityCodes.make_segment_name

    def page_count(self) -> int:
        return self.end_page - self.start_page + 1

    def page_indices(self) -> list[int]:
        return list(range(self.start_page, self.end_page + 1))


class ArchiveSession:
    """Shared mutable state across the 3 archive steps."""

    def __init__(self):
        self.identity: Optional[IdentityCodes] = None
        self.session_id: str = _new_session_id()
        self._temp_root: Optional[str] = None

        # Nhiều hồ sơ (nhập thư mục tại Bước 2 — xem dossier_model): danh
        # sách hồ sơ CÓ THỨ TỰ + registry tài liệu theo ID ổn định. Khi
        # danh sách RỖNG, phiên chạy luồng đơn hồ sơ cũ qua `identity`.
        # Luồng nhiều hồ sơ KHÔNG ĐỌC `identity` — resolve mã qua
        # `identity_for_doc()` (một cửa duy nhất) để không có nguồn lệch nhau.
        self.dossiers: list["DossierState"] = []
        self.documents_by_id: dict[str, "DocumentState"] = {}

        # Step 1 source state
        self.source_pdf: Optional[str] = None
        self.source_page_count: int = 0
        # Cut points: a sorted set of page indices i meaning "split BEFORE page i".
        # Always implicitly contains 0 and source_page_count as bounds.
        self.cut_points: set[int] = set()

        # OCR cache populated by Step 1 background runner. Heavy page payloads
        # are spilled to temp so long source PDFs don't keep every OCR result
        # resident in RAM.
        self.ocr_cache: dict[int, dict] = {}
        self._ocr_cache_paths: dict[int, str] = {}
        self._cache_lock = threading.Lock()

        # Step 1 → Step 2 handoff: segments after physical split (paths absolute)
        self.segments: list[Segment] = []
        self.step1_ocr_pdf_path: Optional[str] = None
        self.step1_ocr_json_path: Optional[str] = None
        self.doc_start_predictions: list[dict] = []

    # ── temp dir ────────────────────────────────────────────────────

    def temp_dir(self) -> str:
        """Lazily-allocated session-scoped temp dir under ./temp/archive_<sid>/."""
        if self._temp_root is None:
            base = os.path.join(os.getcwd(), "temp", f"archive_{self.session_id}")
            os.makedirs(base, exist_ok=True)
            self._temp_root = base
        return self._temp_root

    # Sub-directory layout — all 3 steps' intermediate artefacts live under
    # the per-session temp root so a single `cleanup_temp()` wipes everything.
    #
    #   <temp_dir>/
    #   ├── _step1_source_ocr.pdf{,.json}   # full-source OCR (uncorrected)
    #   ├── _step1_split/*.pdf              # segment PDFs after Step 1 cut
    #   ├── _step2_kie/*_ocr.pdf{,.json}    # KIE outputs (text-corrected JSON)
    #   └── _step3_signed/*.pdf             # PDFs after digital signing

    def step1_split_dir(self) -> str:
        d = os.path.join(self.temp_dir(), "_step1_split")
        os.makedirs(d, exist_ok=True)
        return d

    def step2_kie_dir(self, dossier_id: Optional[str] = None) -> str:
        """KIE output dir; luồng nhiều hồ sơ tách THƯ MỤC CON theo hồ sơ để
        PDF/JSON trùng tên nguồn không đè nhau (mục 6 của kế hoạch)."""
        d = os.path.join(self.temp_dir(), "_step2_kie")
        if dossier_id:
            d = os.path.join(d, dossier_id)
        os.makedirs(d, exist_ok=True)
        return d

    def step3_signed_dir(self, dossier_id: Optional[str] = None) -> str:
        d = os.path.join(self.temp_dir(), "_step3_signed")
        if dossier_id:
            d = os.path.join(d, dossier_id)
        os.makedirs(d, exist_ok=True)
        return d

    # ── nhiều hồ sơ ─────────────────────────────────────────────────

    def set_dossiers(self, dossiers, documents) -> list[dict]:
        """Thay phiên nhiều hồ sơ: lưu state, trả doc-dicts cho Bước 2 theo
        đúng thứ tự hồ sơ → tài liệu. Gọi SAU kiểm tra chưa-lưu của luồng cũ
        (mục 7: chuẩn bị phiên mới xong mới thay phiên cũ)."""
        self.dossiers = list(dossiers)
        self.documents_by_id = {d.id: d for d in documents}
        by_id = {d.id: d for d in self.dossiers}
        doc_dicts = []
        for doc in documents:
            doc.status = "Pending"
            doc_dicts.append(document_doc_dict(doc, by_id[doc.dossier_id]))
        return doc_dicts

    def clear_dossiers(self) -> None:
        self.dossiers = []
        self.documents_by_id = {}

    @property
    def multi_dossier(self) -> bool:
        return bool(self.dossiers)

    def dossier_by_id(self, dossier_id: str) -> Optional["DossierState"]:
        return next((d for d in self.dossiers if d.id == dossier_id), None)

    def document_by_id(self, doc_id: str) -> Optional["DocumentState"]:
        return self.documents_by_id.get(doc_id)

    def identity_for_doc(self, doc: dict) -> Optional[IdentityCodes]:
        """Resolve identity THEO TÀI LIỆU — cửa vào duy nhất cho ký/xuất/
        import (mục 6/8): luồng nhiều hồ sơ tra qua hồ sơ của tài liệu, luồng
        cũ (Bước 1/ZIP) trả về `identity` chung như trước."""
        dossier_id = doc.get("_dossier_id") if isinstance(doc, dict) else None
        if dossier_id:
            dossier = self.dossier_by_id(dossier_id)
            if dossier is not None:
                return dossier.identity
        return self.identity

    def update_document_state(self, doc_id: str, **fields) -> None:
        """Đồng bộ kết quả xử lý vào registry theo ID (pipeline callback gọi
        sau khi đã ghi doc-dict, hoặc ngược lại)."""
        doc = self.documents_by_id.get(doc_id)
        if doc is None:
            return
        for key, value in fields.items():
            if hasattr(doc, key):
                setattr(doc, key, value)

    def cleanup_temp(self) -> None:
        """Remove the per-session temp dir. Safe to call repeatedly."""
        if self._temp_root and os.path.isdir(self._temp_root):
            # Bật "Giới hạn tốc độ thao tác file": không chặn caller — cả
            # thư mục được dời sang rác rồi xóa dần ở nền. Tắt (mặc định):
            # xóa ngay tại chỗ full tốc, caller đợi xóa xong. Caller có thể
            # giữ session_id và tạo lại đúng đường dẫn này → chỉ xóa những
            # gì có NGAY LÚC NÀY, không xóa tại chỗ mù.
            slow_delete.rmtree_async(self._temp_root, inplace_fallback=True)
        self._temp_root = None

    # ── new run ─────────────────────────────────────────────────────

    def reset_for_new_source(self, pdf_path: str, page_count: int) -> None:
        """Wipe per-source state and start fresh under a new session_id so
        any in-flight runner that captured the old id can't clobber new files."""
        self.cleanup_temp()
        self.session_id = _new_session_id()
        self.source_pdf = pdf_path
        self.source_page_count = page_count
        self.cut_points = set()
        with self._cache_lock:
            self.ocr_cache = {}
            self._ocr_cache_paths = {}
        self.segments = []
        self.step1_ocr_pdf_path = None
        self.step1_ocr_json_path = None
        self.doc_start_predictions = []

    # ── cut point manipulation ──────────────────────────────────────

    def toggle_cut(self, page_idx: int) -> bool:
        """Toggle a cut between page `page_idx-1` and `page_idx` (i.e. "split
        BEFORE this page"). Returns True if the cut is now ON."""
        if page_idx <= 0 or page_idx >= self.source_page_count:
            return False
        if page_idx in self.cut_points:
            self.cut_points.discard(page_idx)
            return False
        self.cut_points.add(page_idx)
        return True

    def has_cut(self, page_idx: int) -> bool:
        return page_idx in self.cut_points

    def compute_segments(self) -> list[Segment]:
        """Materialise segments from current cut_points. STT starts at 1."""
        if self.source_page_count <= 0:
            return []
        boundaries = sorted({0, self.source_page_count, *self.cut_points})
        segs: list[Segment] = []
        for i in range(len(boundaries) - 1):
            start = boundaries[i]
            end = boundaries[i + 1] - 1
            stt = i + 1
            name = self.identity.make_segment_name(stt) if self.identity else f"segment_{stt:03d}.pdf"
            segs.append(Segment(start_page=start, end_page=end, name=name))
        return segs

    # ── OCR cache ───────────────────────────────────────────────────

    def cache_page(self, page_idx: int, page_result: dict) -> None:
        page_idx = int(page_idx)
        cache_dir = os.path.join(self.temp_dir(), "_ocr_page_cache")
        os.makedirs(cache_dir, exist_ok=True)
        dest = os.path.join(cache_dir, f"page_{page_idx:06d}.json.zst")
        tmp = dest + ".tmp"
        try:
            import zstandard as zstd
            encoder = json.JSONEncoder(ensure_ascii=False)
            with open(tmp, "wb") as fh:
                with zstd.ZstdCompressor(level=3).stream_writer(fh) as writer:
                    for chunk in encoder.iterencode(page_result or {}):
                        writer.write(chunk.encode("utf-8"))
            os.replace(tmp, dest)
        except Exception:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            raise
        with self._cache_lock:
            self.ocr_cache.pop(page_idx, None)
            self._ocr_cache_paths[page_idx] = dest

    def get_cached_page(self, page_idx: int) -> Optional[dict]:
        page_idx = int(page_idx)
        with self._cache_lock:
            cached = self.ocr_cache.get(page_idx)
            path = self._ocr_cache_paths.get(page_idx)
        if cached is not None:
            return cached
        if not path or not os.path.exists(path):
            return None
        try:
            with open(path, "rb") as fh:
                return read_zstd_json_bounded(fh, _MAX_PAGE_CACHE_JSON)
        except Exception:
            # Corrupt or over-limit cache — drop it and let the caller re-OCR
            # the page. Log the reason without file content.
            logger.warning(
                "get_cached_page(%s): cached JSON rejected "
                "(corrupt or over %s-byte limit); page will be re-OCRed",
                page_idx, _MAX_PAGE_CACHE_JSON,
            )
            return None

    def has_cached_page(self, page_idx: int) -> bool:
        page_idx = int(page_idx)
        with self._cache_lock:
            return page_idx in self.ocr_cache or page_idx in self._ocr_cache_paths

    def cached_page_count(self) -> int:
        with self._cache_lock:
            return len(set(self.ocr_cache) | set(self._ocr_cache_paths))

    def all_pages_cached(self) -> bool:
        return self.cached_page_count() >= self.source_page_count > 0

    def clear_ocr_cache(self) -> None:
        paths = []
        with self._cache_lock:
            paths = list(self._ocr_cache_paths.values())
            self.ocr_cache = {}
            self._ocr_cache_paths = {}
        if not paths:
            return
        # Thư mục _ocr_page_cache là của riêng lượt này và mỗi trang là một
        # file: dời CẢ THƯ MỤC sang rác (một thao tác) rồi để janitor xóa dần
        # ở nền, thay vì vòng os.remove hàng nghìn file trong tích tắc.
        cache_dir = os.path.dirname(paths[0])
        if not slow_delete.rmtree_async(cache_dir):
            # Dời không được (còn handle mở) → giữ hành vi cũ, chỉ có nhịp.
            for path in paths:
                try:
                    if path and os.path.exists(path):
                        slow_delete.remove_file(path)
                except OSError:
                    pass

    def cache_slice(self, source_pages) -> "_OcrCacheSlice":
        return _OcrCacheSlice(self, list(source_pages or []))


class _OcrCacheSlice:
    """Lazy local-page -> source-page OCR cache view for Step 1 handoff."""

    def __init__(self, session: ArchiveSession, source_pages: list[int]):
        self._session = session
        self._source_pages = [int(p) for p in source_pages]

    def __bool__(self) -> bool:
        return any(self._session.has_cached_page(p) for p in self._source_pages)

    def __len__(self) -> int:
        return len(self._source_pages)

    def get(self, page_idx: int, default=None):
        try:
            source_idx = self._source_pages[int(page_idx)]
        except (IndexError, TypeError, ValueError):
            return default
        cached = self._session.get_cached_page(source_idx)
        return default if cached is None else cached
