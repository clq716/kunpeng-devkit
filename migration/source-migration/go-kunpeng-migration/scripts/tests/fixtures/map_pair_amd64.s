// SPDX-License-Identifier: MulanPSL-2.0
#include "textflag.h"

TEXT ·pair(SB), NOSPLIT, $0-40
    MOVQ x_base+0(FP), SI
    MOVQ x_len+8(FP), DX
    MOVSD a+24(FP), X4
    MOVSD m+32(FP), X5
    TESTQ DX, DX
    JZ done
    XORQ AX, AX
addloop:
    MOVSD (SI)(AX*8), X0
    ADDSD X4, X0
    MOVSD X0, (SI)(AX*8)
    INCQ AX
    CMPQ AX, DX
    JB addloop
    XORQ AX, AX
mulloop:
    MOVSD (SI)(AX*8), X0
    MULSD X5, X0
    MOVSD X0, (SI)(AX*8)
    INCQ AX
    CMPQ AX, DX
    JB mulloop
done:
    RET
