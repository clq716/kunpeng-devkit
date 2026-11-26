#include "textflag.h"

// func Sum64x2(a []uint64) uint64
// Positive case: 2-wide in-place unrolled sum. The latch advances the index by
// two elements per iteration, matching the parameterized unroll width.
TEXT ·Sum64x2(SB), NOSPLIT, $0-24
	MOVQ a_base+0(FP), AX
	MOVQ a_len+8(FP), CX
	XORL DX, DX
	XORL BX, BX
loop:
	ADDQ (AX)(DX*8), BX
	ADDQ 8(AX)(DX*8), BX
	ADDQ $2, DX
	CMPQ DX, CX
	JB loop
	MOVQ BX, ret+24(FP)
	RET
