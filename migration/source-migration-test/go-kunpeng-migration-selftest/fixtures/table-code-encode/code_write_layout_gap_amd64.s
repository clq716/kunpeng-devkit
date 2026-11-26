// Recognition regression fixture: table-code-encode via vector-encoder-producer
// WITHOUT legacy layout facts (regression for the MIXED_FAMILIES KeyError that
// hit both z03 and z04 — proposals from vector-encoder-producer don't carry
// m["facts"]["layout"], which is only produced by the scalar mixed_encoders
// shape analysis). This kernel uses VPGATHERDD + K-mask scatter, triggering
// the vector-encoder-producer proposal path in plan9_vector_encoder_flow.
#include "textflag.h"

TEXT ·codeWriteLayoutGap(SB), NOSPLIT, $0-48
	MOVQ table+0(FP), R10
	MOVQ tokens+8(FP), R11
	MOVQ buf+16(FP), R12
	MOVQ n+24(FP), R13
	MOVQ $0x0, R14           // token index
	MOVQ $0x0, R15           // committed byte count
	XORQ AX, AX              // bit buffer
	XORQ BX, BX              // bit count

layout_gap_loop:
	CMPQ R14, R13
	JGE layout_gap_done
	// byte zero-extension builds the lane index vector in-register
	VPMOVZXBD (R11)(R14*1), Y0
	// gather 32-bit table entries through the register-resident index
	VPGATHERDD (R10)(Y0*4), Y1, K1
	// split code and length fields (packed-fields-extract shape)
	VPSRLD $24, Y1, Y2
	VPANDD $0xffffff, Y1, Y3
	// K-mask scatter write of 64-bit lanes into the private output window
	VPSCATTERQQ Y2, K2, (R12)(Y3*8)
	// advance token index and committed count
	ADDQ $0x1, R14
	ADDQ $0x8, R15
	JMP layout_gap_loop

layout_gap_done:
	MOVQ R15, written+32(FP)
	RET
