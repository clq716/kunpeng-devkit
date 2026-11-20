#include "textflag.h"

// func Bump64(a []uint64) uint64 increments every element in place.
// Negative case: the loop body writes the data segment, so the region is not
// a read-only reduction and neither engine may claim it.
TEXT ·Bump64(SB), NOSPLIT, $0-24
	MOVQ a_base+0(FP), AX
	MOVQ a_len+8(FP), CX
	XORL DX, DX
	XORL BX, BX
loop:
	INCQ (AX)(DX*8)
	INCQ DX
	CMPQ DX, CX
	JB loop
	MOVQ BX, ret+24(FP)
	RET
