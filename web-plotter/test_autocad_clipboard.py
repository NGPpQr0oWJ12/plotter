from contextlib import ExitStack
import ctypes as ct
import os
from pathlib import Path, PureWindowsPath
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import autocad_clipboard as clipboard


NAME = "A$C74695CBB.DWG"
DWG = b"AC1032\0synthetic selection"


class AutoCadPathTests(unittest.TestCase):
    def test_only_accepts_direct_selection_dwg_in_user_temp(self):
        folder = r"C:\Users\Тест\Temp"
        with patch.dict(os.environ, {"TEMP": folder, "TMP": "", "LOCALAPPDATA": ""}):
            self.assertEqual(clipboard._temporary_path(folder.lower() + "\\" + NAME),
                             PureWindowsPath(folder) / NAME)
            for filename in (
                NAME, "C:\\Other\\" + NAME, "\\\\server\\share\\" + NAME,
                "\\\\?\\" + folder + "\\" + NAME, folder + "\\..\\Temp\\" + NAME,
                folder + "\\other\\" + NAME, folder + "\\drawing.dwg",
                folder + "\\A$CXXXXXXXX.DWG", folder + "\\" + NAME + ":stream",
            ):
                with self.subTest(filename=filename), self.assertRaisesRegex(ValueError, "локальной"):
                    clipboard._temporary_path(filename)

    def test_no_native_clipboard_outside_windows(self):
        with patch.object(os, "name", "posix"):
            self.assertIsNone(clipboard.read_autocad_clipboard())


@unittest.skipUnless(os.name == "nt", "Windows clipboard and file handles")
class AutoCadClipboardTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        directory = self.stack.enter_context(TemporaryDirectory())
        self.root = Path(directory) / "Копия"
        self.root.mkdir()
        self.file = self.root / NAME
        self.stack.enter_context(patch.dict(os.environ, {"TEMP": str(self.root)}))

        # Both clipboard DLL interfaces are synthetic. Only the file operations
        # and drive type check use the OS, within our own temporary directory.
        self.user = Mock()
        self.kernel = Mock()
        self.kernel.GetDriveTypeW = ct.WinDLL("kernel32").GetDriveTypeW
        libraries = {"user32": self.user, "kernel32": self.kernel}
        self.stack.enter_context(patch.object(ct, "WinDLL", side_effect=lambda name, **kwargs: libraries[name]))
        self.user.EnumClipboardFormats.side_effect = [13, 0xC001, 0xC002, 0]
        self.user.GetClipboardFormatNameW.side_effect = self.format_name
        self.user.GetClipboardData.return_value = 123
        self.set_payload(str(self.file).encode("utf-16-le").ljust(520, b"\0"))

    @staticmethod
    def format_name(fmt, buffer, size):
        buffer.value = "AutoCAD.r24.1" if fmt == 0xC002 else "Other.AutoCAD.r24"
        return len(buffer.value)

    def set_payload(self, data):
        self.payload = ct.create_string_buffer(data)
        self.kernel.GlobalSize.return_value = len(data)
        self.kernel.GlobalLock.return_value = ct.addressof(self.payload)

    def test_reads_only_clipboard_selection(self):
        self.file.write_bytes(DWG)
        (self.root / "A$C12345678.DWG").write_bytes(b"AC1032newer file")
        self.assertEqual(clipboard.read_autocad_clipboard(), DWG)
        self.user.GetClipboardData.assert_called_once_with(0xC002)
        self.kernel.GlobalUnlock.assert_called_once_with(123)
        self.user.CloseClipboard.assert_called_once()

    def test_no_registered_format(self):
        self.user.EnumClipboardFormats.side_effect = [13, 0xC001, 0]
        self.assertIsNone(clipboard.read_autocad_clipboard())
        self.user.GetClipboardData.assert_not_called()
        self.user.CloseClipboard.assert_called_once()

    def test_busy_clipboard(self):
        self.user.OpenClipboard.return_value = 0
        with patch.object(clipboard.time, "sleep"), self.assertRaisesRegex(ValueError, "занят"):
            clipboard.read_autocad_clipboard()
        self.user.CloseClipboard.assert_not_called()

    def test_truncated_buffer_is_never_dereferenced(self):
        self.set_payload(b"short")
        with self.assertRaises(ValueError):
            clipboard.read_autocad_clipboard()
        self.kernel.GlobalLock.assert_not_called()
        self.user.CloseClipboard.assert_called_once()

    def test_never_falls_back_to_source_filename(self):
        self.file.write_bytes(DWG)
        self.set_payload(b"\0" * 520 + str(self.file).encode("utf-16-le") + b"\0\0")
        with self.assertRaises(ValueError):
            clipboard.read_autocad_clipboard()
        self.kernel.GlobalUnlock.assert_called_once()
        self.user.CloseClipboard.assert_called_once()

    def test_missing_file_does_not_disclose_path_or_pick_newer_file(self):
        (self.root / "A$C12345678.DWG").write_bytes(DWG)
        with self.assertRaises(ValueError) as error:
            clipboard.read_autocad_clipboard()
        self.assertNotIn(NAME, str(error.exception))
        self.assertNotIn(str(self.root), str(error.exception))

    def test_network_drive_never_opens_file(self):
        self.kernel.GetDriveTypeW = Mock(return_value=4)
        with patch("_winapi.CreateFile") as create, self.assertRaises(ValueError):
            clipboard.read_autocad_clipboard()
        create.assert_not_called()

    def test_hardlink_is_rejected(self):
        (self.root / "source.dwg").write_bytes(DWG)
        try:
            self.file.hardlink_to(self.root / "source.dwg")
        except PermissionError:
            # Windows AppContainer can block hardlink creation.
            self.file.write_bytes(DWG)
            linked = Mock(st_file_attributes=0, st_mode=stat.S_IFREG, st_nlink=2)
            self.stack.enter_context(patch.object(os, "fstat", return_value=linked))
        with self.assertRaisesRegex(ValueError, "локальной"):
            clipboard.read_autocad_clipboard()

    def test_reparse_point_is_rejected_before_reading(self):
        self.file.write_bytes(DWG)
        link = Mock(st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        with patch.object(os, "fstat", return_value=link), self.assertRaisesRegex(ValueError, "локальной"):
            clipboard.read_autocad_clipboard()

    def test_bad_signature(self):
        self.file.write_bytes(b"AC9999wrong file type")
        with self.assertRaisesRegex(ValueError, "распознать"):
            clipboard.read_autocad_clipboard()

    def test_excessive_file_size(self):
        self.file.write_bytes(DWG)
        with patch.object(clipboard, "MAX_FILE_BYTES", 8), self.assertRaisesRegex(ValueError, "превышает"):
            clipboard.read_autocad_clipboard()
