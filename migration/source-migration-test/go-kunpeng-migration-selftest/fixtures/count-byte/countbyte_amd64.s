#include "textflag.h"

// func CountByte(b []byte, c uint8) int
TEXT ·CountByte(SB), NOSPLIT, $0-40
	MOVQ b_base+0(FP), AX
	MOVQ b_len+8(FP), CX
	MOVB c+24(FP), DI
	XORL DX, DX
	XORL SI, SI
loop:
	CMPB (AX)(DX*1), DI
	SETEQ AL
	ADDB AL, SI
	INCQ DX
	CMPQ DX, CX
	JB loop
	MOVQ SI, ret+32(FP)
	RET
