#include "textflag.h"

// func Sum64(a []uint64) uint64
TEXT ·Sum64(SB), NOSPLIT, $0-24
	MOVQ a_base+0(FP), AX
	MOVQ a_len+8(FP), CX
	XORL DX, DX
	XORL BX, BX
loop:
	ADDQ (AX)(DX*8), BX
	INCQ DX
	CMPQ DX, CX
	JB loop
	MOVQ BX, ret+24(FP)
	RET
