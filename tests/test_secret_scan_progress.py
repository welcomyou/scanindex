from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from scanindex.core import secret_scan_progress as ssp


@pytest.fixture(autouse=True)
def _progress_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(
        ssp, "progress_dir", lambda: str(tmp_path / "scan_progress")
    )
    return tmp_path / "scan_progress"


FOLDER = r"D:\tailieu"


def _make(folder: str = FOLDER, mode: str = "fast") -> ssp.SecretScanProgress:
    return ssp.SecretScanProgress.create(folder, mode)


def test_create_save_load_roundtrip() -> None:
    prog = _make()
    prog.record_file("a.pdf", "ok")
    prog.record_file("b.pdf", "err", "PDF hỏng")
    prog.record_matches([{"keyword": "Mật", "page_number": 1}])
    prog.save()

    loaded = ssp.SecretScanProgress.load(FOLDER, "fast")
    assert loaded is not None
    assert loaded.done_files() == {"a.pdf"}
    done, errors, skipped, found = loaded.stats()
    assert (done, errors, skipped, found) == (1, 1, 0, 1)
    assert loaded.matches == [{"keyword": "Mật", "page_number": 1}]
    prog.discard()


def test_skip_state_is_not_retried_on_resume() -> None:
    """File hỏng (0 byte / không phải PDF) ghi trạng thái "skip": tính vào
    done_files() để resume bỏ qua luôn, tách khỏi _errors, giữ nguyên lý do."""
    prog = _make()
    prog.record_file("ok.pdf", "ok")
    prog.record_file("rac.pdf", "skip", "Không phải PDF hợp lệ (nội dung hỏng)")
    prog.record_file("trong.pdf", "skip", "File rỗng (0 byte)")
    prog.record_file("loi.pdf", "err", "OCR thất bại")
    assert prog.done_files() == {"ok.pdf", "rac.pdf", "trong.pdf"}
    assert prog.stats() == (1, 1, 2, 0)

    prog.save()
    prog.close()  # R3: nhả khóa owner — load dưới đây không bị foreign
    loaded = ssp.SecretScanProgress.load(FOLDER, "fast")
    assert loaded is not None
    assert loaded.done_files() == {"ok.pdf", "rac.pdf", "trong.pdf"}
    assert loaded._skipped == {
        "rac.pdf": "Không phải PDF hợp lệ (nội dung hỏng)",
        "trong.pdf": "File rỗng (0 byte)",
    }
    assert loaded._errors == {"loi.pdf": "OCR thất bại"}

    # File hỏng sau đó "ok" (được sửa/chép lại) → phải rời khỏi skip.
    loaded.record_file("rac.pdf", "ok")
    assert loaded.done_files() == {"ok.pdf", "rac.pdf", "trong.pdf"}
    assert loaded._skipped == {"trong.pdf": "File rỗng (0 byte)"}
    loaded.close()
    prog.discard()
    loaded.discard()


def test_skip_state_survives_compaction() -> None:
    prog = _make()
    prog.record_file("rac.pdf", "skip", "PDF không có trang")
    prog.record_file("ok.pdf", "ok")
    prog.save()
    prog.close()

    loaded = ssp.SecretScanProgress.load(FOLDER, "fast")
    assert loaded is not None
    # Nén ngay: snapshot phải giữ đủ dòng skip.
    loaded._compact()
    reloaded = ssp.SecretScanProgress.load(FOLDER, "fast")
    assert reloaded is not None
    assert reloaded.done_files() == {"ok.pdf", "rac.pdf"}
    assert reloaded._skipped == {"rac.pdf": "PDF không có trang"}
    prog.discard()
    loaded.discard()
    reloaded.discard()


def test_error_overrides_ok_for_same_file() -> None:
    prog = _make()
    prog.record_file("x.pdf", "ok")
    prog.record_file("x.pdf", "err", "lỗi sau")
    assert prog.done_files() == set()
    prog.save()

    loaded = ssp.SecretScanProgress.load(FOLDER, "fast")
    assert loaded.done_files() == set()
    assert loaded._errors == {"x.pdf": "lỗi sau"}
    prog.discard()


def test_mode_and_folder_keyed_separately() -> None:
    prog = _make(mode="fast")
    prog.record_file("a.pdf", "ok")
    prog.save()
    prog2 = _make(folder=r"D:\khac", mode="fast")
    prog2.record_file("b.pdf", "ok")
    prog2.save()

    assert ssp.SecretScanProgress.load(FOLDER, "thorough") is None
    assert ssp.SecretScanProgress.load(r"D:\khac", "fast").done_files() == {"b.pdf"}
    prog.discard()
    prog2.discard()


def test_load_missing_or_garbage_returns_none() -> None:
    assert ssp.SecretScanProgress.load(r"D:\chua_quet", "fast") is None
    path = ssp.journal_path(FOLDER, "fast")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("{dòng rác không phải json\n")
    assert ssp.SecretScanProgress.load(FOLDER, "fast") is None
    # File rỗng (header chưa kịp ghi khi mất điện).
    with open(path, "w", encoding="utf-8") as f:
        f.write("")
    assert ssp.SecretScanProgress.load(FOLDER, "fast") is None


def test_torn_tail_keeps_prior_events() -> None:
    """Mất điện giữa lúc ghi dòng cuối: replay giữ mọi sự kiện trước đó."""
    prog = _make()
    prog.record_file("a.pdf", "ok")
    prog.record_file("b.pdf", "ok")
    prog.save()
    prog.close()
    with open(ssp.journal_path(FOLDER, "fast"), "a", encoding="utf-8") as f:
        f.write('{"t":"f","p":"c.p')  # dòng bị đứt giữa chừng

    loaded = ssp.SecretScanProgress.load(FOLDER, "fast")
    assert loaded.done_files() == {"a.pdf", "b.pdf"}


def test_discard_removes_journal() -> None:
    prog = _make()
    prog.record_file("a.pdf", "ok")
    prog.save()
    assert os.path.isfile(ssp.journal_path(FOLDER, "fast"))
    prog.discard()
    assert not os.path.isfile(ssp.journal_path(FOLDER, "fast"))
    prog.discard()  # discard lần nữa không lỗi


def test_save_is_atomic_no_tmp_leftover() -> None:
    prog = _make()
    prog.record_file("a.pdf", "ok")
    prog.save()
    leftovers = [
        n for n in os.listdir(ssp.progress_dir()) if n.endswith(".tmp")
    ]
    assert leftovers == []
    with open(ssp.journal_path(FOLDER, "fast"), encoding="utf-8") as f:
        header = json.loads(f.readline())
    assert header["t"] == "h" and header["folder"] == FOLDER
    prog.discard()


def test_compaction_collapses_overwritten_events(monkeypatch) -> None:
    """Ghi quá ngưỡng (floor hạ thấp) → journal được nén: các sự kiện cũ
    bị ghi đè (ok→err→ok trên cùng file) phải gộp lại thành 1 dòng/file."""
    monkeypatch.setattr(ssp, "_JOURNAL_FLOOR_LINES", 5)
    prog = _make()
    # Cùng 1 file ghi 20 lần — journal thô sẽ có 20 dòng, nén còn 1.
    for i in range(10):
        prog.record_file("x.pdf", "ok")
        prog.record_file("x.pdf", "err", f"lần {i}")
    prog.record_matches([{"keyword": "Mật", "page_number": 1}])
    prog.save()  # 21 dòng > floor 5 → nén

    assert prog._appended_lines == 0  # compact đã chạy
    with open(ssp.journal_path(FOLDER, "fast"), encoding="utf-8") as f:
        lines = [json.loads(l) for l in f if l.strip()]
    assert len(lines) == 3  # 1 header + 1 file (trạng thái cuối) + 1 match
    file_events = [e for e in lines if e.get("t") == "f"]
    assert len(file_events) == 1 and file_events[0]["s"] == "err"

    loaded = ssp.SecretScanProgress.load(FOLDER, "fast")
    assert loaded.done_files() == set()
    assert loaded._errors == {"x.pdf": "lần 9"}
    assert len(loaded.matches) == 1
    prog.discard()


def test_compaction_on_loaded_journal(monkeypatch) -> None:
    """Resume từ journal lớn: nén phải kích hoạt trên nền snapshot đã có sẵn."""
    monkeypatch.setattr(ssp, "_JOURNAL_FLOOR_LINES", 5)
    prog = _make()
    for i in range(20):
        prog.record_file(f"f{i}.pdf", "ok")
    prog.save()
    prog.close()

    loaded = ssp.SecretScanProgress.load(FOLDER, "fast")
    assert loaded is not None
    for i in range(30):
        loaded.record_file(f"g{i}.pdf", "ok")
    loaded.save()  # 30 dòng mới > max(5, 21 dòng sẵn) → nén

    assert loaded._appended_lines == 0
    with open(ssp.journal_path(FOLDER, "fast"), encoding="utf-8") as f:
        line_count = sum(1 for _ in f)
    assert line_count == 1 + 20 + 30  # header + 20 file cũ + 30 file mới
    assert ssp.SecretScanProgress.load(FOLDER, "fast").done_files() >= {
        "f0.pdf", "g29.pdf"
    }
    loaded.discard()


def test_prune_stale_removes_old_keeps_new() -> None:
    old = ssp.journal_path(r"D:\cu", "fast")
    new = ssp.journal_path(r"D:\moi", "fast")
    for path in (old, new):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write("{}")
    stale_ts = time.time() - 40 * 86400
    os.utime(old, (stale_ts, stale_ts))

    assert ssp.prune_stale(max_age_days=30) == 1
    assert not os.path.isfile(old)
    assert os.path.isfile(new)


def test_prune_stale_removes_orphan_tmp() -> None:
    directory = ssp.progress_dir()
    os.makedirs(directory, exist_ok=True)
    tmp = os.path.join(directory, "secret_scan_abc123.jsonl.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("{}")
    stale_ts = time.time() - 3 * 86400
    os.utime(tmp, (stale_ts, stale_ts))

    assert ssp.prune_stale() == 1
    assert not os.path.isfile(tmp)


def test_scale_record_then_load_100k_files() -> None:
    """Mô phỏng quy mô lớn: 100k file — ghi tiếp O(1)/file, load nhanh.

    Đây là test 'hơi' chậm (~vài giây) nhưng bảo đảm kiến trúc journal
    không thoái hóa theo số file như bản ghi-lại-toàn-bộ-JSON.
    """
    prog = _make()
    t0 = time.perf_counter()
    for i in range(100_000):
        prog.record_file(f"thu_muc_con/file_{i:06d}.pdf", "ok")
    prog.record_file("loi.pdf", "err", "hỏng")
    prog.save()
    record_secs = time.perf_counter() - t0

    t0 = time.perf_counter()
    loaded = ssp.SecretScanProgress.load(FOLDER, "fast")
    load_secs = time.perf_counter() - t0

    assert loaded.done_files() == {f"thu_muc_con/file_{i:06d}.pdf" for i in range(100_000)}
    assert loaded.stats() == (100_000, 1, 0, 0)
    # Ghi tiếp phải nhanh (nếu vẫn là ghi-lại-toàn-bộ thì 100k lần ghi
    # sẽ mất hàng phút). Nới lỏng để tránh test giật theo máy chậm.
    assert record_secs < 30, f"ghi {record_secs:.1f}s quá chậm"
    assert load_secs < 15, f"load {load_secs:.1f}s quá chậm"
    prog.discard()


def test_split_pending_skips_done_files() -> None:
    from scanindex.ui.screens.secret_file_scan_screen import _split_pending

    folder = r"D:\tailieu"
    files = [
        os.path.join(folder, "a.pdf"),
        os.path.join(folder, "b.pdf"),
        os.path.join(folder, "sub", "c.pdf"),
    ]
    pending, skipped = _split_pending(files, folder, {"a.pdf"})
    assert skipped == 1
    assert pending == [(2, files[1]), (3, files[2])]


def test_split_pending_nothing_done() -> None:
    from scanindex.ui.screens.secret_file_scan_screen import _split_pending

    files = [r"D:\tailieu\a.pdf"]
    pending, skipped = _split_pending(files, r"D:\tailieu", set())
    assert skipped == 0
    assert pending == [(1, files[0])]


# ── FileRegistry: sổ file toàn cục (bỏ qua file đã quét, không đổi) ──────

VER = "1.2.0"
MATCH = [{"keyword": "Mật", "page_number": 1, "note": "x"}]


def _reg() -> ssp.FileRegistry:
    return ssp.FileRegistry.load()  # chưa có gì → registry rỗng


def test_registry_record_lookup_roundtrip() -> None:
    reg = _reg()
    reg.record(r"D:\a\b\c.pdf", 123, 1000.5, "fast", VER, MATCH)
    reg.save()

    loaded = ssp.FileRegistry.load()
    hit = loaded.lookup(r"D:\a\b\c.pdf", 123, 1000.5, "fast", VER)
    assert hit == MATCH


def test_registry_miss_when_file_changed() -> None:
    reg = _reg()
    reg.record(r"D:\a\c.pdf", 123, 1000.5, "fast", VER, MATCH)
    assert reg.lookup(r"D:\a\c.pdf", 999, 1000.5, "fast", VER) is None  # đổi size
    assert reg.lookup(r"D:\a\c.pdf", 123, 2000.0, "fast", VER) is None  # đổi mtime


def test_registry_miss_when_version_or_mode_differs() -> None:
    reg = _reg()
    reg.record(r"D:\a\c.pdf", 123, 1000.5, "fast", VER, MATCH)
    assert reg.lookup(r"D:\a\c.pdf", 123, 1000.5, "fast", "9.9.9") is None
    assert reg.lookup(r"D:\a\c.pdf", 123, 1000.5, "thorough", VER) is None


def test_registry_case_insensitive_path_on_windows() -> None:
    reg = _reg()
    reg.record(r"D:\A\Report.PDF", 10, 5.0, "fast", VER, MATCH)
    assert reg.lookup(r"d:\a\report.pdf", 10, 5.0, "fast", VER) == MATCH


def test_registry_cross_folder_semantics() -> None:
    """Quét xong b/c (ghi registry) → quét a/ tra cùng đường dẫn file vẫn hit."""
    reg = _reg()
    for name in ("p1.pdf", "p2.pdf"):
        reg.record(os.path.join(r"D:\a\b\c", name), 50, 7.0, "fast", VER, [])
    reg.save()

    loaded = ssp.FileRegistry.load()
    assert loaded.lookup(
        os.path.join(r"D:\a\b\c", "p1.pdf"), 50, 7.0, "fast", VER
    ) == []
    assert loaded.lookup(os.path.join(r"D:\a\b\c", "p2.pdf"), 50, 7.0, "fast", VER) == []
    assert loaded.lookup(os.path.join(r"D:\a\b\c", "p3.pdf"), 50, 7.0, "fast", VER) is None


def test_registry_record_overwrites_old_entry() -> None:
    reg = _reg()
    reg.record(r"D:\a\c.pdf", 123, 1000.5, "fast", VER, [])
    reg.record(r"D:\a\c.pdf", 200, 2000.0, "fast", VER, MATCH)
    assert reg.lookup(r"D:\a\c.pdf", 200, 2000.0, "fast", VER) == MATCH
    assert reg.lookup(r"D:\a\c.pdf", 123, 1000.5, "fast", VER) is None


def test_registry_compaction(monkeypatch) -> None:
    monkeypatch.setattr(ssp, "_JOURNAL_FLOOR_LINES", 5)
    reg = _reg()
    for i in range(10):
        reg.record(r"D:\a\c.pdf", i, float(i), "fast", VER, MATCH)  # cùng key
    reg.save()  # 10 dòng > floor 5 → nén còn header + 1 entry

    assert reg._appended_lines == 0
    with open(ssp.registry_path(), encoding="utf-8") as f:
        lines = [json.loads(l) for l in f if l.strip()]
    assert len(lines) == 2  # header + 1 entry cuối cùng
    loaded = ssp.FileRegistry.load()
    assert loaded.lookup(r"D:\a\c.pdf", 9, 9.0, "fast", VER) == MATCH


def test_registry_corrupt_file_degrades_to_empty() -> None:
    os.makedirs(ssp.progress_dir(), exist_ok=True)
    with open(ssp.registry_path(), "w", encoding="utf-8") as f:
        f.write("không phải json\n")
    reg = ssp.FileRegistry.load()
    assert reg.lookup(r"D:\a\c.pdf", 1, 1.0, "fast", VER) is None
    # Vẫn ghi được tiếp sau khi phục hồi rỗng.
    reg.record(r"D:\a\c.pdf", 1, 1.0, "fast", VER, MATCH)
    reg.save()
    reg.close()
    assert ssp.FileRegistry.load().lookup(r"D:\a\c.pdf", 1, 1.0, "fast", VER) == MATCH


def test_journal_torn_tail_self_heals_for_future_appends() -> None:
    """Đuôi đứt được cắt bỏ khi load: sự kiện ghi SAU khi resume phải đọc
    lại được (không nằm phía sau dòng hỏng vĩnh viễn)."""
    prog = _make()
    prog.record_file("a.pdf", "ok")
    prog.save()
    prog.close()
    with open(ssp.journal_path(FOLDER, "fast"), "a", encoding="utf-8") as f:
        f.write('{"t":"f","p":"c.p')  # mất điện giữa lúc ghi

    resumed = ssp.SecretScanProgress.load(FOLDER, "fast")
    assert resumed.done_files() == {"a.pdf"}
    resumed.record_file("b.pdf", "ok")  # ghi tiếp sau khi phục hồi
    resumed.save()
    resumed.close()

    again = ssp.SecretScanProgress.load(FOLDER, "fast")
    assert again.done_files() == {"a.pdf", "b.pdf"}


def test_clear_all_removes_journal_and_registry() -> None:
    prog = _make()
    prog.record_file("a.pdf", "ok")
    prog.save()
    reg = _reg()
    reg.record(r"D:\a\c.pdf", 1, 1.0, "fast", VER, MATCH)
    reg.save()
    directory = ssp.progress_dir()
    before = os.listdir(directory)
    assert any(n.startswith("secret_scan_") for n in before)
    assert any(n.startswith("file_registry") for n in before)

    # Như màn hình: đóng handle cuối lượt quét rồi mới xóa được trên Windows.
    prog.close()
    reg.close()
    removed = ssp.clear_all()

    # Lock identities must survive cleanup; only the history is removed.
    locks = {n for n in before if n.endswith((".ownerlock", ".writerlock"))}
    assert removed == len(before) - len(locks)
    assert set(os.listdir(directory)) == locks
    assert ssp.SecretScanProgress.load(FOLDER, "fast") is None
    assert ssp.FileRegistry.load().lookup(r"D:\a\c.pdf", 1, 1.0, "fast", VER) is None


@pytest.mark.parametrize("tail", [
    b'{"t":',
    b'{"keyword":"\xe1',
    b'{"keyword":"\xe1\n',
    b'{"t":"r"}',
    b'{broken\n',
])
@pytest.mark.parametrize("repair_fails", [False, True])
def test_registry_torn_tail_then_positive_update_survives_reload(
    tmp_path, monkeypatch, tail, repair_fails,
):
    source = str(tmp_path / "a.pdf")
    reg = ssp.FileRegistry.load()
    reg.record(source, 10, 1.0, "fast", VER, [])
    reg.save()
    reg.close()
    path = Path(ssp.registry_path())
    damaged = path.read_bytes() + tail
    path.write_bytes(damaged)

    def fail_compact(self):
        raise OSError("injected repair failure")

    with monkeypatch.context() as fault:
        if repair_fails:
            fault.setattr(ssp.FileRegistry, "_compact", fail_compact)
        reg = ssp.FileRegistry.load()
    try:
        assert reg.lookup(source, 10, 1.0, "fast", VER) == []
        if repair_fails:
            assert reg.poisoned
            assert path.read_bytes() == damaged
            with pytest.raises(ssp.WriterPoisonedError):
                reg.record(source, 10, 1.0, "fast", VER, MATCH)
            assert reg.recover_writer()
        reg.record(source, 10, 1.0, "fast", VER, MATCH,
                   status="confirmed_positive")
        reg.save()
    finally:
        reg.close()
    loaded = ssp.FileRegistry.load()
    try:
        assert loaded.lookup_with_status(source, 10, 1.0, "fast", VER) == (
            MATCH, "confirmed_positive",
        )
        assert any(p.read_bytes() == damaged
                   for p in path.parent.glob(path.name + ".corrupt-*"))
    finally:
        loaded.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows owner locks")
def test_registry_readonly_does_not_repair_torn_tail():
    owner = ssp.FileRegistry.load()
    try:
        owner.record(FOLDER + r"\a.pdf", 1, 1.0, "fast", VER, [])
        owner.save()
        owner._writer.close_fd_only()
        path = Path(ssp.registry_path())
        damaged = path.read_bytes() + b'{"t":'
        path.write_bytes(damaged)
        view = ssp.FileRegistry.load()
        try:
            assert view.readonly
            assert view.lookup(FOLDER + r"\a.pdf", 1, 1.0, "fast", VER) == []
            assert not view.recover_writer()
            assert path.read_bytes() == damaged
            assert not list(path.parent.glob(path.name + ".corrupt-*"))
        finally:
            view.close()
    finally:
        owner.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows owner locks")
def test_clear_preserves_registry_staging_and_unrelated_files():
    owner = ssp.FileRegistry.load()
    try:
        owner.record(FOLDER + r"\a.pdf", 1, 1.0, "fast", VER, [])
        owner.save()
        directory = Path(ssp.progress_dir())
        protected = [directory / "file_registry.jsonl.tmp",
                     directory / "not_secret_marks.json",
                     directory / "unrelated.json"]
        for path in protected:
            path.write_bytes(b"keep")
        assert ssp.clear_all() == 0
        assert all(path.read_bytes() == b"keep" for path in protected)
        assert Path(ssp.registry_path()).exists()
    finally:
        owner.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows owner locks")
@pytest.mark.parametrize("cleaner", ["clear", "prune"])
@pytest.mark.parametrize("alias", ["journal", "legacy", "tmp"])
def test_cleanup_preserves_all_aliases_of_active_owner(cleaner, alias):
    prog = _make()
    try:
        path = {
            "journal": ssp.journal_path(FOLDER, "fast"),
            "legacy": ssp.legacy_journal_path(FOLDER, "fast"),
            "tmp": ssp.journal_path(FOLDER, "fast") + ".tmp",
        }[alias]
        if alias != "journal":
            Path(path).write_bytes(b"staging or legacy data")
        original = Path(path).read_bytes()
        stale = time.time() - 40 * 86400
        os.utime(path, (stale, stale))
        if cleaner == "clear":
            ssp.clear_all()
        else:
            ssp.prune_stale()
        assert Path(path).read_bytes() == original
    finally:
        prog.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows owner locks")
@pytest.mark.parametrize("kind", ["clear", "prune", "registry"])
@pytest.mark.parametrize("delete_fails", [False, True])
def test_cleanup_holds_lease_at_actual_delete_boundary(
    tmp_path, monkeypatch, kind, delete_fails,
):
    if kind == "registry":
        reg = ssp.FileRegistry.load()
        reg.record(str(tmp_path / "a.pdf"), 1, 1.0, "fast", VER, [])
        reg.save()
        reg.close()
        target = ssp.registry_path()
    else:
        prog = _make()
        prog.save()
        prog.close()
        target = ssp.journal_path(FOLDER, "fast")
    stale = time.time() - 40 * 86400
    os.utime(target, (stale, stale))
    real_remove = os.remove
    child_states = []
    code = """
import json, sys
from scanindex.core import secret_scan_progress as s
s.progress_dir = lambda: sys.argv[1]
obj = s.FileRegistry.load() if sys.argv[3] == 'registry' else s.SecretScanProgress.load(sys.argv[2], 'fast')
print(json.dumps({'blocked': obj.readonly if sys.argv[3] == 'registry' else obj.foreign}))
obj.close()
"""

    def remove(path, *args, **kwargs):
        if os.path.normcase(str(path)) == os.path.normcase(target):
            result = subprocess.run(
                [sys.executable, "-c", code, ssp.progress_dir(), FOLDER, kind],
                cwd=str(Path(__file__).resolve().parents[1]),
                capture_output=True, text=True, timeout=15, check=True,
            )
            child_states.append(json.loads(result.stdout))
            if delete_fails:
                raise OSError("injected delete failure")
        return real_remove(path, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(ssp.os, "remove", remove)
        if kind == "prune":
            assert ssp.prune_stale() == int(not delete_fails)
        else:
            assert ssp.clear_all() == int(not delete_fails)
    assert child_states == [{"blocked": True}]
    assert os.path.exists(target) is delete_fails
    # The cleaner also releases its lease after finishing.
    obj = (ssp.FileRegistry.load() if kind == "registry" else _make())
    try:
        assert not (obj.readonly if kind == "registry" else obj.foreign)
    finally:
        obj.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows owner locks")
def test_failed_legacy_migration_recovery_retains_owner(monkeypatch):
    legacy = Path(ssp.legacy_journal_path(FOLDER, "fast"))
    legacy.parent.mkdir(parents=True)
    legacy.write_text(json.dumps({
        "t": "h", "v": 1, "folder": FOLDER, "mode": "fast",
    }) + '\n' + json.dumps({"t": "f", "p": "a.pdf", "s": "ok"}) + '\n',
                      encoding="utf-8")

    def fail_compact(self):
        raise OSError("injected migration failure")

    with monkeypatch.context() as fault:
        fault.setattr(ssp.SecretScanProgress, "_compact", fail_compact)
        prog = ssp.SecretScanProgress.load(FOLDER, "fast")
    try:
        assert prog.poisoned
        assert prog._owner_fh is not None
        assert prog.recover_writer()
        foreign = ssp.SecretScanProgress.load(FOLDER, "fast")
        try:
            assert foreign.foreign
            assert not foreign.recover_writer()
        finally:
            foreign.close()
        prog.record_file("b.pdf", "ok")
        prog.save()
    finally:
        prog.close()
    assert not prog.recover_writer()  # A closed object's RAM has no ownership.
    loaded = ssp.SecretScanProgress.load(FOLDER, "fast")
    try:
        assert not loaded.foreign
        assert loaded.done_files() == {"a.pdf", "b.pdf"}
    finally:
        loaded.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows owner locks")
def test_load_read_error_releases_probe_owner(monkeypatch):
    prog = _make()
    prog.save()
    prog.close()
    with monkeypatch.context() as fault:
        fault.setattr(ssp, "_read_jsonl_lines", lambda path: (None, True))
        with pytest.raises(ssp.JournalReadError):
            ssp.SecretScanProgress.load(FOLDER, "fast")
    loaded = ssp.SecretScanProgress.load(FOLDER, "fast")
    try:
        assert loaded is not None and not loaded.foreign
    finally:
        loaded.close()


def test_kie_same_run_dedup_keeps_single_future(tmp_path):
    from scanindex.core import secret_scan_kie as sk

    canonical = tmp_path / "canonical.json"
    canonical.write_text("{}", encoding="utf-8")
    started, release = threading.Event(), threading.Event()
    calls, results = [], []

    def job(payload):
        calls.append(payload)
        started.set()
        assert release.wait(10)
        return {"status": "ready", "fields_by_source": {}}

    coord = sk.KieCoordinator(
        processes=1, executor_factory=lambda n: ThreadPoolExecutor(max_workers=n),
        job_fn=job,
    )
    payload = {"canonical_path": str(canonical), "selected_ordinals": [1, 0],
               "model_fp": "same", "run_id": "active"}
    try:
        assert coord.submit(payload, results.append)[0]
        assert started.wait(5)
        assert coord.submit({**payload, "selected_ordinals": [0, 1]}, results.append)[0]
        release.set()
        assert coord.wait_all(timeout=10)
    finally:
        release.set()
        coord.shutdown(wait=True)
    assert len(calls) == 1
    assert len(results) == 2
    assert all(result["status"] == "ready" for result in results)


@pytest.mark.parametrize("same_run,credit_full", [(False, False), (True, False), (False, True)])
def test_kie_cancelled_future_cannot_take_new_subscriber(tmp_path, same_run, credit_full):
    from scanindex.core import secret_scan_kie as sk
    from scanindex.core.ocr import direct_engine as de

    canonical = tmp_path / "canonical.json"
    canonical.write_text("{}", encoding="utf-8")
    started, release = threading.Event(), threading.Event()
    calls, old_results, new_results = [], [], []

    def job(payload):
        calls.append(payload["run_id"])
        started.set()
        assert release.wait(10)
        return {"status": "ready", "fields_by_source": {}}

    coord = sk.KieCoordinator(
        processes=1, executor_factory=lambda n: ThreadPoolExecutor(max_workers=n),
        job_fn=job,
    )
    old = {"canonical_path": str(canonical), "selected_ordinals": [0],
           "model_fp": "same", "run_id": "old"}
    new = {**old, "run_id": "old" if same_run else "resumed"}
    refused = same_run or credit_full
    try:
        assert coord.submit(old, old_results.append)[0]
        assert started.wait(5)
        coord.cancel_run("old")
        if credit_full:
            coord.max_outstanding = 1
        accepted, reason = coord.submit(new, new_results.append)
        assert accepted is not refused
        if refused:
            assert reason
        assert not coord.wait_all(timeout=0.01)
        assert de._has_live_input_under(de._norm_path_key(str(canonical)))
        release.set()
        assert coord.wait_all(timeout=10)
    finally:
        release.set()
        coord.shutdown(wait=True)
    assert old_results[0]["error_code"] == "cancelled"
    assert calls == (["old"] if refused else ["old", "resumed"])
    assert new_results == ([] if refused else [
        {"status": "ready", "fields_by_source": {}},
    ])
    assert not de._has_live_input_under(de._norm_path_key(str(canonical)))


# ── R3-01: append registry lỗi phải rollback RAM + cắt dòng ghi dở ────────

def test_registry_record_append_failure_rolls_back_ram(tmp_path, monkeypatch) -> None:
    """R3-01: append event 'r' lỗi MỘT lần → record phải NÂM lỗi (không nuốt),
    RAM trả về đúng trạng thái đĩa (entry cũ nguyên vẹn khi replace / không
    có entry mới khi ghi lần đầu), dòng ghi dở được cắt sạch; retry sau đó
    ghi bền vững và reload đọc được."""
    real_write = os.write
    state = {"fail_next": False}

    def flaky_write(fd, data):
        if state["fail_next"]:
            state["fail_next"] = False
            real_write(fd, data[:5])  # ghi DỞ 5 byte rồi lỗi (mô phỏng mất
            raise OSError("injected registry append failure")  # điện giữa dòng)
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", flaky_write)

    reg = _reg()
    path = str(tmp_path / "a.pdf")
    open(path, "wb").write(b"x")
    st = os.stat(path)

    # Entry cũ có sẵn (kịch bản replace): lỗi → phải trả về entry CŨ.
    reg.record(path, st.st_size, st.st_mtime, "fast", VER, [{"m": 1}])
    reg.save()
    state["fail_next"] = True
    with pytest.raises(OSError):
        reg.record(path, st.st_size, st.st_mtime, "fast", "new-ver", [{"m": 2}])
    assert reg.lookup(path, st.st_size, st.st_mtime, "fast", "new-ver") is None, (
        "append lỗi → RAM không được giữ entry mới chưa bền vững"
    )
    assert reg.lookup(path, st.st_size, st.st_mtime, "fast", VER) == [{"m": 1}], (
        "replace: entry cũ phải nguyên vẹn sau khi append mới lỗi"
    )

    # Ghi lần đầu (chưa có entry cũ): lỗi → không được có entry ma trong RAM.
    path2 = str(tmp_path / "b.pdf")
    open(path2, "wb").write(b"y")
    st2 = os.stat(path2)
    state["fail_next"] = True
    with pytest.raises(OSError):
        reg.record(path2, st2.st_size, st2.st_mtime, "fast", VER, MATCH)
    assert reg.lookup(path2, st2.st_size, st2.st_mtime, "fast", VER) is None

    # Retry hết lỗi (fault đã tự tắt sau khi bắn một lần) → bền vững;
    # file phải là JSONL sạch (không đuôi hỏng). LƯU Ý: không gọi
    # monkeypatch.undo() giữa test — nó tắt luôn fixture _progress_dir.
    reg.record(path, st.st_size, st.st_mtime, "fast", "new-ver", [{"m": 2}])
    reg.record(path2, st2.st_size, st2.st_mtime, "fast", VER, MATCH)
    reg.save()
    reg.close()

    reloaded = ssp.FileRegistry.load()
    assert reloaded.lookup(path, st.st_size, st.st_mtime, "fast", "new-ver") == [{"m": 2}]
    assert reloaded.lookup(path2, st2.st_size, st2.st_mtime, "fast", VER) == MATCH
    reloaded.close()
    with open(ssp.registry_path(), encoding="utf-8") as f:
        for raw in f:
            if raw.strip():
                json.loads(raw)  # dòng dở sẽ ném JSONDecodeError


# ── R3-06: commit thay thế theo bucket, không duyệt lại toàn bộ matches ───

def test_commit_replace_file_order_matches_legacy_flat_append(tmp_path) -> None:
    """Thay bucket phải tái tạo đúng thứ tự của bản append phẳng: [a1, b1]
    → replace a → [b1, a2] (kết quả mới nối CUỐI như cũ), và thứ tự sống
    sót qua save/reload (replay rpf) giống hệt."""
    folder = str(tmp_path / "kho")
    os.makedirs(folder, exist_ok=True)
    a = os.path.join(folder, "a.pdf")
    b = os.path.join(folder, "b.pdf")
    a1 = {"source_path": a, "relative_path": "a.pdf", "keyword": "MẬT",
          "page_number": 1}
    a2 = dict(a1, keyword="TỐI MẬT")
    b1 = {"source_path": b, "relative_path": "b.pdf", "keyword": "MẬT",
          "page_number": 1}

    prog = _make(folder=folder)
    prog.record_matches([a1, b1])
    prog.commit_replace_file("a.pdf", ssp._norm_path(a), [a2])
    assert prog.matches == [b1, a2], (
        f"phải giữ semantics nối-cuối của bản cũ (thấy {prog.matches})"
    )
    prog.save()
    prog.close()

    loaded = ssp.SecretScanProgress.load(folder, "fast")
    assert loaded is not None
    assert loaded.matches == [b1, a2]
    loaded.discard()


def test_commit_replace_file_no_full_matches_rescan(tmp_path, monkeypatch) -> None:
    """R3-06: 128 commit file mới sạch trên nền 100 file có sẵn (200 match)
    phải O(file mới) — KHÔNG chuẩn hóa lại toàn bộ matches trong khóa chung
    mỗi commit (bản cũ: ≥ 128 × 200 lần `_norm_path`)."""
    folder = str(tmp_path / "kho")
    os.makedirs(folder, exist_ok=True)
    prog = _make(folder=folder)
    for i in range(100):
        p = os.path.join(folder, f"old{i}.pdf")
        prog.record_file(f"old{i}.pdf", "ok")
        prog.record_matches([
            {"source_path": p, "relative_path": f"old{i}.pdf",
             "keyword": "MẬT", "page_number": 1},
            {"source_path": p, "relative_path": f"old{i}.pdf",
             "keyword": "TỐI MẬT", "page_number": 2},
        ])

    real_norm = ssp._norm_path
    count = {"n": 0}

    def counting_norm(p):
        count["n"] += 1
        return real_norm(p)

    monkeypatch.setattr(ssp, "_norm_path", counting_norm)
    for i in range(128):
        p = os.path.join(folder, f"new{i}.pdf")
        prog.commit_replace_file(f"new{i}.pdf", real_norm(p), [])
    monkeypatch.undo()

    # Cũ: mỗi commit duyệt toàn bộ matches → ≥ 128 × 200 = 25.600 lượt gọi.
    # Mới: O(1)/commit (bucket key có sẵn) + một vài lượt của test.
    assert count["n"] < 500, (
        f"commit phải thay đúng bucket, không duyệt toàn bộ matches "
        f"(thấy {count['n']} lượt _norm_path)"
    )
    assert prog.stats()[3] == 200, "file mới sạch không được thêm/bớt match"
    # Replace file CÓ kết quả cũ vẫn phải thay đúng bucket của riêng nó.
    prog.commit_replace_file(
        "old0.pdf", real_norm(os.path.join(folder, "old0.pdf")),
        [{"source_path": os.path.join(folder, "old0.pdf"),
          "relative_path": "old0.pdf", "keyword": "TUYỆT MẬT", "page_number": 1}],
    )
    assert prog.stats()[3] == 199, "thay 2 match cũ bằng 1 match mới"
    keywords_old0 = [
        d["keyword"] for d in prog.matches
        if d["relative_path"] == "old0.pdf"
    ]
    assert keywords_old0 == ["TUYỆT MẬT"]
    prog.discard()


def test_run_history_append_read_and_clear(tmp_path) -> None:
    """Sổ đợt quét hoàn tất: ghi/đọc theo thư mục, đúng mode + số liệu,
    và clear_all() (nút Xóa lịch sử) dọn cả sổ."""
    folder_a = str(tmp_path / "kho_a")
    folder_b = str(tmp_path / "kho_b")
    ssp.append_run_history(
        folder_a, "thorough10", "2026-12-04T10:00:00",
        "2026-12-04T10:01:12", 12, 1, 2, 4, "1.1.27",
    )
    ssp.append_run_history(
        folder_a, "fast", "2026-12-04T11:00:00",
        "2026-12-04T11:00:05", 3, 0, 0, 0, "1.1.27",
    )
    ssp.append_run_history(
        folder_b, "fast", "2026-12-04T09:00:00",
        "2026-12-04T09:00:03", 5, 0, 1, 1, "1.1.27",
    )

    rows = ssp.run_history_for_folder(folder_a)
    assert [r["mode"] for r in rows] == ["fast", "thorough10"], (
        "mới nhất (started_at lớn hơn) phải đứng trước"
    )
    assert rows[1]["done"] == 12 and rows[1]["err"] == 1
    assert rows[1]["skip"] == 2 and rows[1]["found"] == 4
    assert rows[1]["av"] == "1.1.27"
    assert len(ssp.run_history_for_folder(folder_b)) == 1

    if os.name == "nt":
        # _root_identity dùng normcase — cách viết khác hoa/thường của cùng
        # thư mục phải ra cùng một định danh.
        assert len(ssp.run_history_for_folder(folder_a.upper())) == 2

    assert ssp.run_history_for_folder(str(tmp_path / "khong-ton-tai")) == []

    # Xóa lịch sử quét dọn CẢ sổ đợt hoàn tất (tiền tố secret_scan_).
    assert ssp.clear_all() > 0
    assert ssp.run_history_for_folder(folder_a) == []


def _append_history(folder=FOLDER, *, run_id="first"):
    return ssp.append_run_history(
        folder, "fast", "2026-12-04T10:00:00", "2026-12-04T10:01:00",
        1, 0, 0, 1, VER, run_id=run_id,
    )


@pytest.mark.parametrize("tail", [b'{"t":', b'{"folder":"\xe1', b'{broken\n', b'\xe1\n'])
def test_run_history_repairs_tail_and_preserves_valid_records(tail):
    assert _append_history()
    path = Path(ssp.run_history_path())
    damaged = path.read_bytes() + tail
    path.write_bytes(damaged)
    assert [r["run_id"] for r in ssp.run_history_for_folder(FOLDER)] == ["first"]
    assert _append_history(run_id="second")
    assert {r["run_id"] for r in ssp.run_history_for_folder(FOLDER)} == {"first", "second"}
    assert any(p.read_bytes() == damaged for p in path.parent.glob(path.name + ".corrupt-*"))
    assert path.read_bytes().endswith(b"\n")
    for raw in path.read_bytes().splitlines():
        json.loads(raw.decode("utf-8"))


def test_run_history_recovers_valid_lines_after_old_utf8_corruption():
    assert _append_history()
    path = Path(ssp.run_history_path())
    good_line = path.read_bytes()
    second_line = good_line.replace(b'"first"', b'"second"')
    path.write_bytes(good_line + b'{"folder":"\xe1\n' + second_line)
    assert _append_history(run_id="third")
    assert {r["run_id"] for r in ssp.run_history_for_folder(FOLDER)} == {"first", "second", "third"}


def test_run_history_repair_failure_does_not_append_behind_damage(monkeypatch):
    assert _append_history()
    path = Path(ssp.run_history_path())
    damaged = path.read_bytes() + b'{"t":'
    path.write_bytes(damaged)

    def fail_replace(*args):
        raise OSError("injected history repair failure")

    with monkeypatch.context() as fault:
        fault.setattr(ssp.os, "replace", fail_replace)
        assert not _append_history(run_id="second")
    assert path.read_bytes() == damaged
    assert _append_history(run_id="second")
    assert {r["run_id"] for r in ssp.run_history_for_folder(FOLDER)} == {"first", "second"}


def test_run_history_publish_is_idempotent_and_distinguishes_same_second_runs():
    assert _append_history()
    original = Path(ssp.run_history_path()).read_bytes()
    assert _append_history()
    assert Path(ssp.run_history_path()).read_bytes() == original
    assert _append_history(run_id="second")
    rows = ssp.run_history_for_folder(FOLDER)
    assert len(rows) == 2
    assert len({r["started_at"] for r in rows}) == 1


@pytest.mark.parametrize("old_header", [False, True])
def test_run_id_survives_replay_and_compaction(old_header):
    prog = _make()
    prog.save()
    identity = prog.run_id
    prog.close()
    if old_header:
        path = Path(ssp.journal_path(FOLDER, "fast"))
        header = json.loads(path.read_text(encoding="utf-8"))
        header.pop("rid")
        path.write_text(json.dumps(header) + "\n", encoding="utf-8")
    loaded = ssp.SecretScanProgress.load(FOLDER, "fast")
    try:
        if old_header:
            assert loaded.run_id.startswith("legacy-")
            identity = loaded.run_id
        assert loaded.run_id == identity
        loaded._compact()
    finally:
        loaded.close()
    again = ssp.SecretScanProgress.load(FOLDER, "fast")
    try:
        assert again.run_id == identity
    finally:
        again.close()
    fresh = _make()
    try:
        assert fresh.run_id != identity
    finally:
        fresh.close()


def test_legacy_completion_can_be_retried_without_duplicate_history():
    assert _append_history(run_id="")
    assert _append_history(run_id="legacy-stable-id")
    assert len(ssp.run_history_for_folder(FOLDER)) == 1


@pytest.mark.skipif(os.name != "nt", reason="Windows process locks")
def test_history_append_waits_for_prune_and_preserves_new_record(monkeypatch):
    from contextlib import contextmanager

    assert _append_history()
    path = ssp.run_history_path()
    stale = time.time() - 40 * 86400
    os.utime(path, (stale, stale))
    real_mtime, real_lease = os.path.getmtime, ssp._cleanup_lease
    blocked = threading.Event()
    published = []
    writer = None

    @contextmanager
    def observe_lease(candidate):
        with real_lease(candidate) as acquired:
            if threading.current_thread() is writer and not acquired:
                blocked.set()
            yield acquired

    def mtime(candidate):
        nonlocal writer
        observed = real_mtime(candidate)
        if candidate == path and writer is None:
            writer = threading.Thread(target=lambda: published.append(_append_history(run_id="second")))
            writer.start()
            assert blocked.wait(3)
        return observed

    try:
        with monkeypatch.context() as fault:
            fault.setattr(ssp, "_cleanup_lease", observe_lease)
            fault.setattr(ssp.os.path, "getmtime", mtime)
            assert ssp.prune_stale() == 1
            writer.join(5)
        assert not writer.is_alive()
        assert published == [True]
        assert [r["run_id"] for r in ssp.run_history_for_folder(FOLDER)] == ["second"]
    finally:
        if writer is not None:
            writer.join(5)


@pytest.mark.skipif(os.name != "nt", reason="Windows process locks")
def test_concurrent_history_publishers_keep_all_runs():
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda i: _append_history(run_id=f"run-{i}"), range(12)))
    assert all(results)
    assert {r["run_id"] for r in ssp.run_history_for_folder(FOLDER)} == {f"run-{i}" for i in range(12)}
