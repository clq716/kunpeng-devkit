#include "textflag.h"

// func CommonPrefix32(a, b []byte) int
// Positive case: the same prefix loop at AVX2 width. The loads are 32-byte
// (YMM), so the width binding resolves to W=32 from the access width alone.
TEXT ·CommonPrefix32(SB), NOSPLIT, $0-56
	MOVQ a_base+0(FP), AX
	MOVQ a_len+8(FP), CX
	MOVQ b_base+24(FP), DI
	XORL SI, SI
loop:
	VMOVDQU (AX)(SI*1), Y0
	VMOVDQU (DI)(SI*1), Y1
	VPCMPEQB Y1, Y0, Y2
	VPMOVMSKB Y2, BP
	NOTQ BP
	TESTQ BP, BP
	JEQ advance
	BSFQ BP, R9
	SHRQ $3, R9
	ADDQ SI, R9
	JMP out
advance:
	ADDQ $32, SI
	SUBQ $32, CX
	CMPQ $32, CX
	JAE loop
out:
	MOVQ SI, ret+48(FP)
	RET
