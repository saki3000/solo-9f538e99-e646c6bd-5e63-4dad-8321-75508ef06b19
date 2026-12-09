"""Read an ELF build ID from file bytes.

The diagnostic API reports the build ID that is baked into the exact ELF file
that was loaded for a batch.  It deliberately reads bytes (the file is a
private, immutable snapshot taken at load time) instead of asking the plugin
for a self-reported string: two builds can share every exported symbol and
still differ in their .note.gnu.build-id.
"""

from __future__ import annotations

import struct
from typing import Optional

PT_NOTE = 4
NT_GNU_BUILD_ID = 3
ELF_TYPES = {1: "<", 2: ">"}


class ElfError(ValueError):
    pass


def _read_note(data: bytes, offset: int, endian: str = "<") -> list[tuple[bytes, int, bytes]]:
    notes = []
    while offset + 12 <= len(data):
        namesz, descsz, ntype = struct.unpack_from(endian + "III", data, offset)
        offset += 12
        if namesz > 4096 or descsz > 65536:
            break
        name = data[offset : offset + namesz]
        offset += namesz
        offset = (offset + 3) & ~3
        desc = data[offset : offset + descsz]
        offset += descsz
        offset = (offset + 3) & ~3
        notes.append((name.rstrip(b"\0"), ntype, desc))
    return notes


def parse_build_id_from_notes(data: bytes, endian: str = "<") -> Optional[str]:
    """Return the GNU build ID from a PT_NOTE segment payload."""
    for name, ntype, desc in _read_note(data, 0, endian):
        if name == b"GNU" and ntype == NT_GNU_BUILD_ID and desc:
            return desc.hex()
    return None


def parse_build_id(data: bytes) -> Optional[str]:
    """Return the hex GNU build ID embedded in *data*, or None."""
    if len(data) < 64 or data[:4] != b"\x7fELF":
        raise ElfError("not an ELF file")
    elf_class = data[4]
    endian = ELF_TYPES.get(data[5])
    if elf_class not in (1, 2) or endian is None:
        raise ElfError("unsupported ELF class/endianness")
    if elf_class == 1:
        e_phoff = struct.unpack_from(endian + "I", data, 28)[0]
        e_phentsize = struct.unpack_from(endian + "H", data, 42)[0]
        e_phnum = struct.unpack_from(endian + "H", data, 44)[0]
        ph_fmt = endian + "IIIIIIII"
    else:
        e_phoff = struct.unpack_from(endian + "Q", data, 32)[0]
        e_phentsize = struct.unpack_from(endian + "H", data, 54)[0]
        e_phnum = struct.unpack_from(endian + "H", data, 56)[0]
        ph_fmt = endian + "IIQQQQQQ"

    if e_phoff + e_phnum * e_phentsize > len(data):
        raise ElfError("program header table out of bounds")

    note_ranges = []
    for i in range(e_phnum):
        fields = struct.unpack_from(
            ph_fmt, data, e_phoff + i * e_phentsize
        )
        p_type = fields[0]
        p_offset = fields[2]
        p_filesz = fields[5]
        if p_type == PT_NOTE:
            note_ranges.append((p_offset, p_offset + p_filesz))

    for start, end in note_ranges:
        found = parse_build_id_from_notes(data[start:end], endian)
        if found:
            return found
    return None
