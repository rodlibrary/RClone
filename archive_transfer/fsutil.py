"""File dates, safe names, checksums. No third-party packages."""
import ctypes
import datetime as dt
import hashlib
import os
import sys
import unicodedata

WINDOWS = sys.platform == "win32"
MAC = sys.platform == "darwin"
CAN_SET_CREATED = WINDOWS or MAC
DATE_TOLERANCE = 2.0  # seconds; some network shares store dates this coarsely

# One naming rule on every computer, so a transfer made on a Mac also opens on Windows.
# % is included because common BagIt validators don't decode it the way the standard asks.
RCLONE_ENCODING = ("Slash,LtGt,DoubleQuote,Colon,Question,Asterisk,Pipe,BackSlash,"
                   "Percent,Ctl,Del,RightSpace,RightPeriod,InvalidUtf8,Dot")
_UNSAFE = {c: chr(ord(c) + 0xFEE0) for c in '<>":?*|\\%'}
_LOOKALIKE = set(_UNSAFE.values())


def long_path(path):
    """Let Windows open paths longer than 260 characters."""
    path = os.path.abspath(path)
    if not WINDOWS or path.startswith("\\\\?\\"):
        return path
    if path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


def local_name(name):
    """The name rclone gives a Drive file on disk under RCLONE_ENCODING."""
    out = []
    for ch in name:
        if ch in _UNSAFE:
            out.append(_UNSAFE[ch])
        elif ch in _LOOKALIKE:
            out.append("\u201b" + ch)
        else:
            out.append(ch)
    text = "".join(out)
    if text.endswith("."):
        text = text[:-1] + "\uff0e"
    elif text.endswith(" "):
        text = text[:-1] + "\u2420"
    return text


def local_path(drive_path):
    return "/".join(local_name(part) for part in drive_path.split("/"))


def collision_key(path):
    """Paths with the same key overwrite each other on Windows, macOS and most shares."""
    return unicodedata.normalize("NFC", path).casefold()


def parse_time(text):
    """RFC 3339 text to a UTC timestamp, or None."""
    if not text:
        return None
    text = text.replace("Z", "+00:00")
    if "." in text:  # Python accepts at most six decimal places
        head, rest = text.split(".", 1)
        digits = rest[:len(rest) - len(rest.lstrip("0123456789"))]
        text = head + "." + digits[:6].ljust(6, "0") + rest[len(digits):]
    try:
        when = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    return when.timestamp()


def iso(ts):
    if ts is None:
        return ""
    when = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc) + dt.timedelta(seconds=ts)
    return when.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _set_created_windows(path, ts):
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    k32.SetFileTime.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 3
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    # FILE_WRITE_ATTRIBUTES, share all, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS (for folders)
    handle = k32.CreateFileW(long_path(path), 0x100, 7, None, 3, 0x02000000, None)
    if handle in (None, wintypes.HANDLE(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        ticks = int((ts + 11644473600) * 10_000_000)
        ft = wintypes.FILETIME(ticks & 0xFFFFFFFF, ticks >> 32)
        if not k32.SetFileTime(handle, ctypes.byref(ft), None, None):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        k32.CloseHandle(handle)


def _set_created_mac(path, ts):
    class AttrList(ctypes.Structure):
        _fields_ = [("count", ctypes.c_ushort), ("reserved", ctypes.c_uint16),
                    ("common", ctypes.c_uint32), ("vol", ctypes.c_uint32), ("dir", ctypes.c_uint32),
                    ("file", ctypes.c_uint32), ("fork", ctypes.c_uint32)]

    class TimeSpec(ctypes.Structure):
        _fields_ = [("sec", ctypes.c_long), ("nsec", ctypes.c_long)]

    libc = ctypes.CDLL(None, use_errno=True)
    libc.setattrlist.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p,
                                 ctypes.c_size_t, ctypes.c_ulong]
    attrs = AttrList(5, 0, 0x00000200, 0, 0, 0, 0)  # ATTR_CMN_CRTIME
    sec = int(ts // 1)
    value = TimeSpec(sec, int((ts - sec) * 1e9))
    if libc.setattrlist(os.fsencode(path), ctypes.byref(attrs), ctypes.byref(value),
                        ctypes.sizeof(value), 0):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), path)


def read_times(path):
    """(created, modified) as stored on disk. created is None where it can't be read."""
    st = os.stat(long_path(path))
    created = getattr(st, "st_birthtime", None)
    if created is None and WINDOWS:
        created = st.st_ctime
    return created, st.st_mtime


def close_enough(a, b):
    return a is not None and b is not None and abs(a - b) <= DATE_TOLERANCE


def stamp(path, created, modified):
    """Set both dates, then read them back. Returns (created_status, modified_status).

    Statuses: "kept", "not kept", "not supported" (this system can't store it), "unknown".
    """
    problem = None
    for attempt in range(2):  # changing one date can disturb the other on some shares
        try:
            if modified is not None:
                os.utime(long_path(path), (modified, modified))
            if created is not None and WINDOWS:
                _set_created_windows(path, created)
            elif created is not None and MAC:
                _set_created_mac(path, created)
        except OSError as err:
            problem = err
        have_created, have_modified = read_times(path)
        good_m = modified is None or close_enough(have_modified, modified)
        good_c = created is None or not CAN_SET_CREATED or close_enough(have_created, created)
        if good_m and good_c:
            break
    del problem
    c = ("unknown" if created is None else "not supported" if not CAN_SET_CREATED
         else "kept" if good_c else "not kept")
    m = "unknown" if modified is None else "kept" if good_m else "not kept"
    return c, m


def hash_file(path, stop=None):
    """(md5, sha256, size)"""
    md5, sha, size = hashlib.md5(usedforsecurity=False), hashlib.sha256(), 0
    with open(long_path(path), "rb") as fh:
        while chunk := fh.read(1 << 20):
            if stop is not None and stop.is_set():
                raise InterruptedError
            md5.update(chunk)
            sha.update(chunk)
            size += len(chunk)
    return md5.hexdigest(), sha.hexdigest(), size


def write_atomic(path, data):
    """A file is either fully written or absent, so an interrupted transfer can resume."""
    path = long_path(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".part"
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def human_size(n):
    for unit in ("bytes", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:,.0f} {unit}" if unit == "bytes" else f"{n:,.1f} {unit}"
        n /= 1024
