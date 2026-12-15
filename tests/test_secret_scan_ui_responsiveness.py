"""Offscreen UI regressions using synthetic files only; no OCR/models."""
from __future__ import annotations

import os
import sys
import subprocess
import threading
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")
from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QSplitter

from scanindex.infra import translations
from scanindex.ui import theme
from scanindex.ui.screens import secret_file_scan_screen as ui


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def screen(qapp, tmp_path, monkeypatch):
    # Construction clears the preview cache: keep all state in tmp_path.
    monkeypatch.setattr(ui, "get_base_dir", lambda: str(tmp_path))
    monkeypatch.setattr(ui.ssp, "progress_dir", lambda: str(tmp_path / "progress"))
    previous_lang = translations.current_locale.lang
    translations.current_locale.set_language("vi")
    widget = ui.SecretFileScanScreen()
    widget._pool_warm_started = True
    widget.resize(1280, 800)
    yield widget
    widget._feedback_timer.stop()
    widget.close()
    widget.deleteLater()
    qapp.processEvents()
    translations.current_locale.set_language(previous_lang)


def _match(tmp_path, name="a.pdf", page=1):
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_bytes(b"synthetic document")
    return ui.SecretScanMatch(
        source_path=str(path),
        relative_path=name,
        keyword="Mật",
        page_number=page,
        mode="Trang đầu",
        ocr_pdf_path="",
        note="PDF gốc; trang đầu",
    )


def _send_from_worker(screen, qapp, *matches):
    def emit():
        for match in matches:
            screen._result_found.emit(match)

    worker = threading.Thread(target=emit)
    worker.start()
    worker.join(timeout=5)
    assert not worker.is_alive()
    qapp.processEvents()


def _assert_counts(screen):
    matches = screen._current_matches()
    files = len({ui._norm(m.source_path) for m in matches if m.source_path})
    rows = screen.table.rowCount()
    visible = sum(not screen.table.isRowHidden(r) for r in range(rows))
    assert len(screen._result_file_keys) == files
    assert screen._visible_result_rows == visible
    assert f"Tổng: {files} văn bản mật" in screen.lbl_total.text()
    if visible != rows:
        assert f"hiện {visible}/{rows}" in screen.lbl_total.text()


def test_scroll_does_not_retranslate_existing_cells(
    screen, qapp, tmp_path, monkeypatch
):
    for i in range(300):
        screen._add_result(_match(tmp_path, page=i + 1), quiet=True)
    screen._refresh_totals()
    existing_filter = getattr(qapp, "_scanindex_i18n_filter", None)
    translations.install_event_filter(qapp)
    try:
        screen.show()
        qapp.processEvents()
        reads = []
        original_item = screen.table.item

        def item(row, col):
            reads.append((row, col))
            return original_item(row, col)

        monkeypatch.setattr(screen.table, "item", item)
        for pos in (10, 40, 5):
            screen.table.verticalScrollBar().setValue(pos)
            screen.table.viewport().repaint()
        # Qt paints visible cells itself. Python must not walk the model.
        assert reads == []
        assert screen.table.rowCount() == 300

        # Explicit language changes must still translate existing items.
        translations.current_locale.set_language("en")
        translations.retranslate_widget_tree(screen)
        assert screen.table.item(0, 7).text() == translations.localize_text("Trang đầu")
        assert screen.table.item(0, 7).text() != "Trang đầu"
        assert screen.table.item(0, 2).text() == "a.pdf"
        screen._add_result(_match(tmp_path, "b.pdf"))
        assert screen.table.item(300, 7).text() == screen.table.item(0, 7).text()
        translations.current_locale.set_language("vi")
        translations.retranslate_widget_tree(screen)
        assert screen.table.item(0, 7).text() == "Trang đầu"
    finally:
        if existing_filter is None:
            qapp.removeEventFilter(qapp._scanindex_i18n_filter)
            del qapp._scanindex_i18n_filter


def test_insert_does_not_read_old_rows_or_change_selection(
    screen, qapp, tmp_path, monkeypatch
):
    for i in range(300):
        screen._add_result(_match(tmp_path, page=i + 1), quiet=True)
    screen._refresh_totals()
    screen.show()
    qapp.processEvents()
    screen.table.setCurrentCell(40, 2)
    screen.table.verticalScrollBar().setValue(30)
    screen._on_select_all_toggled(True)
    previous_scroll = screen.table.verticalScrollBar().value()
    original_item = screen.table.item
    reads = []

    def item(row, col):
        reads.append(row)
        return original_item(row, col)

    monkeypatch.setattr(screen.table, "item", item)
    screen._busy = True
    screen._add_result(_match(tmp_path, "b.pdf"))
    assert all(row >= 300 for row in reads)
    assert screen.table.currentRow() == 40
    assert screen.table.verticalScrollBar().value() == previous_scroll
    assert ui._norm(str(tmp_path / "a.pdf")) in screen._checked_paths
    assert screen.btn_batch_delete.isEnabled()
    assert screen.table.horizontalHeader().check_state() == Qt.CheckState.PartiallyChecked
    _assert_counts(screen)


def test_counts_filter_replace_and_reset(screen, tmp_path):
    a = _match(tmp_path, "keep/a.pdf")
    b = _match(tmp_path, "other/b.pdf")
    screen._add_result(a)
    screen._add_result(_match(tmp_path, "keep/a.pdf", page=2))
    screen._add_result(b)
    _assert_counts(screen)
    screen.filter_edit.setText("keep")
    _assert_counts(screen)
    screen._add_result(_match(tmp_path, "other/c.pdf"))
    assert screen.table.isRowHidden(3)
    screen._add_result(_match(tmp_path, "keep/d.pdf"))
    _assert_counts(screen)
    screen._remove_file_rows(b.source_path)
    _assert_counts(screen)
    screen._on_results_replace({"path": a.source_path, "matches": [asdict(a)]})
    _assert_counts(screen)
    screen.filter_edit.clear()
    _assert_counts(screen)
    screen._reset_results()
    _assert_counts(screen)
    screen._load_matches_into_table([a, b], replace=True)
    _assert_counts(screen)


def test_actions_still_work_during_worker_results(
    screen, qapp, tmp_path, monkeypatch
):
    monkeypatch.setattr(screen, "_confirm_paths", lambda *args: True)
    screen._busy = True
    a, b, c = [_match(tmp_path, name) for name in ("a.pdf", "b.pdf", "c.pdf")]
    _send_from_worker(screen, qapp, a, _match(tmp_path, page=2), b)
    screen.table.item(0, 0).setCheckState(Qt.CheckState.Checked)
    screen._preview_current = a
    screen._refresh_action_buttons()
    assert screen.btn_batch_delete.isEnabled()
    assert screen.btn_preview_not_secret.isEnabled()
    screen._mark_not_secret([a.source_path])
    assert Path(a.source_path).exists()
    assert ui.ssp.NotSecretMarks.load().is_marked(a.source_path)
    # A late result for the marked file must still pass the existing gate.
    _send_from_worker(screen, qapp, a, c)
    assert {m.source_path for m in screen._current_matches()} == {b.source_path, c.source_path}
    screen.table.item(0, 0).setCheckState(Qt.CheckState.Checked)
    screen._batch_delete_clicked()
    assert not Path(b.source_path).exists()
    assert [m.source_path for m in screen._current_matches()] == [c.source_path]
    _assert_counts(screen)
    xlsx = str(tmp_path / "results.xlsx")
    ui.export_matches_to_excel(screen._current_matches(), xlsx)
    assert [m.source_path for m in ui.load_secret_matches_from_excel(xlsx)] == [c.source_path]


def test_failed_delete_preserves_rows_and_counts(screen, tmp_path, monkeypatch):
    a = _match(tmp_path)
    screen._busy = True
    screen._add_result(a)
    monkeypatch.setattr(screen, "_confirm_paths", lambda *args: True)
    monkeypatch.setattr(screen, "_show_path_errors", lambda *args: None)

    def locked(path):
        raise PermissionError("synthetic locked file")

    monkeypatch.setattr(ui, "_permanent_delete", locked)
    screen._delete_files([a.source_path])
    assert Path(a.source_path).exists()
    assert screen._current_matches() == [a]
    _assert_counts(screen)


def test_feedback_coalesces_without_overwriting_completion(screen, qapp):
    screen._busy = True
    screen._set_status("initial")
    for i in range(20):
        screen._status_changed.emit(f"scanning {i}")
        screen._progress_changed.emit(i + 1, 20)
    assert screen.status_label.text() == "initial"
    # Timers can be delayed under the full suite's native/model load.
    # Wait for the UI condition with a bound, retaining the no-immediate-update assertion.
    for _ in range(100):
        if screen.status_label.text() == "scanning 19":
            break
        QTest.qWait(10)
    assert screen.status_label.text() == "scanning 19"
    assert screen.progress.value() == 20
    screen._status_changed.emit("stale")
    screen._progress_changed.emit(20, 20)
    screen._on_finished({"total": 20, "scanned": 20})
    final_status = screen.status_label.text()
    assert "Hoàn tất" in final_status
    QTest.qWait(150)
    assert screen.status_label.text() == final_status
    assert not screen._feedback_timer.isActive()


def test_select_all_recounts_header_once(screen, tmp_path, monkeypatch):
    for i in range(100):
        screen._add_result(_match(tmp_path, page=i + 1), quiet=True)
    calls = []
    original = screen._update_select_all_state

    def update():
        calls.append(True)
        original()

    monkeypatch.setattr(screen, "_update_select_all_state", update)
    screen._on_select_all_toggled(True)
    assert len(calls) == 1
    assert all(screen.table.item(r, 0).checkState() == Qt.CheckState.Checked for r in range(100))
    assert screen.table.horizontalHeader().check_state() == Qt.CheckState.Checked


def _confirm_plan(screen, folder, monkeypatch, action="run"):
    class Box(QMessageBox):
        def exec(self):
            def act():
                if action == "escape":
                    QTest.keyClick(self, Qt.Key.Key_Escape)
                elif action == "close":
                    self.close()
                elif action == "reject":
                    self.reject()
                else:
                    role = {"run": self.ButtonRole.AcceptRole,
                            "restart": self.ButtonRole.DestructiveRole,
                            "cancel": self.ButtonRole.RejectRole}[action]
                    next(b for b in self.buttons() if self.buttonRole(b) == role).click()
            QTimer.singleShot(0, act)
            return super().exec()

    decision = ui.ResumeDecision(ui.ResumeDecision.RESTART)
    with monkeypatch.context() as dialog_patch:
        dialog_patch.setattr(ui, "QMessageBox", Box)
        # An unexpected error should fail assertions, not block the test.
        dialog_patch.setattr(Box, "warning", lambda *a: None)
        accepted = screen._cont_plan_and_confirm(str(folder), decision, "thorough_cont")
    return accepted, decision


def _release_plan_registry(screen):
    registry = screen._cont_registry_for_run
    screen._cont_registry_for_run = None
    if registry is not None:
        registry.close()


@pytest.mark.parametrize("action", ["run", "restart", "cancel", "escape", "close", "reject"])
def test_plan_confirmation_exit_owns_registry_once(screen, tmp_path, monkeypatch, action):
    match = _match(tmp_path)
    screen._add_result(match)
    monkeypatch.setattr(ui, "_pdf_page_count", lambda p: 15)
    try:
        accepted, decision = _confirm_plan(screen, tmp_path, monkeypatch, action)
        assert accepted is (action in {"run", "restart"})
        assert decision.restart_full is (action == "restart")
        assert (screen._cont_registry_for_run is not None) is accepted
        assert not screen.is_busy()
        assert screen.table.rowCount() == 1
    finally:
        _release_plan_registry(screen)
    view = ui.ssp.FileRegistry.load()
    try:
        assert not view.readonly
    finally:
        view.close()


def test_plan_io_runs_off_gui_and_keeps_heartbeat(screen, qapp, tmp_path, monkeypatch):
    _match(tmp_path)
    started, release = threading.Event(), threading.Event()
    main_thread = threading.get_ident()
    threads, ticks, busy_states = [], [], []
    real_load = ui.ssp.FileRegistry.load
    real_iter = ui._iter_supported_files

    def load():
        threads.append(threading.get_ident())
        return real_load()

    def files(folder):
        threads.append(threading.get_ident())
        yield from real_iter(folder)

    def pages(path):
        threads.append(threading.get_ident())
        started.set()
        assert release.wait(3)
        return 15

    def heartbeat():
        if started.is_set():
            ticks.append(True)
            busy_states.append(screen.is_busy())
            if len(ticks) >= 3:
                release.set()

    monkeypatch.setattr(ui.ssp.FileRegistry, "load", load)
    monkeypatch.setattr(ui, "_iter_supported_files", files)
    monkeypatch.setattr(ui, "_pdf_page_count", pages)
    timer = QTimer(screen)
    timer.timeout.connect(heartbeat)
    timer.start(5)
    try:
        accepted, _ = _confirm_plan(screen, tmp_path, monkeypatch)
        assert accepted
        assert len(ticks) >= 3 and all(busy_states)
        assert threads and all(t != main_thread for t in threads)
    finally:
        release.set()
        timer.stop()
        _release_plan_registry(screen)


@pytest.mark.parametrize("phase", ["enumerate", "load", "pages"])
def test_cancel_background_plan_preserves_table_and_releases_registry(
    screen, qapp, tmp_path, monkeypatch, phase,
):
    match = _match(tmp_path)
    screen._add_result(match)
    started, release = threading.Event(), threading.Event()
    real_load = ui.ssp.FileRegistry.load
    cancelled = []

    def pause():
        started.set()
        assert release.wait(3)

    def files(folder):
        if phase == "enumerate":
            pause()
        yield match.source_path

    def load():
        registry = real_load()
        if phase == "load":
            pause()
        return registry

    def pages(path):
        if phase == "pages":
            pause()
        return 15

    def cancel():
        if started.is_set() and not cancelled:
            dialog = qapp.activeModalWidget()
            if isinstance(dialog, ui._ContPlanProgressDialog):
                cancelled.append(True)
                dialog.reject()
                release.set()

    monkeypatch.setattr(ui, "_iter_supported_files", files)
    monkeypatch.setattr(ui.ssp.FileRegistry, "load", load)
    monkeypatch.setattr(ui, "_pdf_page_count", pages)
    timer = QTimer(screen)
    timer.timeout.connect(cancel)
    timer.start(5)
    try:
        accepted, _ = _confirm_plan(screen, tmp_path, monkeypatch)
        assert not accepted and cancelled
        assert not screen.is_busy()
        assert screen._cont_registry_for_run is None
        assert screen.table.rowCount() == 1
        assert not os.path.exists(ui.ssp.journal_path(str(tmp_path), "thorough_cont"))
    finally:
        release.set()
        timer.stop()
        _release_plan_registry(screen)
    view = real_load()
    try:
        assert not view.readonly
    finally:
        view.close()


def test_large_plan_stops_at_1501_before_registry_load(tmp_path, monkeypatch):
    seen = []
    def files(folder):
        for i in range(5000):
            seen.append(i)
            yield str(tmp_path / f"{i}.pdf")
    monkeypatch.setattr(ui, "_iter_supported_files", files)
    monkeypatch.setattr(ui.ssp.FileRegistry, "load", lambda: pytest.fail("large plan loads registry"))
    monkeypatch.setattr(ui.ssp, "run_history_for_folder", lambda folder: [])
    result = ui._build_cont_plan(str(tmp_path), threading.Event())
    assert result["limited"]
    assert len(seen) == 1501


@pytest.mark.parametrize("phase", ["wrapper", "work_root", "journal", "enumerate"])
def test_preloaded_registry_released_on_every_startup_failure(
    screen, tmp_path, monkeypatch, phase,
):
    registry = ui.ssp.FileRegistry.load()
    screen._cont_registry_for_run = registry
    finished = []
    screen._scan_finished.connect(finished.append)
    def fail(*args, **kwargs):
        raise OSError("injected startup failure")
    with monkeypatch.context() as fault:
        if phase == "wrapper":
            fault.setattr(screen, "_run_worker_impl", fail)
        elif phase == "work_root":
            fault.setattr(ui, "get_base_dir", fail)
        elif phase == "journal":
            fault.setattr(ui.ssp.SecretScanProgress, "create", fail)
        else:
            fault.setattr(ui, "_iter_supported_files", fail)
        screen._run_worker(str(tmp_path), False, None, "thorough_cont", 0)
    assert screen._cont_registry_for_run is None
    assert len(finished) == 1 and not finished[0]["durability_confirmed"]
    view = ui.ssp.FileRegistry.load()
    try:
        assert not view.readonly
    finally:
        view.close()


def test_scan_thread_start_failure_closes_preloaded_registry(screen, tmp_path, monkeypatch):
    screen.folder_edit.setText(str(tmp_path))
    decision = ui.ResumeDecision(ui.ResumeDecision.RESTART)
    monkeypatch.setattr(screen, "_resume_decision", lambda *a, **kw: decision)
    def plan(*args):
        screen._cont_registry_for_run = ui.ssp.FileRegistry.load()
        return True
    def fail(*args):
        raise RuntimeError("cannot start thread")
    monkeypatch.setattr(screen, "_cont_plan_and_confirm", plan)
    monkeypatch.setattr(threading.Thread, "start", fail)
    screen._run_clicked()
    assert not screen.is_busy()
    assert screen._cont_registry_for_run is None
    view = ui.ssp.FileRegistry.load()
    try:
        assert not view.readonly
    finally:
        view.close()


def test_cached_continuation_marks_old_row_in_table_and_export(screen, qapp, tmp_path, monkeypatch):
    from scanindex.infra.version import get_version
    match = _match(tmp_path)
    st = os.stat(match.source_path)
    registry = ui.ssp.FileRegistry.load()
    registry.record(match.source_path, st.st_size, st.st_mtime, "thorough", get_version(),
                    [asdict(match)], status="confirmed_positive")
    registry.save()
    registry.close()
    monkeypatch.setattr(ui, "memory_snapshot_text", lambda: "")
    monkeypatch.setattr(ui, "scan_one_file_for_secret_artifact", lambda *a, **kw: pytest.fail("unexpected OCR"))
    screen._run_worker(str(tmp_path), False, None, "thorough_cont", 0)
    qapp.processEvents()
    rows = screen._current_matches()
    marker = "kế thừa từ lượt quét trước"
    assert len(rows) == 1
    assert rows[0].note.count(marker) == 1
    assert marker in screen.table.item(0, 8).text()
    assert ui._mark_reused_match(asdict(rows[0]))["note"].count(marker) == 1
    output = str(tmp_path / "result.xlsx")
    ui.export_matches_to_excel(rows, output)
    restored = ui.load_secret_matches_from_excel(output)
    assert len(restored) == 1 and marker in restored[0].note


def test_dialog_teardown_does_not_abandon_late_registry(screen, qapp, tmp_path, monkeypatch):
    _match(tmp_path)
    started, release, done = threading.Event(), threading.Event(), threading.Event()
    real_load, real_build = ui.ssp.FileRegistry.load, ui._build_cont_plan

    def load():
        registry = real_load()
        started.set()
        assert release.wait(3)
        return registry

    def build(*args):
        try:
            return real_build(*args)
        finally:
            done.set()

    def teardown():
        if started.is_set():
            dialog = qapp.activeModalWidget()
            if isinstance(dialog, ui._ContPlanProgressDialog):
                dialog.accept()

    monkeypatch.setattr(ui.ssp.FileRegistry, "load", load)
    monkeypatch.setattr(ui, "_build_cont_plan", build)
    timer = QTimer(screen)
    timer.timeout.connect(teardown)
    timer.start(5)
    try:
        accepted, _ = _confirm_plan(screen, tmp_path, monkeypatch)
        assert not accepted
        assert screen._cont_registry_for_run is None
    finally:
        timer.stop()
        release.set()
    assert done.wait(3)
    view = real_load()
    try:
        assert not view.readonly
    finally:
        view.close()


def test_real_crash_after_history_publish_does_not_duplicate_on_resume(
    screen, qapp, tmp_path, monkeypatch,
):
    folder = tmp_path / "files"
    folder.mkdir()
    (folder / "a.pdf").write_bytes(b"synthetic PDF; scanner is mocked")
    code = r'''
import os,sys
from pathlib import Path
from PySide6.QtWidgets import QApplication
from scanindex.core import secret_scan_progress as p
from scanindex.ui.screens import secret_file_scan_screen as s
root=Path(sys.argv[1]); folder=root/'files'
p.progress_dir=lambda:str(root/'progress');s.get_base_dir=lambda:str(root)
s.memory_snapshot_text=lambda:'';s._file_worker_count=lambda n:1
app=QApplication([]);obj=s.SecretFileScanScreen();obj.history_checkbox.setChecked(True)
s.scan_one_file_for_secret_artifact=lambda *a,**kw:s.SecretScanArtifact(matches=[],source_pdf=a[0],canonical={},status='clean')
original=p.SecretScanProgress.discard
def discard(self):
    if Path(p.run_history_path()).exists():os._exit(77)
    return original(self)
p.SecretScanProgress.discard=discard
obj._run_worker(str(folder),False,None,'thorough_cont',0)
'''
    child = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", code, str(tmp_path)],
        cwd=str(Path(__file__).resolve().parents[1]), capture_output=True, timeout=30,
    )
    assert child.returncode == 77, child.stderr.decode(errors="replace")
    before = ui.ssp.run_history_for_folder(str(folder))
    assert len(before) == 1
    prog = ui.ssp.SecretScanProgress.load(str(folder), "thorough_cont")
    assert prog is not None and before[0]["run_id"] == prog.run_id
    monkeypatch.setattr(ui, "memory_snapshot_text", lambda: "")
    monkeypatch.setattr(ui, "scan_one_file_for_secret_artifact", lambda *a, **kw: pytest.fail("resume repeats OCR"))
    screen._run_worker(str(folder), False,
                       ui.ResumeDecision(ui.ResumeDecision.RESUME, prog=prog), "thorough_cont", 0)
    qapp.processEvents()
    after = ui.ssp.run_history_for_folder(str(folder))
    assert len(after) == 1 and after[0]["run_id"] == before[0]["run_id"]
    assert not os.path.exists(ui.ssp.journal_path(str(folder), "thorough_cont"))


def test_splitter_handle_fills_the_gap_between_panes(screen, qapp):
    """Tay nắm kéo bảng / khung xem trước: độ dày thật của tay nắm (Qt lấy từ
    QSS) phải đúng bằng khe layout (setHandleWidth). Stylesheet toàn cục ép
    `QSplitter::handle {width: 3px}` đè lên setHandleWidth() — tay nắm 2px cũ
    từng là 4px thật và đè lệch lên mép hai pane."""
    previous_stylesheet = qapp.styleSheet()
    qapp.setStyleSheet(theme.APP_STYLESHEET)
    try:
        screen.show()
        qapp.processEvents()
        splitter = screen.findChild(QSplitter)
        left, right, handle = (splitter.widget(0), splitter.widget(1),
                               splitter.handle(1))
        assert splitter.handleWidth() == ui._SPLITTER_HANDLE_PX
        assert handle.width() == ui._SPLITTER_HANDLE_PX
        assert right.x() - (left.x() + left.width()) == ui._SPLITTER_HANDLE_PX
        assert handle.x() == left.x() + left.width()
        assert handle.x() + handle.width() == right.x()
    finally:
        qapp.setStyleSheet(previous_stylesheet)
