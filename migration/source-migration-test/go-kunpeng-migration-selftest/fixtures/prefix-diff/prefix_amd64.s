#include "textflag.h"

// func CommonPrefix(a, b []byte) int
TEXT ·CommonPrefix(SB), NOSPLIT, $0-56
	MOVQ a_base+0(FP), AX
	MOVQ a_len+8(FP), CX
	MOVQ b_base+24(FP), DI
	XORL SI, SI
loop:
	MOVQ (AX)(SI*1), R8
	XORQ (DI)(SI*1), R8
	JEQ advance
	BSFQ R8, R9
	SHRQ $3, R9
	ADDQ SI, R9
	JMP out
advance:
	ADDQ $8, SI
	SUBQ $8, CX
	CMPQ $8, CX
	JAE loop
out:
	MOVQ SI, ret+48(FP)
	RET
