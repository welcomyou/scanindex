"""Các luồng đi qua "xóa chậm": dọn phiên Số hóa, xóa file mật, và vòng
settings (tab Cài đặt → MainWindow → [General] trong ini → lớp xóa).

Test mặc định của repo TẮT xóa chậm (conftest); các test ở đây BẬT nó qua biến
môi trường vì mục đích chính là kiểm hành vi theo nhịp.
"""
from __future__ import annotations

import configparser
import os
import stat
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from scanindex.infra import slow_delete as sd  # noqa: E402
from scanindex.infra import rate_limit as rl  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_bucket(monkeypatch):
    """Mỗi test khởi đầu với bucket đầy; cuối test xả hết hàng đợi janitor."""
    with sd._cond:
        sd._tokens = 0.0
        sd._refilled_at = None
    yield
    sd.wait_drained(15)


def _on(monkeypatch, rate: str = "1000") -> None:
    monkeypatch.setenv(sd.ENV_ENABLED, "1")
    monkeypatch.setenv(sd.ENV_RATE, rate)


def _isolated(tmp_path: Path, monkeypatch) -> None:
    """temp của app + thư mục làm việc đều trong tmp_path, không đụng repo."""
    monkeypatch.setenv("SCANINDEX_BASE_DIR", str(tmp_path / "app"))
    monkeypatch.chdir(tmp_path)


def _make_files(directory: Path, count: int, suffix: str = ".json.zst") -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        (directory / f"page_{i:06d}{suffix}").write_bytes(b"x" * 16)


# ── phiên Số hóa lưu trữ (session.py) ─────────────────────────────────

def test_stale_dirs_are_retired_then_deleted_in_background(tmp_path, monkeypatch):
    """Dọn sau crash: thư mục biến mất ngay, janitor xóa file ở nền theo nhịp."""
    from scanindex.core.digitization import session

    _on(monkeypatch, rate="50")
    _isolated(tmp_path, monkeypatch)
    stale = tmp_path / "temp" / "archive_20260101_000000_ab12"
    _make_files(stale / "_ocr_page_cache", 40)
    unrelated = tmp_path / "temp" / "bench_giu_lai"
    unrelated.mkdir()

    assert session.cleanup_stale_temp_dirs() == 1

    assert not stale.exists()
    assert unrelated.exists()
    trash = tmp_path / "app" / "temp" / sd.TRASH_DIRNAME
    entries = list(trash.iterdir()) if trash.exists() else []
    # 40 file: 20 lượt đầu miễn phí, 20 còn lại chia 50/giây → ngay sau lời gọi
    # janitor còn đang xóa, tức KHÔNG phải 40 file biến mất trong một nhịp.
    assert len(entries) == 1
    assert any(entries[0].iterdir())

    assert sd.wait_drained(15)
    assert not trash.exists()


def test_clear_ocr_cache_retires_whole_cache_dir(tmp_path, monkeypatch):
    from scanindex.core.digitization import session

    _on(monkeypatch)
    _isolated(tmp_path, monkeypatch)
    sess = session.ArchiveSession()
    for i in range(30):
        sess.cache_page(i, {"page": i})
    cache_dir = Path(sess.temp_dir()) / "_ocr_page_cache"
    assert len(list(cache_dir.iterdir())) == 30

    sess.clear_ocr_cache()

    assert sess.cached_page_count() == 0
    assert not cache_dir.exists()
    # Phiên vẫn dùng lại được ngay: trang mới → thư mục được tạo lại.
    sess.cache_page(99, {"page": 99})
    assert sess.get_cached_page(99) == {"page": 99}
    sess.cleanup_temp()


def test_cleanup_temp_spares_files_written_to_recreated_dir(tmp_path, monkeypatch):
    """Reset quy trình giữ nguyên session_id → cùng đường dẫn được tạo lại;
    janitor chỉ xóa những file có NGAY lúc dọn, không xóa file mới."""
    from scanindex.core.digitization import session

    _on(monkeypatch)
    _isolated(tmp_path, monkeypatch)
    sess = session.ArchiveSession()
    root = Path(sess.temp_dir())
    _make_files(root / "_step1_split", 6, suffix=".pdf")
    fh = open(root / "_step1_split" / "page_000000.pdf", "rb")  # còn handle mở
    try:
        sess.cleanup_temp()
        assert sess._temp_root is None

        again = Path(sess.temp_dir())
        assert again == root
        (again / "moi.pdf").write_bytes(b"new")
        assert sd.wait_drained(15)

        assert (again / "moi.pdf").exists()
        assert not (again / "_step1_split" / "page_000001.pdf").exists()
    finally:
        fh.close()


# ── xóa file mật (secret_file_scan_screen) ───────────────────────────

@pytest.fixture(scope="module")
def qapp():
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


def _secret_screen(tmp_path, monkeypatch, confirm: bool = True):
    pytest.importorskip("PySide6")
    import scanindex.ui.screens.secret_file_scan_screen as ui
    from scanindex.core import secret_scan_progress as ssp

    monkeypatch.setattr(
        ssp, "progress_dir", lambda: str(tmp_path / "scan_progress")
    )
    monkeypatch.setattr(
        ui.SecretFileScanScreen, "_confirm_paths", lambda *a, **k: confirm
    )
    error_calls: list[list[str]] = []
    monkeypatch.setattr(
        ui.SecretFileScanScreen, "_show_path_errors",
        lambda self, intro, errors: error_calls.append(list(errors)),
    )
    screen = ui.SecretFileScanScreen()
    return ui, screen, error_calls


def _add(ui, screen, path: str) -> None:
    screen._add_result(
        ui.SecretScanMatch(
            source_path=path,
            relative_path=os.path.basename(path),
            keyword="Mật",
            page_number=1,
            mode="fast",
            ocr_pdf_path="",
            note="trang đầu",
        )
    )


def test_delete_many_files_shows_progress_and_waits_for_paced_worker(
    qapp, tmp_path, monkeypatch
):
    pytest.importorskip("PySide6")
    _on(monkeypatch, rate="20")
    _isolated(tmp_path, monkeypatch)
    ui, screen, error_calls = _secret_screen(tmp_path, monkeypatch)

    shown: list = []

    class _SpyProgress(ui.QProgressDialog):
        def show(self) -> None:
            shown.append(self)
            super().show()

    monkeypatch.setattr(ui, "QProgressDialog", _SpyProgress)
    paths = []
    for i in range(30):
        p = tmp_path / f"a{i}.pdf"
        p.write_bytes(b"x" * 8)
        paths.append(str(p))
        _add(ui, screen, str(p))
    assert screen.table.rowCount() == 30

    screen._delete_files(paths)

    # 30 file: 20 lượt miễn phí + 10 lượt chờ 1/20 giây → phải hiện hộp thoại chờ.
    assert len(shown) == 1
    assert not shown[0].isVisible()
    assert not any(os.path.exists(p) for p in paths)
    assert screen.table.rowCount() == 0
    assert error_calls == []


def test_delete_keeps_row_of_locked_file_under_pacing(qapp, tmp_path, monkeypatch):
    pytest.importorskip("PySide6")
    _on(monkeypatch)
    _isolated(tmp_path, monkeypatch)
    ui, screen, error_calls = _secret_screen(tmp_path, monkeypatch)
    paths = []
    for i in range(24):
        p = tmp_path / f"a{i}.pdf"
        p.write_bytes(b"x" * 8)
        paths.append(str(p))
        _add(ui, screen, str(p))
    fh = open(paths[7], "rb")  # file đang bị chương trình khác giữ
    try:
        screen._delete_files(paths)
    finally:
        fh.close()

    assert os.path.exists(paths[7]), "file đang khóa phải còn nguyên"
    assert [m.source_path for m in screen._current_matches()] == [paths[7]]
    assert len(error_calls) == 1 and len(error_calls[0]) == 1
    assert not any(os.path.exists(p) for i, p in enumerate(paths) if i != 7)


def test_preview_delete_still_advances_to_next_row_when_paced(
    qapp, tmp_path, monkeypatch
):
    """`_preview_delete_clicked` dựa vào việc `_delete_files` trả về SAU khi
    xóa xong để nhảy sang dòng kế — hợp đồng đó phải giữ dù xóa ở thread nền."""
    pytest.importorskip("PySide6")
    _on(monkeypatch, rate="20")
    _isolated(tmp_path, monkeypatch)
    ui, screen, _errors = _secret_screen(tmp_path, monkeypatch)
    pa = tmp_path / "a.pdf"
    pb = tmp_path / "b.pdf"
    pa.write_bytes(b"x" * 8)
    pb.write_bytes(b"x" * 8)
    _add(ui, screen, str(pa))
    _add(ui, screen, str(pb))

    screen._show_preview(0)
    screen._preview_delete_clicked()

    assert not pa.exists()
    assert screen.table.rowCount() == 1
    assert screen._row_path(0) == str(pb)
    assert screen._preview_current.source_path == str(pb)


# ── vòng settings ─────────────────────────────────────────────────────

def test_settings_tab_rate_limit_roundtrip(qapp):
    pytest.importorskip("PySide6")
    from scanindex.ui.tabs.settings_tab import SettingsTab

    tab = SettingsTab(current_language="vi")
    vals = tab.get_values()
    assert vals["rate_limit"] is False  # một công tắc, mặc định tắt
    assert vals["scan_stat_rate"] == str(rl.DEFAULT_SCAN_STAT_RATE)
    assert vals["history_bump_rate"] == str(rl.DEFAULT_HISTORY_BUMP_RATE)
    assert vals["delete_rate"] == str(sd.DEFAULT_RATE)
    assert not tab.entry_scan_stat_rate.isEnabled()
    assert not tab.entry_history_bump_rate.isEnabled()
    assert not tab.entry_slow_delete_rate.isEnabled()
    # Nhãn phải mờ CÙNG ô nhập (không phải chỉ entry).
    assert not tab.lbl_scan_stat_rate.isEnabled()
    assert not tab.lbl_history_bump_rate.isEnabled()
    assert not tab.lbl_slow_delete_rate.isEnabled()

    base = dict(wait_page="1", compare_int="1", concurrency="4",
                export_workers="1", model="", verbose=True)
    tab.set_values(**base, rate_limit=True, scan_stat_rate="abc",
                   delete_rate="junk")
    vals = tab.get_values()
    assert vals["rate_limit"] is True
    assert vals["scan_stat_rate"] == str(rl.DEFAULT_SCAN_STAT_RATE)  # nhập bậy → mặc định
    assert vals["delete_rate"] == str(sd.DEFAULT_RATE)
    assert tab.entry_scan_stat_rate.isEnabled()
    assert tab.entry_history_bump_rate.isEnabled()
    assert tab.entry_slow_delete_rate.isEnabled()
    assert tab.lbl_scan_stat_rate.isEnabled()
    assert tab.lbl_history_bump_rate.isEnabled()
    assert tab.lbl_slow_delete_rate.isEnabled()

    tab.set_values(**base, rate_limit=True, delete_rate="5000")
    assert tab.get_values()["delete_rate"] == str(sd.MAX_RATE)

    # Nút khôi phục: tắt công tắc + trả mọi ô về mặc định.
    tab._reset_rate_limit_defaults()
    vals = tab.get_values()
    assert vals["rate_limit"] is False
    assert vals["scan_stat_rate"] == str(rl.DEFAULT_SCAN_STAT_RATE)
    assert vals["history_bump_rate"] == str(rl.DEFAULT_HISTORY_BUMP_RATE)
    assert vals["delete_rate"] == str(sd.DEFAULT_RATE)
    assert not tab.entry_slow_delete_rate.isEnabled()


def _tab_stub():
    class _Tab:
        def __init__(self) -> None:
            self.vals: dict = {}

        def get_values(self) -> dict:
            return dict(self.vals)

    class _LogPanel:
        def set_verbose(self, *_args) -> None:
            pass

    return _Tab(), _LogPanel()


def _fake_window(ini: Path, monkeypatch):
    """Đối tượng giả tối thiểu để gọi thẳng MainWindow.load/save_settings."""
    from scanindex.infra import data_versioning
    from scanindex.ui import main_window as mw

    # SimpleNamespace không phải QWidget — tắt hộp thoại xác nhận lưu để
    # save_settings chạy trọn vẹn (trước đây test này fail tại đây).
    monkeypatch.setattr(
        mw.QMessageBox, "information", lambda *a, **k: None
    )
    monkeypatch.setattr(
        data_versioning, "get_active_settings_path", lambda: str(ini)
    )
    tab, log_panel = _tab_stub()
    fake = types.SimpleNamespace(
        config=configparser.ConfigParser(),
        current_language="vi",
        settings_tab=tab,
        log_panel=log_panel,
        log=lambda *_a, **_k: None,
        _saved={},
        max_parallel_ocr_files=4,
        max_export_workers=1,
    )
    for name in ("load_settings", "save_settings", "_apply_rate_limit_settings"):
        setattr(fake, name, types.MethodType(getattr(mw.MainWindow, name), fake))
    # staticmethod → nhận nguyên hàm, không bọc self.
    fake._normalize_kie_mode_setting = mw.MainWindow._normalize_kie_mode_setting
    fake.load_settings()
    return fake


@pytest.fixture
def _ini_env(tmp_path, monkeypatch):
    from scanindex.infra import rate_limit as rl
    monkeypatch.delenv(sd.ENV_ENABLED, raising=False)
    monkeypatch.delenv(sd.ENV_RATE, raising=False)
    monkeypatch.setattr(sd, "_configured", None)
    monkeypatch.delenv(rl.ENV_ENABLED, raising=False)
    monkeypatch.setattr(rl, "_configured", None)
    monkeypatch.setattr(rl, "_resolved", None)
    return tmp_path / "settings.ini"


def test_main_window_legacy_slow_delete_ignored(tmp_path, monkeypatch, _ini_env):
    """File settings bản cũ (chưa có [RateLimit], còn key [General]
    SlowDelete=True): key legacy bị BỎ QUA — công tắc mặc định TẮT cho mọi
    người (full tốc); ai bị block thì tự vào bật."""
    from scanindex.infra import translations

    translations.set_lang("vi")
    _ini_env.write_text(
        "[General]\nLanguage = vi\nSlowDelete = True\nSlowDeleteRate = 7\n",
        encoding="utf-8",
    )
    fake = _fake_window(_ini_env, monkeypatch)
    assert fake._saved["rate_limit"] is False
    assert fake._saved["delete_rate"] == str(sd.DEFAULT_RATE)
    assert sd.settings() == (False, sd.DEFAULT_RATE)  # legacy không bật nhịp

    # Lưu lần đầu: cấu hình chuyển hẳn sang [RateLimit], key cũ không được ghi.
    fake.settings_tab.vals = {
        "wait_page": "1", "compare_int": "1", "concurrency": "4",
        "secret_file_workers": "2", "model": "", "verbose": True,
        "correct": False, "show_log_panel": False, "theme": "dark",
        "kie_mode": "layoutlmv3", "doc_types": [], "catalogs": {},
        "rate_limit": False, "scan_stat_rate": "2000",
        "history_bump_rate": "1000", "delete_rate": "20",
    }
    fake.save_settings()
    parser = configparser.ConfigParser()
    parser.read(str(_ini_env), encoding="utf-8")
    assert parser["RateLimit"]["Enabled"] == "False"
    assert not parser.has_option("General", "SlowDelete")


def test_main_window_saves_and_loads_rate_limit(tmp_path, monkeypatch, _ini_env):
    """Roundtrip mục [RateLimit]: mặc định tắt, lưu/load giữ nguyên giá trị."""
    from scanindex.infra import translations

    translations.set_lang("vi")
    fake = _fake_window(_ini_env, monkeypatch)
    assert fake._saved["rate_limit"] is False  # mặc định tắt — chạy full tốc
    assert rl.settings() == (False, rl.DEFAULT_SCAN_STAT_RATE,
                             rl.DEFAULT_HISTORY_BUMP_RATE)

    fake.settings_tab.vals = {
        "wait_page": "1", "compare_int": "1", "concurrency": "4",
        "secret_file_workers": "2", "model": "", "verbose": True,
        "correct": False, "show_log_panel": False, "theme": "dark",
        "kie_mode": "layoutlmv3", "doc_types": [], "catalogs": {},
        "rate_limit": True, "scan_stat_rate": "1500",
        "history_bump_rate": "800", "delete_rate": "30",
    }
    fake.save_settings()

    parser = configparser.ConfigParser()
    parser.read(str(_ini_env), encoding="utf-8")
    assert parser["RateLimit"]["Enabled"] == "True"
    assert parser["RateLimit"]["ScanStatRate"] == "1500"
    assert parser["RateLimit"]["HistoryBumpRate"] == "800"
    assert parser["RateLimit"]["DeleteRate"] == "30"
    assert rl.settings() == (True, 1500, 800)
    assert sd.settings() == (True, 30)  # một công tắc áp xuống cả xóa file

    # Rate gõ sai/á trần → ép về biên trước khi ghi.
    fake.settings_tab.vals.update(
        scan_stat_rate="junk", history_bump_rate="999999", delete_rate="0"
    )
    fake.save_settings()
    parser.read(str(_ini_env), encoding="utf-8")
    assert parser["RateLimit"]["ScanStatRate"] == str(rl.DEFAULT_SCAN_STAT_RATE)
    assert parser["RateLimit"]["HistoryBumpRate"] == str(rl.MAX_RATE)
    assert parser["RateLimit"]["DeleteRate"] == str(sd.MIN_RATE)

    # Lần khởi động sau đọc lại đúng giá trị đã lưu.
    again = _fake_window(_ini_env, monkeypatch)
    assert again._saved["rate_limit"] is True
    assert again._saved["scan_stat_rate"] == str(rl.DEFAULT_SCAN_STAT_RATE)
    assert again._saved["history_bump_rate"] == str(rl.MAX_RATE)
    assert again._saved["delete_rate"] == str(sd.MIN_RATE)
    assert rl.settings() == (True, rl.DEFAULT_SCAN_STAT_RATE, rl.MAX_RATE)
