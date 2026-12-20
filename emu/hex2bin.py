#!/usr/bin/env python3
"""Intel HEX -> flat binary starting at the lowest address.

The gen2 application starts at 0x08002000, the gen3 one at 0x08011000; the
emulators load the flat image at those addresses.

    python emu/hex2bin.py <in.hex> <out.bin>
"""
from __future__ import annotations

import sys


def load_hex(path: str) -> tuple[int, bytes]:
    """Return (lowest address, image bytes); gaps are filled with 0xFF."""
    mem, base = {}, 0
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line.startswith(":"):
                continue
            b = bytes.fromhex(line[1:])
            if sum(b) & 0xFF:
                raise ValueError(f"bad checksum in {path}: {line}")
            n, addr, typ = b[0], (b[1] << 8) | b[2], b[3]
            if typ == 0:
                for i in range(n):
                    mem[base + addr + i] = b[4 + i]
            elif typ == 4:
                base = ((b[4] << 8) | b[5]) << 16
            elif typ == 2:
                base = ((b[4] << 8) | b[5]) << 4
    lo, hi = min(mem), max(mem)
    return lo, bytes(mem.get(a, 0xFF) for a in range(lo, hi + 1))


def convert(hex_path: str, bin_path: str) -> tuple[int, int]:
    lo, data = load_hex(hex_path)
    with open(bin_path, "wb") as f:
        f.write(data)
    return lo, len(data)


if __name__ == "__main__":
    lo, n = convert(sys.argv[1], sys.argv[2])
    print(f"0x{lo:08X}-0x{lo + n - 1:08X} ({n} bytes)")
