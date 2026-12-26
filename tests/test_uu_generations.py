"""Synthetic Windows process snapshots. No real query or service operation."""
from __future__ import annotations

import ctypes
import struct
import sys
import unittest
from contextlib import ExitStack
from unittest.mock import Mock, patch

from szu_guardian import uu_remote as uu


@unittest.skipUnless(sys.platform == "win32" and ctypes.sizeof(ctypes.c_void_p) == 8, "Windows x64 ABI")
class ProcessLifetimeTests(unittest.TestCase):
    def setUp(self):
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        self.processes = {uu.CLIENT_IMAGE: {333}, uu.ONLINE_IMAGE: {111}}
        self.rows = [(uu.CLIENT_IMAGE, 333, 23), ("Unrelated.exe", 123, 30), (uu.ONLINE_IMAGE, 111, 42)]
        self.corrupt = lambda data, total: total
        self.query = Mock(side_effect=self.read)
        self.patches.enter_context(patch.object(uu.ctypes, "WinDLL", return_value=Mock(NtQuerySystemInformation=self.query)))

    def read(self, kind, data, size, used):
        self.assertEqual(kind, 252)
        offset = 0
        for index, (name, pid, sequence) in enumerate(self.rows):
            encoded = name.encode("utf-16-le")
            length = len(encoded)
            step = (48 + length + 7) & ~7
            jump = step if index < len(self.rows) - 1 else 0
            start = offset + 48
            struct.pack_into("<I4xQQQHH4xQ", data, offset, jump, pid, 1, sequence,
                             length, length + 2, ctypes.addressof(data) + start)
            data[start:start + length] = encoded
            offset += step
        used._obj.value = self.corrupt(data, offset)
        return 0

    def test_identity_is_specific_to_process_lifetime(self):
        first = uu._uu_generations(self.processes)
        self.assertEqual(first, frozenset({(uu.CLIENT_IMAGE, 333, 23), (uu.ONLINE_IMAGE, 111, 42)}))
        self.rows[0] = (uu.CLIENT_IMAGE, 333, 55)
        self.assertNotEqual(uu._uu_generations(self.processes), first)

    def test_missing_extra_duplicate_or_incomplete_identity_forbids_restart(self):
        base = self.rows.copy()
        for new in (
            base[1:], base + [base[0]], base + [(uu.CLIENT_IMAGE, 992, 74)],
            [(uu.CLIENT_IMAGE, 333, 0), *base[1:]], [(uu.CLIENT_IMAGE, 222, 23), *base[1:]],
        ):
            with self.subTest(new=new):
                self.rows = new
                self.assertIsNone(uu._uu_generations(self.processes))

    def test_faulty_buffer_is_never_used(self):
        for offset, fmt, value in ((0, "<I", 1), (0, "<I", 5000), (32, "<H", 1), (40, "<Q", 9)):
            with self.subTest(offset=offset):
                self.corrupt = lambda data, total: struct.pack_into(fmt, data, offset, value) or total
                self.assertIsNone(uu._uu_generations(self.processes))
        for length in (0, 47, 1024 * 1024 + 1):
            self.corrupt = lambda data, total: length
            self.assertIsNone(uu._uu_generations(self.processes))

    def test_unavailable_api_unsupported_os_and_query_error_cannot_authorize(self):
        for result in (0xC0000003, 0xC0000004, OSError(5), AttributeError("absent")):
            self.query.side_effect = [result]
            self.assertIsNone(uu._uu_generations(self.processes))
