#include "textflag.h"

// func Sum64BadStep(a []uint64) uint64 skips every third element.
// Negative case: the body unrolls two units but the latch advances three, so
// the constraint step_elems == times fails and neither engine may claim it.
TEXT ·Sum64BadStep(SB), NOSPLIT, $0-24
	MOVQ a_base+0(FP), AX
	MOVQ a_len+8(FP), CX
	XORL DX, DX
	XORL BX, BX
loop:
	ADDQ (AX)(DX*8), BX
	ADDQ 8(AX)(DX*8), BX
	ADDQ $3, DX
	CMPQ DX, CX
	JB loop
	MOVQ BX, ret+24(FP)
	RET
