"""Unit tests for the ELF build-ID reader.

Run with:  python3 -I -m unittest discover -s tests -v
"""

import os
import struct
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from qc_diag import elf  # noqa: E402

SAMPLES = os.path.join(os.path.dirname(HERE), "samples")


def _fake_elf(build_id: bytes, endian: str = "<", bits: int = 64) -> bytes:
    cls = 1 if bits == 32 else 2
    ident = b"\x7fELF" + bytes([cls, 1 if endian == "<" else 2, 1]) + b"\0" * 9
    note = b""
    name = b"GNU\0"
    note += struct.pack(endian + "III", len(name), len(build_id), 3)
    note += name
    note += b"\0" * ((4 - len(note) % 4) % 4)
    note += build_id
    note += b"\0" * ((4 - len(note) % 4) % 4)

    e_phoff = 52 if bits == 32 else 64
    e_phentsize = 32 if bits == 32 else 56
    e_phnum = 2
    if bits == 32:
        ehdr = ident + struct.pack(
            endian + "HHIIIIIHHHHHH",
            3, 3, 1, 0, e_phoff, 0, 0, 52, e_phentsize, e_phnum, 40, 0, 0,
        )
        # e_phentsize/e_phnum offsets in a 32-bit header differ, so patch them.
        ehdr = bytearray(ehdr)
        struct.pack_into(endian + "H", ehdr, 42, e_phentsize)
        struct.pack_into(endian + "H", ehdr, 44, e_phnum)
        ehdr = bytes(ehdr)
        load = struct.pack(
            endian + "IIIIIIII", 1, 0x1000, 0x1000, 0x1000, 0x1000, 0x10, 0x10, 0x1000
        )
    else:
        ehdr = ident + struct.pack(
            endian + "HHIQQQIHHHHHH",
            3, 0x3E, 1, 0, e_phoff, 0, 0, 64, e_phentsize, e_phnum, 64, 0, 0,
        )
        load = struct.pack(
            endian + "IIQQQQQQ", 1, 0x4, 0x1000, 0x1000, 0x1000, 0x10, 0x10, 0x1000
        )
    notes_off = e_phoff + e_phentsize * e_phnum
    if bits == 32:
        note_ph = struct.pack(
            endian + "IIIIIIII", 4, notes_off, notes_off, notes_off, 0, len(note), len(note), 4
        )
    else:
        note_ph = struct.pack(
            endian + "IIQQQQQQ", 4, 0, notes_off, notes_off, 0, len(note), len(note), 4
        )
    return ehdr + load + note_ph + note


class BuildIdTests(unittest.TestCase):
    def test_sample_plugins_have_distinct_ids(self):
        ids = {}
        for name in ("libqc_grader-v1.so", "libqc_grader-v2.so"):
            with open(os.path.join(SAMPLES, name), "rb") as fh:
                data = fh.read()
            bid = elf.parse_build_id(data)
            self.assertIsNotNone(bid)
            self.assertEqual(len(bid), 40)  # sha1 build-id
            ids[name] = bid
        self.assertNotEqual(ids["libqc_grader-v1.so"], ids["libqc_grader-v2.so"])

    def test_matches_readelf(self):
        with open(os.path.join(SAMPLES, "libqc_grader-v1.so"), "rb") as fh:
            data = fh.read()
        self.assertEqual(
            elf.parse_build_id(data), "5e632359f4b2975b01b53dd5490aab918c9692f0"
        )

    def test_64_and_32_bit_notes(self):
        for endian in ("<", ">"):
            for bits in (32, 64):
                blob = _fake_elf(b"\xde\xad\xbe\xef", endian, bits)
                self.assertEqual(elf.parse_build_id(blob), "deadbeef")

    def test_no_build_id(self):
        blob = _fake_elf(b"\x01\x02", "<", 64)
        # Strip the build-id note type by rewriting it to NT_GNU_ABI_TAG.
        idx = blob.index(b"GNU\0")
        note_start = idx - 12
        blob = bytearray(blob)
        struct.pack_into("<I", blob, note_start + 8, 1)
        self.assertIsNone(elf.parse_build_id(bytes(blob)))

    def test_not_elf(self):
        with self.assertRaises(elf.ElfError):
            elf.parse_build_id(b"not an elf at all")

    def test_truncated_is_error(self):
        with self.assertRaises(elf.ElfError):
            elf.parse_build_id(b"\x7fELF" + b"\0" * 10)


if __name__ == "__main__":
    unittest.main()
