"""Decode the V153 register-only VEX encoding shared by graph and corpus matching."""

import re


def raw_vnni(instructions):
    """Decode precisely one VEX.128/256.66.0F38.W0 50 /r register instruction.

    BYTE/LONG are little-endian data directives in the source assembler.
    A site boundary/entry into the middle of this instruction still needs CFG evidence.
    """
    data = bytearray()
    for ins in instructions:
        size = {"BYTE": 1, "LONG": 4}.get(ins.get("op"))
        args = ins.get("args", [])
        if not size or len(args) != 1:
            return
        literal = re.fullmatch(r"\s*\$\s*([-+]?)\s*(0[xX][0-9a-fA-F]+|\d+)\s*", args[0])
        if not literal:
            return
        raw = literal[1] + literal[2]
        n = int(raw, 16 if "x" in raw.lower() else 10)
        if not -(1 << (8 * size - 1)) <= n < (1 << (8 * size)):
            return
        data.extend((n % (1 << (size * 8))).to_bytes(size, "little"))
        if len(data) > 5:
            return
    if (
        len(data) != 5
        or data[0] != 0xC4
        or data[1] & 0x1F != 2
        or data[2] & 0x83 != 1
        or data[3] != 0x50
        or data[4] >> 6 != 3
    ):
        return
    _, p, q, _, modrm = data
    width = "Y" if q & 4 else "X"
    src2 = (modrm & 7) | ((~p >> 5 & 1) << 3)
    src1 = ~q >> 3 & 15
    dst = (modrm >> 3 & 7) | ((~p >> 7 & 1) << 3)
    return {"op": "VPDPBUSD", "args": [width + str(n) for n in (src2, src1, dst)]}
