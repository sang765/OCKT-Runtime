#!/usr/bin/env python3
"""Rewrite one NUL-terminated .dynstr string in place.

Android's package manager only extracts files whose names end in `.so`, so the
Termux PRoot binary cannot carry its real dependency name `libtalloc.so.2`: both
the DT_NEEDED entry in `libproot` and the DT_SONAME in `libtalloc` are rewritten
to `libtalloc.so`.

The replacement is written in place and may only be equal-length or shorter, so
every other offset in the string table stays valid. The patch is refused unless
the old string appears exactly once, is referenced from the dynamic section, and
no other reference points into the middle of it.
"""
from __future__ import annotations

import argparse
import struct
import sys

DT_NEEDED = 1
DT_STRTAB = 5
DT_SONAME = 14
DT_RUNPATH = 15
DT_RPATH = 29
SHT_DYNSYM = 11
SHT_GNU_VERNEED = 0x6FFFFFFE


class Elf:
    def __init__(self, data: bytes):
        self.data = data
        if data[:4] != b"\x7fELF":
            raise SystemExit("not an ELF file")
        self.bits = 64 if data[4] == 2 else 32
        self.endian = "<" if data[5] == 1 else ">"
        if self.bits == 64:
            self.shoff, = struct.unpack_from(self.endian + "Q", data, 0x28)
            self.shentsize, self.shnum = struct.unpack_from(self.endian + "HH", data, 0x3A)
        else:
            self.shoff, = struct.unpack_from(self.endian + "I", data, 0x20)
            self.shentsize, self.shnum = struct.unpack_from(self.endian + "HH", data, 0x2E)

    def sections(self):
        for i in range(self.shnum):
            off = self.shoff + i * self.shentsize
            if self.bits == 64:
                name, stype, _, _, offset, size = struct.unpack_from(self.endian + "IIQQQQ", self.data, off)
            else:
                name, stype, _, _, offset, size = struct.unpack_from(self.endian + "IIIIII", self.data, off)
            yield {"name": name, "type": stype, "offset": offset, "size": size, "info": 0}

    def dynamic(self):
        for sec in self.sections():
            if sec["type"] not in (6, 0x6FFFFFFD):  # SHT_DYNAMIC, SHT_GNU_versym-adjacent
                continue
            entsize = 16 if self.bits == 64 else 8
            for i in range(sec["size"] // entsize):
                off = sec["offset"] + i * entsize
                if self.bits == 64:
                    tag, val = struct.unpack_from(self.endian + "qQ", self.data, off)
                else:
                    tag, val = struct.unpack_from(self.endian + "iI", self.data, off)
                if tag == 0:
                    break
                yield tag, val

    def dynstr(self):
        dyn = {tag: val for tag, val in self.dynamic()}
        if DT_STRTAB not in dyn:
            return None, 0
        vaddr = dyn[DT_STRTAB]
        # Translate the virtual address to a file offset using program headers.
        if self.bits == 64:
            phoff, = struct.unpack_from(self.endian + "Q", self.data, 0x20)
            phentsize, phnum = struct.unpack_from(self.endian + "HH", self.data, 0x36)
        else:
            phoff, = struct.unpack_from(self.endian + "I", self.data, 0x1C)
            phentsize, phnum = struct.unpack_from(self.endian + "HH", self.data, 0x2A)
        for i in range(phnum):
            off = phoff + i * phentsize
            if self.bits == 64:
                p_type, _, p_offset, p_vaddr, _, p_filesz = struct.unpack_from(self.endian + "IIQQQQ", self.data, off)
            else:
                p_type, p_offset, p_vaddr, _, p_filesz = struct.unpack_from(self.endian + "IIIII", self.data, off)
            if p_type != 1:  # PT_LOAD
                continue
            if p_vaddr <= vaddr < p_vaddr + p_filesz:
                return p_offset + (vaddr - p_vaddr), p_filesz - (vaddr - p_vaddr)
        return vaddr, len(self.data) - vaddr

    def dynstr_references(self):
        refs = []
        for tag, val in self.dynamic():
            if tag in (DT_NEEDED, DT_SONAME, DT_RUNPATH, DT_RPATH):
                refs.append(val)
        for sec in self.sections():
            if sec["type"] == SHT_DYNSYM and sec.get("entsize"):
                for i in range(sec["size"] // sec["entsize"]):
                    off = sec["offset"] + i * sec["entsize"]
                    if self.bits == 64:
                        name_off, = struct.unpack_from(self.endian + "I", self.data, off)
                    else:
                        name_off, = struct.unpack_from(self.endian + "I", self.data, off)
                    refs.append(name_off)
        return refs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("file")
    ap.add_argument("old")
    ap.add_argument("new")
    args = ap.parse_args()

    old, new = args.old.encode(), args.new.encode()
    if len(new) > len(old):
        sys.exit("new string longer than old")

    with open(args.file, "rb") as handle:
        data = bytearray(handle.read())
    elf = Elf(bytes(data))
    str_off, str_size = elf.dynstr()
    if str_off is None:
        sys.exit("no DT_STRTAB in %s" % args.file)
    table = bytes(data[str_off:str_off + str_size])
    hits = [
        i for i in range(len(table))
        if table.startswith(old + b"\0", i) and (i == 0 or table[i - 1] == 0)
    ]
    if len(hits) != 1:
        sys.exit("expected exactly one %r in .dynstr of %s, found %d" % (args.old, args.file, len(hits)))
    idx = hits[0]
    refs = elf.dynstr_references()
    if idx not in refs:
        sys.exit("%r is not referenced from the dynamic section" % args.old)
    inside = [r for r in refs if idx < r <= idx + len(old)]
    if inside:
        sys.exit("other dynstr references point inside %r (%s); refusing" % (args.old, inside))

    padded = new + b"\0" * (len(old) - len(new) + 1)
    data[str_off + idx:str_off + idx + len(old) + 1] = padded
    with open(args.file, "wb") as handle:
        handle.write(data)
    print("patched %s: %s -> %s" % (args.file, args.old, args.new))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
