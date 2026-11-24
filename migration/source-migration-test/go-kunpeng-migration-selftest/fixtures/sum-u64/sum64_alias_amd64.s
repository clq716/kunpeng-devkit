#include "textflag.h"

// func SumBad(a []uint64) uint64 accumulates into the index register.
// Negative case: the accumulator doubles as the induction register, so the
// reduction overwrites the loop cursor and neither engine may claim it.
TEXT ·SumBad(SB), NOSPLIT, $0-24
	MOVQ a_base+0(FP), AX
	MOVQ a_len+8(FP), CX
	XORL DX, DX
	XORL BX, BX
loop:
	ADDQ (AX)(DX*8), DX
	INCQ DX
	CMPQ DX, CX
	JB loop
	MOVQ DX, ret+24(FP)
	RET
