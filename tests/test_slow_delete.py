"""Xóa file theo nhịp: bucket chung, rmtree, dời sang rác + janitor."""
from __future__ import annotations

import os
import stat
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from scanindex.infra import slow_delete as sd  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_bucket(monkeypatch):
    """Mỗi test khởi đầu với bucket đầy; cuối test xả hết hàng đợi janitor."""
    with sd._cond:
        sd._tokens = 0.0
        sd._refilled_at = None
    yield
    sd.wait_drained(15)


def _fast(monkeypatch, rate: str = "1000") -> None:
    monkeypatch.setenv(sd.ENV_ENABLED, "1")
    monkeypatch.setenv(sd.ENV_RATE, rate)


def _make_tree(root, files: int = 30, subdirs: int = 3):
    for d in range(subdirs):
        sub = root / f"d{d}"
        sub.mkdir(parents=True)
        for i in range(files // subdirs):
            (sub / f"f{i}.bin").write_bytes(b"x")
    return root


# ── nhịp ──────────────────────────────────────────────────────────────

def test_disabled_deletes_without_pacing(tmp_path, monkeypatch):
    monkeypatch.setenv(sd.ENV_ENABLED, "0")
    tree = _make_tree(tmp_path / "cache", files=300)

    t0 = time.perf_counter()
    sd.rmtree(tree)

    assert not tree.exists()
    assert time.perf_counter() - t0 < 1.0
    assert sd._refilled_at is None  # không tiêu token nào
    with sd._cond:
        assert sd._tokens == 0.0


def test_bucket_allows_burst_then_paces(monkeypatch):
    _fast(monkeypatch, rate="20")

    t0 = time.perf_counter()
    for _ in range(20):
        sd.acquire()
    assert time.perf_counter() - t0 < 0.05  # burst 20 lượt: ngay lập tức

    t1 = time.perf_counter()
    sd.acquire()
    assert time.perf_counter() - t1 >= 0.03  # lượt 21: chờ ~1/20 giây


def test_shared_bucket_caps_total_rate_across_threads(monkeypatch):
    """Bốn luồng cùng xóa vẫn chỉ đạt đúng trần chung của tiến trình."""
    _fast(monkeypatch, rate="40")
    done: list[int] = []

    def work() -> None:
        for _ in range(20):
            sd.acquire()
            done.append(1)

    threads = [threading.Thread(target=work) for _ in range(4)]
    t0 = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed = time.perf_counter() - t0

    assert len(done) == 80
    # 80 lượt: 20 đầu miễn phí, 60 còn lại chia đúng 40/giây → ≥ 1.4 giây.
    assert elapsed >= 1.4


# ── cấu hình ──────────────────────────────────────────────────────────

def test_env_overrides_configure_and_rate_is_clamped(monkeypatch):
    monkeypatch.setattr(sd, "_configured", None)
    monkeypatch.delenv(sd.ENV_ENABLED, raising=False)
    monkeypatch.delenv(sd.ENV_RATE, raising=False)

    sd.configure(False, 5)
    assert sd.settings() == (False, 5)

    monkeypatch.setenv(sd.ENV_ENABLED, "1")
    monkeypatch.setenv(sd.ENV_RATE, "0")
    assert sd.settings() == (True, 1)  # env thắng configure(); rate tối thiểu 1
    monkeypatch.setenv(sd.ENV_RATE, "99999")
    assert sd.settings() == (True, 1000)
    monkeypatch.setenv(sd.ENV_RATE, "abc")
    assert sd.settings() == (True, sd.DEFAULT_RATE)


def test_ini_is_used_when_no_env_and_no_configure(tmp_path, monkeypatch):
    monkeypatch.setattr(sd, "_configured", None)
    monkeypatch.delenv(sd.ENV_ENABLED, raising=False)
    monkeypatch.delenv(sd.ENV_RATE, raising=False)
    from scanindex.infra import data_versioning
    ini = tmp_path / "settings.ini"
    monkeypatch.setattr(
        data_versioning, "get_active_settings_path", lambda: str(ini)
    )

    assert sd.settings() == (False, sd.DEFAULT_RATE)  # chưa có file → TẮT (full tốc)

    ini.write_text(
        "[RateLimit]\nEnabled = True\nDeleteRate = 7\n", encoding="utf-8"
    )
    # Kết quả được cache đến khi env/configure() đổi (như app thật: MainWindow
    # gọi configure() sau mỗi lần lưu) → xóa cache để đọc lại file.
    monkeypatch.setattr(sd, "_resolved", None)
    assert sd.settings() == (True, 7)


def test_legacy_general_keys_are_ignored(tmp_path, monkeypatch):
    """Key legacy [General] SlowDelete của bản cũ bị bỏ qua hoàn toàn:
    không còn tự bật nhịp xóa theo file settings cũ."""
    monkeypatch.setattr(sd, "_configured", None)
    monkeypatch.delenv(sd.ENV_ENABLED, raising=False)
    monkeypatch.delenv(sd.ENV_RATE, raising=False)
    from scanindex.infra import data_versioning
    ini = tmp_path / "settings.ini"
    monkeypatch.setattr(
        data_versioning, "get_active_settings_path", lambda: str(ini)
    )
    ini.write_text(
        "[General]\nSlowDelete = True\nSlowDeleteRate = 7\n", encoding="utf-8"
    )
    monkeypatch.setattr(sd, "_resolved", None)
    assert sd.settings() == (False, sd.DEFAULT_RATE)


# ── xóa đồng bộ ───────────────────────────────────────────────────────

def test_rmtree_paced_removes_nested_tree_with_read_only(tmp_path, monkeypatch):
    _fast(monkeypatch)
    tree = _make_tree(tmp_path / "cache", files=60)
    os.chmod(tree / "d0" / "f0.bin", stat.S_IREAD)

    sd.rmtree(tree)

    assert not tree.exists()


def test_remove_file_handles_read_only(tmp_path, monkeypatch):
    _fast(monkeypatch)
    p = tmp_path / "ro.bin"
    p.write_bytes(b"x")
    os.chmod(p, stat.S_IREAD)

    sd.remove_file(p)

    assert not p.exists()


def test_rmtree_strict_raises_like_shutil(tmp_path, monkeypatch):
    _fast(monkeypatch)
    tree = _make_tree(tmp_path / "cache", files=6)
    fh = open(tree / "d0" / "f0.bin", "rb")
    try:
        with pytest.raises(PermissionError):
            sd.rmtree(tree, ignore_errors=False)
    finally:
        fh.close()


def test_rmtree_does_not_follow_junctions(tmp_path, monkeypatch):
    if os.name != "nt":
        pytest.skip("junction chỉ có trên Windows")
    import _winapi

    _fast(monkeypatch)
    outside = _make_tree(tmp_path / "outside", files=6)
    tree = tmp_path / "cache"
    tree.mkdir()
    _winapi.CreateJunction(str(outside), str(tree / "link"))
    (tree / "a.bin").write_bytes(b"x")

    sd.rmtree(tree)

    assert not tree.exists()
    assert len(list(outside.rglob("*.bin"))) == 6


# ── dời sang rác rồi xóa ở nền ────────────────────────────────────────

def test_retire_tree_moves_whole_tree_then_janitor_deletes(tmp_path, monkeypatch):
    _fast(monkeypatch)
    monkeypatch.setenv("SCANINDEX_BASE_DIR", str(tmp_path / "app"))
    tree = _make_tree(tmp_path / "work" / "archive_abc", files=40)

    trash = sd.retire_tree(tree)

    assert trash is not None
    assert not tree.exists()  # biến mất ngay, bất kể bên trong có 40 file
    assert os.path.basename(os.path.dirname(trash)) == sd.TRASH_DIRNAME
    assert os.path.dirname(os.path.dirname(trash)) == str(tmp_path / "app" / "temp")
    assert sd.wait_drained(15)
    assert not os.path.exists(trash)
    assert not os.path.exists(tmp_path / "app" / "temp" / sd.TRASH_DIRNAME)


def test_retire_tree_blocked_by_open_handle(tmp_path, monkeypatch):
    _fast(monkeypatch)
    tree = _make_tree(tmp_path / "archive_abc", files=6)
    fh = open(tree / "d0" / "f0.bin", "rb")
    try:
        assert sd.retire_tree(tree, attempts=1) is None
        assert tree.exists()  # GIỮ NGUYÊN tại chỗ, không xóa gì cả

        # inplace_fallback: janitor xóa được gì xóa nấy ở nền.
        assert sd.rmtree_async(tree, inplace_fallback=True) is False
        assert sd.wait_drained(15)
        assert sorted(p.name for p in tree.rglob("*")) == ["d0", "f0.bin"]
    finally:
        fh.close()

    # Handle đã nhả → dời được ngay.
    assert sd.rmtree_async(tree, inplace_fallback=True) is True
    assert not tree.exists()


def test_rmtree_async_inplace_fallback_spares_files_written_afterwards(
    tmp_path, monkeypatch
):
    """Đường dẫn được tạo lại sử dụng: file ghi SAU lời gọi không bị janitor đụng."""
    _fast(monkeypatch)
    tree = _make_tree(tmp_path / "archive_abc", files=6)
    fh = open(tree / "d0" / "f0.bin", "rb")
    try:
        assert sd.rmtree_async(tree, inplace_fallback=True) is False
        (tree / "d0" / "moi.bin").write_bytes(b"new")
        (tree / "d0" / "d_moi").mkdir()
        (tree / "d0" / "d_moi" / "moi2.bin").write_bytes(b"new")

        assert sd.wait_drained(15)

        assert sorted(str(p.relative_to(tree)) for p in tree.rglob("*")) == [
            os.path.join("d0"),
            os.path.join("d0", "d_moi"),
            os.path.join("d0", "d_moi", "moi2.bin"),
            os.path.join("d0", "f0.bin"),
            os.path.join("d0", "moi.bin"),
        ]
    finally:
        fh.close()


def test_rmtree_async_keeps_tree_when_retire_fails_without_fallback(
    tmp_path, monkeypatch
):
    _fast(monkeypatch)
    tree = _make_tree(tmp_path / "archive_abc", files=6)
    fh = open(tree / "d0" / "f0.bin", "rb")
    try:
        assert sd.rmtree_async(tree) is False
        assert len(list(tree.rglob("*.bin"))) == 6  # không file nào bị xóa
        assert sd.wait_drained(5)  # và không gì được đưa vào hàng đợi
    finally:
        fh.close()


def test_rmtree_reusable_falls_back_to_sync_paced_delete(tmp_path, monkeypatch):
    """Caller cần đường dẫn trống ngay: dời không được thì xóa tại chỗ, chặn đến xong."""
    _fast(monkeypatch)
    tree = _make_tree(tmp_path / "build", files=6)
    fh = open(tree / "d0" / "f0.bin", "rb")
    try:
        sd.rmtree_reusable(tree)
        assert sorted(p.name for p in tree.rglob("*")) == ["d0", "f0.bin"]
    finally:
        fh.close()

    sd.rmtree_reusable(tree)

    assert not tree.exists()


def test_retire_refuses_trash_dir_and_missing_path(tmp_path, monkeypatch):
    _fast(monkeypatch)
    trash = tmp_path / sd.TRASH_DIRNAME
    trash.mkdir()
    (trash / "x.bin").write_bytes(b"x")

    assert sd.retire_tree(trash) is None
    assert (trash / "x.bin").exists()
    assert sd.retire_tree(tmp_path / "khong-ton-tai") is None


def test_resume_trash_roots_enqueues_leftovers(tmp_path, monkeypatch):
    _fast(monkeypatch)
    monkeypatch.setenv("SCANINDEX_BASE_DIR", str(tmp_path / "app"))
    old = tmp_path / "app" / "temp" / sd.TRASH_DIRNAME / "20260101_000000_1_abcd_archive_old"
    _make_tree(old, files=6)

    sd.resume_trash_roots()

    assert sd.wait_drained(15)
    assert not old.exists()
