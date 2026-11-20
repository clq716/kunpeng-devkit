#include "textflag.h"

// func Sum64x4(a []uint64) uint64
// Positive case: 4-wide two-address unrolled sum. Each unit loads one element
// into a scratch register and adds it into the accumulator; the scratch must
// not alias the accumulator for the reaching-def edge to hold per repetition.
TEXT ·Sum64x4(SB), NOSPLIT, $0-24
	MOVQ a_base+0(FP), AX
	MOVQ a_len+8(FP), CX
	XORL DX, DX
	XORL BX, BX
loop:
	MOVQ (AX)(DX*8), R10
	ADDQ R10, BX
	MOVQ 8(AX)(DX*8), R10
	ADDQ R10, BX
	MOVQ 16(AX)(DX*8), R10
	ADDQ R10, BX
	MOVQ 24(AX)(DX*8), R10
	ADDQ R10, BX
	ADDQ $4, DX
	CMPQ DX, CX
	JB loop
	MOVQ BX, ret+24(FP)
	RET
