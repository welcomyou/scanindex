"""
MainWindow — Central application window for ScanIndex.
Contains all business logic, processing pipeline, and signal wiring.
Ported from OCRApp class in ocr_app.py (3222 lines) → modular PySide6.
"""
import os
import re
import sys
import time
import threading
import hashlib
import configparser
import concurrent.futures
import json
import tempfile

from PySide6.QtWidgets import (
    QMainWindow, QSplitter, QStackedWidget, QWidget, QVBoxLayout,
    QFileDialog, QMessageBox, QApplication, QProgressDialog, QLabel,
    QInputDialog,
)
from PySide6.QtCore import QPoint, QSize, Qt, QTimer, Slot, QThread, Signal
from PySide6.QtGui import QFont

from scanindex.ui.theme import (
    COLOR_BG, COLOR_SURFACE, COLOR_BORDER, COLOR_TEXT_SECONDARY, FONT_UI, SP,
    LOG_INFO, LOG_ERROR, LOG_DEBUG, LOG_SUCCESS,
    STATUS_KEY_MAP, STATUS_COLOR_MAP, ACTIVE_THEME
)
from scanindex.ui.signals import AppSignals
from scanindex.ui.icons import load_all_icons
from scanindex.ui.widgets.log_panel import LogPanel
from scanindex.ui.widgets.splash_overlay import SplashOverlay
from scanindex.ui.pdf_to_word import DnDTab
from scanindex.ui.digitization import ArchiveContainer
from scanindex.ui.tabs.settings_tab import SettingsTab
from scanindex.ui.tabs.about_tab import AboutTab
from scanindex.ui.dialogs.comparison_dialog import ComparisonDialog
from scanindex.ui.dialogs.text_preview_dialog import TextPreviewDialog
from scanindex.ui.screens import (
    HomeScreen, SupportToolsScreen, RepositoryScreen, ScreenContainer,
    FUNCTION_HOME, FUNCTION_PDF_TO_WORD, FUNCTION_DIGITIZATION,
    FUNCTION_REPOSITORY,
    FUNCTION_SETTINGS, FUNCTION_ABOUT, FUNCTION_SUPPORT_TOOLS,
)
from scanindex.ui.model_manager import (
    ModelManager,
    GROUP_CORE_OCR, GROUP_CORRECTION, GROUP_TABLE_EXTRACTION, GROUP_KIE,
    GROUP_ARCHIVE_SPLITTER, GROUP_LABELS,
)

from scanindex.infra import translations
from scanindex.infra import slow_delete
from scanindex.infra import rate_limit
from scanindex.infra.translations import get_text
from scanindex.infra import paths as portable_utils
from scanindex.infra.paths import get_resource_path
from scanindex.core.pdf.input_conversion import (
    image_page_count,
    image_to_pdf,
    is_image_path,
    is_supported_document_path,
    ocr_pdf_output_path,
)

# Heavy modules — all None at startup; populated lazily by ModelManager loaders
# when user navigates into a screen that needs them.
direct_ocr_engine = None
file_utils = None
pypdf = None
correction_engine = None
pdf_utils = None
table_anchored_merger = None

SCREEN_AI_WORKERS_PER_FILE = 4
DEFAULT_WINDOW_SIZE = QSize(1200, 680)
WINDOW_SCREEN_MARGIN = 8


def _pdf2word_file_threads() -> int:
    """Số file-thread PDF→Word — chính sách nội bộ, TÁCH KHỎI ô concurrency
    (mục 12.2.3): ô concurrency chỉ là số worker pool OCR. Mỗi file tự cấp
    trang tới admission budget, nên vài file-thread là đủ no pool; nhiều hơn
    chỉ thêm áp lực fitz/GIL trong process chính."""
    try:
        from scanindex.core.ocr import direct_engine as _de

        capacity = int(_de.get_parallel_capacity())
    except Exception:
        capacity = 2
    return max(2, min(8, capacity))


def per_file_pre_workers(parallel_files: int) -> int:
    """Cap preprocessing thread count so N parallel files don't oversubscribe CPU.
    Each file's pre_process_pdf would otherwise grab cpu_count-1 threads."""
    parallel_files = max(1, int(parallel_files))
    return max(1, (os.cpu_count() or 4) // parallel_files)


def _run_preprocess_and_ocr(input_path, output_path, num_pages, parallel_files,
                             update_callback, debug_mode, wait_per_page,
                             comparison_interval, source_document_path,
                             ocr_log_callback=None):
    """Shared helper: preprocess (with thread cap + rotation metadata) then OCR.

    Returns (res, msg). Caller is responsible for cleaning up the preprocessed file."""
    try:
        from scanindex.core.preprocessing import preprocessing
    except ModuleNotFoundError as exc:
        if exc.name not in {"scanindex.core.preprocessing", "scanindex.core.preprocessing.preprocessing"}:
            raise
        sys.path.append(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "src"))
        import preprocessing

    pre_path = os.path.join(os.path.dirname(input_path), f"pre_{os.path.basename(input_path)}")

    pre_workers = per_file_pre_workers(parallel_files)
    pre_result = preprocessing.pre_process_pdf(
        input_path, pre_path,
        update_callback=update_callback,
        debug_mode=debug_mode,
        max_workers=pre_workers,
        return_metadata=True,
    )

    if isinstance(pre_result, tuple) and len(pre_result) == 3:
        pre_ok, _, pre_meta = pre_result
    else:
        pre_ok = pre_result[0] if isinstance(pre_result, tuple) else False
        pre_meta = {}

    rotations = (pre_meta or {}).get("page_rotations") or None
    target_input = pre_path if pre_ok and os.path.exists(pre_path) else input_path

    res, msg = direct_ocr_engine.process_pdf(
        target_input, output_path, num_pages=num_pages,
        update_callback=ocr_log_callback or update_callback,
        wait_per_page=wait_per_page,
        comparison_interval=comparison_interval,
        source_document_path=source_document_path,
        preprocess_rotations=rotations,
        preprocess_metadata=pre_meta,
        canonical_profile="docx_export",
        include_layout_analysis=True,
    )

    if pre_ok and os.path.exists(pre_path):
        try:
            os.remove(pre_path)
        except Exception:
            pass

    return res, msg


def _source_page_count(source_path: str) -> int:
    if is_image_path(source_path):
        try:
            return image_page_count(source_path)
        except Exception:
            return 1
    try:
        with open(source_path, "rb") as f_in:
            return len(pypdf.PdfReader(f_in).pages)
    except Exception:
        return 1


def _run_source_to_ocr_pdf(input_path, output_path, num_pages, parallel_files,
                           update_callback, debug_mode, wait_per_page,
                           comparison_interval,
                           ocr_log_callback=None):
    """Normalize supported inputs to PDF, then run the existing OCR pipeline."""
    if is_image_path(input_path):
        with tempfile.TemporaryDirectory(prefix="ocrtool_image_pdf_") as temp_dir:
            source_stem = os.path.splitext(os.path.basename(input_path))[0] or "image"
            temp_pdf = os.path.join(temp_dir, source_stem + ".pdf")
            image_to_pdf(input_path, temp_pdf)
            return _run_preprocess_and_ocr(
                input_path=temp_pdf,
                output_path=output_path,
                num_pages=num_pages,
                parallel_files=parallel_files,
                update_callback=update_callback,
                debug_mode=debug_mode,
                wait_per_page=wait_per_page,
                comparison_interval=comparison_interval,
                source_document_path=temp_pdf,
                ocr_log_callback=ocr_log_callback,
            )

    return _run_preprocess_and_ocr(
        input_path=input_path,
        output_path=output_path,
        num_pages=num_pages,
        parallel_files=parallel_files,
        update_callback=update_callback,
        debug_mode=debug_mode,
        wait_per_page=wait_per_page,
        comparison_interval=comparison_interval,
        source_document_path=input_path,
        ocr_log_callback=ocr_log_callback,
    )


def _log_optional(log_callback, msg, level=LOG_INFO):
    if not log_callback:
        return
    try:
        log_callback(msg, level)
    except TypeError:
        log_callback(msg)


def _cleanup_ocr_intermediate(pdf_path, source_path=None, log_callback=None):
    """Remove OCR/cache artifacts after DOCX export succeeds."""
    if not pdf_path:
        return
    try:
        abs_pdf = os.path.abspath(pdf_path)
        if not abs_pdf.lower().endswith(".pdf"):
            return
        source_abs = os.path.abspath(source_path) if source_path else None
        cleanup_paths = [
            abs_pdf + ".json",
            abs_pdf + ".json.zst",
            abs_pdf + ".tmp",
        ]
        if not source_abs or abs_pdf != source_abs:
            cleanup_paths.insert(0, abs_pdf)
        for path in cleanup_paths:
            if os.path.exists(path):
                os.remove(path)
                _log_optional(
                    log_callback,
                    f"Removed intermediate OCR artifact: {os.path.basename(path)}",
                    LOG_INFO,
                )
    except Exception as e:
        _log_optional(
            log_callback,
            f"Could not remove intermediate OCR artifact: {e}",
            LOG_ERROR,
        )


def _docx_output_for_ocr_pdf(pdf_path):
    base, _ = os.path.splitext(pdf_path)
    if base.lower().endswith("_ocr"):
        base = base[:-4]
    return base + "_final.docx"


class _KhoImportWorker(QThread):
    """Background thread for Importer.import_dossier."""
    progress = Signal(object)        # ImportProgress
    finished_ok = Signal(object)     # ImportProgress
    failed = Signal(str)

    def __init__(self, archive_path, codes, docs):
        super().__init__()
        self._archive_path = archive_path
        self._codes = codes
        self._docs = docs
        self._cancel = False

    def cancel(self):
        self._cancel = True

    def run(self):
        try:
            from scanindex.core.repository.store import ArchiveStore
            from scanindex.core.repository.indexer import HybridIndex
            from scanindex.core.repository.importer import Importer
            from scanindex.infra.data_versioning import get_active_db_filename
            from scanindex.ui.repository.screen import (
                _read_skip_duplicate_docs_setting,
            )

            # Honour the "Không lưu văn bản trùng thừa" setting (default
            # ON): duplicates are skipped; OFF keeps them (still reported).
            skip_duplicates = _read_skip_duplicate_docs_setting()

            res = None
            store = ArchiveStore(
                self._archive_path, db_filename=get_active_db_filename()
            )
            with store:
                idx = HybridIndex(self._archive_path)
                idx.open()
                try:
                    importer = Importer(store, idx)
                    res = importer.import_dossier(
                        self._codes, self._docs,
                        progress_cb=lambda p: self.progress.emit(p),
                        cancel_check=lambda: self._cancel,
                        skip_duplicates=skip_duplicates,
                    )
                finally:
                    idx.close()
            if res is not None:
                self.finished_ok.emit(res)
        except Exception as e:
            import traceback
            self.failed.emit(f"{e}\n{traceback.format_exc()}")


class _KhoImportMultiWorker(QThread):
    """Nhập Kho NHIỀU HỒ SƠ (mục 8.2): một kết nối store/index, nhập tuần
    tự từng hồ sơ; lỗi một hồ sơ KHÔNG chặn các hồ sơ sau. `on_doc_done`
    (chạy trên thread này) do caller cấp — đánh dấu tài liệu đã nhập theo
    ID phiên để bấm nhập lại bỏ qua phần đã xong (phục hồi thao tác, không
    phải kiểm trùng nội dung)."""

    progress = Signal(object, int, int)      # ImportProgress, dossier_idx, dossier_total
    finished_ok = Signal(list)               # list[{label, ok, prog, error}]
    failed = Signal(str)

    def __init__(self, archive_path, jobs, on_doc_done=None):
        super().__init__()
        self._archive_path = archive_path
        self._jobs = list(jobs)              # list[(DossierCodes, docs, label)]
        self._on_doc_done = on_doc_done
        self._cancel = False

    def cancel(self):
        self._cancel = True

    def run(self):
        try:
            from scanindex.core.repository.store import ArchiveStore
            from scanindex.core.repository.indexer import HybridIndex
            from scanindex.core.repository.importer import Importer
            from scanindex.infra.data_versioning import get_active_db_filename
            from scanindex.ui.repository.screen import (
                _read_skip_duplicate_docs_setting,
            )

            # Căn cứ theo cấu hình hiện có (quyết định người dùng): ON bỏ
            # trùng trong cùng hồ sơ; OFF nhập đủ nhưng vẫn báo duplicate.
            skip_duplicates = _read_skip_duplicate_docs_setting()

            store = ArchiveStore(
                self._archive_path, db_filename=get_active_db_filename()
            )
            results = []
            with store:
                idx = HybridIndex(self._archive_path)
                idx.open()
                try:
                    importer = Importer(store, idx)
                    for i, (codes, docs, label) in enumerate(self._jobs):
                        if self._cancel:
                            break
                        try:
                            prog = importer.import_dossier(
                                codes, docs,
                                progress_cb=(
                                    lambda p, _i=i: self.progress.emit(
                                        p, _i, len(self._jobs))),
                                cancel_check=lambda: self._cancel,
                                skip_duplicates=skip_duplicates,
                                on_doc_done=self._on_doc_done,
                            )
                            results.append(
                                {"label": label, "ok": True,
                                 "prog": prog, "error": ""})
                        except Exception as e:
                            results.append(
                                {"label": label, "ok": False,
                                 "prog": None, "error": str(e)})
                finally:
                    idx.close()
            self.finished_ok.emit(results)
        except Exception as e:
            import traceback
            self.failed.emit(f"{e}\n{traceback.format_exc()}")


class MainWindow(QMainWindow):
    """Main application window."""

    def __init__(self):
        super().__init__()
        self._base_window_title = get_text("app_title")
        self.setWindowTitle(self._base_window_title)
        self._initial_window_bounds_checked = False
        self._resize_for_primary_screen()

        # --- Signals ---
        self.signals = AppSignals()
        self.signals.status_updated.connect(self._on_status_updated)
        self.signals.status_with_output.connect(self._on_status_with_output)
        self.signals.status_with_correction.connect(self._on_status_with_correction)
        self.signals.log_message.connect(self._on_log_message)
        self.signals.processing_finished.connect(self._on_processing_finished)
        self.signals.models_ready.connect(self._on_models_ready)
        self.signals.cache_updated.connect(self._on_cache_updated)

        # --- State ---
        self.dnd_files = []
        self.is_processing = False
        self.stop_event = threading.Event()
        self.pipeline = None

        self.spinner_chars = ["\u280b", "\u2819", "\u2839", "\u2838", "\u283c", "\u2834",
                              "\u2826", "\u2827", "\u2807", "\u280f"]
        self.spinner_idx = 0
        self._ui_watchdog_last_tick = time.perf_counter()
        self._ui_watchdog_last_report = 0.0

        # Parallel OCR at file level. Each file uses ~4 internal ScreenAI workers.
        self.max_parallel_ocr_files = _pdf2word_file_threads()
        # DOCX export stays single-process; table models are memory-heavy.
        self.max_export_workers = 1
        self.ocr_executor = None
        self.export_executor = None
        self.correction_lock = threading.Lock()

        # Model lifecycle (lazy-load per screen)
        self.model_manager: ModelManager | None = None

        # Icons
        self.icons = load_all_icons()

        # Config
        self.config = configparser.ConfigParser()
        self.current_language = "vi"

        # Load settings before building UI
        self.load_settings()

        # Wipe leftover archive temp dirs from prior runs. Each archive
        # session minted a `./temp/archive_<sid>` subdir; if the app
        # crashed mid-session those folders survive until a new run
        # cleans them up.
        try:
            from scanindex.core.digitization.session import cleanup_stale_temp_dirs
            removed = cleanup_stale_temp_dirs()
            if removed:
                print(f"[startup] Cleaned up {removed} stale archive temp dir(s)")
        except Exception as e:
            print(f"[startup] archive temp cleanup skipped: {e}")

        # --- Build UI ---
        self._build_ui()

        # --- Spinner timer (80ms) ---
        self._spinner_timer = QTimer(self)
        self._spinner_timer.setInterval(80)
        self._spinner_timer.timeout.connect(self._animate_status)
        self._spinner_timer.start()
        self._start_ui_watchdog()

        # --- Register model loaders (no eager load — lazy per-screen) ---
        # ModelManager tracks which groups are loaded; loaders fire on first
        # navigation into a screen that requires the group. App opens with
        # zero heavy modules in memory.
        self.model_manager = ModelManager()
        self._register_model_groups(self.model_manager)

    def _resize_for_primary_screen(self):
        """Keep the first frame smaller than the desktop work area.

        Qt uses logical pixels here. On laptop displays with DPI scaling, the
        available logical height can be smaller than the old fixed 680px
        startup height, which lets Windows place the title bar off-screen.
        """
        screen = QApplication.primaryScreen()
        if screen is None:
            self.resize(DEFAULT_WINDOW_SIZE)
            return
        available = screen.availableGeometry()
        width = min(DEFAULT_WINDOW_SIZE.width(),
                    max(1, available.width() - 2 * WINDOW_SCREEN_MARGIN))
        height = min(DEFAULT_WINDOW_SIZE.height(),
                     max(1, available.height() - 2 * WINDOW_SCREEN_MARGIN))
        self.resize(width, height)

    def showEvent(self, event):
        super().showEvent(event)
        if self._initial_window_bounds_checked:
            return
        self._initial_window_bounds_checked = True
        # Native frame margins and the final monitor are reliable only after
        # show(). Clamp once more so the title bar remains reachable.
        QTimer.singleShot(0, self._ensure_initial_window_bounds)

    def _ensure_initial_window_bounds(self):
        screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            return

        available = screen.availableGeometry().adjusted(
            WINDOW_SCREEN_MARGIN,
            WINDOW_SCREEN_MARGIN,
            -WINDOW_SCREEN_MARGIN,
            -WINDOW_SCREEN_MARGIN,
        )
        if available.width() <= 0 or available.height() <= 0:
            available = screen.availableGeometry()

        frame = self.frameGeometry()
        frame_extra_width = max(0, frame.width() - self.width())
        frame_extra_height = max(0, frame.height() - self.height())
        max_client_size = QSize(
            max(1, available.width() - frame_extra_width),
            max(1, available.height() - frame_extra_height),
        )
        target_size = self.size().boundedTo(max_client_size)
        if target_size != self.size():
            self.resize(target_size)

        frame = self.frameGeometry()
        target_x = min(
            max(frame.x(), available.left()),
            max(available.left(), available.right() - frame.width() + 1),
        )
        target_y = min(
            max(frame.y(), available.top()),
            max(available.top(), available.bottom() - frame.height() + 1),
        )
        if target_x != frame.x() or target_y != frame.y():
            self.move(self.pos() + QPoint(target_x - frame.x(), target_y - frame.y()))

    # ================================================================
    # UI CONSTRUCTION
    # ================================================================

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(0, 0, 0, 0)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        main_layout.addWidget(self.splitter)

        # --- Left panel: stacked screens (Home + functional screens) ---
        self.stack = QStackedWidget()
        self.stack.setMinimumWidth(360)  # narrow enough that tiles can reflow to 1 col

        self.home_screen = HomeScreen()
        self.home_screen.function_selected.connect(self._navigate_to)
        self.stack.addWidget(self.home_screen)

        # Build content widgets (existing tabs reused as content)
        self.dnd_tab = DnDTab(icons=self.icons)
        self.archive_tab = ArchiveContainer(icons=self.icons)
        self.archive_tab.log_message.connect(lambda m: self.log(str(m)))
        self.archive_tab.step1_segments_ready.connect(self._arc_start_from_step1)
        self.settings_tab = SettingsTab(current_language=self.current_language)
        self.about_tab = AboutTab()
        self.support_tools_screen = SupportToolsScreen()
        self.repository_screen = RepositoryScreen()
        self.repository_screen.log_message.connect(
            lambda m, lvl: self.log(m, lvl)
        )

        # Wrap each in a ScreenContainer (header + back button)
        self.screen_containers: dict[str, ScreenContainer] = {}
        screen_specs = [
            (FUNCTION_PDF_TO_WORD, "Chuyển scan PDF → Word", self.dnd_tab),
            (FUNCTION_DIGITIZATION, "Số hóa lưu trữ", self.archive_tab),
            (FUNCTION_REPOSITORY, "Kho lưu trữ", self.repository_screen),
            (FUNCTION_SUPPORT_TOOLS, "Công cụ", self.support_tools_screen),
            (FUNCTION_SETTINGS, "Cấu hình", self.settings_tab),
            (FUNCTION_ABOUT, "Giới thiệu", self.about_tab),
        ]
        for key, title, content in screen_specs:
            container = ScreenContainer(
                title=title, content=content,
                busy_check=lambda: self.is_processing,
                cancel_cb=self._cancel_running_task,
            )
            container.back_requested.connect(self._navigate_home)
            self.screen_containers[key] = container
            self.stack.addWidget(container)

        # Archive workflow gets a "Start over" header action so the user
        # can wipe all 3 steps + temp files in one click.
        self.screen_containers[FUNCTION_DIGITIZATION].add_header_action(
            get_text("arc_workflow_reset"),
            self._arc_reset_workflow,
            danger=True,
        )
        self._digitization_header_status = QLabel("")
        self._digitization_header_status.setVisible(False)
        self._digitization_header_status.setStyleSheet(
            f"color: {COLOR_TEXT_SECONDARY}; font: 600 12px '{FONT_UI}';"
        )
        self.screen_containers[FUNCTION_DIGITIZATION].add_title_widget(
            self._digitization_header_status
        )
        self.screen_containers[FUNCTION_REPOSITORY].add_title_widget(
            self.repository_screen.header_info_widget(),
            stretch=100,
        )
        self._background_model_loading: set[str] = set()
        self._background_model_status: dict[str, str] = {}
        self._pending_dnd_start_after_models = False
        self._digitization_splitter_warmup_started = False
        self._digitization_splitter_ready = False
        self._digitization_splitter_failed = False
        self._digitization_correction_failed = False
        self._digitization_kie_failed = False

        # Track which function declares which model groups
        self.screen_model_groups: dict[str, list[str]] = {
            FUNCTION_HOME: [],  # idle on home
            FUNCTION_PDF_TO_WORD: [],  # loaded in background; the screen opens immediately
            # Step 1 can start as soon as OCR is ready. Correction is warmed in
            # the background so entering the archive workflow does not wait on
            # the Proton CT2 model.
            FUNCTION_DIGITIZATION: [GROUP_CORE_OCR],
            FUNCTION_REPOSITORY: [],
            FUNCTION_SUPPORT_TOOLS: [GROUP_CORE_OCR],
            FUNCTION_SETTINGS: [],
            FUNCTION_ABOUT: [],
        }
        self.screen_background_model_groups: dict[str, list[str]] = {
            FUNCTION_PDF_TO_WORD: [GROUP_CORE_OCR, GROUP_CORRECTION, GROUP_TABLE_EXTRACTION],
            # KIE is warmed by a custom background chain after the LightGBM
            # splitter is ready; it must not block Step 1 OCR/splitting.
            FUNCTION_DIGITIZATION: [GROUP_CORRECTION],
        }

        self.splitter.addWidget(self.stack)

        # --- Right panel: global log ---
        self.log_panel = LogPanel()
        self.log_panel.setMinimumWidth(240)
        self.splitter.addWidget(self.log_panel)

        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 0)
        self.splitter.setSizes([800, 300])

        # Wire SupportToolsScreen's log to the global log panel
        self.support_tools_screen.log_message.connect(
            lambda msg, lvl: self.log(msg, lvl)
        )

        # --- Connect signals ---
        self._connect_signals()

        # --- Apply saved settings to UI ---
        self._apply_settings_to_ui()

        # Show home initially
        self.stack.setCurrentWidget(self.home_screen)
        self._current_function = FUNCTION_HOME

        # Splash overlay (covers the stack while screen-specific models load)
        self.splash_overlay = SplashOverlay(self.stack)
        self.stack.installEventFilter(self.splash_overlay)
        self.splash_overlay.hide()

        # Wire load-status signal: ModelManager will emit each step here
        self.signals.screen_load_status.connect(self.splash_overlay.set_status)
        self.signals.screen_load_finished.connect(self._on_screen_load_finished)
        self.signals.background_model_status.connect(self._on_background_model_status)
        self.signals.background_model_finished.connect(self._on_background_model_finished)

    def _connect_signals(self):
        # DnD tab
        self.dnd_tab.add_files_clicked.connect(self.add_files_dialog)
        self.dnd_tab.process_clicked.connect(self.start_dnd_process)
        self.dnd_tab.stop_clicked.connect(self.stop_ocr)
        self.dnd_tab.clear_clicked.connect(self.clear_list)
        self.dnd_tab.file_list.files_dropped.connect(self.drop_files)

        # Archive tab
        self.archive_tab.browse_input_clicked.connect(self._arc_browse_input)
        self.archive_tab.process_clicked.connect(self._arc_start_process)
        self.archive_tab.stop_clicked.connect(self.stop_ocr)
        self.archive_tab.export_external_clicked.connect(self._arc_export_external)
        self.archive_tab.import_kho_clicked.connect(self._arc_import_to_kho)
        self.archive_tab.zip_dropped.connect(self._on_zip_dropped)

        # Settings tab
        self.settings_tab.save_clicked.connect(self.save_settings)
        self.settings_tab.language_changed.connect(self.on_language_change)
        self.settings_tab.model_changed.connect(self.on_model_change)
        self.settings_tab.log_panel_toggled.connect(self._toggle_log_panel)
        self.settings_tab.reset_archive_requested.connect(self._reset_archive_data_from_settings)

    # ================================================================
    # NAVIGATION (QStackedWidget)
    # ================================================================

    def _effective_model_groups(self, function_id: str, groups: list[str]) -> list[str]:
        effective = list(groups or [])
        if GROUP_CORRECTION in effective and not bool(self._saved.get("correct", False)):
            effective.remove(GROUP_CORRECTION)
        return effective

    def _navigate_to(self, function_id: str):
        """Switch to a functional screen, reconciling model loads/releases.
        If models need loading, show a splash overlay until done."""
        if function_id == FUNCTION_HOME:
            self._navigate_home()
            return
        if (function_id != getattr(self, "_current_function", None)
                and not self._confirm_current_screen_can_leave()):
            return
        container = self.screen_containers.get(function_id)
        if container is None:
            self.log(f"Unknown screen: {function_id}", LOG_ERROR)
            return
        if function_id != FUNCTION_PDF_TO_WORD:
            self._pending_dnd_start_after_models = False

        required = self._effective_model_groups(
            function_id, self.screen_model_groups.get(function_id, []))
        background = set(self._effective_model_groups(
            function_id, self.screen_background_model_groups.get(function_id, [])))
        # Honor the global "Bật sửa chính tả" setting: if disabled, never load
        # the correction model — even on screens that would normally use it.
        if GROUP_CORRECTION in required and not bool(self._saved.get("correct", False)):
            required.remove(GROUP_CORRECTION)
        required_set = set(required)

        # Switch to the screen first so the overlay covers the right area
        self.stack.setCurrentWidget(container)
        self._current_function = function_id

        # Kho lưu trữ caches the dossier list at construction time. If the
        # user just imported a new dossier via Step 3, refresh on entry so
        # they don't see a stale empty kho.
        if function_id == FUNCTION_REPOSITORY:
            try:
                self.repository_screen.refresh_after_import()
            except Exception as e:
                self.log(f"Repository refresh failed: {e}", LOG_ERROR)

        # Passive screens (Settings, About, Kho lưu trữ — required=[]) MUST
        # NOT touch the loaded set: keep whatever a previous feature loaded
        # so the user can pop into Settings and back without paying a reload.
        # Models are only released when the user enters a different feature
        # screen whose required groups differ from what is loaded.
        if not required:
            self._start_background_model_loads(function_id)
            return

        currently = self.model_manager.loaded_groups() if self.model_manager else set()
        keep_loaded_background = currently & background
        reconcile_target = required_set | keep_loaded_background
        missing_foreground = required_set - currently
        extras_to_release = currently - reconcile_target
        if not missing_foreground and not extras_to_release:
            self._start_background_model_loads(function_id)
            return  # already in the desired foreground state

        # Show overlay BEFORE starting work so user sees feedback immediately
        title_map = {
            FUNCTION_PDF_TO_WORD: "Đang chuẩn bị: Chuyển scan PDF → Word",
            FUNCTION_DIGITIZATION: "Đang chuẩn bị: Số hóa lưu trữ",
            FUNCTION_REPOSITORY: "Đang mở Kho lưu trữ",
            FUNCTION_SUPPORT_TOOLS: "Đang chuẩn bị: Công cụ",
            FUNCTION_SETTINGS: "Đang chuẩn bị: Cấu hình",
            FUNCTION_ABOUT: "Đang chuẩn bị: Giới thiệu",
        }
        self.splash_overlay.show_loading(
            title=title_map.get(function_id, "Đang chuẩn bị..."),
            initial_status="Khởi động tải thư viện...",
        )

        def worker():
            try:
                self.model_manager.reconcile(
                    reconcile_target,
                    log_cb=lambda m: (
                        self.signals.log_message.emit(m, LOG_INFO),
                        self.signals.screen_load_status.emit(m),
                    ),
                )
            finally:
                self.signals.screen_load_finished.emit(function_id)

        threading.Thread(target=worker, daemon=True).start()

    def _on_screen_load_finished(self, function_id: str):
        """Hide splash overlay when reconcile finishes."""
        self.splash_overlay.hide()
        self._start_background_model_loads(function_id)

    def _start_background_model_loads(self, function_id: str):
        if self.model_manager is None:
            return
        groups = self._effective_model_groups(
            function_id, self.screen_background_model_groups.get(function_id, []))
        for group in groups:
            if self.model_manager.is_loaded(group) or group in self._background_model_loading:
                continue
            if function_id == FUNCTION_DIGITIZATION and group == GROUP_CORRECTION:
                self._digitization_correction_failed = False
            self._background_model_loading.add(group)
            label = GROUP_LABELS.get(group, group)
            self.signals.background_model_status.emit(
                group, f"Đang tải thư viện {label}..."
            )

            def worker(g=group):
                ok = False
                try:
                    ok = self.model_manager.ensure_loaded(
                        g,
                        log_cb=lambda m: (
                            self.signals.log_message.emit(m, LOG_INFO),
                            self.signals.background_model_status.emit(g, str(m)),
                        ),
                    )
                finally:
                    self.signals.background_model_finished.emit(g, bool(ok))

            threading.Thread(
                target=worker,
                name=f"bg-model-{group}",
                daemon=True,
            ).start()

        if function_id == FUNCTION_DIGITIZATION:
            self._start_digitization_warmup_chain()

    def _start_digitization_warmup_chain(self):
        """Warm Step 1 splitter first, then KIE, without blocking Step 1."""
        if self.model_manager is None:
            return
        if self._digitization_splitter_ready:
            if not self.model_manager.is_loaded(GROUP_KIE):
                self._start_background_model_loads_for_groups([GROUP_KIE])
            self._refresh_digitization_model_status()
            return
        if self._digitization_splitter_warmup_started:
            return
        self._digitization_splitter_warmup_started = True
        self._digitization_splitter_failed = False
        self._background_model_loading.add(GROUP_ARCHIVE_SPLITTER)
        self.signals.background_model_status.emit(
            GROUP_ARCHIVE_SPLITTER,
            translations.localize_text("Loading LightGBM splitter..."),
        )
        self._refresh_digitization_model_status()

        def worker():
            ok = False
            t0 = time.monotonic()
            try:
                from scanindex.core.digitization import page_splitter as archive_page_splitter
                archive_page_splitter.load_model()
                archive_page_splitter.load_signer_model()
                self.signals.log_message.emit(
                    f"[digitization-warmup] LightGBM splitter ready in {time.monotonic() - t0:.1f}s",
                    LOG_INFO,
                )
                ok = True
            except Exception as e:
                self.signals.log_message.emit(
                    f"[digitization-warmup] LightGBM splitter warmup failed: {e}",
                    LOG_ERROR,
                )
            finally:
                self.signals.background_model_finished.emit(GROUP_ARCHIVE_SPLITTER, ok)

        threading.Thread(
            target=worker,
            name="digitization-lightgbm-warmup",
            daemon=True,
        ).start()

    def _start_background_model_loads_for_groups(self, groups: list[str]):
        if self.model_manager is None:
            return
        for group in groups:
            if self.model_manager.is_loaded(group) or group in self._background_model_loading:
                continue
            self._background_model_loading.add(group)
            label = translations.localize_text(GROUP_LABELS.get(group, group))
            self.signals.background_model_status.emit(
                group, translations.localize_text(f"Loading library {label}...")
            )

            def worker(g=group):
                ok = False
                try:
                    ok = self.model_manager.ensure_loaded(
                        g,
                        log_cb=lambda m: (
                            self.signals.log_message.emit(m, LOG_INFO),
                            self.signals.background_model_status.emit(g, str(m)),
                        ),
                    )
                finally:
                    self.signals.background_model_finished.emit(g, bool(ok))

            threading.Thread(
                target=worker,
                name=f"bg-model-{group}",
                daemon=True,
            ).start()

    def _pdf_to_word_run_groups(self) -> list[str]:
        return self._effective_model_groups(
            FUNCTION_PDF_TO_WORD,
            self.screen_background_model_groups.get(FUNCTION_PDF_TO_WORD, []),
        )

    def _pdf_to_word_models_ready_for_run(self) -> bool:
        if self.model_manager is None:
            return False
        return all(self.model_manager.is_loaded(g) for g in self._pdf_to_word_run_groups())

    def _queue_dnd_start_until_models_ready(self) -> bool:
        if self._pdf_to_word_models_ready_for_run():
            return False
        if self.model_manager is None:
            self.log("ModelManager chưa sẵn sàng; chưa thể chạy OCR.", LOG_ERROR)
            return True
        self._pending_dnd_start_after_models = True
        self._start_background_model_loads(FUNCTION_PDF_TO_WORD)
        missing = [
            GROUP_LABELS.get(g, g)
            for g in self._pdf_to_word_run_groups()
            if not self.model_manager.is_loaded(g)
        ]
        self.log(
            "Đang tải thư viện cho Chuyển scan PDF -> Word: "
            + ", ".join(missing)
            + ". Tác vụ sẽ tự chạy sau khi tải xong.",
            LOG_INFO,
        )
        return True

    def _on_background_model_status(self, group: str, text: str):
        self._background_model_status[group] = text or GROUP_LABELS.get(group, group)
        self._refresh_background_model_status()
        if group in (GROUP_ARCHIVE_SPLITTER, GROUP_CORRECTION, GROUP_KIE):
            self._refresh_digitization_model_status()

    def _on_background_model_finished(self, group: str, ok: bool):
        self._background_model_loading.discard(group)
        if ok:
            self._background_model_status[group] = (
                f"✓ {GROUP_LABELS.get(group, group)} sẵn sàng"
            )
        else:
            self._background_model_status[group] = (
                f"Không tải được {GROUP_LABELS.get(group, group)}"
            )
        if group == GROUP_ARCHIVE_SPLITTER:
            self._digitization_splitter_warmup_started = False
            self._digitization_splitter_ready = bool(ok)
            self._digitization_splitter_failed = not bool(ok)
            if ok and getattr(self, "_current_function", None) == FUNCTION_DIGITIZATION:
                self._start_background_model_loads_for_groups([GROUP_KIE])
        elif group == GROUP_CORRECTION:
            self._digitization_correction_failed = not bool(ok)
        elif group == GROUP_KIE:
            self._digitization_kie_failed = not bool(ok)
        if group in (GROUP_ARCHIVE_SPLITTER, GROUP_CORRECTION, GROUP_KIE):
            self._refresh_digitization_model_status()
        self._refresh_background_model_status(done=ok)
        if ok:
            QTimer.singleShot(2500, lambda g=group: self._clear_background_model_status(g))
        elif self._pending_dnd_start_after_models and group in self._pdf_to_word_run_groups():
            self._pending_dnd_start_after_models = False
            self.log(
                f"Không tải được {GROUP_LABELS.get(group, group)}; chưa thể chạy Chuyển scan PDF -> Word.",
                LOG_ERROR,
            )
        if (self._pending_dnd_start_after_models
                and getattr(self, "_current_function", None) == FUNCTION_PDF_TO_WORD
                and self._pdf_to_word_models_ready_for_run()):
            self._pending_dnd_start_after_models = False
            QTimer.singleShot(0, self.start_thread)

    def _clear_background_model_status(self, group: str):
        if group in self._background_model_loading:
            return
        self._background_model_status.pop(group, None)
        self._refresh_background_model_status()
        if group in (GROUP_ARCHIVE_SPLITTER, GROUP_CORRECTION, GROUP_KIE):
            self._refresh_digitization_model_status()

    def _refresh_background_model_status(self, *, done: bool = False):
        if not self._background_model_status:
            self.setWindowTitle(getattr(self, "_base_window_title", get_text("app_title")))
            return
        text = next(reversed(self._background_model_status.values()))
        if self._background_model_loading and not done:
            ch = self.spinner_chars[self.spinner_idx % len(self.spinner_chars)]
            text = f"{ch} {text}"
        base = getattr(self, "_base_window_title", get_text("app_title"))
        self.setWindowTitle(f"{base} - {text}")

    def _refresh_digitization_model_status(self):
        label = getattr(self, "_digitization_header_status", None)
        if label is None:
            return
        parts: list[str] = []
        correction_enabled = bool(self._saved.get("correct", False))
        correction_loaded = (
            self.model_manager is not None
            and self.model_manager.is_loaded(GROUP_CORRECTION)
        )
        if correction_enabled:
            if GROUP_CORRECTION in self._background_model_loading:
                parts.append("Correction: loading")
            elif correction_loaded:
                parts.append("Correction: ready")
            elif self._digitization_correction_failed:
                parts.append("Correction: failed")

        if GROUP_ARCHIVE_SPLITTER in self._background_model_loading:
            parts.append("LightGBM: loading")
        elif self._digitization_splitter_ready:
            parts.append("LightGBM: ready")
        elif self._digitization_splitter_failed:
            parts.append("LightGBM: failed")

        kie_loaded = (
            self.model_manager is not None
            and self.model_manager.is_loaded(GROUP_KIE)
        )
        if GROUP_KIE in self._background_model_loading:
            parts.append("LayoutLMv3: loading in background")
        elif kie_loaded:
            parts.append("LayoutLMv3: ready")
        elif self._digitization_kie_failed:
            parts.append("LayoutLMv3: failed")

        text = " | ".join(parts)
        label.setText(text)
        label.setVisible(bool(text))

    def _navigate_home(self):
        """Back to home — keep all currently loaded models (per design)."""
        if (getattr(self, "_current_function", None) != FUNCTION_HOME
                and not self._confirm_current_screen_can_leave()):
            return
        self.stack.setCurrentWidget(self.home_screen)
        self._current_function = FUNCTION_HOME

    def _confirm_current_screen_can_leave(self) -> bool:
        if getattr(self, "_current_function", None) == FUNCTION_DIGITIZATION:
            try:
                return bool(self.archive_tab.confirm_unsaved_before_leave())
            except Exception as e:
                self.log(f"Archive leave guard failed: {e}", LOG_ERROR)
                return False
        return True

    def _cancel_running_task(self):
        """User confirmed cancel from the back-button dialog. Stops pipeline
        and cleans up obvious temp files (pre_*.pdf in known dirs)."""
        try:
            self.stop_ocr()
        except Exception:
            pass
        if self.pipeline:
            try:
                self.pipeline.stop()
            except Exception:
                pass
        # Best-effort: remove pre_*.pdf temp files in DnD inputs and Archive output
        try:
            for f in self.dnd_files:
                p = f.get("path")
                if not p:
                    continue
                pre = os.path.join(os.path.dirname(p), f"pre_{os.path.basename(p)}")
                if os.path.exists(pre):
                    try:
                        os.remove(pre)
                    except Exception:
                        pass
        except Exception:
            pass
        self.is_processing = False

    # ================================================================
    # SETTINGS
    # ================================================================

    @staticmethod
    def _normalize_kie_mode_setting(value: str | None) -> str:
        if value is None or not str(value).strip():
            return "layoutlmv3"
        mode = str(value).strip().lower().replace("-", "_")
        if mode == "layoutlmv3_visual":
            return "layoutlmv3"
        if mode == "layoutlmv3":
            return mode
        raise ValueError(f"Invalid KIE mode setting {value!r}; expected 'layoutlmv3'.")

    def load_settings(self):
        from scanindex.infra.data_versioning import get_active_settings_path
        settings_path = get_active_settings_path()
        # NOTE: we no longer seed settings.ini from .example on first launch.
        # Fresh installs use in-RAM defaults below; a real file is only written
        # when the user explicitly saves in the Settings tab. This keeps a
        # "fresh launch then copy-over" scenario from stamping a default file
        # that could be mistaken for user data.

        self.config.read(settings_path, encoding="utf-8")

        # Defaults — note `concurrency` now means concurrent OCR PAGES, not files
        try:
            from scanindex.core.digitization.doctype import all_display_names
            doc_type_defaults = all_display_names()
        except Exception:
            doc_type_defaults = []
        catalog_defaults = {
            "document_types": {
                "label": "Thể loại văn bản",
                "values": doc_type_defaults,
                "system": True,
            }
        }
        self._saved = {
            "w_page": "1.0", "w_int": "1.0",
            "concurrency": "4",   # default 4 page workers
            "secret_file_workers": "2",   # quét file mật: số tài liệu song song
            "export_workers": "1",
            "model": "", "gpu": "CPU", "verbose": True,
            "correct": False, "export": True,
            "zip_include_canonical": True,
            "skip_duplicate_docs": True,
            "show_log_panel": False,
            "kie_mode": None,
            "doc_types": doc_type_defaults,
            "catalogs": catalog_defaults,
            "theme": ACTIVE_THEME,
            # Giới hạn tốc độ thao tác file — mặc định TẮT: mọi thao tác,
            # kể cả xóa file, chạy full tốc (bản trước mặc định hãm xóa
            # 20 file/giây). Bật thì cả đối chiếu/nâng cấp lịch sử lẫn xóa
            # file đều chạy theo nhịp.
            "rate_limit": False,
            "scan_stat_rate": str(rate_limit.DEFAULT_SCAN_STAT_RATE),
            "history_bump_rate": str(rate_limit.DEFAULT_HISTORY_BUMP_RATE),
            "delete_rate": str(slow_delete.DEFAULT_RATE),
        }

        if os.path.exists(settings_path):
            try:
                if "General" in self.config:
                    self.current_language = self.config["General"].get("Language", "vi")
                    translations.set_lang(self.current_language)
                    theme_val = str(self.config["General"].get("Theme", ACTIVE_THEME)).strip().lower()
                    self._saved["theme"] = "light" if theme_val == "light" else "dark"
                if "RateLimit" in self.config:
                    self._saved["rate_limit"] = self.config["RateLimit"].getboolean(
                        "Enabled", False
                    )
                    self._saved["scan_stat_rate"] = str(
                        rate_limit.clamp_rate(
                            self.config["RateLimit"].get(
                                "ScanStatRate", str(rate_limit.DEFAULT_SCAN_STAT_RATE)
                            ),
                            rate_limit.DEFAULT_SCAN_STAT_RATE,
                        )
                    )
                    self._saved["history_bump_rate"] = str(
                        rate_limit.clamp_rate(
                            self.config["RateLimit"].get(
                                "HistoryBumpRate",
                                str(rate_limit.DEFAULT_HISTORY_BUMP_RATE),
                            ),
                            rate_limit.DEFAULT_HISTORY_BUMP_RATE,
                        )
                    )
                    self._saved["delete_rate"] = str(
                        slow_delete.clamp_rate(
                            self.config["RateLimit"].get(
                                "DeleteRate", str(slow_delete.DEFAULT_RATE)
                            )
                        )
                    )
                # Key legacy [General] SlowDelete/SlowDeleteRate của bản cũ
                # bị BỎ QUA hoàn toàn: công tắc mặc định TẮT cho mọi người —
                # full tốc; ai bị block thì tự vào bật (quyết định sản phẩm).

                if "OCR" in self.config:
                    self._saved["w_page"] = self.config["OCR"].get("WaitPerPage", "1.0")
                    self._saved["w_int"] = self.config["OCR"].get("ComparisonInterval", "1.0")

                    # `MaxConcurrentOCR` now means "concurrent OCR pages" across the
                    # whole app (1..2*cpu reasonable; clamp at cpu_count)
                    max_cpu = os.cpu_count() or 4
                    try:
                        conc = int(self.config["OCR"].get("MaxConcurrentOCR", "4"))
                    except ValueError:
                        conc = 4
                    conc = max(1, min(conc, max_cpu))
                    self._saved["concurrency"] = str(conc)
                    self.max_parallel_ocr_files = conc  # legacy attribute name kept

                    self._saved["correct"] = self.config["OCR"].getboolean("CorrectEnabled", False)
                    # PDF-to-Word now always exports DOCX; keep the old
                    # setting ignored so stale settings.ini cannot disable it.
                    self._saved["export"] = True
                    self._saved["verbose"] = self.config["OCR"].getboolean("VerboseLog", True)
                    self._saved["show_log_panel"] = self.config["OCR"].getboolean("ShowLogPanel", False)

                if "Correction" in self.config:
                    self._saved["model"] = self.config["Correction"].get("Model", "")

                if "Export" in self.config:
                    self._saved["zip_include_canonical"] = self.config["Export"].getboolean(
                        "IncludeCanonicalZip", True
                    )

                if "Repository" in self.config:
                    self._saved["skip_duplicate_docs"] = self.config["Repository"].getboolean(
                        "SkipDuplicateDocs", True
                    )

                if "SecretScan" in self.config:
                    # Số tài liệu quét song song ở màn "Rà soát file mật"
                    # (tầng file, tách khỏi MaxConcurrentOCR — tầng trang).
                    try:
                        sfw = int(
                            self.config["SecretScan"].get("MaxFileWorkers", "2")
                        )
                    except ValueError:
                        sfw = 2
                    self._saved["secret_file_workers"] = str(max(1, sfw))

                if "KIE" in self.config:
                    self._saved["kie_mode"] = self._normalize_kie_mode_setting(
                        self.config["KIE"].get("Mode")
                    )
                elif os.path.exists(settings_path):
                    # File exists but lacks [KIE] — treat as a real config error.
                    raise ValueError("Missing [KIE] section in settings.ini.")
                # else: no settings file yet (fresh install) → kie_mode stays
                # at its default None; no need to raise.

                # DOCX export workers are intentionally fixed at 1. Older
                # settings.ini files may still contain MaxExportWorkers, but
                # the UI no longer exposes or honors it because each export
                # worker can hold a heavy table model in memory.
                self._saved["export_workers"] = "1"
                self.max_export_workers = 1

                if "Catalog" in self.config:
                    raw_catalogs = self.config["Catalog"].get("CatalogsJson", "").strip()
                    if raw_catalogs:
                        try:
                            parsed = json.loads(raw_catalogs)
                            if isinstance(parsed, dict):
                                self._saved["catalogs"] = parsed
                                doc_catalog = parsed.get("document_types", {})
                                if isinstance(doc_catalog, dict):
                                    values = doc_catalog.get("values", [])
                                    if isinstance(values, list):
                                        self._saved["doc_types"] = [str(v) for v in values]
                        except Exception:
                            pass
                try:
                    from scanindex.core.digitization.doctype import all_display_names
                    if not self._saved.get("doc_types"):
                        self._saved["doc_types"] = all_display_names()
                    if not self._saved.get("catalogs"):
                        self._saved["catalogs"] = {
                            "document_types": {
                                "label": "Thể loại văn bản",
                                "values": self._saved["doc_types"],
                                "system": True,
                            }
                        }
                except Exception:
                    pass

                self.log(get_text("msg_settings_loaded", settings_path))
            except Exception as e:
                self.log(f"Failed to load settings: {e}", LOG_ERROR)
        # Đẩy xuống lớp xóa dùng chung cả khi settings lỗi (lúc đó là mặc định)
        # — cleanup temp lúc khởi động chạy ngay sau đây và phải tôn trọng nó.
        self._apply_rate_limit_settings()

    def _apply_rate_limit_settings(self):
        """Có hiệu lực ngay, không cần khởi động lại: một công tắc điều khiển
        cả nhịp kiểm tra file (rate_limit) lẫn nhịp xóa file (slow_delete)."""
        enabled = bool(self._saved.get("rate_limit", False))
        rate_limit.configure(
            enabled,
            int(self._saved.get(
                "scan_stat_rate", rate_limit.DEFAULT_SCAN_STAT_RATE
            )),
            int(self._saved.get(
                "history_bump_rate", rate_limit.DEFAULT_HISTORY_BUMP_RATE
            )),
        )
        slow_delete.configure(
            enabled,
            int(self._saved.get("delete_rate", slow_delete.DEFAULT_RATE)),
        )

    def _apply_settings_to_ui(self):
        s = self._saved
        model_name = s["model"]
        if correction_engine and not model_name:
            model_name = correction_engine.MODEL_PROTON_CT2_OPT
        if correction_engine:
            self.settings_tab.set_model_choices([correction_engine.MODEL_PROTON_CT2_OPT])

        self.settings_tab.set_values(
            wait_page=s["w_page"],
            compare_int=s["w_int"],
            concurrency=s["concurrency"],
            export_workers=s["export_workers"],
            model=model_name,
            verbose=s["verbose"],
            correct=s["correct"],
            export=s["export"],
            show_log_panel=s["show_log_panel"],
            kie_mode=self._normalize_kie_mode_setting(s.get("kie_mode")),
            doc_types=s.get("doc_types", []),
            catalogs=s.get("catalogs"),
            theme=s.get("theme", ACTIVE_THEME),
            zip_include_canonical=s.get("zip_include_canonical", True),
            skip_duplicate_docs=s.get("skip_duplicate_docs", True),
            secret_file_workers=s.get("secret_file_workers", "2"),
            rate_limit=s.get("rate_limit", False),
            scan_stat_rate=s.get(
                "scan_stat_rate", str(rate_limit.DEFAULT_SCAN_STAT_RATE)
            ),
            history_bump_rate=s.get(
                "history_bump_rate", str(rate_limit.DEFAULT_HISTORY_BUMP_RATE)
            ),
            delete_rate=s.get("delete_rate", str(slow_delete.DEFAULT_RATE)),
        )

        self.log_panel.set_verbose(s["verbose"])
        self._toggle_log_panel(s["show_log_panel"])

    def save_settings(self):
        from scanindex.infra.data_versioning import get_active_settings_path
        settings_path = get_active_settings_path()
        vals = self.settings_tab.get_values()

        # Validate OCR pages concurrency (1..cpu_count)
        max_cpu = os.cpu_count() or 4
        try:
            val_ocr = int(vals["concurrency"])
            val_ocr = max(1, min(val_ocr, max_cpu))
        except ValueError:
            val_ocr = 4
        self.max_parallel_ocr_files = val_ocr

        # DOCX export is fixed to one worker; the old user-facing setting was
        # removed to avoid over-allocating memory-heavy table-export workers.
        val_exp = 1
        self.max_export_workers = val_exp

        # Số tài liệu quét song song ở màn "Rà soát file mật". Clamp 1..8 —
        # mỗi file-worker mở PDF riêng bằng PyMuPDF trong process chính
        # (stress-test ổn định ở mức thấp; xem docstring _file_worker_count).
        try:
            val_sfw = max(1, min(8, int(vals.get("secret_file_workers", "2"))))
        except (TypeError, ValueError):
            val_sfw = 2
        if "SecretScan" not in self.config:
            self.config["SecretScan"] = {}
        self.config["SecretScan"]["MaxFileWorkers"] = str(val_sfw)
        self._saved["secret_file_workers"] = str(val_sfw)

        # Giới hạn tốc độ thao tác file: một công tắc cho cả nhịp kiểm tra
        # file lẫn nhịp xóa file; rate ép về biên (ô nhập là text tự do).
        self._saved["rate_limit"] = bool(vals.get("rate_limit", False))
        self._saved["scan_stat_rate"] = str(
            rate_limit.clamp_rate(
                vals.get("scan_stat_rate", ""),
                rate_limit.DEFAULT_SCAN_STAT_RATE,
            )
        )
        self._saved["history_bump_rate"] = str(
            rate_limit.clamp_rate(
                vals.get("history_bump_rate", ""),
                rate_limit.DEFAULT_HISTORY_BUMP_RATE,
            )
        )
        self._saved["delete_rate"] = str(
            slow_delete.clamp_rate(vals.get("delete_rate", ""))
        )

        new_theme = "light" if str(vals.get("theme", "dark")).lower() == "light" else "dark"
        self.config["General"] = {
            "Language": self.current_language,
            "Theme": new_theme,
        }
        self.config["RateLimit"] = {
            "Enabled": str(self._saved["rate_limit"]),
            "ScanStatRate": self._saved["scan_stat_rate"],
            "HistoryBumpRate": self._saved["history_bump_rate"],
            "DeleteRate": self._saved["delete_rate"],
        }
        theme_changed = new_theme != ACTIVE_THEME
        self._saved["theme"] = new_theme
        self.config["OCR"] = {
            "WaitPerPage": vals["wait_page"],
            "ComparisonInterval": vals["compare_int"],
            "MaxConcurrentOCR": str(val_ocr),
            "CorrectEnabled": str(bool(vals.get("correct", False))),
            "ExportEnabled": "True",
            "VerboseLog": str(vals["verbose"]),
            "ShowLogPanel": str(vals["show_log_panel"]),
        }
        self._saved["correct"] = bool(vals.get("correct", False))
        self._saved["zip_include_canonical"] = bool(vals.get("zip_include_canonical", True))
        self.config["Export"] = {
            "IncludeCanonicalZip": str(self._saved["zip_include_canonical"]),
        }
        # [Repository] also carries the user's Kho `path` (written by the
        # Kho screen); merge the option instead of replacing the section so
        # saving settings never wipes the configured archive location.
        self._saved["skip_duplicate_docs"] = bool(vals.get("skip_duplicate_docs", True))
        if "Repository" not in self.config:
            self.config["Repository"] = {}
        self.config["Repository"]["SkipDuplicateDocs"] = str(
            self._saved["skip_duplicate_docs"]
        )
        self.config["Correction"] = {
            "Model": vals["model"],
            "Acceleration": "CPU",
        }
        self.config["TableExtraction"] = {
            "engine": "hybrid",
            "device": "cpu",
            "MaxExportWorkers": str(val_exp),
        }
        old_kie_mode = self._saved.get("kie_mode")
        new_kie_mode = self._normalize_kie_mode_setting(vals.get("kie_mode"))
        self.config["KIE"] = {
            "Mode": new_kie_mode,
        }
        try:
            from scanindex.core.digitization.doctype import serialize_display_names
            catalogs = vals.get("catalogs", {})
            self.config["Catalog"] = {
                "DocumentTypesJson": serialize_display_names(vals.get("doc_types", [])),
                "CatalogsJson": json.dumps(catalogs, ensure_ascii=False),
            }
            self._saved["doc_types"] = vals.get("doc_types", [])
            self._saved["catalogs"] = catalogs
        except Exception:
            pass
        self._saved["kie_mode"] = new_kie_mode
        if old_kie_mode != new_kie_mode:
            try:
                from scanindex.core.kie import engine as kie_engine
                kie_engine.release_kie(None)
            except Exception:
                pass

        if correction_engine:
            model = vals["model"] or correction_engine.MODEL_PROTON_CT2_OPT
            correction_engine.set_model_name(model)
        self.log_panel.set_verbose(vals["verbose"])

        portable_utils.ensure_writable(settings_path)
        # A user-initiated save means the file is now real, authored config —
        # clear any auto_seeded marker left by first-launch seeding so a later
        # version-per-file merge won't treat it as a throwaway default.
        if self.config.has_section("Meta"):
            self.config.remove_option("Meta", "auto_seeded")
            if not self.config.options("Meta"):
                self.config.remove_section("Meta")
        # The Kho screen can rewrite [Repository] path directly on disk while
        # the app runs; refresh it from the file so this full rewrite never
        # reverts the user's chosen archive location.
        try:
            if os.path.exists(settings_path):
                _fresh = configparser.ConfigParser()
                _fresh.read(settings_path, encoding="utf-8")
                if _fresh.has_option("Repository", "path"):
                    if "Repository" not in self.config:
                        self.config["Repository"] = {}
                    self.config["Repository"]["path"] = _fresh.get(
                        "Repository", "path"
                    )
        except Exception:
            pass
        saved_ok = False
        save_error = ""
        try:
            with open(settings_path, "w", encoding="utf-8") as f:
                self.config.write(f)
            saved_ok = True
        except Exception as e:
            save_error = str(e)
            self.log(f"Failed to save settings: {e}", LOG_ERROR)
        self._apply_rate_limit_settings()

        # Visible feedback for the Save action — the log panel may be hidden,
        # so the result must surface as a dialog. On theme change the restart
        # prompt doubles as the save confirmation (no stacked double dialog).
        if saved_ok:
            self.log(get_text("msg_settings_saved", settings_path))
            if theme_changed:
                QMessageBox.information(
                    self,
                    get_text("lbl_theme"),
                    get_text("msg_theme_restart_required"),
                )
            else:
                QMessageBox.information(
                    self,
                    get_text("msg_save_success"),
                    get_text("msg_settings_saved", settings_path),
                )
        else:
            QMessageBox.warning(
                self,
                get_text("msg_error"),
                get_text("msg_settings_save_failed", settings_path, save_error),
            )

    # ================================================================
    # LOG PANEL TOGGLE
    # ================================================================

    def _toggle_log_panel(self, visible: bool):
        self.log_panel.setVisible(visible)

    def _reset_archive_data_from_settings(self):
        worker = getattr(self, "_arc_kho_worker", None)
        if worker is not None and worker.isRunning():
            QMessageBox.warning(
                self, "Reset dữ liệu kho",
                "Kho đang có tác vụ chuyển dữ liệu. Hãy chờ hoàn tất rồi thử lại.",
            )
            return

        archive_path = getattr(self.repository_screen, "_archive_path", None)
        confirm_word = "XOA KHO"
        ask = QMessageBox.warning(
            self,
            "Reset dữ liệu kho?",
            "Thao tác này sẽ xóa toàn bộ dữ liệu trong Kho lưu trữ nội bộ:\n"
            "- Hồ sơ và metadata\n"
            "- PDF đã chuyển vào kho\n"
            "- Chỉ mục tìm kiếm nhanh\n\n"
            f"Kho hiện tại: {archive_path}\n\n"
            "Không thể hoàn tác.",
            QMessageBox.StandardButton.Cancel | QMessageBox.StandardButton.Ok,
            QMessageBox.StandardButton.Cancel,
        )
        if ask != QMessageBox.StandardButton.Ok:
            return

        typed, ok = QInputDialog.getText(
            self,
            "Xác nhận reset dữ liệu kho",
            f"Gõ chính xác '{confirm_word}' để xác nhận xóa toàn bộ dữ liệu kho:",
        )
        if not ok:
            return
        if typed.strip() != confirm_word:
            QMessageBox.information(
                self, "Reset dữ liệu kho",
                "Chữ xác nhận không đúng. Dữ liệu kho chưa bị xóa.",
            )
            return

        try:
            reset_path = self.repository_screen.reset_archive_data()
        except Exception as e:
            self.log(f"Reset dữ liệu kho thất bại: {e}", LOG_ERROR)
            QMessageBox.critical(
                self, "Reset dữ liệu kho",
                f"Không reset được dữ liệu kho:\n{e}",
            )
            return
        self.log(f"Đã reset dữ liệu kho: {reset_path}", LOG_SUCCESS)
        QMessageBox.information(
            self,
            "Reset dữ liệu kho",
            "Đã xóa dữ liệu kho và tạo lại kho rỗng.",
        )

    # ================================================================
    # LANGUAGE
    # ================================================================

    def on_language_change(self, lang_code: str):
        if lang_code == self.current_language:
            return
        self.current_language = lang_code
        translations.set_lang(lang_code)

        # Window title (per-screen titles are baked into ScreenContainer headers)
        self._base_window_title = get_text("app_title")
        self._refresh_background_model_status()

        # Update tab contents
        self.dnd_tab.update_texts()
        self.archive_tab.update_texts()
        self.settings_tab.update_texts()
        self.about_tab.update_texts()
        self.support_tools_screen.update_texts()

        # Newer/legacy screens use a gettext-style source catalog instead of
        # keyed labels. Retranslate the complete live widget tree so changing
        # language does not require rebuilding screens or losing their state.
        translations.retranslate_widget_tree(self)
        self.log_panel.update_texts()
        self.repository_screen.update_texts()

        # Refresh file lists to update status translations
        self.refresh_file_list()

    # ================================================================
    # LOGGING
    # ================================================================

    def log(self, msg: str, level: str = LOG_INFO):
        """Thread-safe log. Can be called from any thread."""
        self.signals.log_message.emit(msg, level)

    def gui_log_callback(self, msg, level=LOG_INFO):
        self.log(msg, level)

    def log_callback(self, msg, level=LOG_INFO):
        self.signals.log_message.emit(msg, level)

    @Slot(str, str)
    def _on_log_message(self, msg, level):
        # Mirror every UI log into the persistent rotating file so support
        # has a durable trail after the app closes (the LogPanel is RAM-only).
        try:
            from scanindex.infra import app_log
            app_log.write(msg, level)
        except Exception:
            pass
        if hasattr(self, 'log_panel'):
            self.log_panel.append_log(msg, level)

    def _start_ui_watchdog(self):
        self._ui_watchdog_timer = QTimer(self)
        self._ui_watchdog_timer.setInterval(250)
        self._ui_watchdog_timer.timeout.connect(self._tick_ui_watchdog)
        self._ui_watchdog_timer.start()

    def _tick_ui_watchdog(self):
        now = time.perf_counter()
        elapsed_ms = (now - self._ui_watchdog_last_tick) * 1000.0
        self._ui_watchdog_last_tick = now
        if elapsed_ms < 850.0:
            return
        if now - self._ui_watchdog_last_report < 4.0:
            return
        self._ui_watchdog_last_report = now
        docs = getattr(self, "_arc_documents", []) or []
        active = []
        for doc in docs:
            status = str(doc.get("status") or "")
            if status and status not in ("Pending", "Done", "Failed", "Corrected", "OCR Done"):
                active.append(status)
        summary = ", ".join(active[:6])
        if len(active) > 6:
            summary += f", +{len(active) - 6}"
        if not summary:
            summary = "none"
        self.log(
            f"[UI] event loop stall {elapsed_ms:.0f} ms "
            f"(processing={self.is_processing}, archive_active={summary})",
            LOG_DEBUG,
        )

    # ================================================================
    # MODEL INIT
    # ================================================================

    def _register_model_groups(self, mm: ModelManager):
        """Register loader+releaser callbacks for each model group.

        Loaders import their heavy modules on first invocation, so app startup
        does not pay the cost of any model the user does not actually open."""

        def load_core_ocr(log_cb):
            global direct_ocr_engine, file_utils, pypdf, pdf_utils
            if direct_ocr_engine is None:
                log_cb("Tải OCR engine (ScreenAI)...")
                from scanindex.core.ocr import direct_engine as m_ocr
                direct_ocr_engine = m_ocr
            if file_utils is None:
                from scanindex.infra import file_utils as m_file
                file_utils = m_file
            if pypdf is None:
                import pypdf as m_pypdf
                pypdf = m_pypdf
            if pdf_utils is None:
                from scanindex.core.pdf import utils as m_pdf
                pdf_utils = m_pdf
            # Spawn the multiprocessing pool so DLL workers fork now,
            # avoiding first-OCR latency on the user's first run.
            log_cb("Khởi động OCR pool (ScreenAI DLL workers)...")
            try:
                direct_ocr_engine._get_pool()
            except Exception as e:
                log_cb(f"OCR pool init failed (will retry on first OCR): {e}")

        def release_core_ocr(log_cb):
            if direct_ocr_engine is None:
                return
            try:
                direct_ocr_engine.shutdown_pool()
            except Exception as e:
                log_cb(f"OCR pool shutdown error: {e}")

        def load_correction(log_cb):
            global correction_engine
            if correction_engine is None:
                log_cb("Tải module sửa chính tả (Proton CT2)...")
                try:
                    from scanindex.core.correction import engine as m_corr
                    correction_engine = m_corr
                except Exception as e:
                    log_cb(f"correction_engine import failed: {e}")
                    return
            try:
                correction_engine.init_client(
                    log_callback=lambda *a: log_cb(" ".join(str(x) for x in a))
                )
            except Exception as e:
                log_cb(f"Correction init error: {e}")
                return
            # Notify UI so settings combo populates with available models.
            self.signals.models_ready.emit()

        def release_correction(log_cb):
            if correction_engine is None:
                return
            try:
                # Best-effort: drop module-level model refs if the engine exposes them
                for attr in ("_pt_tokenizer", "_pt_translator", "_pt_model"):
                    if hasattr(correction_engine, attr):
                        setattr(correction_engine, attr, None)
            except Exception:
                pass

        def load_table_extraction(log_cb):
            global table_anchored_merger
            log_cb("Tải table_anchored_merger (GMFT + Docling v1 ONNX)...")
            try:
                from scanindex.core.tables import docx_exporter as m_table
                table_anchored_merger = m_table
            except Exception as e:
                log_cb(f"table_anchored_merger import failed: {e}")
            log_cb("Dùng pipeline chính: DocLayout bbox + GMFT-ONNX + Docling v1 step-cache ONNX")

        def release_table_extraction(log_cb):
            # Tear down the export ProcessPool (workers hold GMFT in their
            # own processes). New runs will respawn it lazily.
            try:
                if self.export_executor is not None:
                    self.export_executor.shutdown(wait=False)
                    self.export_executor = None
            except Exception as e:
                log_cb(f"Export pool shutdown error: {e}")

        def load_kie(log_cb):
            mode = self._normalize_kie_mode_setting(self._saved.get("kie_mode"))
            self._saved["kie_mode"] = mode
            log_cb(f"Tải KIE inference (mode={mode})...")
            from scanindex.core.kie import engine as kie_engine
            if not kie_engine.warmup_kie(mode, log_cb=log_cb):
                raise RuntimeError(f"KIE warmup failed for mode={mode}")

        def release_kie(log_cb):
            try:
                from scanindex.core.kie import engine as kie_engine
                kie_engine.release_kie(None)
            except Exception:
                pass

        mm.register(GROUP_CORE_OCR, load_core_ocr, release_core_ocr)
        mm.register(GROUP_CORRECTION, load_correction, release_correction)
        mm.register(GROUP_TABLE_EXTRACTION, load_table_extraction, release_table_extraction)
        mm.register(GROUP_KIE, load_kie, release_kie)

    @Slot()
    def _on_models_ready(self):
        self.log(get_text("msg_info_models_ready"))
        if correction_engine:
            self.settings_tab.set_model_choices([correction_engine.MODEL_PROTON_CT2_OPT])
            self._apply_settings_to_ui()

    def on_model_change(self, choice):
        def _change():
            if correction_engine:
                correction_engine.set_model_name(choice, log_callback=self.gui_log_callback)
                self.gui_log_callback(f"Model changed to: {choice}")
        threading.Thread(target=_change, daemon=True).start()

    # ================================================================
    # FILE MANAGEMENT
    # ================================================================

    def add_files_dialog(self):
        files, _ = QFileDialog.getOpenFileNames(
            self,
            translations.localize_text("Select PDF or Image Files"),
            "",
            translations.localize_text(
                "Documents (*.pdf *.png *.bmp *.jpeg *.jpg *.tif *.tiff);;"
                "PDF Files (*.pdf);;Image Files (*.png *.bmp *.jpeg *.jpg *.tif *.tiff)"
            ),
        )
        count = 0
        existing = {item["path"] for item in self.dnd_files}
        for f in files:
            if is_supported_document_path(f) and f not in existing:
                self.dnd_files.append({"path": f, "status": "Pending", "output_path": None})
                existing.add(f)
                count += 1
        if count > 0:
            self.refresh_file_list()
            self.log(get_text("msg_added_files", count))

    def drop_files(self, file_paths: list):
        count = 0
        existing = {item["path"] for item in self.dnd_files}
        for f in file_paths:
            if is_supported_document_path(f) and f not in existing:
                self.dnd_files.append({"path": f, "status": "Pending", "output_path": None})
                existing.add(f)
                count += 1
        if count > 0:
            self.refresh_file_list()
            self.log(get_text("msg_added_drop", count))

    def remove_file(self, idx):
        if 0 <= idx < len(self.dnd_files):
            status = self.dnd_files[idx]["status"]
            if status in ["Processing", "OCR Processing", "Correcting..."]:
                return
            del self.dnd_files[idx]
            self.refresh_file_list()

    def clear_list(self):
        if self.is_processing:
            return
        self.dnd_files = []
        self.refresh_file_list()

    def refresh_file_list(self):
        self.dnd_tab.file_list.populate(self.dnd_files)
        # Connect item signals
        for i in range(len(self.dnd_files)):
            w = self.dnd_tab.file_list.get_widget(i)
            if w:
                w.rerun_clicked.connect(self.re_run_file)
                w.view_raw_clicked.connect(
                    lambda idx: self.show_text_preview(idx, "raw", "dnd"))
                w.view_corrected_clicked.connect(
                    lambda idx: self.show_corrected_content(idx, "dnd"))
                w.view_metadata_clicked.connect(
                    lambda idx: self.show_metadata_dialog(idx, "dnd"))
                w.open_folder_clicked.connect(self.open_output_folder)
                w.remove_clicked.connect(self.remove_file)

    def open_output_folder(self, idx):
        if not (0 <= idx < len(self.dnd_files)):
            return
        output_path = self.dnd_files[idx].get("output_path") or ""
        if not output_path:
            return
        output_path = os.path.abspath(output_path)
        folder = os.path.dirname(output_path)
        if not os.path.isdir(folder):
            QMessageBox.warning(self, "Lỗi", f"Không tìm thấy thư mục:\n{folder}")
            return
        try:
            os.startfile(folder)
        except Exception as exc:
            QMessageBox.warning(self, "Lỗi", f"Không mở được thư mục:\n{folder}\n{exc}")

    # ================================================================
    # STATUS UPDATES (from worker threads via signals)
    # ================================================================

    def update_item_status(self, list_type, idx, status, output_path=None, corrected_text=None):
        """Thread-safe status update — emits signal."""
        if corrected_text:
            self.signals.status_with_correction.emit(list_type, idx, status,
                                                      output_path or "", corrected_text)
        elif output_path:
            self.signals.status_with_output.emit(list_type, idx, status, output_path)
        else:
            self.signals.status_updated.emit(list_type, idx, status)

    @Slot(str, int, str)
    def _on_status_updated(self, list_type, idx, status):
        if list_type == "archive":
            self._arc_update_doc(idx, status)
            return
        if 0 <= idx < len(self.dnd_files):
            self.dnd_files[idx]["status"] = status
            w = self.dnd_tab.file_list.get_widget(idx)
            if w:
                w.update_status(status)

    @Slot(str, int, str, str)
    def _on_status_with_output(self, list_type, idx, status, output_path):
        if list_type == "archive":
            self._arc_update_doc(idx, status, output_path)
            return
        if 0 <= idx < len(self.dnd_files):
            self.dnd_files[idx]["status"] = status
            if output_path:
                self.dnd_files[idx]["output_path"] = output_path
            w = self.dnd_tab.file_list.get_widget(idx)
            if w:
                w.update_item(self.dnd_files[idx])

    @Slot(str, int, str, str, str)
    def _on_status_with_correction(self, list_type, idx, status, output_path, corrected_text):
        if list_type == "archive":
            self._arc_update_doc(idx, status, output_path)
            return
        if 0 <= idx < len(self.dnd_files):
            self.dnd_files[idx]["status"] = status
            if output_path:
                self.dnd_files[idx]["output_path"] = output_path
            if corrected_text:
                self.dnd_files[idx]["corrected_text"] = corrected_text
            w = self.dnd_tab.file_list.get_widget(idx)
            if w:
                w.update_item(self.dnd_files[idx])

    def _arc_update_doc(self, idx, status, output_path=None):
        """Update archive document status and refresh archive tab UI.

        Per-row status drives the file list visual: greyed/spinner/bright/red.
        Progress bar removed in favour of inline row-level state."""
        docs = getattr(self, '_arc_documents', [])
        if 0 <= idx < len(docs):
            docs[idx]["status"] = status
            if output_path:
                docs[idx]["output_path"] = output_path
            # Push the new state to the archive tab's list row
            self.archive_tab.update_doc_status(idx, status)
            # If all done/failed, finalize
            terminal = ("Done", "Corrected", "OCR Done", "Failed", "Done (Export Failed)")
            done = sum(1 for d in docs if d["status"] in terminal)
            if done == len(docs):
                self.archive_tab.set_processing_state(False)
                self.log(f"Archive: All {len(docs)} files processed", LOG_SUCCESS)

    @Slot(str, int, str, str)
    def _on_cache_updated(self, list_type, idx, key, value):
        if list_type == "archive":
            docs = getattr(self, '_arc_documents', [])
            # Special keys driven from the worker thread:
            if key == "_preprocess_progress":
                try:
                    data = json.loads(value or "{}")
                except Exception:
                    data = {}
                action = data.get("action")
                if action == "show":
                    self.archive_tab.show_preprocess_progress(
                        data.get("total", len(docs))
                    )
                elif action == "update":
                    self.archive_tab.update_preprocess_progress(
                        done=data.get("done"),
                        total=data.get("total"),
                        current_file=data.get("current_file"),
                        status=data.get("status"),
                    )
                elif action == "hide":
                    self.archive_tab.hide_preprocess_progress()
                return
            if key == "_progress":
                try:
                    cur, total = (int(p) for p in (value or "0/1").split("/"))
                except Exception:
                    cur, total = 0, max(1, len(docs))
                self.archive_tab.set_progress(cur, total)
                return
            if key == "_refresh":
                # File `idx` completed — if the user is currently viewing it,
                # reload the viewer (now showing the OCR output instead of input).
                # `_current_doc_idx` lives on Step 2 (`archive_tab.archive_tab`
                # aliases it via a legacy property); the container itself does
                # not expose the attribute.
                step2 = getattr(self.archive_tab, "archive_tab",
                                self.archive_tab)
                cur = getattr(step2, "_current_doc_idx", -1)
                if cur == idx:
                    doc = docs[idx] if 0 <= idx < len(docs) else {}
                    viewer = getattr(step2, "pdf_viewer", None)
                    current_pdf = os.path.abspath(getattr(viewer, "_pdf_path", "") or "")
                    desired_pdf = ""
                    for candidate in (doc.get("output_path"), doc.get("ocr_path"), doc.get("pdf_path")):
                        if candidate and os.path.exists(candidate):
                            desired_pdf = os.path.abspath(candidate)
                            break
                    current_json = getattr(viewer, "_canonical_path", None) if viewer is not None else None
                    desired_json = doc.get("json_path") or ""
                    if (
                        desired_pdf
                        and current_pdf == desired_pdf
                        and (not desired_json or current_json)
                    ):
                        return
                    self.archive_tab.refresh_current_doc()
                return
            if 0 <= idx < len(docs):
                docs[idx][key] = value
            return
        if 0 <= idx < len(self.dnd_files):
            self.dnd_files[idx][key] = value

    def _arc_emit_preprocess_progress(
        self,
        action: str,
        done=None,
        total=None,
        current_file=None,
        status=None,
    ):
        payload = {
            "action": action,
            "done": done,
            "total": total,
            "current_file": current_file,
            "status": status,
        }
        self.signals.cache_updated.emit(
            "archive", 0, "_preprocess_progress",
            json.dumps(payload, ensure_ascii=False),
        )

    def update_file_cache(self, idx, key, value, list_type="dnd"):
        self.signals.cache_updated.emit(list_type, idx, key, str(value) if value else "")

    # ================================================================
    # PREVIEW / COMPARISON
    # ================================================================

    def show_text_preview(self, idx, mode="raw", list_type="dnd"):
        try:
            if idx < 0 or idx >= len(self.dnd_files):
                return
            item = self.dnd_files[idx]
            pdf_path = item.get("output_path")
            if not pdf_path or not os.path.exists(pdf_path):
                return

            content = item.get("original_text", "")
            if not content:
                with open(pdf_path, "rb") as f_in:
                    reader = pypdf.PdfReader(f_in)
                    for page in reader.pages:
                        content += page.extract_text(extraction_mode="layout") + "\n\n"
                self.dnd_files[idx]["original_text"] = content

            title = get_text("win_raw_text", os.path.basename(pdf_path))
            dlg = TextPreviewDialog(title, content, parent=self)
            dlg.show()
        except Exception as e:
            QMessageBox.critical(self, get_text("msg_error"),
                                 f"Failed to read PDF text:\n{str(e)}")

    def show_corrected_content(self, idx, list_type="dnd"):
        if not (0 <= idx < len(self.dnd_files)):
            return
        item = self.dnd_files[idx]
        corrected = item.get("corrected_text") or ""
        fname = os.path.basename(item["path"])

        original = item.get("original_text", "")
        if not original and item.get("output_path") and os.path.exists(item["output_path"]):
            try:
                with open(item["output_path"], "rb") as f_in:
                    reader = pypdf.PdfReader(f_in)
                    for p in reader.pages:
                        original += p.extract_text(extraction_mode="layout") + "\n\n"
                self.dnd_files[idx]["original_text"] = original
            except Exception:
                original = "(Could not read original)"

        if not corrected:
            corrected = original

        dlg = ComparisonDialog(fname, original, corrected, file_idx=idx, parent=self)
        dlg.reprocess_requested.connect(
            lambda fidx, text: self._save_corrected_from_comparison(fidx, text, dlg))
        dlg.show()

    def show_metadata_dialog(self, idx, list_type="dnd"):
        if not (0 <= idx < len(self.dnd_files)):
            return
        item = self.dnd_files[idx]
        metadata = item.get("metadata")
        if not metadata:
            return
        fname = os.path.basename(item["path"])
        from scanindex.ui.dialogs.metadata_dialog import MetadataDialog
        dlg = MetadataDialog(metadata, filename=fname, parent=self)
        dlg.show()

    def _save_corrected_from_comparison(self, idx, corrected_text, dialog):
        try:
            if idx is None or idx < 0 or idx >= len(self.dnd_files):
                QMessageBox.critical(self, get_text("msg_error"), "Invalid file index")
                return

            item = self.dnd_files[idx]
            pdf_path = item.get("output_path")
            if not pdf_path or not os.path.exists(pdf_path):
                QMessageBox.critical(self, get_text("msg_error"), "Source PDF not found")
                return

            original_text = item.get("original_text", "")
            if not original_text:
                with open(pdf_path, "rb") as f_in:
                    reader = pypdf.PdfReader(f_in)
                    for page in reader.pages:
                        original_text += page.extract_text(extraction_mode="layout") + "\n\n"

            src_pdf = pdf_path
            output_path = pdf_path
            baseline_text = original_text

            self.log(f"Saving corrected PDF: {output_path}")
            success, msg = pdf_utils.create_corrected_pdf(
                src_pdf, output_path, baseline_text, corrected_text,
                log_callback=self.gui_log_callback
            )

            if success:
                QMessageBox.information(self, get_text("msg_save_success"),
                                        get_text("msg_save_content", output_path, msg))
                self.log(f"Corrected PDF saved: {output_path}")
                self.dnd_files[idx]["corrected_text"] = corrected_text
                self.dnd_files[idx]["output_path"] = output_path
                self.dnd_files[idx]["status"] = "Corrected"
                self.refresh_file_list()

                cached_orig = self.dnd_files[idx].get("original_text", "")
                dialog.refresh_state(cached_orig, corrected_text)

                self._export_from_comparison(idx, output_path)
            else:
                QMessageBox.critical(self, get_text("msg_error"), msg)
                self.log(f"Failed to save: {msg}", LOG_ERROR)
        except Exception as e:
            QMessageBox.critical(self, get_text("msg_error"),
                                 f"Failed to save corrected PDF:\n{str(e)}")
            self.log(f"Error saving PDF: {e}", LOG_ERROR)

    def _export_from_comparison(self, idx, pdf_src):
        if not os.path.exists(pdf_src):
            return
        item = self.dnd_files[idx]
        input_pdf = item["path"]
        base_in = os.path.splitext(input_pdf)[0]
        final_docx = base_in + "_final.docx"
        self.log(f"Queueing Export: {final_docx}")

        if self.export_executor is None:
            from scanindex.core.tables.export_worker import init_export_worker
            self.export_executor = concurrent.futures.ProcessPoolExecutor(
                max_workers=self.max_export_workers,
                initializer=init_export_worker)

        from scanindex.core.tables.export_worker import run_export_task
        future = self.export_executor.submit(
            run_export_task, pdf_src, final_docx,
            metadata=item.get("metadata"))

        def done_cb(fut):
            try:
                if not fut.cancelled():
                    res = fut.result()
                    if res["success"]:
                        self.gui_log_callback(f"Export Success: {res['path']}")
                        _cleanup_ocr_intermediate(pdf_src, input_pdf, self.gui_log_callback)
                        self.signals.status_with_output.emit(
                            "dnd", idx, "Done", final_docx)
                    else:
                        self.gui_log_callback(f"Export Failed: {res['msg']}")
            except Exception as e:
                self.gui_log_callback(f"Export Error: {e}")

        future.add_done_callback(done_cb)

    # ================================================================
    # ARCHIVE TAB
    # ================================================================

    def _arc_reset_workflow(self):
        """Header "↻ Bắt đầu lại" button — wipe every step's UI state and
        the per-session temp dir after confirming with the user."""
        confirm = QMessageBox(self)
        confirm.setWindowTitle(get_text("arc_workflow_reset_title"))
        confirm.setIcon(QMessageBox.Icon.Question)
        confirm.setText(get_text("arc_workflow_reset_title"))
        confirm.setInformativeText(get_text("arc_workflow_reset_confirm"))
        confirm.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        confirm.setDefaultButton(QMessageBox.StandardButton.No)
        if confirm.exec() != QMessageBox.StandardButton.Yes:
            return

        runner = getattr(self, "_archive_runner", None)
        if runner is not None:
            try:
                runner.cancel()
            except Exception:
                pass
            self._archive_runner = None
        self._arc_documents = []
        self._arc_completed_count = 0
        self._arc_doc_index_by_id = {}
        self.is_processing = False
        try:
            self.archive_tab.reset_workflow()
        except Exception as e:
            self.log(f"Archive: reset failed: {e}", LOG_ERROR)
            return
        self.log("Archive: workflow reset (temp wiped)", LOG_INFO)

    def _arc_browse_input(self):
        """Chọn thư mục cho Bước 2 — nhập thư mục NHIỀU HỒ SƠ (mục 3-5 kế hoạch).

        Quét cấu trúc chuẩn (thread nền): có hồ sơ hợp lệ → popup chọn hồ sơ
        (DossierSelectionDialog nhúng editor cây dùng chung); không nhận diện
        được hồ sơ nào → đề nghị gom toàn bộ PDF thành MỘT hồ sơ qua
        DossierInfoDialog hiện có. Hủy popup/hộp thoại KHÔNG làm mất phiên
        hiện tại — danh sách cũ chỉ được thay sau khi người dùng chốt."""
        # If Step 2 already has a populated document list, picking a new
        # folder will replace it — confirm + cancel any in-flight runner so
        # the user doesn't silently lose Step 1 results or interrupt KIE.
        if not self.archive_tab.confirm_unsaved_before_leave():
            return
        existing_docs = self.archive_tab.get_documents()
        if existing_docs:
            ok = QMessageBox.question(
                self, "Xác nhận",
                "Bạn đã có danh sách file trong Bước 2. "
                "Chọn thư mục mới sẽ huỷ tiến trình hiện tại — tiếp tục?",
            )
            if ok != QMessageBox.StandardButton.Yes:
                return
            prev = getattr(self, "_archive_runner", None)
            if prev is not None:
                try:
                    prev.cancel()
                except Exception:
                    pass
        d = QFileDialog.getExistingDirectory(
            self, translations.localize_text("Chọn thư mục chứa PDF")
        )
        if not d:
            return

        from scanindex.core.digitization.folder_scan import scan_archive_folder
        scan = self._arc_scan_folder_blocking(d)
        if scan is None:
            return
        if not scan.has_pdfs:
            QMessageBox.information(
                self,
                translations.get_text("arc_browse_no_pdf_title"),
                translations.get_text("arc_browse_no_pdf_body"),
            )
            return

        session = self.archive_tab.session
        if scan.valid_dossiers:
            # Cấu trúc chuẩn → popup chọn hồ sơ (dùng editor cây chung).
            from scanindex.ui.dialogs.dossier_selection_dialog import (
                DossierSelectionDialog,
            )
            dlg = DossierSelectionDialog(d, scan=scan, parent=self)
            dlg.editor.log_message.connect(
                lambda m, lvl="info": self.signals.log_message.emit(
                    str(m),
                    LOG_SUCCESS if lvl == "success" else
                    ("warning" if lvl == "warning" else LOG_INFO),
                )
            )
            if not dlg.exec() or dlg.selection_result is None:
                self.log("Archive: dossier selection cancelled", LOG_INFO)
                return
            self._arc_setup_multi_dossier_session(dlg.selection_result, d)
        else:
            # Không có cấu trúc chuẩn → đề nghị gom một hồ sơ (mục 5).
            confirm = QMessageBox.question(
                self,
                translations.get_text("arc_browse_merge_title"),
                translations.get_text("arc_browse_merge_body"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            if confirm != QMessageBox.StandardButton.Yes:
                QMessageBox.information(
                    self,
                    translations.get_text("arc_browse_merge_title"),
                    translations.get_text("arc_browse_merge_cancelled"),
                )
                return
            from scanindex.ui.dialogs.archive_session_dialog import (
                DossierInfoDialog,
            )
            dlg = DossierInfoDialog(
                initial=session.identity,
                seed_for_unstructured=session.session_id,
                parent=self,
                # Số trang thực tế chưa biết (chưa OCR từng PDF nguồn).
                actual_page_count=None,
            )
            # Tên hồ sơ điền sẵn bằng tên thư mục người dùng chọn (gợi ý).
            dlg.set_title_suggestion(os.path.basename(d.rstrip(os.sep)))
            if not dlg.exec():
                self.log("Archive: folder pick cancelled (no identity)", LOG_INFO)
                return
            identity = dlg.result_codes()
            if identity is None:
                return
            pdf_files = []
            for root, _, files in os.walk(d):
                for name in files:
                    if name.lower().endswith(".pdf"):
                        pdf_files.append(os.path.join(root, name))
            pdf_files.sort()
            self._arc_setup_merged_dossier_session(d, identity, pdf_files)

        # Switch Step 2 back to "from folder" mode in case it was on step1
        try:
            self.archive_tab._step2.set_source_mode("folder")
        except Exception:
            pass
        self.archive_tab.set_input_folder(d)

        confirm = QMessageBox(self)
        confirm.setWindowTitle("Bước 2 - Trích xuất KIE")
        confirm.setIcon(QMessageBox.Icon.Question)
        confirm.setText("Đã chọn xong thư mục PDF.")
        confirm.setInformativeText(
            "Bạn muốn xử lý ngay hay chỉ lưu đường dẫn để xử lý sau?"
        )
        btn_process = confirm.addButton("Xử lý", QMessageBox.ButtonRole.AcceptRole)
        btn_skip = confirm.addButton("Bỏ qua", QMessageBox.ButtonRole.RejectRole)
        confirm.setDefaultButton(btn_process)
        confirm.exec()
        if confirm.clickedButton() is btn_process:
            self._arc_start_process()

    def _arc_scan_folder_blocking(self, folder: str):
        """Quét cấu trúc thư mục ở thread nền (chỉ đường dẫn, không OCR) —
        cây lớn không treo UI (mục 3.1)."""
        from scanindex.core.digitization.folder_scan import scan_archive_folder

        result: dict = {}

        def work():
            try:
                result["scan"] = scan_archive_folder(folder)
            except Exception as exc:  # đường dẫn hỏng / quyền đọc
                result["error"] = str(exc)

        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            th = threading.Thread(target=work, daemon=True,
                                  name="arc-folder-scan")
            th.start()
            while th.is_alive():
                QApplication.processEvents()
                time.sleep(0.02)
        finally:
            QApplication.restoreOverrideCursor()
        scan = result.get("scan")
        if scan is None:
            QMessageBox.critical(
                self,
                translations.get_text("arc_browse_no_pdf_title"),
                translations.get_text("arc_browse_scan_failed").format(
                    error=result.get("error", "")),
            )
        return scan

    def _arc_setup_multi_dossier_session(self, selection, folder: str) -> None:
        """Chốt popup chọn hồ sơ → phiên nhiều hồ sơ (mục 6). Thay phiên cũ
        CHỈ sau khi người dùng đã chốt; hủy popup không đụng dữ liệu cũ."""
        from scanindex.core.digitization.dossier_model import (
            build_from_selection,
        )
        session = self.archive_tab.session
        session.clear_dossiers()
        dossiers, documents = build_from_selection(selection)
        docs = session.set_dossiers(dossiers, documents)
        self._arc_documents = docs
        self.archive_tab.set_documents(docs)
        self.archive_tab.set_output_folder(session.step2_kie_dir())
        self.log(
            f"Archive: imported {len(dossiers)} dossier(s), "
            f"{len(docs)} PDF file(s) from {folder}",
            LOG_INFO,
        )

    def _arc_setup_merged_dossier_session(self, folder: str, identity,
                                          pdf_files: list) -> None:
        """Luồng "không chuẩn": gom toàn bộ PDF (mọi độ sâu) vào MỘT hồ sơ
        (mục 5). Vẫn đi qua phiên nhiều hồ sơ (một DossierState) để Bước 2/3
        và ký/xuất dùng chung cơ chế; PDF trùng basename giữ đường dẫn gốc."""
        from scanindex.core.digitization.dossier_model import (
            build_single_dossier,
        )
        session = self.archive_tab.session
        session.clear_dossiers()
        dossiers, documents = build_single_dossier(folder, identity, pdf_files)
        docs = session.set_dossiers(dossiers, documents)
        self._arc_documents = docs
        self.archive_tab.set_documents(docs)
        self.archive_tab.set_output_folder(session.step2_kie_dir())
        self.log(
            f"Archive: merged {len(docs)} PDF file(s) into one dossier "
            f"from {folder}",
            LOG_INFO,
        )

    def _arc_start_process(self):
        """Start the new 3-stage archive pipeline (page-level OCR + correction
        + KIE) on every PDF in the input folder. KIE intermediates go to the
        per-session temp dir (`<temp>/_step2_kie/`); the user only picks an
        external folder later via Step 3's "Xuất hồ sơ nén"."""
        in_dir = self.archive_tab.get_input_folder()
        if not in_dir:
            QMessageBox.warning(self, "Warning", "Please select an input folder.")
            return
        # ZIP-reopen fast-path: when the input folder is the `_zip_input/`
        # scratch dir (populated by `_on_zip_dropped`), the PDFs already carry
        # a text layer — run the lightweight KIE-only path instead of the full
        # OCR + correction pipeline.
        if os.path.basename(in_dir.rstrip(os.sep)) == "_zip_input":
            self._arc_start_process_from_zip()
            return
        session = self.archive_tab.session
        out_dir = session.step2_kie_dir()
        self.archive_tab.set_output_folder(out_dir)

        # Nhiều hồ sơ (nhập thư mục chuẩn/gộp một hồ sơ): file_specs theo
        # _doc_id (ID ổn định, không basename) + thư mục con tạm theo hồ sơ
        # (mục 6). Callback theo ID vẫn đúng khi trùng tên file.
        multi = (
            session.multi_dossier
            and bool(getattr(self, "_arc_documents", []))
            and isinstance(self._arc_documents[0], dict)
            and bool(self._arc_documents[0].get("_doc_id"))
        )
        specs = None
        if multi:
            pdf_files = []
            index_by_id: dict = {}
            for i, doc in enumerate(self._arc_documents):
                src = doc.get("pdf_path") or doc.get("path")
                pdf_files.append(src)
                index_by_id[str(doc["_doc_id"])] = i
                # Pipeline-owned fields reset for a fresh run; metadata từ
                # lần chạy trước (nếu có) được giữ như luồng đơn.
                doc["output_path"] = None
                doc["ocr_path"] = None
                doc["json_path"] = None
                doc["zones"] = {}
                doc["status"] = "Pending"
            from scanindex.core.digitization.runner import FileSpec
            specs = [
                FileSpec(
                    input_path=doc.get("pdf_path") or doc.get("path"),
                    file_id=str(doc["_doc_id"]),
                    output_subdir=str(doc.get("_dossier_id") or ""),
                )
                for doc in self._arc_documents
            ]
            self.log(
                f"Archive: {len(session.dossiers)} dossier(s), "
                f"{len(pdf_files)} PDF file(s) (multi-dossier import)",
            )
            self.signals.log_message.emit(
                translations.get_text("arc_multi_process_started").format(
                    n=len(session.dossiers), m=len(pdf_files)),
                LOG_INFO,
            )
        else:
            try:
                pdf_files = []
                for root, _, files in os.walk(in_dir):
                    for name in files:
                        if name.lower().endswith(".pdf"):
                            pdf_files.append(os.path.join(root, name))
                pdf_files = sorted(pdf_files)
            except Exception as e:
                QMessageBox.critical(self, "Error", str(e))
                return
            if not pdf_files:
                QMessageBox.information(self, "Info", "No PDF files found.")
                return

            self.log(
                f"Archive: Found {len(pdf_files)} PDF file(s) recursively in {in_dir}"
            )

            # Build the UI documents list. When the input came from an exported
            # ZIP (zip_roundtrip), each PDF already carries a `metadata` dict
            # parsed from the ZIP's MetaDuLieu.xlsx — preserve it so the operator's
            # prior edits survive re-running OCR + KIE. Only pipeline-owned fields
            # (output_path / json_path / status) reset for a fresh run.
            prior_by_path = {}
            for d in (getattr(self, "_arc_documents", None) or []):
                p = d.get("pdf_path") or d.get("path")
                if p:
                    prior_by_path[p] = d
            self._arc_documents = []
            for f in pdf_files:
                prior = prior_by_path.get(f)
                if prior is not None:
                    doc = dict(prior)
                    doc["output_path"] = None
                    doc["ocr_path"] = None
                    doc["json_path"] = None
                    doc["zones"] = {}
                    doc["status"] = "Pending"
                else:
                    doc = {"pdf_path": f, "path": f, "output_path": None,
                           "ocr_path": None, "json_path": None,
                           "metadata": {}, "zones": {}, "status": "Pending"}
                self._arc_documents.append(doc)

        # Map event file_id → chỉ số dòng: nhiều hồ sơ = _doc_id; luồng đơn =
        # basename (hành vi cũ, một hồ sơ nên không trùng tên).
        if multi:
            self._arc_doc_index_by_id = {
                str(d["_doc_id"]): i
                for i, d in enumerate(self._arc_documents)
            }
        else:
            self._arc_doc_index_by_id = {
                os.path.basename(d["path"]): i
                for i, d in enumerate(self._arc_documents)
            }
        self.archive_tab.set_documents(self._arc_documents)
        step2 = getattr(self.archive_tab, "_step2", None) \
            or getattr(self.archive_tab, "archive_tab", None)
        if step2 is not None and getattr(step2, "pdf_viewer", None) is not None:
            try:
                step2.pdf_viewer.clear()
                step2._current_doc_idx = -1
            except Exception:
                pass
        self.is_processing = True
        self.archive_tab.set_processing_state(True)
        self.archive_tab.set_progress(0, len(self._arc_documents))
        self.archive_tab.show_preprocess_progress(len(self._arc_documents))
        if self._arc_documents:
            self._arc_documents[0]["status"] = "Preparing..."
            self.archive_tab.update_doc_status(0, "Preparing...")

        # Resolve KIE mode from settings
        kie_mode = self._normalize_kie_mode_setting(self._saved.get("kie_mode"))
        self._saved["kie_mode"] = kie_mode

        from scanindex.core.digitization.runner import (
            ArchiveRunner, EVENT_FILE_PREPROCESS_START, EVENT_FILE_PREPROCESS_DONE,
        )
        from scanindex.core.pipeline.batch_pipeline import (
            EVENT_FILE_QUEUED, EVENT_PAGE_DONE, EVENT_FILE_OCR_DONE,
            EVENT_CORRECTION_START, EVENT_CORRECTION_DONE,
            EVENT_KIE_START, EVENT_KIE_DONE,
            EVENT_FILE_COMPLETE, EVENT_FILE_FAILED, EVENT_PIPELINE_DONE,
        )

        # Counter for completed files (drives progress bar)
        self._arc_completed_count = 0
        self._arc_preprocess_done_count = 0
        self._arc_preprocess_done_files = set()

        # State machine: a row only animates while work is *actually* running
        # on it. Between stages (e.g. OCR done but correction queue is busy
        # with another file), status reverts to "Pending" so the row goes
        # gray. Stage starts (PAGE_DONE / CORRECTION_START / KIE_START) flip
        # status back to active. Done / Failed are terminal.
        def on_event(evt, payload):
            file_id = payload.get("file_id") if isinstance(payload, dict) else None
            if file_id is not None:
                total_preprocess = len(self._arc_documents)
                if evt == EVENT_FILE_PREPROCESS_START:
                    self._arc_emit_preprocess_progress(
                        "update",
                        done=getattr(self, "_arc_preprocess_done_count", 0),
                        total=total_preprocess,
                        current_file=file_id,
                        status="Đang tiền xử lý PDF trước OCR/KIE...",
                    )
                elif evt == EVENT_FILE_PREPROCESS_DONE:
                    done_files = getattr(self, "_arc_preprocess_done_files", set())
                    if file_id not in done_files:
                        done_files.add(file_id)
                        self._arc_preprocess_done_files = done_files
                        self._arc_preprocess_done_count = min(
                            total_preprocess,
                            getattr(self, "_arc_preprocess_done_count", 0) + 1,
                        )
                    done_count = getattr(self, "_arc_preprocess_done_count", 0)
                    status = (
                        "Preprocess xong. Đang chuyển sang OCR/KIE..."
                        if done_count >= total_preprocess
                        else "Đã preprocess xong, chuẩn bị file tiếp theo..."
                    )
                    self._arc_emit_preprocess_progress(
                        "update",
                        done=done_count,
                        total=total_preprocess,
                        current_file=file_id,
                        status=status,
                    )
                elif evt == EVENT_FILE_QUEUED:
                    self._arc_emit_preprocess_progress("hide")
                # file_id = _doc_id (nhiều hồ sơ) hoặc basename (luồng đơn)
                # — tra bảng dựng lúc start, không so basename trực tiếp.
                i = self._arc_doc_index_by_id.get(file_id)
                if i is not None:
                    doc = self._arc_documents[i]
                    changed = False
                    if evt == EVENT_FILE_PREPROCESS_START:
                        doc["status"] = "Preprocess..."
                        changed = True
                    elif evt == EVENT_FILE_PREPROCESS_DONE:
                        doc["status"] = "Pending"
                        changed = True
                    elif evt == EVENT_FILE_QUEUED:
                        doc["status"] = "OCR..."
                        changed = True
                    elif evt == EVENT_PAGE_DONE:
                        # First completed page = at least one of this file's
                        # pages was actually running on a worker. Light up the
                        # row. Subsequent PAGE_DONE events are no-ops here.
                        pd = doc.get("_pages_done", 0) + 1
                        doc["_pages_done"] = pd
                        if pd == 1 and doc.get("status") == "Pending":
                            doc["status"] = "OCR..."
                            changed = True
                    elif evt == EVENT_FILE_OCR_DONE:
                        # All pages done; file is now waiting in correction
                        # queue. Queue wait != active → revert to Pending.
                        doc["status"] = "Pending"
                        changed = True
                    elif evt == EVENT_CORRECTION_START:
                        doc["status"] = "Correcting..."
                        changed = True
                    elif evt == EVENT_CORRECTION_DONE:
                        # Waiting in KIE queue
                        doc["status"] = "Pending"
                        changed = True
                    elif evt == EVENT_KIE_START:
                        doc["status"] = "KIE..."
                        changed = True
                    elif evt == EVENT_KIE_DONE:
                        task = payload.get("task")
                        if task is not None:
                            doc["output_path"] = task.output_pdf_path
                            doc["json_path"] = task.output_json_path
                            doc["selected_pages"] = getattr(task, "selected_pages", None)
                            doc["signature_page"] = getattr(task, "signature_page", None)
                            doc["page_selection"] = getattr(task, "page_selection", {})
                            ann = getattr(task, "kie_annotation", None)
                            if ann:
                                doc["annotation"] = ann
                            if doc.get("_doc_id"):
                                self.archive_tab.session.update_document_state(
                                    str(doc["_doc_id"]),
                                    ocr_path=task.output_pdf_path,
                                    canonical_path=task.output_json_path,
                                )
                        # Brief lull before FILE_COMPLETE — gray
                        doc["status"] = "Pending"
                        changed = True
                    elif evt == EVENT_FILE_COMPLETE:
                        doc["status"] = "Done"
                        self._arc_completed_count += 1
                        self.signals.cache_updated.emit(
                            "archive", i, "_progress",
                            f"{self._arc_completed_count}/{len(self._arc_documents)}",
                        )
                        # If the user is currently viewing this file, swap
                        # the viewer from the input PDF to the OCR output.
                        self.signals.cache_updated.emit(
                            "archive", i, "_refresh", "1",
                        )
                        changed = True
                    elif evt == EVENT_FILE_FAILED:
                        doc["status"] = "Failed"
                        self._arc_completed_count += 1
                        changed = True
                    if changed:
                        self.signals.status_updated.emit("archive", i, doc["status"])
            if evt == EVENT_PIPELINE_DONE:
                self._arc_emit_preprocess_progress("hide")
                try:
                    self.archive_tab.session.clear_ocr_cache()
                except Exception:
                    pass
                self.is_processing = False
                self.signals.processing_finished.emit()

        self._archive_runner = ArchiveRunner(
            output_dir=out_dir,
            input_dir=None if multi else in_dir,
            file_specs=specs,
            kie_mode=kie_mode,
            on_event=on_event,
            log_cb=lambda m: self.signals.log_message.emit(str(m), LOG_INFO),
            write_excel_on_done=False,    # Excel is exported manually via the button
            enable_correction=bool(self._saved.get("correct", False)),
        )
        self._archive_runner.start()
        self.log(f"Archive: pipeline started on {len(pdf_files)} files (KIE={kie_mode})")

    def _arc_start_process_from_zip(self):
        """Fast-path "Xử lý" for the ZIP-reopen workflow.

        The PDFs in the reopened ZIP already carry a text layer, so we skip the
        heavy OCR/correction pipeline entirely: for each file we extract the
        native text layer into a canonical JSON (with word/line bboxes) — or
        fall back to a single re-OCR for scan PDFs whose image needs it — then
        run KIE and enrich the JSON. Reuses the same per-event state machine
        as the folder/Step-1 paths so the UI (row states, progress bar) works
        unchanged.

        Runs on a daemon thread so the GUI stays responsive; events are
        forwarded to the UI thread via Qt signals (thread-safe)."""
        from scanindex.core.pipeline.batch_pipeline import (
            EVENT_FILE_QUEUED, EVENT_PAGE_DONE, EVENT_FILE_OCR_DONE,
            EVENT_CORRECTION_START, EVENT_CORRECTION_DONE,
            EVENT_KIE_START, EVENT_KIE_DONE,
            EVENT_FILE_COMPLETE, EVENT_FILE_FAILED, EVENT_PIPELINE_DONE,
        )

        # Anchor on Step 2's own document list so pipeline-thread mutations
        # (output_path / json_path / status) are visible when the user clicks.
        step2 = getattr(self.archive_tab, "_step2", None) \
            or getattr(self.archive_tab, "archive_tab", None)
        if step2 is not None and getattr(step2, "_documents", None):
            self._arc_documents = step2._documents
        else:
            self.log("Archive: ZIP fast-path has no document list", LOG_ERROR)
            return
        if step2 is not None and getattr(step2, "pdf_viewer", None) is not None:
            try:
                step2.pdf_viewer.clear()
                step2._current_doc_idx = -1
            except Exception:
                pass

        # Reset per-doc pipeline state but keep the metadata parsed from the
        # ZIP's MetaDuLieu.xlsx — the operator's prior edits must survive.
        for doc in self._arc_documents:
            doc["status"] = "Pending"
            doc["output_path"] = doc.get("pdf_path")  # viewer fallback pre-KIE
            doc["ocr_path"] = None
            doc["json_path"] = ""
            doc.setdefault("metadata", {})

        self.archive_tab.set_processing_state(True)
        self._arc_completed_count = 0
        self.is_processing = True
        kie_mode = self._normalize_kie_mode_setting(self._saved.get("kie_mode"))
        self._saved["kie_mode"] = kie_mode

        out_dir = self.archive_tab.session.step2_kie_dir()
        self.archive_tab.set_output_folder(out_dir)
        total = len(self._arc_documents)
        self.archive_tab.set_progress(0, total)

        session = self.archive_tab.session

        # Per-event state machine — mirror of the folder/Step-1 handlers, but
        # fed by our own worker instead of ArchiveRunner.
        def on_event(evt, payload):
            file_id = payload.get("file_id") if isinstance(payload, dict) else None
            if file_id is not None:
                for i, doc in enumerate(self._arc_documents):
                    if os.path.basename(doc.get("path", "")) != file_id:
                        continue
                    changed = False
                    if evt == EVENT_FILE_QUEUED:
                        doc["status"] = "KIE..."; changed = True
                    elif evt == EVENT_KIE_START:
                        doc["status"] = "KIE..."; changed = True
                    elif evt == EVENT_KIE_DONE:
                        task = payload.get("task")
                        if task is not None:
                            doc["output_path"] = task.get("output_pdf_path")
                            doc["json_path"] = task.get("output_json_path")
                            ann = task.get("annotation")
                            if ann:
                                doc["annotation"] = ann
                                for f in ann.get("field_instances", []) or []:
                                    if (f.get("label") == "SECRECY_MARK"
                                            and (f.get("text") or "").strip()):
                                        doc["_secrecy"] = f["text"].strip()
                                        break
                        doc["status"] = "Pending"; changed = True
                    elif evt == EVENT_FILE_COMPLETE:
                        doc["status"] = "Done"
                        self._arc_completed_count += 1
                        self.archive_tab.set_progress(
                            self._arc_completed_count, total
                        )
                        self.signals.cache_updated.emit(
                            "archive", i, "_refresh", "1",
                        )
                        changed = True
                    elif evt == EVENT_FILE_FAILED:
                        doc["status"] = "Failed"
                        self._arc_completed_count += 1
                        self.archive_tab.set_progress(
                            self._arc_completed_count, total
                        )
                        changed = True
                    if changed:
                        self.signals.status_updated.emit("archive", i, doc["status"])
                    break
            if evt == EVENT_PIPELINE_DONE:
                self.is_processing = False
                self.signals.processing_finished.emit()

        def worker():
            try:
                from scanindex.core.pdf.text_extractor import extract_digital_pdf_as_ocr
                from scanindex.core.kie import engine as kie_engine
                from scanindex.core.kie.engine import extract_metadata_kie
                from scanindex.core.digitization.metadata_export import (
                    write_enriched_canonical_json,
                )
                from scanindex.core.digitization import page_splitter
                from scanindex.core.digitization.runner import _unique_output_pdf_path

                self.signals.log_message.emit(
                    f"Warming KIE ({kie_mode}) for ZIP fast-path...", LOG_INFO
                )
                if not kie_engine.warmup_kie(
                    kie_mode, log_cb=lambda m: self.signals.log_message.emit(str(m), LOG_INFO)
                ):
                    raise RuntimeError(f"KIE warmup failed for mode={kie_mode}")

                for doc in self._arc_documents:
                    in_pdf = doc.get("pdf_path") or doc.get("path")
                    file_id = os.path.basename(in_pdf)
                    try:
                        on_event(EVENT_FILE_QUEUED, {"file_id": file_id})
                        stem = os.path.splitext(file_id)[0]
                        out_pdf = _unique_output_pdf_path(out_dir, stem)
                        out_json = out_pdf + ".json.zst"

                        # The PDFs in a reopened ZIP always carry a text layer
                        # (they were already processed through Step 2 + signed
                        # before export). So we extract that text layer into a
                        # canonical JSON — which gives us word/line bboxes for
                        # KIE — WITHOUT re-OCR. This is critical:
                        #   - re-OCR (`process_pdf`) rebuilds the PDF from
                        #     scratch and DESTROYS the digital signature;
                        #   - re-OCR also degrades text quality (ScreenAI
                        #     re-recognizes, introducing typos like
                        #     "VĂN PHÒNG" → "VĂN PHNG").
                        # `extract_digital_pdf_as_ocr` copies the source file
                        # verbatim (signature intact) and reads its text layer.
                        # Files without a text layer are skipped (kept with
                        # their ZIP-parsed metadata) rather than re-OCR'd.
                        self.signals.log_message.emit(
                            f"[{file_id}] Extracting text layer (no re-OCR, "
                            f"signature preserved)...",
                            LOG_INFO,
                        )
                        ok, err = extract_digital_pdf_as_ocr(
                            in_pdf, out_pdf,
                            source_document_path=in_pdf,
                            canonical_profile="layoutlmv3_runtime",
                        )
                        if not ok:
                            raise RuntimeError(
                                f"extract_digital_pdf_as_ocr failed: {err}"
                            )
                        # Skip KIE for files whose text layer is empty (e.g.
                        # a pure scan with no overlay) — re-OCR would destroy
                        # the signature. Keep the metadata parsed from Excel.
                        from scanindex.core.canonical_io import load_canonical
                        try:
                            _check = load_canonical(out_json)
                            _nwords = sum(
                                len(p.get("words", []))
                                for p in _check.get("pages", [])
                            )
                        except Exception:
                            _nwords = 0
                        if _nwords == 0:
                            self.signals.log_message.emit(
                                f"[{file_id}] No text layer found — skipping "
                                f"KIE (signature would be lost by re-OCR). "
                                f"Metadata kept from ZIP.",
                                LOG_ERROR,
                            )
                            doc["output_path"] = out_pdf
                            doc["json_path"] = out_json
                            doc["status"] = "Done"
                            self._arc_completed_count += 1
                            self.archive_tab.set_progress(
                                self._arc_completed_count, total
                            )
                            self.signals.cache_updated.emit(
                                "archive", self._arc_documents.index(doc),
                                "_refresh", "1",
                            )
                            self.signals.status_updated.emit(
                                "archive", self._arc_documents.index(doc), "Done"
                            )
                            continue

                        # Signer-page selection (page 0 + predicted signer).
                        selected_pages = None
                        signature_page = None
                        page_selection = {}
                        try:
                            result = page_splitter.predict_signer_page(out_json)
                            page_selection = result
                            sp = result.get("signer_page")
                            if sp is None:
                                selected_pages = [0]
                            else:
                                signature_page = int(sp)
                                selected_pages = sorted({0, int(sp)})
                        except Exception as e:
                            self.signals.log_message.emit(
                                f"[{file_id}] signer-page selector failed: {e}",
                                LOG_ERROR,
                            )
                            selected_pages = [0]

                        on_event(EVENT_KIE_START, {"file_id": file_id})
                        ann = extract_metadata_kie(
                            out_json, kie_mode, selected_pages=selected_pages
                        )
                        write_enriched_canonical_json(out_json, ann)

                        # Hand the results to the UI state machine.
                        doc["selected_pages"] = selected_pages
                        doc["signature_page"] = signature_page
                        doc["page_selection"] = page_selection
                        on_event(EVENT_KIE_DONE, {
                            "file_id": file_id,
                            "task": {
                                "output_pdf_path": out_pdf,
                                "output_json_path": out_json,
                                "annotation": ann,
                            },
                        })
                        on_event(EVENT_FILE_COMPLETE, {"file_id": file_id})
                        self.signals.log_message.emit(
                            f"[{file_id}] KIE done "
                            f"({len(ann.get('field_instances', []))} fields)",
                            LOG_SUCCESS,
                        )
                    except Exception as e:
                        self.signals.log_message.emit(
                            f"[{file_id}] ZIP fast-path failed: {e}", LOG_ERROR
                        )
                        on_event(EVENT_FILE_FAILED, {"file_id": file_id})
            except Exception as e:
                # Surface any worker-level failure (import, warmup, …) that
                # would otherwise die silently on the daemon thread.
                self.signals.log_message.emit(
                    f"ZIP fast-path aborted: {e}", LOG_ERROR
                )
            finally:
                on_event(EVENT_PIPELINE_DONE, {})

        self._archive_runner = None  # signal "no ArchiveRunner to cancel"
        t = threading.Thread(target=worker, daemon=True, name="arc-zip-fastpath")
        t.start()
        self.log(
            f"Archive: ZIP fast-path started on {total} file(s) (KIE-only, KIE={kie_mode})"
        )

    def _arc_start_from_step1(self, documents):
        """Pipeline kicked off from Step 1's "Chuyển bước 2" handoff. The
        document list is already populated in the GUI; here we just build
        FileSpecs (with pre-OCR cache from `session.ocr_cache`) and start
        the runner. Cancels any in-flight previous run first."""
        # Luồng Step 1 là đơn hồ sơ — dọn state đa hồ sơ (nếu còn) để
        # identity resolve luôn qua session.identity (mục 6).
        try:
            self.archive_tab.session.clear_dossiers()
        except Exception:
            pass
        from scanindex.core.digitization.runner import ArchiveRunner, FileSpec
        from scanindex.core.pipeline.batch_pipeline import (
            EVENT_FILE_QUEUED, EVENT_PAGE_DONE, EVENT_FILE_OCR_DONE,
            EVENT_CORRECTION_START, EVENT_CORRECTION_DONE,
            EVENT_KIE_START, EVENT_KIE_DONE,
            EVENT_FILE_COMPLETE, EVENT_FILE_FAILED, EVENT_PIPELINE_DONE,
        )

        # Cancel any prior runner from a previous Step 1 → Step 2 trip
        prev = getattr(self, "_archive_runner", None)
        if prev is not None:
            try:
                prev.cancel()
            except Exception:
                pass

        # KIE outputs always land in the session-scoped temp dir, regardless
        # of input source (folder pick or Step-1 handoff). The "Xuất hồ sơ
        # nén" button in Step 3 is the only path that writes to a user-chosen
        # external location.
        out_dir = self.archive_tab.session.step2_kie_dir()
        self.archive_tab.set_output_folder(out_dir)

        # IMPORTANT: PySide6 `Signal(list)` deep-copies its payload, so the
        # `documents` we received here is a separate object from the one
        # `archive_tab._on_step1_to_step2` already pushed into Step 2 via
        # `set_documents(docs, ...)`. Mutating our local copy from the
        # pipeline thread (output_path / json_path / status) would leave
        # Step 2's list untouched and `_on_doc_selected` would read None.
        # Anchor on Step 2's own list reference so mutations are visible
        # both in the pipeline event handler and when the user clicks a row.
        step2 = getattr(self.archive_tab, "_step2", None) \
            or getattr(self.archive_tab, "archive_tab", None)
        if step2 is not None and getattr(step2, "_documents", None):
            self._arc_documents = step2._documents
        else:
            self._arc_documents = documents
        if step2 is not None and getattr(step2, "pdf_viewer", None) is not None:
            try:
                step2.pdf_viewer.clear()
                step2._current_doc_idx = -1
            except Exception:
                pass
        self.archive_tab.set_processing_state(True)
        self._arc_completed_count = 0
        kie_mode = self._normalize_kie_mode_setting(self._saved.get("kie_mode"))
        self._saved["kie_mode"] = kie_mode
        self.is_processing = True

        # Build FileSpecs with pre-OCR cache slices from the session
        session = self.archive_tab.session
        specs = []
        for doc in documents:
            seg = doc.get("_step1_segment")
            source_pages = doc.get("_step1_source_pages")
            if not source_pages and seg is not None:
                source_pages = list(seg.page_indices())
            if not source_pages:
                continue
            page_cache = session.cache_slice(source_pages)
            specs.append(FileSpec(
                input_path=doc["pdf_path"],
                file_id=os.path.basename(doc["pdf_path"]),
                source_document_path=doc.get("_step1_source_pdf"),
                source_page_indices=list(source_pages),
                pre_ocr_cache=page_cache,
                from_step1=True,
            ))

        # Reuse the same per-event state machine as folder mode
        def on_event(evt, payload):
            file_id = payload.get("file_id") if isinstance(payload, dict) else None
            if file_id is not None:
                for i, doc in enumerate(self._arc_documents):
                    if os.path.basename(doc["path"]) != file_id:
                        continue
                    changed = False
                    if evt == EVENT_FILE_QUEUED:
                        doc["status"] = "OCR..."
                        changed = True
                    elif evt == EVENT_PAGE_DONE:
                        pd = doc.get("_pages_done", 0) + 1
                        doc["_pages_done"] = pd
                        if pd == 1 and doc.get("status") == "Pending":
                            doc["status"] = "OCR..."
                            changed = True
                    elif evt == EVENT_FILE_OCR_DONE:
                        doc["status"] = "Pending"; changed = True
                    elif evt == EVENT_CORRECTION_START:
                        doc["status"] = "Correcting..."; changed = True
                    elif evt == EVENT_CORRECTION_DONE:
                        doc["status"] = "Pending"; changed = True
                    elif evt == EVENT_KIE_START:
                        doc["status"] = "KIE..."; changed = True
                    elif evt == EVENT_KIE_DONE:
                        task = payload.get("task")
                        if task is not None:
                            doc["output_path"] = task.output_pdf_path
                            doc["json_path"] = task.output_json_path
                            doc["selected_pages"] = getattr(task, "selected_pages", None)
                            doc["signature_page"] = getattr(task, "signature_page", None)
                            doc["page_selection"] = getattr(task, "page_selection", {})
                            # KIE inference also produces SECRECY_MARK; if
                            # Step 1's page-level detector missed (header
                            # not visible / not on first split page),
                            # promote KIE's signal so the row goes red.
                            ann = getattr(task, "kie_annotation", None) or {}
                            if ann:
                                doc["annotation"] = ann
                            for f in ann.get("field_instances", []) or []:
                                if (f.get("label") == "SECRECY_MARK"
                                        and (f.get("text") or "").strip()):
                                    doc["_secrecy"] = f["text"].strip()
                                    break
                        doc["status"] = "Pending"; changed = True
                    elif evt == EVENT_FILE_COMPLETE:
                        doc["status"] = "Done"
                        self._arc_completed_count += 1
                        self.signals.cache_updated.emit(
                            "archive", i, "_refresh", "1",
                        )
                        changed = True
                    elif evt == EVENT_FILE_FAILED:
                        doc["status"] = "Failed"
                        self._arc_completed_count += 1
                        changed = True
                    if changed:
                        self.signals.status_updated.emit("archive", i, doc["status"])
                    break
            if evt == EVENT_PIPELINE_DONE:
                self.is_processing = False
                self.signals.processing_finished.emit()

        self._archive_runner = ArchiveRunner(
            output_dir=out_dir,
            file_specs=specs,
            kie_mode=kie_mode,
            on_event=on_event,
            log_cb=lambda m: self.signals.log_message.emit(str(m), LOG_INFO),
            write_excel_on_done=False,
            enable_correction=bool(self._saved.get("correct", False)),
        )
        self._archive_runner.start()
        self.log(f"Archive: Step 1→2 pipeline started on {len(specs)} segments (KIE={kie_mode})")

    def _arc_pick_final_pdf(self, doc: dict, stt: int = 0,
                            identity=None) -> str | None:
        """Choose which PDF represents the document for external delivery /
        Kho import. Priority: signed PDF in `<temp>/_step3_signed/` if it
        exists, else the KIE-overlay PDF in `<temp>/_step2_kie/`."""
        kie_pdf = doc.get("output_path") or ""
        if not kie_pdf:
            return None
        signed_dir = self.archive_tab.session.step3_signed_dir()
        if stt > 0:
            signed_name = self._arc_export_pdf_name(identity, stt, kie_pdf)
            signed_pdf = os.path.join(signed_dir, signed_name)
            if os.path.exists(signed_pdf):
                return signed_pdf
        # Backward-compatible lookup for signed files created before Step 3
        # started naming signed outputs by the current dossier identity.
        signed_pdf = os.path.join(signed_dir, os.path.basename(kie_pdf))
        if os.path.exists(signed_pdf):
            return signed_pdf
        if os.path.exists(kie_pdf):
            return kie_pdf
        return None

    @staticmethod
    def _arc_canonical_name(pdf_path: str) -> str:
        """Drop the `_ocr` suffix the KIE pipeline appended so files land in
        Kho / external folders under their archive-canonical name."""
        stem, ext = os.path.splitext(os.path.basename(pdf_path))
        if stem.endswith("_ocr"):
            stem = stem[:-4]
        return f"{stem}{ext}"

    @staticmethod
    def _arc_stt_for_doc(doc: dict, fallback_position: int) -> int:
        """Resolve the document ordinal used to name its export PDF.

        Prefers the operator's edited ``so_thu_tu`` from Step 2's metadata
        form (kept in sync with the on-screen order by the drag-reorder
        handler) so the ZIP member name ``…-NNN.pdf`` matches the workbook's
        "Số thứ tự văn bản trong hồ sơ" cell. Falls back to the 1-based
        list position when the field is blank or not an integer."""
        raw = str((doc.get("metadata") or {}).get("so_thu_tu", "")).strip()
        try:
            n = int(raw)
            if n > 0:
                return n
        except (ValueError, TypeError):
            pass
        return max(1, int(fallback_position))

    @classmethod
    def _arc_export_pdf_name(cls, identity, stt: int,
                             fallback_pdf_path: str | None = None) -> str:
        """Final HSLTCQ PDF name for external ZIP / Kho storage.

        Always prefer the current dossier identity, so editing dossier info
        in Step 3 before export/import changes the output names even when
        the Step 2 source files were arbitrary names such as `a.pdf`.
        """
        name = ""
        if identity is not None:
            try:
                if identity.is_complete():
                    name = identity.make_segment_name(stt)
            except Exception:
                name = ""
        if not name and fallback_pdf_path:
            name = cls._arc_canonical_name(fallback_pdf_path)
        if not name:
            name = f"document-{stt:03d}.pdf"
        stem, ext = os.path.splitext(name)
        stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", stem).strip(" .")
        ext = ext if ext.lower() == ".pdf" else ".pdf"
        return f"{stem or f'document-{stt:03d}'}{ext}"

    @staticmethod
    def _arc_export_zip_name(identity) -> str:
        parts = [
            getattr(identity, "ma_dinh_danh", "") or "",
            getattr(identity, "ma_phong", "") or "",
            getattr(identity, "muc_luc", "") or "",
            getattr(identity, "ho_so", "") or "",
        ]
        parts = [str(p).strip() for p in parts]
        if not all(parts):
            return "HSLTCQ.zip"
        stem = "-".join(parts)
        stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", stem).strip(" .")
        return f"{stem or 'HSLTCQ'}.zip"

    # ── nhiều hồ sơ: nhóm + kiểm tra bản ký (mục 8) ─────────────────

    def _arc_multi_groups(self, documents: list) -> list:
        """Nhóm doc theo `_dossier_id` GIỮ THỨ TỪ; trả [(DossierState|None,
        [doc...])]."""
        session = self.archive_tab.session
        groups: list = []
        pos: dict = {}
        for doc in documents:
            did = str(doc.get("_dossier_id") or "")
            if did not in pos:
                pos[did] = len(groups)
                groups.append((session.dossier_by_id(did), []))
            groups[pos[did]][1].append(doc)
        return groups

    def _arc_group_label(self, dossier) -> str:
        if dossier is not None:
            return dossier.composite_label()
        return "(không rõ hồ sơ)"

    def _arc_signed_pdf_for_doc(self, doc: dict, stt: int,
                                identity) -> str:
        """Bản ký CÒN HIỆU LỰC của tài liệu (mục 8): `_signed_path` khớp
        vân tay bản nguồn, hoặc file theo tên segment trong thư mục ký của
        hồ sơ. Bản stale (nguồn đã sửa/re-OCR sau ký) → trả "" — tuyệt đối
        không âm thầm thay bằng bản OCR khi xuất."""
        kie_pdf = doc.get("output_path") or ""
        signed_path = str(doc.get("_signed_path") or "")
        if signed_path and os.path.exists(signed_path):
            from scanindex.ui.digitization.signing_step import (
                _fingerprint_matches,
            )
            if _fingerprint_matches(kie_pdf, doc.get("_signed_from") or {}):
                return signed_path
            return ""   # bản nguồn đã đổi sau ký → bản ký hết hiệu lực
        # Fallback: file đã ký theo tên canonical trong thư mục ký của hồ sơ
        # (ký trước khi nâng cấp phiên bản, hoặc "Đã ký (có sẵn)" đã copy).
        did = str(doc.get("_dossier_id") or "")
        if did:
            signed_dir = self.archive_tab.session.step3_signed_dir(did)
            candidate = os.path.join(
                signed_dir,
                self._arc_export_pdf_name(identity, stt, kie_pdf))
            if os.path.exists(candidate):
                return candidate
        return ""

    def _arc_export_external(self):
        """Step 3 button "Xuất hồ sơ nén" — bundle Excel metadata
        + the final PDFs (signed if present, else KIE overlay) for the
        dossier into a single `HSLTCQ.zip` (or `<dossier_code>.zip`)
        written into a user-chosen folder. Layout matches the
        verified-working reference E:/TEMP/HSLTCQ (1).zip:

            HSLTCQ/
              └── METADATA/
                    ├── MetaDuLieu.xlsx     # 4 sheets: Hồ sơ / Văn bản / Ảnh / Video
                    ├── <stem-1>.pdf
                    ├── <stem-1>.pdf.json.zst   # optional (setting, default on)
                    └── <stem-N>.pdf

        When the "kèm .json.zst" setting is on (default), each PDF travels
        with its canonical sidecar (OCR + KIE) so the ZIP can be re-imported
        into Kho lưu trữ without re-running OCR/KIE; the receiving
        PMKhoSohoa importer ignores the extra files.

        After success, offer to import the dossier into Kho."""
        # Flush pending form edits (Độ mật, Ngôn ngữ, …) into doc["metadata"]
        # so write_aggregated_excel's form-override layer picks them up.
        if not self.archive_tab.confirm_unsaved_before_leave():
            return
        try:
            self.archive_tab._step2._save_current_fields()
        except Exception:
            pass
        documents = self.archive_tab.get_documents()
        if not documents:
            QMessageBox.information(self, "Xuất hồ sơ nén",
                                     "Chưa có hồ sơ để xuất. Hãy chạy Bước 2 trước.")
            return
        # Nhiều hồ sơ: MỘT ZIP cho mỗi hồ sơ (mục 8.1) — luồng riêng, giữ
        # đúng identity/metadata của từng hồ sơ.
        if self.archive_tab.session.multi_dossier:
            self._arc_export_external_multi(documents)
            return
        out_dir = QFileDialog.getExistingDirectory(
            self, translations.localize_text("Chọn thư mục để lưu file ZIP")
        )
        if not out_dir:
            return

        try:
            import tempfile
            import zipfile
            from scanindex.core.digitization.runner import write_aggregated_excel

            identity = self.archive_tab.session.identity
            include_canonical = bool(self._saved.get("zip_include_canonical", True))
            from scanindex.core.canonical_io import companion_for_pdf, resolve_companion

            export_docs = []
            skipped = 0
            for doc in documents:
                stt = self._arc_stt_for_doc(doc, len(export_docs) + 1)
                src = self._arc_pick_final_pdf(doc, stt=stt, identity=identity)
                if not src or not os.path.isfile(src):
                    skipped += 1
                    continue
                export_name = self._arc_export_pdf_name(
                    identity, stt, src
                )
                # Canonical sidecar (OCR + KIE) to bundle next to the PDF so
                # the ZIP can re-enter Kho lưu trữ without re-running
                # OCR/KIE. Resolved the same way `_arc_import_to_kho` does:
                # the companion belongs to the Step-2 KIE PDF even when the
                # exported PDF is the signed variant (established pairing).
                canonical_path = ""
                if include_canonical:
                    kie_pdf = doc.get("output_path") or ""
                    json_path = doc.get("json_path") or ""
                    if not json_path and kie_pdf:
                        json_path = str(companion_for_pdf(kie_pdf))
                    if json_path:
                        resolved = resolve_companion(json_path)
                        canonical_path = str(resolved) if resolved is not None else ""
                doc_for_export = dict(doc)
                doc_for_export["export_source_path"] = src
                doc_for_export["export_file_name"] = export_name
                doc_for_export["canonical_path"] = canonical_path
                export_docs.append(doc_for_export)

            if not export_docs:
                QMessageBox.warning(
                    self, "Xuất hồ sơ nén",
                    "Không có PDF hợp lệ để xuất.",
                )
                return

            tmp_xlsx = tempfile.NamedTemporaryFile(
                suffix=".xlsx", delete=False
            )
            tmp_xlsx.close()
            excel_tmp_path = tmp_xlsx.name
            write_aggregated_excel(export_docs, excel_tmp_path, identity=identity)

            # Reference zip layout (verified working on the receiving
            # system): top folder "HSLTCQ/", inner "METADATA/" with the
            # workbook + all PDFs at the same level. The receiving
            # importer matches against these exact path segments.
            zip_name = self._arc_export_zip_name(identity)
            zip_path = os.path.join(out_dir, zip_name)
            if os.path.exists(zip_path):
                base, ext = os.path.splitext(zip_name)
                for i in range(2, 1000):
                    candidate = os.path.join(out_dir, f"{base}_{i}{ext}")
                    if not os.path.exists(candidate):
                        zip_path = candidate
                        break

            copied = 0
            companions = 0
            try:
                with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                    zf.write(excel_tmp_path, "HSLTCQ/METADATA/MetaDuLieu.xlsx")
                    for doc in export_docs:
                        src = doc["export_source_path"]
                        dst_name = doc["export_file_name"]
                        zf.write(src, f"HSLTCQ/METADATA/{dst_name}")
                        copied += 1
                        # `<pdf>.json.zst` sits next to its PDF so re-import
                        # resolves it via `companion_for_pdf`. PMKhoSohoa only
                        # scans *.pdf + the workbook and ignores these.
                        canonical = doc.get("canonical_path") or ""
                        if canonical and os.path.isfile(canonical):
                            zf.write(
                                canonical,
                                f"HSLTCQ/METADATA/{dst_name}.json.zst",
                            )
                            companions += 1
            finally:
                try:
                    os.unlink(excel_tmp_path)
                except Exception:
                    pass

            zip_log = translations.localize_text(
                f"Archive: ZIP exported — {copied} PDF + Excel"
            )
            if include_canonical:
                zip_log += f" + {companions} .json.zst"
            zip_log += f" → {zip_path}"
            if skipped:
                zip_log += " " + translations.localize_text(
                    f"({skipped} skipped without source)"
                )
            self.log(zip_log, LOG_SUCCESS)
        except Exception as e:
            self.log(f"Archive: Export failed: {e}", LOG_ERROR)
            QMessageBox.critical(self, "Lỗi", f"Xuất thất bại: {e}")
            return

        # After successful external export, offer to also load the dossier
        # into the internal Kho — independent action, user can decline.
        ask = QMessageBox(self)
        ask.setWindowTitle("Chuyển vào Kho?")
        ask.setIcon(QMessageBox.Icon.Question)
        ask.setText("Đã xuất hồ sơ nén.")
        ask.setInformativeText("Bạn có muốn chuyển bộ hồ sơ này vào Kho lưu trữ nội bộ không?")
        ask.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        ask.setDefaultButton(QMessageBox.StandardButton.No)
        if ask.exec() == QMessageBox.StandardButton.Yes:
            self._arc_import_to_kho()

    def _arc_export_external_multi(self, documents: list):
        """Xuất ZIP cho luồng NHIỀU HỒ SƠ (mục 8.1): MỘT ZIP mỗi hồ sơ, chỉ
        chứa PDF cuối (bản ký) + canonical sidecar + Excel metadata của đúng
        hồ sơ đó. Tài liệu chưa ký/bản ký hết hiệu lực ⇒ hồ sơ KHÔNG đủ điều
        kiện xuất — báo rõ và chỉ xuất các hồ sơ đủ điều kiện sau xác nhận
        (không âm thầm thay bản OCR như bản đã ký)."""
        out_dir = QFileDialog.getExistingDirectory(
            self, translations.localize_text("Chọn thư mục để lưu file ZIP")
        )
        if not out_dir:
            return
        try:
            import tempfile
            import zipfile
            from scanindex.core.digitization.runner import write_aggregated_excel
            from scanindex.core.canonical_io import (
                companion_for_pdf, resolve_companion,
            )

            include_canonical = bool(
                self._saved.get("zip_include_canonical", True))
            session = self.archive_tab.session

            plans: list = []
            for dossier, docs in self._arc_multi_groups(documents):
                identity = session.identity_for_doc(docs[0])
                entries, unsigned = [], []
                for pos, doc in enumerate(docs, start=1):
                    stt = self._arc_stt_for_doc(doc, pos)
                    kie_pdf = doc.get("output_path") or ""
                    signed = self._arc_signed_pdf_for_doc(
                        doc, stt, identity) if kie_pdf else ""
                    if not signed or not kie_pdf:
                        unsigned.append(
                            os.path.basename(kie_pdf)
                            or str(doc.get("_doc_id") or "?"))
                        continue
                    entry = dict(doc)
                    entry["export_source_path"] = signed
                    entry["export_file_name"] = self._arc_export_pdf_name(
                        identity, stt, signed)
                    canonical_path = ""
                    if include_canonical:
                        json_path = doc.get("json_path") or ""
                        if not json_path and kie_pdf:
                            json_path = str(companion_for_pdf(kie_pdf))
                        if json_path:
                            resolved = resolve_companion(json_path)
                            canonical_path = (
                                str(resolved)
                                if resolved is not None else "")
                    entry["canonical_path"] = canonical_path
                    entries.append(entry)
                plans.append({
                    "dossier": dossier,
                    "label": self._arc_group_label(dossier),
                    "identity": identity,
                    "entries": entries,
                    "unsigned": unsigned,
                })

            qualifying = [p for p in plans if p["entries"]
                          and not p["unsigned"]]
            blocked = [p for p in plans if p not in qualifying]
            if not qualifying:
                QMessageBox.warning(
                    self, "Xuất hồ sơ nén",
                    translations.get_text("arc_multi_export_none_qualify"),
                )
                return
            if blocked:
                detail = "\n".join(
                    f"• {p['label']}: thiếu/hết hiệu lực "
                    f"{len(p['unsigned'])} bản ký" for p in blocked[:15])
                answer = QMessageBox.question(
                    self,
                    translations.get_text("arc_multi_unsigned_title"),
                    translations.get_text("arc_multi_export_blocked_body")
                    .format(detail),
                    QMessageBox.StandardButton.Yes
                    | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.Yes,
                )
                if answer != QMessageBox.StandardButton.Yes:
                    return

            total_pdf = 0
            total_zip = 0
            for plan in qualifying:
                tmp_xlsx = tempfile.NamedTemporaryFile(
                    suffix=".xlsx", delete=False)
                tmp_xlsx.close()
                excel_tmp_path = tmp_xlsx.name
                write_aggregated_excel(
                    plan["entries"], excel_tmp_path,
                    identity=plan["identity"])
                zip_name = self._arc_export_zip_name(plan["identity"])
                zip_path = os.path.join(out_dir, zip_name)
                if os.path.exists(zip_path):
                    # Xung đột đích: hậu tố _2.._999 — KHÔNG ghi đè (mục 8.1).
                    base, ext = os.path.splitext(zip_name)
                    for i in range(2, 1000):
                        candidate = os.path.join(out_dir, f"{base}_{i}{ext}")
                        if not os.path.exists(candidate):
                            zip_path = candidate
                            break
                copied = 0
                try:
                    with zipfile.ZipFile(zip_path, "w",
                                         zipfile.ZIP_DEFLATED) as zf:
                        zf.write(excel_tmp_path,
                                 "HSLTCQ/METADATA/MetaDuLieu.xlsx")
                        for entry in plan["entries"]:
                            zf.write(entry["export_source_path"],
                                     f"HSLTCQ/METADATA/"
                                     f"{entry['export_file_name']}")
                            copied += 1
                            canonical = entry.get("canonical_path") or ""
                            if canonical and os.path.isfile(canonical):
                                zf.write(
                                    canonical,
                                    f"HSLTCQ/METADATA/"
                                    f"{entry['export_file_name']}.json.zst")
                finally:
                    try:
                        os.unlink(excel_tmp_path)
                    except Exception:
                        pass
                total_pdf += copied
                total_zip += 1
                self.log(
                    f"Archive: ZIP exported — {plan['label']}: "
                    f"{copied} PDF + Excel → {zip_path}",
                    LOG_SUCCESS,
                )
            self.log(
                f"Archive: exported {total_zip} ZIP ({total_pdf} PDF) for "
                f"{len(qualifying)}/{len(plans)} dossier(s)",
                LOG_SUCCESS,
            )
        except Exception as e:
            self.log(f"Archive: Export failed: {e}", LOG_ERROR)
            QMessageBox.critical(self, "Lỗi", f"Xuất thất bại: {e}")
            return

        ask = QMessageBox(self)
        ask.setWindowTitle("Chuyển vào Kho?")
        ask.setIcon(QMessageBox.Icon.Question)
        ask.setText(translations.get_text("arc_multi_export_done_text"))
        ask.setInformativeText(
            translations.get_text("arc_multi_export_ask_kho"))
        ask.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        ask.setDefaultButton(QMessageBox.StandardButton.No)
        if ask.exec() == QMessageBox.StandardButton.Yes:
            self._arc_import_to_kho()

    def _arc_import_to_kho(self):
        """Step 3 button "Chuyển vào Kho" — push the current dossier into
        the internal Kho lưu trữ. Standalone: user can call this without
        first exporting externally."""
        if not self.archive_tab.confirm_unsaved_before_leave():
            return
        try:
            self.archive_tab._step2._save_current_fields()
        except Exception:
            pass
        documents = self.archive_tab.get_documents()
        if not documents:
            QMessageBox.information(self, "Chuyển vào Kho",
                                     "Chưa có hồ sơ để chuyển. Hãy chạy Bước 2 trước.")
            return

        session = self.archive_tab.session
        if session.multi_dossier:
            self._arc_import_to_kho_multi(documents)
            return
        identity = getattr(session, "identity", None)
        if identity is None or not identity.is_complete():
            # Nới lỏng 1.1.17: không chặn khi thiếu mã định danh — tự sinh
            # phần thiếu (cùng cơ chế auto_unstructured, ổn định theo seed
            # phiên) và ghi log để truy vết.
            from scanindex.core.digitization.session import IdentityCodes
            identity = (identity or IdentityCodes()).completed_autofill(
                session.session_id)
            self.log(
                "Archive: mã định danh chưa đủ — tự sinh phần thiếu: "
                f"{identity.ma_dinh_danh}-{identity.ma_phong}-"
                f"{identity.muc_luc}-{identity.ho_so}")

        # Pick final PDF + canonical JSON for each doc. We prefer the signed
        # variant (Step 3 output) but fall back to the KIE PDF for files the
        # user chose not to sign.
        docs_to_import = []
        skipped_no_data = 0
        for doc in documents:
            kie_pdf = doc.get("output_path") or ""
            json_path = doc.get("json_path") or ""
            if not json_path and kie_pdf:
                from scanindex.core.canonical_io import companion_for_pdf

                json_path = str(companion_for_pdf(kie_pdf))
            if json_path:
                from scanindex.core.canonical_io import resolve_companion

                resolved_json = resolve_companion(json_path)
                if resolved_json is not None:
                    json_path = str(resolved_json)
            if not (kie_pdf and os.path.exists(kie_pdf)
                    and json_path and os.path.exists(json_path)):
                skipped_no_data += 1
                continue
            stt = self._arc_stt_for_doc(doc, len(docs_to_import) + 1)
            final_pdf = (
                self._arc_pick_final_pdf(doc, stt=stt, identity=identity)
                or kie_pdf
            )
            target_name = self._arc_export_pdf_name(
                identity, stt, final_pdf
            )
            docs_to_import.append({
                "pdf_path": final_pdf,
                "canonical_json_path": json_path,
                "target_file_name": target_name,
                "metadata": dict(doc.get("metadata") or {}),
            })
        if not docs_to_import:
            QMessageBox.warning(self, "Chuyển vào Kho",
                                 "Không có file hợp lệ để chuyển (thiếu PDF hoặc canonical JSON).")
            return

        from scanindex.core.repository.importer import DossierCodes
        codes = DossierCodes(
            ma_dinh_danh=identity.ma_dinh_danh,
            fonds=identity.ma_phong,
            catalog=identity.muc_luc,
            dossier_code=identity.ho_so,
            fonds_name=getattr(identity, "ten_phong", ""),
            catalog_name=getattr(identity, "ten_muc_luc", ""),
            title=identity.title or f"Hồ sơ {identity.ho_so}",
            is_unstructured=identity.is_unstructured,
            retention=identity.thoi_han_bao_quan,
            term=(identity.nhiem_ky or "")[:10],
            storage_unit=identity.ho_so,            # Đơn vị bảo quản số = ho_so
            physical_state=identity.tinh_trang_vat_ly,
            topic=identity.chuyen_de,
            note=identity.chu_thich,
        )

        self._run_kho_import(codes, docs_to_import)

    def _arc_import_to_kho_multi(self, documents: list):
        """Chuyển vào Kho NHIỀU HỒ SƠ (mục 8.2): import từng hồ sơ với khóa
        (ma_dinh_danh, fonds, catalog, dossier_code) của HỒ SƠ ĐÓ. Ưu tiên
        bản ký còn hiệu lực; tài liệu chưa ký / bản ký hết hiệu lực vẫn
        được chuyển bằng bản KIE sau MỘT lần xác nhận — nhất quán với chế
        độ một hồ sơ (_arc_pick_final_pdf), không còn chặn hồ sơ. Tài liệu
        thiếu PDF/canonical JSON thì bỏ qua (báo rõ trong cùng hộp thoại).
        Tài liệu đã nhập trong phiên (`_kho_import_ok`) được bỏ qua khi
        bấm lại sau lỗi — phục hồi thao tác, không phải kiểm trùng."""
        session = self.archive_tab.session
        jobs: list = []
        plans: list = []
        for dossier, docs in self._arc_multi_groups(documents):
            identity = session.identity_for_doc(docs[0])
            label = self._arc_group_label(dossier)
            if identity is None or not identity.is_complete():
                # Nới lỏng 1.1.17: tự sinh mã thiếu thay vì chặn; seed theo
                # TỪNG hồ sơ để hai hồ sơ không dính trùng mã sinh tự động.
                from scanindex.core.digitization.session import IdentityCodes
                seed = (f"{session.session_id}:"
                        f"{getattr(dossier, 'id', '') or label}")
                identity = (identity or IdentityCodes()).completed_autofill(
                    seed)
                self.log(
                    f"Archive: hồ sơ {label} thiếu mã định danh — tự sinh "
                    f"phần thiếu ({identity.ma_dinh_danh}-{identity.ma_phong}"
                    f"-{identity.muc_luc}-{identity.ho_so})")
            entries, unsigned, missing, resume_skipped = [], [], [], 0
            for pos, doc in enumerate(docs, start=1):
                if doc.get("_kho_import_ok"):
                    resume_skipped += 1
                    continue
                kie_pdf = doc.get("output_path") or ""
                if not kie_pdf or not os.path.exists(kie_pdf):
                    missing.append(
                        str(doc.get("_doc_id") or "?"))
                    continue
                json_path = doc.get("json_path") or ""
                if not json_path:
                    from scanindex.core.canonical_io import companion_for_pdf
                    json_path = str(companion_for_pdf(kie_pdf))
                if json_path:
                    from scanindex.core.canonical_io import resolve_companion
                    resolved = resolve_companion(json_path)
                    if resolved is not None:
                        json_path = str(resolved)
                if not json_path or not os.path.exists(json_path):
                    missing.append(os.path.basename(kie_pdf))
                    continue
                stt = self._arc_stt_for_doc(doc, pos)
                # Ưu tiên bản ký còn hiệu lực; không có (chưa ký hoặc bản ký
                # hết hiệu lực do nguồn đổi sau ký) → dùng bản KIE như chế độ
                # một hồ sơ. Không âm thầm: hộp thoại xác nhận bên dưới liệt
                # kê mọi hồ sơ có bản chưa ký.
                signed = self._arc_signed_pdf_for_doc(doc, stt, identity)
                final_pdf = signed or kie_pdf
                if not signed:
                    unsigned.append(os.path.basename(kie_pdf))
                entries.append({
                    "pdf_path": final_pdf,
                    "canonical_json_path": json_path,
                    "target_file_name": self._arc_export_pdf_name(
                        identity, stt, final_pdf),
                    "metadata": dict(doc.get("metadata") or {}),
                    "_doc_id": str(doc.get("_doc_id") or ""),
                })
            plans.append({
                "label": label,
                "dossier": dossier,
                "identity": identity,
                "entries": entries,
                "unsigned": unsigned,
                "missing": missing,
                "resume_skipped": resume_skipped,
            })

        qualifying = [p for p in plans if p["entries"]]
        if not qualifying:
            QMessageBox.warning(
                self, "Chuyển vào Kho",
                translations.get_text("arc_multi_kho_none_qualify"),
            )
            return
        # Bản chưa ký: KHÔNG chặn, KHÔNG hỏi (nới lỏng 1.1.17 — nhất quán
        # với chế độ một hồ sơ, bản KIE thay bản ký); chỉ ghi log để truy
        # vết sau này.
        for p in plans:
            if p["unsigned"]:
                self.log(
                    f"Archive: {p['label']}: {len(p['unsigned'])} bản chưa "
                    f"ký số — chuyển vào Kho bằng bản chưa ký")
        # Tài liệu thiếu PDF/canonical JSON thì không thể chuyển — vẫn hỏi
        # vì đó là mất dữ liệu so với Bước 2, không phải vấn đề chữ ký.
        missing_plans = [p for p in plans if p["missing"]]
        if missing_plans:
            detail = "\n".join(
                f"• {p['label']}: {len(p['missing'])} bản thiếu "
                f"PDF/canonical JSON" for p in missing_plans[:15])
            answer = QMessageBox.question(
                self,
                translations.get_text("arc_multi_kho_missing_title"),
                translations.get_text("arc_multi_kho_missing_body")
                .format(detail),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return

        from scanindex.core.repository.importer import DossierCodes
        for plan in qualifying:
            identity = plan["identity"]
            codes = DossierCodes(
                ma_dinh_danh=identity.ma_dinh_danh,
                fonds=identity.ma_phong,
                catalog=identity.muc_luc,
                dossier_code=identity.ho_so,
                fonds_name=getattr(identity, "ten_phong", ""),
                catalog_name=getattr(identity, "ten_muc_luc", ""),
                title=identity.title or f"Hồ sơ {identity.ho_so}",
                is_unstructured=identity.is_unstructured,
                retention=identity.thoi_han_bao_quan,
                term=(identity.nhiem_ky or "")[:10],
                storage_unit=identity.ho_so,        # Đơn vị bảo quản số = ho_so
                physical_state=identity.tinh_trang_vat_ly,
                topic=identity.chuyen_de,
                note=identity.chu_thich,
            )
            jobs.append((codes, plan["entries"], plan["label"]))

        resume_note = sum(p["resume_skipped"] for p in qualifying)
        self._run_kho_import_multi(jobs, resume_skipped=resume_note)

    def _run_kho_import_multi(self, jobs: list,
                              *, resume_skipped: int = 0):
        """Back-end nhập Kho nhiều hồ sơ: một store/index, tuần tự từng hồ
        sơ; đánh dấu tài liệu đã nhập theo `_doc_id` ngay khi xong để bấm
        lại sau lỗi không nhập trữ lại phần đã xong (mục 8.2)."""
        repo_screen = self.repository_screen
        archive_path = getattr(repo_screen, "_archive_path", None)
        if getattr(repo_screen, "_store", None) is None or archive_path is None:
            QMessageBox.warning(
                self, "Kho lưu trữ",
                "Kho lưu trữ chưa được mở (vị trí kho không còn hợp lệ).\n"
                "Hãy mở màn hình Kho lưu trữ, chọn lại vị trí kho, rồi thử lại.",
            )
            return

        total_docs = sum(len(entries) for _c, entries, _l in jobs)
        progress = QProgressDialog(
            "Đang chuyển vào Kho lưu trữ…", "Hủy",
            0, max(1, total_docs), self,
        )
        progress.setWindowTitle("Chuyển vào Kho")
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.setValue(0)
        progress.show()

        def on_doc_done(entry: dict) -> None:
            """Chạy trên thread worker: đánh dấu tài liệu đã vào Kho."""
            doc_id = str((entry or {}).get("_doc_id") or "")
            if not doc_id:
                return
            for d in (getattr(self, "_arc_documents", None) or []):
                if str(d.get("_doc_id") or "") == doc_id:
                    d["_kho_import_ok"] = True
                    break

        worker = _KhoImportMultiWorker(archive_path, jobs,
                                       on_doc_done=on_doc_done)

        try:
            self.repository_screen.release_index_for_writer()
        except Exception as e:
            self.log(
                f"Archive: could not release Repository index: {e}",
                LOG_ERROR,
            )

        def _reopen_kho():
            try:
                self.repository_screen.reopen_index_after_writer()
            except Exception as e:
                self.log(
                    f"Archive: could not reopen Repository index: {e}",
                    LOG_ERROR,
                )

        def on_progress(p, dossier_idx, dossier_total):
            done = p.imported + p.skipped + p.failed
            label = jobs[dossier_idx][2] if 0 <= dossier_idx < len(jobs) else ""
            progress.setLabelText(
                f"[{dossier_idx + 1}/{dossier_total}] {label} — "
                f"{p.current_file or ''}  ({done}/{p.total})"
            )
            base = sum(len(j[1]) for j in jobs[:dossier_idx])
            progress.setValue(min(max(1, total_docs), base + done))

        def on_finished_ok(results: list):
            progress.close()
            _reopen_kho()
            ok_jobs = [r for r in results if r.get("ok")]
            failed_jobs = [r for r in results if not r.get("ok")]
            imported = sum(r["prog"].imported for r in ok_jobs)
            duplicates = sum(r["prog"].duplicates for r in ok_jobs)
            failed_docs = sum(r["prog"].failed for r in ok_jobs)
            skip_duplicates_hint = bool(
                self._saved.get("skip_duplicate_docs", True))
            dup_kept = duplicates if not skip_duplicates_hint else 0
            msg = translations.format_import_summary(
                dossiers=len(ok_jobs),
                imported=imported,
                duplicates=duplicates,
                failed=failed_docs,
                duplicate_skipped=duplicates - dup_kept,
                duplicate_kept=dup_kept,
            )
            if resume_skipped:
                msg += "\n" + translations.get_text(
                    "arc_multi_kho_resume_note").format(n=resume_skipped)
            if failed_jobs:
                detail = "\n".join(
                    f"• {r['label']}: {r['error'][:200]}"
                    for r in failed_jobs[:10])
                msg += "\n\n" + translations.get_text(
                    "arc_multi_kho_failed_dossiers") + "\n" + detail
            QMessageBox.information(self, "Chuyển vào Kho hoàn tất", msg)
            self.log(
                f"Archive: imported into Repository — {imported} doc(s) "
                f"across {len(ok_jobs)}/{len(jobs)} dossier(s)",
                LOG_SUCCESS if not failed_jobs else LOG_ERROR,
            )
            all_ok = (not failed_jobs
                      and all(r["prog"].failed == 0 for r in ok_jobs))
            if all_ok and imported > 0:
                ask = QMessageBox.question(
                    self, "Xóa file tạm?",
                    translations.get_text("arc_multi_kho_cleanup_ask"),
                )
                if ask == QMessageBox.StandardButton.Yes:
                    try:
                        self.archive_tab.reset_workflow()
                    except Exception as e:
                        self.log(
                            f"Archive: cleanup after Repository import failed: {e}",
                            LOG_ERROR,
                        )

        def on_failed(error_msg):
            progress.close()
            _reopen_kho()
            self.log(
                f"Archive: import to Repository failed: {error_msg}",
                LOG_ERROR,
            )
            QMessageBox.critical(
                self, "Lỗi",
                f"Chuyển vào Kho thất bại:\n{error_msg}",
            )

        def on_thread_finished():
            if getattr(self, "_arc_kho_worker", None) is worker:
                self._arc_kho_worker = None
            worker.deleteLater()

        worker.progress.connect(on_progress)
        worker.finished_ok.connect(on_finished_ok)
        worker.failed.connect(on_failed)
        worker.finished.connect(on_thread_finished)
        progress.canceled.connect(worker.cancel)
        # Hold a reference so Python doesn't GC the QThread mid-run.
        self._arc_kho_worker = worker
        worker.start()

    def _run_kho_import(self, codes, docs_to_import: list[dict],
                        *, offer_temp_cleanup: bool = True,
                        progress_title: str = "Chuyển vào Kho"):
        """Shared back-end for pushing a prepared dossier into Kho lưu trữ:
        progress dialog + `_KhoImportWorker` + the Tantivy index hand-off.
        Callers hand over fully-resolved entries (`pdf_path` +
        `canonical_json_path`), so this serves both Step 3's "Chuyển vào Kho"
        and the ZIP re-import paths (pre-extracted PDFs + bundled `.json.zst`
        companions — no OCR/KIE re-run)."""
        # Use the Kho screen's *validated* location: at startup it may have
        # prompted the user after the configured path disappeared, so a fresh
        # settings read could still point at a stale folder that would then
        # be silently recreated empty by the worker's ArchiveStore.
        repo_screen = self.repository_screen
        archive_path = getattr(repo_screen, "_archive_path", None)
        if getattr(repo_screen, "_store", None) is None or archive_path is None:
            QMessageBox.warning(
                self, "Kho lưu trữ",
                "Kho lưu trữ chưa được mở (vị trí kho không còn hợp lệ).\n"
                "Hãy mở màn hình Kho lưu trữ, chọn lại vị trí kho, rồi thử lại.",
            )
            return

        progress = QProgressDialog(
            "Đang chuyển vào Kho lưu trữ…", "Hủy",
            0, len(docs_to_import), self,
        )
        progress.setWindowTitle(progress_title)
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.setValue(0)
        progress.show()

        worker = _KhoImportWorker(archive_path, codes, docs_to_import)

        # The Kho screen opens its own HybridIndex (Tantivy) at
        # app startup for fast browse/search. On Windows, Tantivy's
        # writer can't create the new .pos / .term files while another
        # Index instance has them mmap-mapped — we get ACCESS_DENIED.
        # Release Kho's handles for the duration of the import; reopen
        # on completion so the user sees the freshly-imported dossier.
        try:
            self.repository_screen.release_index_for_writer()
        except Exception as e:
            self.log(
                f"Archive: could not release Repository index: {e}",
                LOG_ERROR,
            )

        def on_progress(p):
            done = p.imported + p.skipped + p.failed
            progress.setLabelText(
                f"{p.current_file or ''}  ({done}/{p.total})"
            )
            progress.setValue(done)

        def on_cancelled():
            worker.cancel()

        def _reopen_kho():
            try:
                self.repository_screen.reopen_index_after_writer()
            except Exception as e:
                self.log(
                    f"Archive: could not reopen Repository index: {e}",
                    LOG_ERROR,
                )

        def on_finished_ok(result):
            progress.close()
            _reopen_kho()
            # Snapshot for the summary: with dedup ON duplicates were
            # skipped; with OFF they were kept (inside `imported`).
            skip_duplicates_hint = bool(
                self._saved.get("skip_duplicate_docs", True)
            )
            dup_kept = result.duplicates if not skip_duplicates_hint else 0
            dup_skipped = result.duplicates - dup_kept
            msg = translations.format_import_summary(
                dossiers=1,
                imported=result.imported,
                duplicates=result.duplicates,
                failed=result.failed,
                duplicate_skipped=dup_skipped,
                duplicate_kept=dup_kept,
            )
            QMessageBox.information(self, "Chuyển vào Kho hoàn tất", msg)
            import_log = translations.localize_text(
                f"Archive: imported into Repository — {result.imported}/{result.total}"
            )
            if result.duplicates:
                import_log += translations.localize_text(
                    f", {result.duplicates} duplicates"
                )
            self.log(import_log, LOG_SUCCESS)
            if (offer_temp_cleanup
                    and result.failed == 0 and result.imported > 0):
                ask = QMessageBox.question(
                    self, "Xóa file tạm?",
                    "Hồ sơ đã được chuyển vào Kho an toàn.\n"
                    "Bạn có muốn xóa thư mục tạm của hồ sơ này không?",
                )
                if ask == QMessageBox.StandardButton.Yes:
                    try:
                        self.archive_tab.reset_workflow()
                    except Exception as e:
                        self.log(
                            f"Archive: cleanup after Repository import failed: {e}",
                            LOG_ERROR,
                        )

        def on_failed(error_msg):
            progress.close()
            _reopen_kho()
            self.log(
                f"Archive: import to Repository failed: {error_msg}",
                LOG_ERROR,
            )
            QMessageBox.critical(
                self, "Lỗi",
                f"Chuyển vào Kho thất bại:\n{error_msg}",
            )

        def on_thread_finished():
            if getattr(self, "_arc_kho_worker", None) is worker:
                self._arc_kho_worker = None
            worker.deleteLater()

        worker.progress.connect(on_progress)
        worker.finished_ok.connect(on_finished_ok)
        worker.failed.connect(on_failed)
        worker.finished.connect(on_thread_finished)
        progress.canceled.connect(on_cancelled)
        # Hold a reference so Python doesn't GC the QThread mid-run.
        self._arc_kho_worker = worker
        worker.start()

    def _on_zip_dropped(self, zip_path: str):
        """Reopen an exported archive ZIP (`<dossier>.zip`). When the ZIP
        bundles `.json.zst` sidecars (the "kèm .json.zst" export setting),
        first offer to push the dossier straight into Kho lưu trữ — no
        OCR/KIE re-run. Otherwise (or if declined) reopen it into Step 2 so
        the operator can fix metadata and re-export: the ZIP's
        MetaDuLieu.xlsx is parsed back into identity + per-doc `metadata`;
        the PDFs are extracted into the session temp dir so the viewer and
        Step 3 export both work unchanged. The ZIP format itself is not
        modified."""
        from scanindex.core.digitization.zip_roundtrip import (
            parse_export_zip, ZipRoundtripError,
        )

        # If Step 2 already has documents, replacing them loses unsaved work —
        # confirm first. Also cancel any in-flight pipeline so its file events
        # can't clobber the freshly-loaded rows.
        if self.archive_tab.get_documents():
            if not self.archive_tab.confirm_unsaved_before_leave():
                return
            ask = QMessageBox(self)
            ask.setWindowTitle(get_text("arc_workflow_reset_title"))
            ask.setIcon(QMessageBox.Icon.Question)
            ask.setText(get_text("arc_step2_zip_replace_confirm"))
            ask.setStandardButtons(
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel
            )
            ask.setDefaultButton(QMessageBox.StandardButton.Cancel)
            if ask.exec() != QMessageBox.StandardButton.Yes:
                return
            prev = getattr(self, "_archive_runner", None)
            if prev is not None:
                try:
                    prev.cancel()
                except Exception:
                    pass
                self._archive_runner = None
            self._arc_documents = []
            self._arc_completed_count = 0
            self.is_processing = False
            try:
                self.archive_tab.reset_workflow()
            except Exception as e:
                self.log(f"Archive: reset before ZIP load failed: {e}", LOG_ERROR)

        session = self.archive_tab.session
        try:
            identity, documents, input_dir = parse_export_zip(
                zip_path, session.temp_dir()
            )
        except ZipRoundtripError as e:
            QMessageBox.warning(
                self, get_text("arc_workflow_reset_title"),
                get_text("arc_step2_zip_invalid") + f"\n\n{e}",
            )
            self.log(f"Archive: ZIP load rejected — {e}", LOG_ERROR)
            return
        except Exception as e:
            QMessageBox.critical(
                self, get_text("arc_workflow_reset_title"),
                get_text("arc_step2_zip_failed", str(e)),
            )
            self.log(f"Archive: ZIP load failed — {e}", LOG_ERROR)
            return

        # Fast path: the ZIP carries canonical sidecars → offer a direct Kho
        # import that skips OCR/KIE entirely. Everything `import_dossier`
        # needs is already on the extracted docs (pdf_path + json_path +
        # metadata), so no second extraction is required.
        with_companion = [d for d in documents if d.get("json_path")]
        if (with_companion and identity is not None
                and identity.is_complete()):
            ask = QMessageBox(self)
            ask.setWindowTitle("Nhập vào Kho lưu trữ?")
            ask.setIcon(QMessageBox.Icon.Question)
            ask.setText(
                "ZIP này có sẵn dữ liệu OCR/KIE ({n} văn bản).".format(
                    n=len(with_companion)
                )
            )
            ask.setInformativeText(
                "Nhập thẳng vào Kho lưu trữ (không chạy lại OCR/KIE)?\n\n"
                "Chọn “No” nếu muốn mở vào Bước 2 để chỉnh sửa thông tin."
            )
            ask.setStandardButtons(
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            )
            ask.setDefaultButton(QMessageBox.StandardButton.Yes)
            if ask.exec() == QMessageBox.StandardButton.Yes:
                self._import_zip_documents_to_kho(identity, documents)
                return

        session.identity = identity

        # Step 2 is the editing surface: switch to folder mode so the file
        # list + viewer are visible. The input folder is the `_zip_input/`
        # dir the ZIP was extracted into — NOT the folder the ZIP came from.
        # That way the "Xử lý" button re-runs OCR + KIE on the extracted
        # PDFs (recovering bbox overlays the ZIP didn't carry) and writes
        # fresh overlays into `_step2_kie/`, exactly like folder mode.
        try:
            self.archive_tab._step2.set_source_mode("folder")
        except Exception:
            pass
        try:
            self.archive_tab._step2.set_input_folder(input_dir)
        except Exception:
            pass
        # ZIP reopen là đơn hồ sơ — dọn state đa hồ sơ cũ (nếu còn).
        try:
            self.archive_tab.session.clear_dossiers()
        except Exception:
            pass
        self.archive_tab._step2.set_documents(
            documents, default_status="Corrected"
        )
        self._arc_documents = documents
        self.is_processing = False

        # Jump to Step 2 so the operator lands on the editor.
        try:
            self.archive_tab.goto_step(1)
        except Exception:
            pass

        self.log(
            f"Archive: ZIP reopened — {len(documents)} doc(s) from "
            f"{os.path.basename(zip_path)} (input: {input_dir})",
            LOG_SUCCESS,
        )
        QMessageBox.information(
            self, get_text("arc_workflow_reset_title"),
            get_text("arc_step2_zip_loaded").format(n=len(documents)),
        )

    def _import_zip_documents_to_kho(self, identity, documents: list[dict]):
        """Direct ZIP → Kho import (no OCR/KIE re-run) for docs already
        extracted + parsed by `parse_export_zip`. Docs carrying a canonical
        `.json.zst` companion use it as-is; docs without one (legacy ZIPs)
        import with an empty `canonical_json_path` — the importer
        synthesizes a companion from the PDF text layer (docs with no PDF
        at all are still reported and skipped). Reuses the Step 3 worker
        flow via `_run_kho_import`."""
        from scanindex.core.repository.importer import DossierCodes

        docs_to_import = []
        skipped_no_data = 0
        text_layer_docs = 0
        for doc in documents:
            pdf_path = doc.get("pdf_path") or doc.get("output_path") or ""
            json_path = doc.get("json_path") or ""
            if not (pdf_path and os.path.exists(pdf_path)):
                skipped_no_data += 1
                continue
            if not (json_path and os.path.exists(json_path)):
                # Legacy ZIP doc: no sidecar. The importer synthesizes a
                # canonical companion from the PDF's text layer.
                json_path = ""
                text_layer_docs += 1
            docs_to_import.append({
                "pdf_path": pdf_path,
                "canonical_json_path": json_path,
                # Export PDFs are already `<identity>-NNN.pdf` — keep the
                # name so Kho entries match the workbook's "Tên tệp".
                "target_file_name": os.path.basename(pdf_path),
                "metadata": dict(doc.get("metadata") or {}),
            })

        if not docs_to_import:
            QMessageBox.warning(
                self, "Nhập vào Kho lưu trữ",
                "Không có văn bản hợp lệ để nhập (thiếu PDF).",
            )
            return
        if skipped_no_data:
            self.log(
                f"Archive: ZIP→Repository import — {skipped_no_data} doc(s) skipped "
                "without a source PDF",
                LOG_INFO,
            )
        if text_layer_docs:
            self.log(
                f"Archive: ZIP→Repository import — {text_layer_docs} doc(s) without "
                ".json.zst will import from the PDF text layer",
                LOG_INFO,
            )

        codes = DossierCodes(
            ma_dinh_danh=identity.ma_dinh_danh,
            fonds=identity.ma_phong,
            catalog=identity.muc_luc,
            dossier_code=identity.ho_so,
            fonds_name=getattr(identity, "ten_phong", ""),
            catalog_name=getattr(identity, "ten_muc_luc", ""),
            title=identity.title or f"Hồ sơ {identity.ho_so}",
            is_unstructured=bool(getattr(identity, "is_unstructured", False)),
            retention=identity.thoi_han_bao_quan,
            term=(identity.nhiem_ky or "")[:10],
            storage_unit=identity.ho_so,            # Đơn vị bảo quản số = ho_so
            physical_state=identity.tinh_trang_vat_ly,
            topic=identity.chuyen_de,
            note=identity.chu_thich,
        )
        self.log(
            f"Archive: ZIP→Repository import started — {len(docs_to_import)} doc(s)",
            LOG_INFO,
        )
        # The ZIP extraction lives in the session temp dir; after a
        # successful import offer to reset the workflow, which cleans it.
        self._run_kho_import(
            codes, docs_to_import,
            offer_temp_cleanup=True,
            progress_title="Nhập ZIP vào Kho",
        )

    # ================================================================
    # PROCESSING CONTROL
    # ================================================================

    def set_processing_state(self, is_running):
        self.is_processing = is_running
        self.dnd_tab.set_processing_state(is_running)
        self.archive_tab.set_processing_state(is_running)
        # Note: with QStackedWidget there are no tabs to disable. The Back
        # button on each ScreenContainer already handles cancel-confirm when
        # `is_processing` is True (see ScreenContainer._on_back_clicked).

    def stop_ocr(self):
        if self.is_processing:
            self.log("Stopping requested... waiting for current processes to finish.", LOG_ERROR)
            if self.pipeline:
                self.pipeline.stop()
            runner = getattr(self, "_archive_runner", None)
            if runner is not None:
                try:
                    runner.cancel()
                except Exception:
                    pass
            self.stop_event.set()

    @Slot()
    def _on_processing_finished(self):
        self.set_processing_state(False)

    def start_dnd_process(self):
        if not self.dnd_files:
            return
        if self._queue_dnd_start_until_models_ready():
            return
        self.start_thread()

    def start_thread(self):
        if self.pipeline:
            self.pipeline.stop()

        vals = self.settings_tab.get_values()
        try:
            cfg_wait_page = float(vals["wait_page"])
        except ValueError:
            cfg_wait_page = 1.0
        try:
            cfg_wait_int = float(vals["compare_int"])
        except ValueError:
            cfg_wait_int = 1.0
        try:
            max_w = max(1, int(vals["concurrency"]))
        except ValueError:
            max_w = 4

        config = {
            "wait_page": cfg_wait_page,
            "wait_int": cfg_wait_int,
            "max_workers": max_w,
            "do_correct": bool(self._saved.get("correct", False)),
            "do_metadata": False,
            "do_export": True,
            "force_rerun": False,
        }

        pipeline_items = []
        for i, f in enumerate(self.dnd_files):
            target_path = f.get("output_path")
            if target_path and not str(target_path).lower().endswith(".pdf"):
                target_path = None
            if not is_supported_document_path(f.get("path", "")):
                continue
            pipeline_items.append({
                "index": i, "dnd_item": f,
                "target_path": target_path, "list_type": "dnd",
            })

        if not pipeline_items:
            return

        self.stop_event.clear()
        self.set_processing_state(True)
        # P1-04: tạo pipeline TRƯỚC khi log thuộc tính của nó — lần chạy đầu
        # `self.pipeline` là None; khởi tạo thất bại phải trả trạng thái UI.
        try:
            self.pipeline = ProcessingPipeline(self, pipeline_items, config)
        except Exception as exc:
            self.set_processing_state(False)
            self.log(f"Không khởi tạo được pipeline: {exc}", "err")
            return
        self.log(
            f"Starting Pipeline (PDF→Word file threads: {self.pipeline.parallel_files}, "
            f"OCR pool workers: {max_w})"
        )
        self.pipeline.start()

    # ================================================================
    # RE-RUN SINGLE FILE
    # ================================================================

    def re_run_file(self, idx):
        if idx < 0 or idx >= len(self.dnd_files):
            return
        item = self.dnd_files[idx]

        # Cleanup old derivative files
        out_path = item.get("output_path")
        try:
            src_base, _ = os.path.splitext(item.get("path", ""))
            if out_path:
                cleanup_paths = {
                    out_path,
                    out_path + ".json",
                    out_path + ".json.zst",
                }
                base, ext = os.path.splitext(out_path)
                cleanup_paths.add(base + "_final.docx")
                if str(out_path).lower().endswith("_ocr.pdf"):
                    cleanup_paths.add(_docx_output_for_ocr_pdf(out_path))
            else:
                cleanup_paths = set()
            if src_base:
                cleanup_paths.update({
                    src_base + "_ocr.pdf",
                    src_base + "_ocr.pdf.json",
                    src_base + "_ocr.pdf.json.zst",
                    src_base + "_final.docx",
                })
            for p in cleanup_paths:
                if p and os.path.exists(p):
                    os.remove(p)
        except Exception:
            pass

        self.dnd_files[idx]["status"] = "Pending"
        if out_path and not os.path.exists(out_path):
            self.dnd_files[idx]["output_path"] = None
        self.dnd_files[idx]["corrected_text"] = ""
        self.dnd_files[idx]["original_text"] = ""
        self.refresh_file_list()

        self.stop_event.clear()
        t = threading.Thread(target=self._run_single_file, args=(idx,), daemon=True)
        t.start()

    def _run_single_file(self, idx):
        """Dedicated worker for re-running a single file through the pipeline."""
        if idx < 0 or idx >= len(self.dnd_files):
            return
        f = self.dnd_files[idx]
        do_correct = bool(self._saved.get("correct", False))
        do_export = True

        vals = self.settings_tab.get_values()
        try:
            cfg_wait_page = float(vals["wait_page"])
        except ValueError:
            cfg_wait_page = 1.0
        try:
            cfg_wait_int = float(vals["compare_int"])
        except ValueError:
            cfg_wait_int = 1.0

        self.log(f"Re-running {os.path.basename(f['path'])}...")

        fpath = f["path"]
        fname = os.path.basename(fpath)

        self.update_item_status("dnd", idx, "OCR Processing")

        # Calc output
        if f.get("target_ocr_path"):
            final_out = f["target_ocr_path"]
        else:
            final_out = ocr_pdf_output_path(fpath)
        os.makedirs(os.path.dirname(final_out), exist_ok=True)

        # OCR
        if os.path.exists(final_out):
            self.log(f"  > Output exists ({os.path.basename(final_out)}). Skipping OCR.")
            res, msg, dt = True, None, 0
            self.update_item_status("dnd", idx, "OCR Done", final_out)
        else:
            num_pages = _source_page_count(fpath)

            if self.ocr_executor is None:
                self.ocr_executor = concurrent.futures.ThreadPoolExecutor(
                    max_workers=self.max_parallel_ocr_files)

            def _ocr_work():
                return _run_source_to_ocr_pdf(
                    input_path=fpath,
                    output_path=final_out,
                    num_pages=num_pages,
                    parallel_files=self.max_parallel_ocr_files,
                    update_callback=self.log_callback,
                    debug_mode=self.settings_tab.chk_verbose.isChecked(),
                    wait_per_page=cfg_wait_page,
                    comparison_interval=cfg_wait_int,
                )

            future = self.ocr_executor.submit(_ocr_work)
            t0 = time.time()
            res, msg = future.result()
            dt = time.time() - t0

        current_status = "Failed"
        current_out = None

        if res:
            if dt > 0:
                self.log(f"  > OCR completed in {dt:.2f}s")
            ui_status = "OCR Done" if not do_correct else "OCR Processing"
            self.update_item_status("dnd", idx, ui_status, final_out)
            current_status = "OCR Done"
            current_out = final_out
        else:
            self.log(f"  > OCR Failed: {msg}", LOG_ERROR)
            self.update_item_status("dnd", idx, "Failed")
            return

        if not do_correct and not do_export:
            self.update_item_status("dnd", idx, "Done")
            return

        # Correction
        if current_status == "OCR Done" and do_correct:
            self.update_item_status("dnd", idx, "Correcting...")
            try:
                raw = ""
                r = pypdf.PdfReader(current_out)
                for p in r.pages:
                    raw += p.extract_text(extraction_mode="layout") + "\n\n"
                self.dnd_files[idx]["original_text"] = raw

                # Skip correction nếu file là digital — text native đã chính xác,
                # correction model train cho OCR errors có thể thay đổi sai.
                from scanindex.core.pdf.text_extractor import is_digital_ocr_output
                if is_digital_ocr_output(current_out):
                    self.log("  > Skip correction: digital PDF (text native)")
                    corrected_text = raw
                    dt = 0.0
                else:
                    with self.correction_lock:
                        t0 = time.time()
                        corrected_text = correction_engine.correct_text(raw)
                        dt = time.time() - t0

                self.log(f"  > Correction completed in {dt:.2f}s")

                pdf_utils.create_corrected_pdf(
                    current_out, current_out, raw, corrected_text,
                    log_callback=self.gui_log_callback)

                self.update_item_status("dnd", idx, "Corrected",
                                        current_out, corrected_text=corrected_text)
                current_status = "Corrected"
            except Exception as e:
                self.log(f"  > Correction failed: {e}", LOG_ERROR)
                self.update_item_status("dnd", idx, "OCR Done")

        if current_status == "Corrected" and not do_export:
            self.update_item_status("dnd", idx, "Done")
            return

        # Export
        if do_export and current_status in ("Corrected", "OCR Done"):
            src_pdf = current_out

            if src_pdf and os.path.exists(src_pdf):
                self.update_item_status("dnd", idx, "Exporting...")
                try:
                    final_docx = _docx_output_for_ocr_pdf(src_pdf)

                    if self.export_executor is None:
                        from scanindex.core.tables.export_worker import init_export_worker
                        self.export_executor = concurrent.futures.ProcessPoolExecutor(
                            max_workers=self.max_export_workers,
                            initializer=init_export_worker)

                    from scanindex.core.tables.export_worker import run_export_task
                    doc_metadata = f.get("metadata")
                    future = self.export_executor.submit(
                        run_export_task, os.path.abspath(src_pdf), os.path.abspath(final_docx),
                        metadata=doc_metadata)
                    res = future.result()

                    if res["success"]:
                        self.log(f"  > Export completed: {os.path.basename(final_docx)}")
                        _cleanup_ocr_intermediate(src_pdf, fpath, self.log)
                        self.update_item_status("dnd", idx, "Done", final_docx)
                    else:
                        self.log(f"  > Export Failed: {res['msg']}", LOG_ERROR)
                        self.update_item_status("dnd", idx, "Done (Export Failed)")
                except Exception as e:
                    self.log(f"  > Export Failed: {e}", LOG_ERROR)
                    self.update_item_status("dnd", idx, "Done (Export Failed)")

        if current_status == "OCR Done" and not do_correct and not do_export:
            self.update_item_status("dnd", idx, "Done")

    # ================================================================
    # ANIMATION
    # ================================================================

    def _animate_status(self):
        self.spinner_idx = (self.spinner_idx + 1) % len(self.spinner_chars)
        char = self.spinner_chars[self.spinner_idx]
        animated = ["Processing", "OCR Processing", "Correcting", "Exporting", "Correcting..."]

        for i, item in enumerate(self.dnd_files):
            w = self.dnd_tab.file_list.get_widget(i)
            if w:
                status = item["status"]
                base = status.replace(" \u25d0", "").strip()
                if any(s in base for s in animated):
                    display = translations.get_text(STATUS_KEY_MAP.get(base, base))
                    w.set_spinner_text(f"{display} {char}")
        if getattr(self, "_background_model_loading", None):
            self._refresh_background_model_status()

    # ================================================================
    # CLOSE
    # ================================================================

    def closeEvent(self, event):
        if getattr(self, "_native_shutdown_complete", False):
            event.accept()
            return
        event.ignore()
        if getattr(self, "_native_shutdown_pending", False):
            return
        self._native_shutdown_pending = True
        self.save_settings()
        self.stop_ocr()
        if self.export_executor:
            self.export_executor.shutdown(wait=False)
        if self.ocr_executor:
            self.ocr_executor.shutdown(wait=False)
        try:
            self.archive_tab.cleanup()
        except Exception:
            pass
        # Tools under "Công cụ" (e.g. Ký số hàng loạt) hold their own config
        # state (stamp image, OCR option). Persist it on exit so the user's
        # selections survive a restart.
        try:
            self.support_tools_screen.cleanup()
        except Exception:
            pass
        # D1: dừng NATIVE worker (W/K/P) HỮU HẠN — shutdown hợp tác grace
        # ngắn rồi hard-stop tree qua Windows Job Object; KHÔNG join vô hạn
        # trên Qt thread (chờ tối đa deadline rồi accept close, job bảo đảm
        # tree chết sau khi cửa sổ tắt). Acceptance mức cần test: phản hồi
        # ≤1 s, grace 3 s, tổng ≤10 s.
        try:
            import threading as _threading

            from scanindex.core.runtime.shutdown import shutdown_all

            result = {}
            def stop_runtime():
                try:
                    result["ok"] = shutdown_all()
                except Exception:
                    result["ok"] = False
            _t = _threading.Thread(target=stop_runtime, name="runtime-shutdown", daemon=True)
            _t.start()
            self._native_shutdown_timer = QTimer(self)
            def poll_shutdown():
                if _t.is_alive():
                    return
                self._native_shutdown_timer.stop()
                self._native_shutdown_pending = False
                if result.get("ok") is True:
                    from scanindex.infra.windows_job import close_app_job
                    close_app_job()
                    self._native_shutdown_complete = True
                    self.close()
                else:
                    import logging
                    logging.getLogger(__name__).error("Không xác nhận được toàn bộ worker đã dừng")
                    QMessageBox.warning(self, "Chưa thể đóng an toàn",
                                        "Không xác nhận được toàn bộ worker đã dừng. "
                                        "Cửa sổ được giữ lại; hãy kiểm tra log.")
            self._native_shutdown_timer.timeout.connect(poll_shutdown)
            self._native_shutdown_timer.start(50)
        except Exception:
            import logging
            self._native_shutdown_pending = False
            logging.getLogger(__name__).exception("runtime shutdown_all lỗi")


# ====================================================================
# PROCESSING PIPELINE
# ====================================================================

class ProcessingPipeline:
    """Per-file streaming pipeline: each file runs OCR → Correction → Metadata →
    Export independently. A file's downstream stages (correct/metadata/export)
    start as soon as THAT file's OCR finishes — they do not wait for other
    files' OCR. This lets a small file produce its .docx while a large file is
    still being OCR'd in the shared page-level OCR pool.

    Concurrency model (no deadlock possible — no circular waits):
      - ocr_executor (ThreadPool, shared on app): submits one task per file;
        each task feeds pages into the single shared multiprocessing page pool
        (see core/ocr/direct_engine._get_pool). Pages of different files are
        OCR'd interleaved automatically.
      - downstream_executor (ThreadPool, per-pipeline, 2 workers): runs the
        correct→metadata→export sequence for one file. 2 workers let one file
        export while another file waits on the correction lock.
      - Correction is serialized by app.correction_lock; Export is serialized
        by app.export_executor (ProcessPool, max_workers=1). Both are safe to
        call concurrently from multiple downstream workers.
    """

    def __init__(self, app: MainWindow, files: list, config: dict):
        self.app = app
        self.files = files
        self.config = config
        # TÁCH điều phối file khỏi số worker OCR (mục 12.2.3): số file là
        # chính sách nội bộ — mỗi file tự cấp trang tới admission budget,
        # pool 48 không cần 48 file-thread tiền xử lý trong process chính.
        self.parallel_files = _pdf2word_file_threads()
        self.stop_event = threading.Event()
        # Track downstream futures so _run can wait for the whole run.
        self._down_futures: list = []
        # Guard list mutation: callbacks (from OCR threads) append here while
        # _run's main thread iterates/waits. A lock keeps it consistent.
        self._down_lock = threading.Lock()

        if self.app.ocr_executor is None:
            total_workers = self.parallel_files * SCREEN_AI_WORKERS_PER_FILE
            self.app.log(f"Initializing OCR file pool ({self.parallel_files} parallel files, ~{total_workers} OCR workers)")
            self.app.ocr_executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=self.parallel_files)
        self.executor = self.app.ocr_executor

        # Dedicated pool for correct→metadata→export. Lives for the run.
        self.downstream_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="dnd-downstream")

    def start(self):
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()

    def _run(self):
        self.app.log(f"Pipeline: streaming {len(self.files)} file(s), "
                     f"{self.parallel_files} parallel OCR")

        all_ocr = []
        for item in self.files:
            if self.stop_event.is_set():
                break
            f = item["dnd_item"]
            need_ocr = (f["status"] not in ("Done", "Corrected", "OCR Done")
                        or self.config["force_rerun"])
            if need_ocr:
                self.app.update_item_status(item["list_type"], item["index"],
                                            "OCR Processing")
                fut = self.executor.submit(self._ocr_and_dispatch, f, item)
                all_ocr.append(fut)
                fut.add_done_callback(self._make_ocr_done_cb(item))
            else:
                # Already OCR'd (e.g. Done/Corrected/OCR Done) — go straight
                # to downstream stages.
                item["skipped_ocr"] = True
                self._submit_downstream(item)

        # Wait for every file to finish its OCR (the page pool handles page
        # interleaving; here we just need every file task to have returned).
        concurrent.futures.wait(all_ocr)
        # Wait for all downstream (correct/metadata/export) work to finish so
        # we only emit processing_finished once the whole batch is truly done.
        with self._down_lock:
            down_snapshot = list(self._down_futures)
        if down_snapshot:
            concurrent.futures.wait(down_snapshot)

        # All downstream work is done — release the pool promptly. (shutdown
        # with wait=False is safe: at this point every submitted task has
        # already completed, so there is nothing left to cancel.)
        self.downstream_executor.shutdown(wait=False)

        self.app.log("All files finished.", LOG_SUCCESS)
        self.app.signals.processing_finished.emit()

    def _ocr_and_dispatch(self, f: dict, item: dict):
        """OCR một file rồi nộp downstream NGAY TRONG task — TRƯỚC khi future
        resolve.

        Trước đây việc nộp downstream nằm trong done-callback: `wait(all_ocr)`
        chỉ bảo đảm future RESOLVED, không bảo đảm callback chạy xong — main
        thread có thể `shutdown()` downstream_executor trước khi callback kịp
        submit → "cannot schedule new futures after shutdown", file bị đánh
        dấu Failed dù OCR thành công và correct→metadata→export KHÔNG chạy.
        Nộp trong task bảo đảm: wait(all_ocr) trả về ⇒ mọi submit đã xong."""
        res, msg, out_path = self._ocr_single(f, item)
        if res and not self.stop_event.is_set():
            f["output_path"] = out_path
            # QUAN TRỌNG: set trạng thái TRƯỚC khi nộp downstream —
            # _process_downstream chặn theo f["status"] == "OCR Done" để chạy
            # correction/metadata/export. Callback (chạy SAU downstream bắt
            # đầu) chỉ là cập nhật UI, không còn là người set trạng thái.
            f["status"] = "OCR Done"
            item["ocr_success"] = True
            self._submit_downstream(item)
        return res, msg, out_path

    def _submit_downstream(self, item: dict):
        """Queue one file's correct→metadata→export on the downstream pool."""
        if self.stop_event.is_set():
            return
        try:
            fut = self.downstream_executor.submit(self._process_downstream, item)
        except RuntimeError as exc:
            # Phòng thủ hi hữu (executor đã đóng vì lý do khác): chạy inline
            # thay vì mất bước correct→metadata→export của file.
            self.app.log(f"Downstream pool đã đóng — chạy inline: {exc}")
            self._process_downstream(item)
            return
        with self._down_lock:
            self._down_futures.append(fut)

    def _make_ocr_done_cb(self, item: dict):
        """Build a per-file done-callback for the OCR future.

        Returns a closure that captures `item` correctly (avoiding the classic
        loop-closure bug). Wrapped in try/except so a failure in one file's
        post-OCR handling cannot crash the executor's callback machinery or
        silently swallow the error.
        """
        def _cb(fut):
            try:
                res, msg, out_path = fut.result()
                f = item["dnd_item"]
                if res:
                    # Nộp downstream đã chạy TRONG task (_ocr_and_dispatch) —
                    # callback chỉ cập nhật trạng thái UI (an toàn sau shutdown).
                    f["output_path"] = out_path
                    f["status"] = "OCR Done"
                    item["ocr_success"] = True
                    self.app.update_item_status(item["list_type"], item["index"],
                                                "OCR Done", out_path)
                else:
                    self.app.log(f"OCR Fail: {msg}", LOG_ERROR)
                    f["status"] = "Failed"
                    item["ocr_success"] = False
                    self.app.update_item_status(item["list_type"], item["index"],
                                                "Failed")
            except Exception as e:
                # Never let an exception escape a done-callback — the executor
                # would only log it opaquely. Surface it explicitly instead.
                self.app.log(f"OCR post-processing error: {e}", LOG_ERROR)
                try:
                    item["dnd_item"]["status"] = "Failed"
                    item["ocr_success"] = False
                    self.app.update_item_status(item["list_type"], item["index"],
                                                "Failed")
                except Exception:
                    pass
        return _cb

    def _process_downstream(self, item: dict):
        """Run Correction → Metadata → Export for ONE file (sequential)."""
        if self.stop_event.is_set():
            return
        f = item["dnd_item"]

        # Phase 2: Correction. Runs only when this file OCR'd just now
        # (skipped_ocr files that were already Corrected are left as-is).
        if self.config["do_correct"] and f["status"] == "OCR Done":
            self._correct_single(item)
        if self.stop_event.is_set():
            return

        # Phase 2.5: Metadata extraction (fast, best-effort).
        f = item["dnd_item"]
        if self.config.get("do_metadata", True) and f["status"] in ("Corrected", "OCR Done"):
            self._extract_metadata_single(item)
        if self.stop_event.is_set():
            return

        # Phase 3: Export to .docx. Corrected files always export; OCR-Done
        # files export only when correction was skipped.
        f = item["dnd_item"]
        if self.config["do_export"]:
            pdf_to_export = None
            if f["status"] == "Corrected":
                pdf_to_export = f.get("output_path")
            elif f["status"] == "OCR Done" and not self.config["do_correct"]:
                pdf_to_export = f.get("output_path")
            if pdf_to_export and os.path.exists(pdf_to_export):
                item["pdf_to_export"] = pdf_to_export
                self._export_single(item)

    def _ocr_single(self, f, item):
        file_path = f["path"]
        if item.get("target_path"):
            final_out = item["target_path"]
        elif f.get("target_ocr_path"):
            final_out = f["target_ocr_path"]
        else:
            final_out = ocr_pdf_output_path(file_path)

        os.makedirs(os.path.dirname(final_out), exist_ok=True)

        if os.path.exists(final_out) and not self.config["force_rerun"]:
            self.app.log(f"Output exists {os.path.basename(final_out)}. Skipping OCR.")
            return True, "Exists", final_out

        num_pages = _source_page_count(file_path)

        def _log_cb(msg, level=LOG_INFO):
            verbose = self.app.settings_tab.chk_verbose.isChecked()
            if verbose:
                self.app.log(f"[{os.path.basename(file_path)}] {msg}", level)

        t0 = time.time()
        res, msg = _run_source_to_ocr_pdf(
            input_path=file_path,
            output_path=final_out,
            num_pages=num_pages,
            parallel_files=self.parallel_files,
            update_callback=self.app.log_callback,
            debug_mode=self.app.settings_tab.chk_verbose.isChecked(),
            wait_per_page=self.config["wait_page"],
            comparison_interval=self.config["wait_int"],
            ocr_log_callback=_log_cb,
        )
        dt = time.time() - t0

        if res:
            self.app.log(f"OCR Success: {final_out} ({dt:.1f}s)", LOG_SUCCESS)
            return True, None, final_out
        else:
            return False, msg, None

    def _correct_single(self, item):
        idx = item["index"]
        f = item["dnd_item"]
        fname = os.path.basename(f["path"])
        pdf_path = f.get("output_path")
        if not pdf_path or not os.path.exists(pdf_path):
            return

        self.app.update_item_status(item["list_type"], idx, "Correcting...")

        try:
            raw = f.get("original_text", "")
            if not raw:
                # Wait for file to settle
                def get_size(p):
                    try:
                        return os.path.getsize(p)
                    except Exception:
                        return -1

                last_size = get_size(pdf_path)
                for _ in range(5):
                    time.sleep(0.2)
                    curr = get_size(pdf_path)
                    if curr > 0 and curr == last_size:
                        break
                    last_size = curr

                for attempt in range(3):
                    try:
                        raw = ""
                        with open(pdf_path, "rb") as f_in:
                            r = pypdf.PdfReader(f_in)
                            for p in r.pages:
                                raw += p.extract_text(extraction_mode="layout") + "\n\n"
                        if len(raw) > 10:
                            break
                    except Exception:
                        time.sleep(0.5)

                self.app.update_file_cache(idx, "original_text", raw, item.get("list_type", "dnd"))

            # Skip correction nếu file là digital — text native đã chính xác.
            from scanindex.core.pdf.text_extractor import is_digital_ocr_output
            if is_digital_ocr_output(pdf_path):
                self.app.log(f"Skip correction: digital PDF ({pdf_path})", LOG_INFO)
                corrected = raw
                dt = 0.0
            else:
                with self.app.correction_lock:
                    t0 = time.time()
                    corrected = correction_engine.correct_text(raw)
                    dt = time.time() - t0

            # Save
            out2 = pdf_path

            pdf_utils.create_corrected_pdf(
                pdf_path, out2, raw, corrected,
                log_callback=self.app.gui_log_callback)

            self.app.log(f"Correction Success: {out2} ({dt:.1f}s)", LOG_SUCCESS)

            # Cleanup pre file
            pre_file = f.pop("_pre_file", None)
            if pre_file and os.path.exists(pre_file):
                try:
                    os.remove(pre_file)
                except Exception:
                    pass

            f["status"] = "Corrected"
            f["output_path"] = out2
            f["corrected_text"] = corrected
            self.app.update_item_status(
                item["list_type"], idx, "Corrected", out2, corrected_text=corrected)

        except Exception as e:
            self.app.log(f"Correction Error: {e}", LOG_ERROR)
            self.app.update_item_status(item["list_type"], idx, "OCR Done")

    def _extract_metadata_single(self, item):
        """Phase 2.5: Extract document metadata from OCR JSON companion."""
        f = item["dnd_item"]
        output_path = f.get("output_path", "")
        if not output_path:
            return

        # Find canonical .json.zst companion for the OCR PDF.
        from scanindex.core.canonical_io import resolve_companion
        json_path = resolve_companion(output_path)
        if json_path is None:
            return
        json_path = str(json_path)

        try:
            from scanindex.core.digitization import metadata_extractor as document_metadata_extractor
            metadata = document_metadata_extractor.extract_metadata(
                json_path, log_callback=self.app.log
            )
            f["metadata"] = metadata
            # Trigger UI refresh so "M" button appears
            idx = item["index"]
            self.app.update_item_status(
                item["list_type"], idx, f["status"], output_path)
        except Exception as e:
            self.app.log(f"Metadata extraction error: {e}", LOG_ERROR)

    def _export_single(self, item):
        idx = item["index"]
        pdf_in = item.get("pdf_to_export")
        if not pdf_in or not os.path.exists(pdf_in):
            return

        self.app.update_item_status(item["list_type"], idx, "Exporting...")

        try:
            docx_out = _docx_output_for_ocr_pdf(pdf_in)

            if self.app.export_executor is None:
                from scanindex.core.tables.export_worker import init_export_worker
                self.app.export_executor = concurrent.futures.ProcessPoolExecutor(
                    max_workers=self.app.max_export_workers,
                    initializer=init_export_worker)

            from scanindex.core.tables.export_worker import run_export_task
            t0 = time.time()
            doc_metadata = item["dnd_item"].get("metadata")
            future = self.app.export_executor.submit(
                run_export_task, os.path.abspath(pdf_in), os.path.abspath(docx_out),
                metadata=doc_metadata)
            res = future.result()
            dt = time.time() - t0

            if res["success"]:
                self.app.log(f"Export Success: {docx_out} ({dt:.1f}s)", LOG_SUCCESS)
                item["dnd_item"]["status"] = "Done"
                item["dnd_item"]["output_path"] = docx_out
                _cleanup_ocr_intermediate(
                    pdf_in,
                    item["dnd_item"].get("path"),
                    self.app.log,
                )
                self.app.update_item_status(item["list_type"], idx, "Done", docx_out)
            else:
                self.app.log(f"Export Failed: {res['msg']}", LOG_ERROR)
                self.app.update_item_status(item["list_type"], idx, "Done (Export Failed)")

            # Log export details
            verbose = self.app.settings_tab.chk_verbose.isChecked()
            log_content = res.get("logs", "")
            if verbose and log_content:
                for line in log_content.splitlines():
                    if line.strip():
                        self.app.log(f"  [Exp] {line}", LOG_DEBUG)
        except Exception as e:
            self.app.log(f"Export Exception: {e}", LOG_ERROR)
