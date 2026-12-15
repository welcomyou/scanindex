"""Regression tests for isolated stamps, continuation and Word image scans."""
import os
import threading
from dataclasses import asdict

import fitz
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QMessageBox
from scanindex.core import secret_scan_progress as progress
from scanindex.core.secret_stamp_review import assess_page
from scanindex.infra import translations
from scanindex.infra.version import get_version
from scanindex.ui.screens import secret_file_scan_screen as scan


@pytest.fixture(autouse=True)
def storage(monkeypatch, tmp_path):
    monkeypatch.setattr(progress, "progress_dir", lambda: str(tmp_path / "progress"))
    monkeypatch.setenv("SECRET_SCAN_DISABLE_ROTATE", "1")


def page(*lines):
    return dict(width=600, height=800, page_index=0,
                lines=[dict(text=t, bbox=b) for t, b in lines])


STAMP = [40, 70, 140, 90]


@pytest.mark.parametrize("text", [
    "MẤT", "MẮT", "MÁT", "MẠT", "MẶT TRẬN TỔ QUỐC", "BẢO MẬT",
    "BÍ MẬT NHÀ NƯỚC", "MẬT MÃ", "MẬT DANH", "MẬT NGỌT", "MẬT KHẨU",
    "MẬT ĐỘ", "MỘT SỐ MẶT", "SỐ HÓA VĂN BẢN MẬT", "SỐ LIỆU BẢO MẬT",
    "SỐ 12/BẢO MẬT", "SỐ 12/MẶT", "SỐ 123/MẬT KHẨU", "MẶT BẰNG",
    "ĐẢM BẢO BÍ MẬT AN TOÀN", "TÀI LIỆU THUỘC ĐỘ MẬT", "SỐ 12/MẬT MÃ",
])
def test_body_and_homographs(text):
    assert assess_page(page((text, STAMP))) is None


@pytest.mark.parametrize("before", [
    "thực hiện bảo", "tiết lộ bí", "phân loại độ", "GIẢI", "công tác BẢO",
    "thanh toán bằng TIỀN", "trên BỀ", "một số", "đảm bảo an toàn và bảo",
])
def test_wrapped_before(before):
    data = page((before, [40, 45, 260, 65]), ("MẬT", STAMP))
    assert assess_page(data) is None


@pytest.mark.parametrize("after", [
    "mã", "danh", "ngọt", "khẩu đăng nhập", "độ dân số", "nhà nước",
    "ong", "thiết", "lệnh", "trận", "TRẬN TỔ QUỐC", "bằng", "hàng",
    "trời", "vụ", "thám", "thư", "điện", "mía", "nạ", "cắt",
])
def test_wrapped_after_and_same_row(after):
    for bbox in ([40, 94, 180, 114], [144, 70, 260, 90]):
        assert assess_page(page(("MẬT", STAMP), (after, bbox))) is None


@pytest.mark.parametrize("text,keyword", [
    ("MẬT", "MẬT"), ("M Ậ T", "MẬT"), ("- MẬT -", "MẬT"),
    ("TỐI MẬT", "TỐI MẬT"), ("TUYỆT MẬT", "TUYỆT MẬT"),
    ("Số: 123/QĐ-MẬT", "MẬT"), ("Số 12/MẬT", "MẬT"), ("SÓ 123/QĐ-MẬT", "MẬT"),
])
def test_genuine_mark_on_confidentiality_document(text, keyword):
    doc = page((text, STAMP), ("QUY CHẾ BẢO VỆ BÍ MẬT", [40, 380, 500, 410]))
    hit = assess_page(doc)
    assert hit == keyword
    assert doc["lines"][0]["text"] == text


@pytest.mark.parametrize("text", ["MẬT", "MAT", "MÂT", "MẶT", "M Ậ T", "TOI MAT", "TUYET MAT"])
def test_ab_inclusive_without_confidence_or_heading(text):
    data = page((text, [320, 390, 400, 410]))
    data["lines"][0]["confidence"] = .01
    assert assess_page(data)
    for bbox in ([321, 390, 401, 410], [320, 391, 400, 411], [40, 430, 140, 450]):
        assert assess_page(page((text, bbox))) is None


@pytest.mark.parametrize("other", ["NỘI DUNG", "Kính gửi", "Số: 12", "2026"])
def test_same_row_close_vs_independent_column(other):
    for box in ([5, 70, 36, 90], [145, 72, 290, 92]):
        assert assess_page(page(("MAT", STAMP), (other, box))) is None
    assert assess_page(page(("MAT", STAMP), (other, [350, 70, 520, 90]))) == "MẬT"


@pytest.mark.parametrize("text", ["chia sẻ thông tin", "danh sách các văn bản", "bệnh nhân bị đau"])
def test_wrapped_phrases(text):
    assert assess_page(page((text, [40, 48, 330, 68]), ("MẬT", STAMP))) is None


def test_level_list_and_number_exception():
    assert assess_page(page(("MẬT", STAMP), ("TỐI MẬT", [40, 92, 150, 112]),
                            ("TUYỆT MẬT", [40, 114, 190, 134]))) is None
    assert assess_page(page(("Số: 123/QĐ-MẬT", [400, 500, 580, 520]))) == "MẬT"
    assert assess_page({"lines": [{"text": "MAT"}]}) is None


def make_pdf(path, count):
    with fitz.open() as doc:
        for _ in range(count):
            doc.new_page()
        doc.save(path)


def scan_artifact(p, work, **kw):
    return scan.scan_one_file_for_secret_artifact(
        str(p), p.name, str(work), False, threading.Event(), lambda _: None, **kw)


@pytest.mark.parametrize("accept", [True, False])
def test_highest_or_later_confirmed(tmp_path, monkeypatch, accept):
    p = tmp_path / "test.pdf"
    make_pdf(p, 6)
    visited = []

    def process(pdf, src, indices, *args, **kw):
        visited.extend(indices)
        return {"pages": [dict(page((["MẬT", "TỐI MẬT", "MẬT"][i], STAMP)),
                               page_index=i) for i in indices]}

    monkeypatch.setattr(scan, "_process_pdf_per_page", process)
    monkeypatch.setattr(scan, "_stream_chunk_size", lambda: 1)
    monkeypatch.setattr(scan, "_doc_start_pages", lambda *a, **k: ([2] if accept else [], "test"))
    monkeypatch.setattr(scan, "_apply_kie_org_fallback", lambda *a, **k: None)
    monkeypatch.setattr(scan, "_apply_declassification_notes", lambda *a, **k: None)
    result = scan_artifact(p, tmp_path / "work", page_start=3)
    assert visited == [0, 1, 2]
    assert len(result.matches) == 1
    m = result.matches[0]
    assert m.suspected != accept
    assert m.page_number == (6 if accept else 5)
    assert result.status == ("confirmed_positive" if accept else "suspected")
    if not accept:
        assert "khác: 4" in m.note


def test_docx_graphic_failure_never_clean(tmp_path, monkeypatch):
    from docx import Document
    from PIL import Image
    doc = Document()
    doc.add_paragraph("Bảo mật thông tin")
    p = tmp_path / "document.docx"
    doc.save(p)
    assert not scan._docx_has_graphics(p)
    assert scan_artifact(p, tmp_path / "text").status == "clean"
    img = tmp_path / "stamp.png"
    Image.new("RGB", (100, 60)).save(img)
    doc.sections[0].header.paragraphs[0].add_run().add_picture(str(img))
    doc.save(p)
    assert scan._docx_has_graphics(p)
    monkeypatch.setattr(scan, "_convert_doc_with_word", lambda *a, **kw: False)
    monkeypatch.setattr(scan, "_convert_doc_with_soffice", lambda *a: False)
    with pytest.raises(RuntimeError, match="Microsoft Word"):
        scan_artifact(p, tmp_path / "image")


@pytest.fixture(scope="module")
def app():
    yield QApplication.instance() or QApplication([])


def make_match(p, suspected=True):
    return scan.SecretScanMatch(str(p), p.name, "MẬT", 2, "Tìm kỹ", "",
                                suspected=suspected, review_score=80)


def test_filter_copy_and_excel(tmp_path, app, monkeypatch):
    screen = scan.SecretFileScanScreen()
    m = make_match(tmp_path / "candidate.pdf")
    c = make_match(tmp_path / "confirmed.pdf", False)
    screen._add_result(m)
    screen._add_result(c)
    assert screen.table.item(0, 1).foreground().color().name() == "#aa7800"
    translations.set_combo_value(
        screen.status_filter, scan._STATUS_FILTER_SUSPECTED
    )
    assert screen.table.isRowHidden(1) and not screen.table.isRowHidden(0)
    translations.set_combo_value(screen.status_filter, "MẬT")
    assert screen.table.isRowHidden(0) and not screen.table.isRowHidden(1)
    selected = []
    monkeypatch.setattr(scan, "build_secret_copy_plan", lambda rows: selected.extend(rows))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: args[-1])
    screen._copy_clicked()
    assert selected == [c]
    output = str(tmp_path / "report.xlsx")
    scan.export_matches_to_excel([m, c], output, {"status": "Hoàn tất"})
    loaded = scan.load_secret_matches_from_excel(output)
    assert [(v.keyword, v.suspected) for v in loaded] == [("MẬT", True), ("MẬT", False)]
    screen._reset_results()
    assert not screen._suspected_keys


@pytest.mark.parametrize("confirmed", [True, False])
def test_continue_keeps_or_upgrades(tmp_path, app, monkeypatch, confirmed):
    folder = tmp_path / "input"
    folder.mkdir()
    p = folder / "file.pdf"
    make_pdf(p, 12)
    st = p.stat()
    old = make_match(p)
    reg = progress.FileRegistry.load()
    reg.record(str(p), st.st_size, st.st_mtime, "thorough10", "old",
               [asdict(old)], status="suspected")
    reg.snapshot()
    reg.close()
    calls = []

    def fake(*args, **kw):
        calls.append(kw.get("page_start"))
        new = make_match(p, False)
        new.page_number = 12
        return scan.SecretScanArtifact(matches=[new] if confirmed else [], canonical={},
                                       source_pdf=str(p), status="confirmed_positive" if confirmed else "clean")

    monkeypatch.setattr(scan, "scan_one_file_for_secret_artifact", fake)
    screen = scan.SecretFileScanScreen()
    screen._busy = True
    screen._run_worker(str(folder), False, None, "thorough_cont", 0)
    for _ in range(100):
        app.processEvents()
    assert calls == [10]
    reg = progress.FileRegistry.load()
    try:
        rows, status = reg.lookup_with_status(str(p), st.st_size, st.st_mtime, "thorough", get_version())
        assert status == ("confirmed_positive" if confirmed else "suspected")
        assert scan._derive_status_from_matches(rows) == status
        assert [(r["page_number"], r["suspected"]) for r in rows] == [(12, False) if confirmed else (2, True)]
    finally:
        reg.close()

def test_stamp_next_to_document_number_and_other_homograph():
    doc = page(("MẶT", [45, 22, 120, 38]), ("TỐI MẬT", STAMP),
               ("Số: 12/QĐ", [45, 92, 200, 112]))
    keyword = assess_page(doc)
    assert keyword == "TỐI MẬT"


def test_reject_misread_number_suffix():
    assert assess_page(page(("SÓ 123/QĐ-MẶT", STAMP))) is None

@pytest.mark.parametrize("src", ["test.docx", "test.pdf"])
def test_word_digital_page_with_small_image_still_ocr(tmp_path, monkeypatch, src):
    from scanindex.core.ocr import direct_engine
    from scanindex.core.pdf import docx_page_manifest
    from PIL import Image

    img = tmp_path / "mark.png"
    Image.new("RGB", (120, 60), "red").save(img)
    pdf = tmp_path / "rendered.pdf"
    with fitz.open() as doc:
        for idx in range(2):
            pg = doc.new_page()
            pg.insert_text((30, 160), "A document with a selectable text layer")
            if idx:
                pg.insert_image(fitz.Rect(40, 60, 120, 90), filename=str(img))
        doc.save(pdf)
    monkeypatch.setattr(docx_page_manifest, "classify_pdf_page",
                        lambda *a: {"source_mode": "digital"})
    monkeypatch.setattr(direct_engine, "get_parallel_capacity", lambda: 1)
    visited = []

    def fake_ocr(engine, path, idx, **kw):
        visited.append(idx)
        return {"lines_data": page(("MẬT", STAMP))["lines"], "words_data": [],
                "render_width": 600, "render_height": 800}

    monkeypatch.setattr(scan, "_ocr_one_page_single_worker", fake_ocr)
    result = scan._process_pdf_per_page(str(pdf), src, [0, 1],
                                        threading.Event(), lambda _: None)
    assert visited == [1]
    assert scan._detect_secret_on_page(result, 1) == "MẬT"


def test_review_journal_round_trip(tmp_path):
    p = tmp_path / "input.pdf"
    make_pdf(p, 2)
    m = make_match(p)
    folder = str(tmp_path)
    journal = progress.SecretScanProgress.create(folder, "thorough", get_version())
    journal.commit_replace_file(p.name, progress._norm_path(str(p)), [asdict(m)],
                                fp=(p.stat().st_size, p.stat().st_mtime))
    journal.save()
    journal.close()
    restored = progress.SecretScanProgress.load(folder, "thorough")
    try:
        rows = restored.matches
        assert scan.SecretScanMatch(**rows[0]).display_keyword == "NGHI MẬT (MẬT)"
        assert rows[0]["review_score"] == 80
    finally:
        restored.close()


@pytest.mark.parametrize("heading", ["Kính gửi: Bộ Nội vụ", "CÔNG VĂN", "BÁO CÁO",
                                     "CHỈ THỊ", "Số: 12/QĐ", "THÔNG TƯ"])
def test_header_is_not_a_body_continuation(heading):
    doc = page(("MẬT", STAMP), (heading, [40, 92, 320, 114]))
    hit = assess_page(doc)
    assert hit == "MẬT"

@pytest.mark.parametrize("suffix", ["TRẬN", "TRẦN TỔ QUỐC", "TRAN TO QUOC VIET NAM", "MTTQ", "UBMTTQVN"])
@pytest.mark.parametrize("mark", ["MẬT", "MAT"])
def test_front_fragment_before_splitter(mark, suffix):
    assert assess_page(page((mark, STAMP), (suffix, [45, 110, 300, 132]))) is None


@pytest.mark.parametrize("heading", ["ỦY BAN MẶT TRẬN TỔ QUỐC", "UBMTTQVN", "TRẦN"])
def test_independent_stamp_on_front_document(heading):
    data = page((heading, [20, 20, 300, 40]), ("MẬT", [40, 150, 140, 170]))
    keyword = assess_page(data)
    assert keyword == "MẬT"


@pytest.mark.parametrize("word", ["MẬT", "MAT", "MÂT"])
def test_direct_path_keeps_original_detector(word, monkeypatch):
    from scanindex.core import secret_stamp_review
    monkeypatch.setattr(secret_stamp_review, "assess_page", lambda page: pytest.fail("unexpected review"))
    data = page((word, STAMP))
    matches = scan._collect_secret_matches(
        {"pages": [data]}, [0], source_path="unused", relative_path="test", mode="fast",
        artifact_path="", note="", cancel_event=threading.Event())
    assert [(m.keyword, m.suspected) for m in matches] == [("MẬT", False)]


def test_stronger_line_wins_in_both_orders():
    lines = [("MAT", STAMP), ("TUYỆT MẬT", [40, 180, 200, 200])]
    for records in (lines, lines[::-1]):
        assert assess_page(page(*records)) == "TUYỆT MẬT"


@pytest.mark.parametrize("prefix", ["TỐI", "TUYỆT"])
def test_split_level(prefix):
    assert assess_page(page((prefix, [40, 70, 95, 90]), ("MẬT", [100, 70, 170, 90]))) == prefix + " MẬT"


def test_review_only_on_rejected_starts(tmp_path, monkeypatch):
    p = tmp_path / "test.pdf"
    make_pdf(p, 3)
    seen = []
    def process(pdf, src, indices, *args, **kw):
        rows = [page(("MẬT", STAMP), ("TRẦN TỔ QUỐC", [45, 110, 300, 132])),
                page(("MAT", STAMP)), page(("MẬT", STAMP))]
        return {"pages": [dict(rows[i], page_index=i) for i in indices]}
    def split(*a, **kw):
        seen.append(True)
        return [2], "test"
    monkeypatch.setattr(scan, "_process_pdf_per_page", process)
    monkeypatch.setattr(scan, "_doc_start_pages", split)
    monkeypatch.setattr(scan, "_apply_kie_org_fallback", lambda *a, **k: None)
    monkeypatch.setattr(scan, "_apply_declassification_notes", lambda *a, **k: None)
    result = scan_artifact(p, tmp_path / "work")
    assert len(seen) == 3
    assert [(m.page_number, m.suspected) for m in result.matches] == [(3, False)]

@pytest.mark.parametrize("text", ["MAT", "MẬT", "MẶT"])
@pytest.mark.parametrize("starts", [[], [0, 1]])
def test_original_acceptance_and_review_fallback(tmp_path, monkeypatch, text, starts):
    p = tmp_path / "file.pdf"
    make_pdf(p, 2)
    data = page((text, STAMP), ("Số", [40, 38, 140, 58]))
    def process(pdf, src, indices, *args, **kw):
        return {"pages": [dict(data, page_index=i) for i in indices]}
    monkeypatch.setattr(scan, "_process_pdf_per_page", process)
    monkeypatch.setattr(scan, "_doc_start_pages", lambda *a, **k: (starts, "test"))
    monkeypatch.setattr(scan, "_apply_kie_org_fallback", lambda *a, **k: None)
    monkeypatch.setattr(scan, "_apply_declassification_notes", lambda *a, **k: None)
    result = scan_artifact(p, tmp_path / "work")
    assert result.status == ("confirmed_positive" if starts else "suspected")
    assert len(result.matches) == 1
    assert result.matches[0].suspected == (not starts)
    if not starts:
        assert "khác: 2" in result.matches[0].note


def test_manual_review_buttons_and_persistence(app, tmp_path, monkeypatch):
    s = scan.SecretFileScanScreen()
    monkeypatch.setattr(scan.PdfViewerWidget, "show_pdf", lambda *a, **kw: None)
    paths = [tmp_path / f"item{i}.pdf" for i in range(3)]
    for i, p in enumerate(paths):
        make_pdf(p, 2)
        m = make_match(p, i != 1)
        if i == 0:
            m.keyword = "TỐI MẬT"
        s._add_result(m)
    translations.set_combo_value(s.status_filter, scan._STATUS_FILTER_SUSPECTED)
    s._select_result_row(0)
    s._show_preview(0)
    assert s.btn_preview_confirm_secret.isEnabled()
    s.btn_preview_confirm_secret.click()
    assert s._preview_current.source_path == str(paths[2])
    assert s.table.isRowHidden(0)
    assert s.table.item(0, 1).text() == "TỐI MẬT"
    assert not s._current_matches()[0].suspected
    assert "Người dùng xác nhận" in s._current_matches()[0].note
    monkeypatch.setattr(s, "_confirm_paths", lambda *a: True)
    s.btn_preview_not_secret.click()
    assert s._preview_current is None
    assert not s.btn_preview_confirm_secret.isEnabled()
    other = scan.SecretFileScanScreen()
    other._add_result(make_match(paths[0]))
    assert not other._add_result(make_match(paths[2]))
    assert other._current_matches()[0].keyword == "TỐI MẬT"
    other._show_preview(0)
    assert not other.btn_preview_confirm_secret.isEnabled()
    dest = str(tmp_path / "checked.xlsx")
    scan.export_matches_to_excel(other._current_matches(), dest)
    assert not scan.load_secret_matches_from_excel(dest)[0].suspected
    assert progress.confirmed_level(str(paths[0])) == "TỐI MẬT"


def test_manual_review_changed_file(app, tmp_path, monkeypatch):
    s = scan.SecretFileScanScreen()
    p = tmp_path / "review.txt"
    p.write_text("sample")
    s._add_result(make_match(p))
    s._show_preview(0)
    p.write_text("changed file")
    errors = []
    monkeypatch.setattr(scan.QMessageBox, "warning", lambda *a: errors.append(a))
    s.btn_preview_confirm_secret.click()
    assert errors and s._current_matches()[0].suspected
    assert progress.confirmed_level(str(p)) is None
    progress.confirm_secret(str(p), "MẬT", progress.review_fingerprint(str(p)))
    p.write_text("changed again")
    assert progress.confirmed_level(str(p)) is None
