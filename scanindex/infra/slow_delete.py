"""Giới hạn tốc độ xóa file để app không bị block.

Xóa dồn dập rất nhiều file trong thời gian ngắn là hành vi dễ khiến app bị
chặn đột ngột. Đo thực tế: các đường dẫn dọn cache của app xóa khoảng
10.000 file/giây, nên dọn cache sau crash hay xóa hàng loạt file mật đều rơi
vào trường hợp này.

Khi bật "xóa chậm", mọi thao tác xóa của app đi qua MỘT bucket chung
của toàn tiến trình: nhiều luồng cùng xóa vẫn cộng dồn vào một nhịp. Cây thư
mục lớn không bị xóa tại chỗ ngay: cả thư mục được đổi tên sang thư mục rác
(một thao tác, bất kể bên trong có bao nhiêu file) rồi janitor ở nền xóa dần.

Bật/tắt và nhịp xóa nằm chung mục ``[RateLimit]`` (Enabled / DeleteRate)
với các nhịp kiểm tra file khác — tab Cài đặt, một công tắc duy nhất,
mặc định TẮT: chạy full tốc; người dùng bị block thì vào bật. Key legacy
``[General] SlowDelete`` / ``SlowDeleteRate`` của bản cũ bị bỏ qua.
Biến môi trường ``SCANINDEX_SLOW_DELETE`` / ``SCANINDEX_SLOW_DELETE_RATE``
(nếu đặt) đè mọi nguồn — dùng khi đo đạc/xử sự cố.
"""
from __future__ import annotations

import configparser
import logging
import os
import queue
import secrets
import shutil
import stat
import tempfile
import threading
import time

logger = logging.getLogger(__name__)

ENV_ENABLED = "SCANINDEX_SLOW_DELETE"
ENV_RATE = "SCANINDEX_SLOW_DELETE_RATE"

# 20 file/giây là điểm xuất phát, hiệu chỉnh trên máy thật qua tab Cài đặt
# hoặc biến môi trường.
DEFAULT_RATE = 20
MIN_RATE = 1
MAX_RATE = 1000
TRASH_DIRNAME = ".scanindex_trash"

# Đổi tên thất bại thường chỉ là handle tạm (file vừa ghi còn đang được mở) →
# thử lại với khoảng chờ nhân đôi: 0.08 + 0.16 + 0.32 giây.
_RENAME_ATTEMPTS = 4
_RENAME_RETRY_DELAY = 0.08

_lock = threading.RLock()
_cond = threading.Condition(_lock)
_tokens = 0.0
_refilled_at: float | None = None   # None = bucket chưa dùng lần nào → khởi đầu đầy
_configured: tuple[bool, int] | None = None
_env_seen: tuple[str | None, str | None] | None = None
_resolved: tuple[bool, int] | None = None

_queue: "queue.Queue[tuple]" = queue.Queue()   # ("tree", path, key) | ("snapshot", files, dirs, root, key)
_queued: set[str] = set()
_janitor: threading.Thread | None = None


# ── cấu hình ──────────────────────────────────────────────────────────

def clamp_rate(value) -> int:
    """Ép về số nguyên trong khoảng ``MIN_RATE..MAX_RATE``; lỗi → ``DEFAULT_RATE``."""
    try:
        rate = int(str(value).strip())
    except (TypeError, ValueError):
        return DEFAULT_RATE
    return max(MIN_RATE, min(MAX_RATE, rate))


def _env() -> tuple[str | None, str | None]:
    return os.environ.get(ENV_ENABLED), os.environ.get(ENV_RATE)


def _read_ini() -> tuple[bool | None, int | None]:
    """Đọc bật/nhịp xóa từ mục ``[RateLimit]`` (Enabled + DeleteRate — cùng
    một công tắc "Giới hạn tốc độ thao tác file" trên tab Cài đặt điều khiển
    cả nhịp xóa lẫn nhịp kiểm tra file); ``(None, None)`` nghĩa là không có
    mục này/không đọc được. Key legacy ``[General] SlowDelete`` của bản cũ
    bị bỏ qua hoàn toàn — công tắc mặc định tắt cho mọi người."""
    try:
        from scanindex.infra.data_versioning import get_active_settings_path
        path = get_active_settings_path()
        if not os.path.isfile(path):
            return None, None
        parser = configparser.ConfigParser()
        if not parser.read(path, encoding="utf-8") or "RateLimit" not in parser:
            return None, None
        enabled = parser.getboolean("RateLimit", "Enabled", fallback=None)
        raw_rate = parser.get("RateLimit", "DeleteRate", fallback=None)
        rate = None if raw_rate is None or not raw_rate.strip() else clamp_rate(raw_rate)
        return enabled, rate
    except Exception:
        return None, None


def settings() -> tuple[bool, int]:
    """``(bật, số file xóa tối đa mỗi giây)`` đang hiệu lực.

    Thứ tự ưu tiên: biến môi trường > ``configure()`` > settings.ini > mặc
    định. Mặc định TẮT — full tốc; người dùng bị block thì bật trong tab
    Cài đặt (công tắc "Giới hạn tốc độ thao tác file").
    """
    global _env_seen, _resolved
    env = _env()
    with _lock:
        if env != _env_seen:
            _env_seen = env
            _resolved = None
        if _resolved is not None:
            return _resolved
    ini_enabled, ini_rate = _read_ini()
    enabled = bool(ini_enabled)
    rate = DEFAULT_RATE if ini_rate is None else ini_rate
    if _configured is not None:
        enabled, rate = _configured
    if env[0] is not None and env[0].strip():
        enabled = env[0].strip().lower() not in {"0", "false", "off", "no"}
    if env[1] is not None and env[1].strip():
        rate = clamp_rate(env[1])
    resolved = (enabled, rate)
    with _lock:
        _resolved = resolved
    return resolved


def configure(enabled: bool, rate_per_sec: int) -> None:
    """Đặt cấu hình từ UI — MainWindow gọi sau khi load/lưu settings."""
    global _configured, _resolved, _tokens
    with _cond:
        _configured = (bool(enabled), clamp_rate(rate_per_sec))
        _resolved = None
        _tokens = min(_tokens, _burst(_configured[1]))
        _cond.notify_all()


def is_enabled() -> bool:
    return settings()[0]


# ── nhịp xóa ──────────────────────────────────────────────────────────

def _burst(rate: int) -> int:
    """Số lượt xóa được phép chạy liền không cần chờ (một giây, trần 20)."""
    return max(1, min(rate, 20))


def acquire() -> None:
    """Chờ đến lượt xóa MỘT file/thư mục. Mọi luồng dùng chung một bucket."""
    global _tokens, _refilled_at
    with _cond:
        enabled, rate = settings()
        if not enabled:
            return
        limit = float(_burst(rate))
        while True:
            now = time.monotonic()
            if _refilled_at is None:
                _tokens = limit
            else:
                _tokens = min(limit, _tokens + (now - _refilled_at) * rate)
            _refilled_at = now
            if _tokens >= 1.0:
                _tokens -= 1.0
                return
            _cond.wait((1.0 - _tokens) / rate)


# ── xóa đồng bộ ────────────────────────────────────────────────────────

def _extended_path(path: str) -> str | None:
    """Dạng ``\\\\?\\`` cho đường dẫn dài; None khi không dùng được."""
    if os.name != "nt" or path.startswith("\\\\?\\"):
        return None
    if path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + path[2:]
    if os.path.isabs(path):
        return "\\\\?\\" + os.path.normpath(path)
    return None


def _fs(func, path: str):
    """Gọi hàm filesystem; lỗi thì thử lại qua tiền tố đường dẫn dài."""
    try:
        return func(path)
    except OSError:
        extended = _extended_path(path)
        if extended is None:
            raise
        return func(extended)


def _is_junction(path: str) -> bool:
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is not None:
        return isjunction(path)
    try:
        return bool(os.lstat(path).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    except (OSError, AttributeError):
        return False


def _entry_is_junction(entry: os.DirEntry) -> bool:
    check = getattr(entry, "is_junction", None)
    return bool(check()) if check is not None else False


def _make_writable(path: str) -> None:
    try:
        os.chmod(path, stat.S_IWRITE)
    except OSError:
        pass


class _Abort(Exception):
    """Mang lỗi ra khỏi đệ quy để báo đúng MỘT lần."""

    def __init__(self, exc: BaseException):
        super().__init__()
        self.exc = exc


def _remove_one(path: str, report) -> None:
    """Xóa MỘT file/link theo nhịp; read-only thì gỡ thuộc tính rồi thử lại."""
    acquire()
    try:
        _fs(os.remove, path)
    except PermissionError:
        _make_writable(path)
        try:
            _fs(os.remove, path)
        except OSError as exc:
            report(os.remove, path, exc)
    except OSError as exc:
        report(os.remove, path, exc)


def _rmdir_one(path: str, report) -> None:
    acquire()
    try:
        _fs(os.rmdir, path)
    except PermissionError:
        _make_writable(path)
        try:
            _fs(os.rmdir, path)
        except OSError as exc:
            report(os.rmdir, path, exc)
    except OSError as exc:
        report(os.rmdir, path, exc)


def _rmtree_paced(path: str, report) -> None:
    try:
        with os.scandir(path) as it:
            entries = list(it)
    except OSError as exc:
        report(os.scandir, path, exc)
        return
    for entry in entries:
        child = entry.path
        try:
            if _entry_is_junction(entry):
                # Junction: chỉ gỡ link, tuyệt nhiên không đi vào đích.
                # (is_dir(follow_symlinks=False) vẫn trả True cho junction.)
                _rmdir_one(child, report)
            elif entry.is_dir(follow_symlinks=False):
                _rmtree_paced(child, report)
            else:
                _remove_one(child, report)
        except OSError as exc:
            report(entry.is_dir, child, exc)
    _rmdir_one(path, report)


def remove_file(path) -> None:
    """``os.remove`` có nhịp: file read-only được gỡ thuộc tính rồi xóa."""
    def _raise(func, target: str, exc: OSError) -> None:
        raise _Abort(exc)

    p = os.path.abspath(os.fspath(path))
    try:
        _remove_one(p, _raise)
    except _Abort as abort:
        raise abort.exc


def rmtree(path, ignore_errors: bool = True, onerror=None) -> None:
    """Thay ``shutil.rmtree``: tắt xóa chậm thì y hệt; bật thì xóa từng file
    theo nhịp và chặn caller đến khi xóa xong — chỉ dùng trên luồng nền."""
    path = os.fspath(path)
    if not is_enabled():
        if onerror is None:
            shutil.rmtree(path, ignore_errors=ignore_errors)
        else:
            shutil.rmtree(path, ignore_errors=ignore_errors, onerror=onerror)
        return

    def report(func, target: str, exc: OSError) -> None:
        if onerror is not None:
            try:
                onerror(func, target, (type(exc), exc, exc.__traceback__))
            except _Abort:
                raise
            except BaseException as callback_exc:
                raise _Abort(callback_exc) from None
        elif not ignore_errors:
            raise _Abort(exc) from None

    try:
        if _is_junction(path):
            _rmdir_one(path, report)
        elif os.path.islink(path):
            _remove_one(path, report)
        else:
            _rmtree_paced(path, report)
    except _Abort as abort:
        raise abort.exc


# ── dời sang rác rồi xóa ở nền ─────────────────────────────────────────

def _trash_in(directory: str) -> str:
    return os.path.join(directory, TRASH_DIRNAME)


def _trash_roots(path: str) -> list[str]:
    """Thư mục rác để thử, theo thứ tự ưu tiên: temp của app (giữ thư mục
    của người dùng sạch), rồi cạnh chính cây bị dời (chắc chắn cùng ổ)."""
    candidates: list[str] = []
    try:
        from scanindex.infra.paths import get_base_dir
        candidates.append(_trash_in(os.path.join(get_base_dir(), "temp")))
    except Exception:
        pass
    candidates.append(_trash_in(os.path.dirname(path)))
    ordered: list[str] = []
    seen: set[str] = set()
    for root in candidates:
        key = os.path.normcase(os.path.abspath(root))
        if key not in seen:
            seen.add(key)
            ordered.append(root)
    return ordered


def _start_janitor_locked() -> None:
    """Bật janitor nếu chưa chạy (caller phải giữ ``_lock``)."""
    global _janitor
    if _janitor is None or not _janitor.is_alive():
        _janitor = threading.Thread(
            target=_janitor_loop, daemon=True, name="slow-delete-janitor"
        )
        _janitor.start()


def _enqueue(path: str) -> None:
    """Xóa trọn cây ``path`` ở nền (dành cho mục nằm trong rác)."""
    key = os.path.normcase(os.path.abspath(path))
    with _lock:
        if key in _queued:
            return
        _queued.add(key)
        _queue.put(("tree", path, key))
        _start_janitor_locked()


def _enqueue_siblings(trash_root: str) -> int:
    """Đưa rác còn sót trong ``trash_root`` (từ lần chạy trước) vào hàng đợi."""
    try:
        names = os.listdir(trash_root)
    except OSError:
        return 0
    for name in names:
        _enqueue(os.path.join(trash_root, name))
    return len(names)


def _snapshot_tree(path: str) -> tuple[list[str], list[str]]:
    """Chụp mọi file và thư mục dưới ``path`` (không đi vào junction/symlink)."""
    files: list[str] = []
    dirs: list[str] = []

    def walk(current: str) -> None:
        try:
            with os.scandir(current) as it:
                entries = list(it)
        except OSError:
            return
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False) and not _entry_is_junction(entry):
                    dirs.append(entry.path)
                    walk(entry.path)
                else:
                    files.append(entry.path)
            except OSError:
                pass

    walk(path)
    return files, dirs


def _enqueue_snapshot(path: str) -> None:
    """Xóa ở nền đúng những gì có trong ``path`` NGAY LÚC NÀY.

    Janitor không đụng file ghi SAU lời gọi, nên caller được phép tạo lại và
    tái sử dụng đường dẫn (vd. reset quy trình giữ nguyên session_id)."""
    files, dirs = _snapshot_tree(path)
    key = os.path.normcase(os.path.abspath(path))
    with _lock:
        if key in _queued:
            return
        _queued.add(key)
        _queue.put(("snapshot", files, dirs, path, key))
        _start_janitor_locked()


def _ignore(func, target: str, exc: OSError) -> None:
    pass


def _run_job(job: tuple) -> None:
    if job[0] == "tree":
        path = job[1]
        if os.path.lexists(path):
            if os.path.isdir(path) and not os.path.islink(path):
                rmtree(path, ignore_errors=True)
            else:
                # File/link đơn lẻ bị dời vào rác: rmtree không xử lý được.
                try:
                    acquire()
                    os.remove(path)
                except OSError:
                    pass
        if os.path.basename(os.path.dirname(path)) == TRASH_DIRNAME:
            # Rác đã rỗng thì gỡ luôn thư mục rác cho thư mục của người dùng sạch.
            try:
                os.rmdir(os.path.dirname(path))
            except OSError:
                pass
        return
    _kind, files, dirs, root, _key = job
    for name in files:
        if os.path.lexists(name):
            _remove_one(name, _ignore)
    # Thư mục sâu trước, gốc cuối; còn file mới bên trong thì rmdir bỏ qua.
    for name in [*sorted(dirs, key=len, reverse=True), root]:
        if os.path.lexists(name):
            _rmdir_one(name, _ignore)


def _janitor_loop() -> None:
    while True:
        job = _queue.get()
        key = job[-1]
        try:
            _run_job(job)
        except Exception:
            logger.exception("slow delete janitor: cannot remove %s", key)
        finally:
            with _lock:
                _queued.discard(key)
            _queue.task_done()


def retire_tree(path, *, attempts: int = _RENAME_ATTEMPTS) -> str | None:
    """Đổi tên cả cây sang thư mục rác, trả đường dẫn trong rác (janitor xóa
    dần). Trả ``None`` khi không dời được: tắt xóa chậm, không tồn tại, hoặc
    còn handle mở bên trong — khi đó cây GIỮ NGUYÊN tại chỗ."""
    path = os.path.abspath(os.fspath(path))
    name = os.path.basename(path)
    if not is_enabled() or not name or not os.path.lexists(path):
        return None
    if name.lower() == TRASH_DIRNAME or f"{os.sep}{TRASH_DIRNAME}{os.sep}".lower() in path.lower():
        return None  # không dời chính thư mục rác hay thứ đã nằm trong rác
    stamp = "{}_{:x}_{}_{}".format(
        time.strftime("%Y%m%d_%H%M%S"), os.getpid(), secrets.token_hex(2), name
    )
    for attempt in range(max(1, attempts)):
        if attempt:
            time.sleep(_RENAME_RETRY_DELAY * (2 ** (attempt - 1)))
        for root in _trash_roots(path):
            try:
                os.makedirs(root, exist_ok=True)
                target = os.path.join(root, stamp)
                os.rename(path, target)
            except OSError:
                continue
            _enqueue(target)
            _enqueue_siblings(root)
            return target
    return None


def rmtree_async(path, *, inplace_fallback: bool = False) -> bool:
    """Dọn cây mà không chặn caller; trả True nếu ``path`` đã biến mất lúc
    trả về. Không bao giờ ném lỗi.

    Tắt xóa chậm → ``shutil.rmtree(path, ignore_errors=True)`` như cũ. Bật →
    đổi tên cả cây sang rác (một thao tác) rồi janitor xóa dần. Đổi tên thất
    bại (còn handle mở bên trong) thì mặc định GIỮ NGUYÊN và trả False;
    ``inplace_fallback=True`` ⇒ janitor xóa ở nền đúng những file có trong
    cây NGAY LÚC NÀY (chụp danh sách), nên caller có thể tạo lại đường dẫn
    và ghi file mới vào đó mà không bị đụng.
    """
    path = os.path.abspath(os.fspath(path))
    try:
        if not is_enabled():
            shutil.rmtree(path, ignore_errors=True)
        elif not retire_tree(path) and inplace_fallback:
            _enqueue_snapshot(path)
    except Exception:
        logger.exception("rmtree_async failed: %s", path)
    return not os.path.lexists(path)


def rmtree_reusable(path, *, ignore_errors: bool = True) -> None:
    """Xóa cây và trả về khi ``path`` ĐÃ biến mất — caller tạo lại đường dẫn
    ngay sau đó. Thử dời sang rác trước (một thao tác); thất bại thì xóa tại
    chỗ theo nhịp, chặn caller đến khi xong."""
    path = os.path.abspath(os.fspath(path))
    if not is_enabled() or not os.path.lexists(path):
        shutil.rmtree(path, ignore_errors=ignore_errors)
        return
    if retire_tree(path):
        return
    rmtree(path, ignore_errors=ignore_errors)


def resume_trash_roots() -> None:
    """Gọi lúc khởi động: đưa rác còn sót từ lần chạy trước về lại hàng đợi.
    Tắt xóa chậm thì xóa rác luôn cho sạch."""
    candidates: list[str] = []
    try:
        from scanindex.infra.paths import get_base_dir
        candidates.append(_trash_in(os.path.join(get_base_dir(), "temp")))
    except Exception:
        pass
    candidates.append(_trash_in(os.path.join(os.getcwd(), "temp")))
    try:
        candidates.append(_trash_in(tempfile.gettempdir()))
    except Exception:
        pass
    seen: set[str] = set()
    for root in candidates:
        key = os.path.normcase(os.path.abspath(root))
        if key in seen or not os.path.isdir(root):
            continue
        seen.add(key)
        if is_enabled():
            _enqueue_siblings(root)
        else:
            shutil.rmtree(root, ignore_errors=True)


def wait_drained(timeout: float | None = None) -> bool:
    """Chờ janitor xóa hết hàng đợi. Trả False nếu hết ``timeout`` (giây)."""
    deadline = None if timeout is None else time.monotonic() + timeout
    with _queue.all_tasks_done:
        while _queue.unfinished_tasks:
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                return False
            _queue.all_tasks_done.wait(remaining)
    return True
