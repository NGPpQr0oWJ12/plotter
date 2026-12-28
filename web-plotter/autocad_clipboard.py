"""Read the temporary selection DWG referenced by AutoCAD COPYCLIP on Windows."""

from contextlib import ExitStack
import ctypes as ct
from ctypes import wintypes as win
import os
from pathlib import PureWindowsPath
import re
import stat
import time

from cad import MAX_FILE_BYTES


_FORMAT = re.compile(r"AutoCAD\.r[0-9]{2}(?:\.[0-9]+)?", re.IGNORECASE | re.ASCII)
_FILENAME = re.compile(r"A\$C[0-9a-f]{8}\.dwg", re.IGNORECASE | re.ASCII)
_TEMP_FIELD_BYTES = 260 * 2
_DWG_HEADERS = {b"AC1015", b"AC1018", b"AC1021", b"AC1024", b"AC1027", b"AC1032"}
_INVALID = "Не удалось распознать данные AutoCAD. Скопируйте объекты заново."
_UNSAFE = "Доступен только временный DWG AutoCAD из локальной папки пользователя."


def _api(library, name, result, *arguments):
    function = getattr(library, name)
    function.argtypes, function.restype = arguments, result
    return function


def _clipboard_filename(user, kernel) -> str | None:
    open_clipboard = _api(user, "OpenClipboard", win.BOOL, win.HWND)
    close_clipboard = _api(user, "CloseClipboard", win.BOOL)
    next_format = _api(user, "EnumClipboardFormats", win.UINT, win.UINT)
    format_name = _api(user, "GetClipboardFormatNameW", ct.c_int, win.UINT, win.LPWSTR, ct.c_int)
    get_data = _api(user, "GetClipboardData", win.HANDLE, win.UINT)
    size = _api(kernel, "GlobalSize", ct.c_size_t, win.HGLOBAL)
    lock = _api(kernel, "GlobalLock", ct.c_void_p, win.HGLOBAL)
    unlock = _api(kernel, "GlobalUnlock", win.BOOL, win.HGLOBAL)

    for _ in range(5):
        if open_clipboard(None):
            break
        time.sleep(0.02)
    else:
        raise ValueError("Буфер обмена занят. Повторите вставку.")

    try:
        name = ct.create_unicode_buffer(256)
        fmt = 0
        while True:
            ct.set_last_error(0)
            fmt = next_format(fmt)
            if not fmt:
                if ct.get_last_error():
                    raise ValueError(_INVALID)
                return None
            if fmt < 0xC000 or not format_name(fmt, name, len(name)) or not _FORMAT.fullmatch(name.value):
                continue

            # ObjectARX clipdata.h starts with ACHAR szTempFile[260]. The next
            # field names the original drawing and must never be read or used.
            handle = get_data(fmt)
            if not handle or size(handle) < _TEMP_FIELD_BYTES:
                raise ValueError(_INVALID)
            pointer = lock(handle)
            if not pointer:
                raise ValueError(_INVALID)
            try:
                field = ct.string_at(pointer, _TEMP_FIELD_BYTES).decode("utf-16-le", "surrogatepass")
                filename, delimiter, _ = field.partition("\0")
                if not filename or not delimiter:
                    raise ValueError(_INVALID)
                return filename
            finally:
                unlock(handle)
    finally:
        close_clipboard()


def _temporary_path(filename: str) -> PureWindowsPath:
    path = PureWindowsPath(filename)
    if (not path.is_absolute() or not re.fullmatch(r"[A-Za-z]:", path.drive)
            or ".." in path.parts or not _FILENAME.fullmatch(path.name)):
        raise ValueError(_UNSAFE)
    folders = [PureWindowsPath(os.environ[key]) for key in ("TEMP", "TMP") if os.environ.get(key)]
    if os.environ.get("LOCALAPPDATA"):
        folders.append(PureWindowsPath(os.environ["LOCALAPPDATA"]) / "Temp")
    for folder in folders:
        if folder == path.parent and len(folder.parts) > 1:
            return folder / path.name
    raise ValueError(_UNSAFE)


def _read_dwg(path: PureWindowsPath, kernel) -> bytes:
    import _winapi
    import msvcrt

    drive_type = _api(kernel, "GetDriveTypeW", win.UINT, win.LPCWSTR)
    if drive_type(path.anchor) != 3:  # DRIVE_FIXED
        raise ValueError(_UNSAFE)

    # Pin each directory against renaming, opening reparse points themselves
    # instead of following them. Check the same file handle that we read.
    with ExitStack() as stack:
        for part in (*reversed(path.parents), path):
            is_file = part == path
            flags = 0x00200000  # FILE_FLAG_OPEN_REPARSE_POINT
            if not is_file:
                flags |= 0x02000000  # FILE_FLAG_BACKUP_SEMANTICS for directories
            handle = _winapi.CreateFile(
                str(part), _winapi.GENERIC_READ if is_file else 0x80,  # FILE_READ_ATTRIBUTES
                1 if is_file else 3, 0, _winapi.OPEN_EXISTING, flags, 0,
            )
            try:
                fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
            except OSError:
                _winapi.CloseHandle(handle)
                raise
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError(_UNSAFE)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(_UNSAFE)
        if info.st_size > MAX_FILE_BYTES:
            raise ValueError(f"DWG из буфера превышает {MAX_FILE_BYTES // 1024**2} МБ.")
        with os.fdopen(fd, "rb", closefd=False) as source:
            if info.st_size <= 6 or source.read(6) not in _DWG_HEADERS:
                raise ValueError(_INVALID)
            source.seek(0)
            data = source.read(info.st_size)
            if len(data) != info.st_size:
                raise ValueError(_INVALID)
            return data


def read_autocad_clipboard() -> bytes | None:
    """Return a selection DWG, or None when there is no native AutoCAD selection."""
    if os.name != "nt":
        return None
    try:
        user = ct.WinDLL("user32", use_last_error=True)
        kernel = ct.WinDLL("kernel32", use_last_error=True)
        filename = _clipboard_filename(user, kernel)
        if filename is None:
            return None
        return _read_dwg(_temporary_path(filename), kernel)
    except OSError:
        raise ValueError("Не удалось прочитать временный DWG. Скопируйте объекты в AutoCAD заново.") from None
