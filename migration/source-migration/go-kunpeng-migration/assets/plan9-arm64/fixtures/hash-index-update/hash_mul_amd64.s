// Recognition regression fixture: multiply-shift hash feeding a masked bucket
// index (hash-index-update / mul-hash-index-chain, recall tier).
#include "textflag.h"

TEXT ·hashMulBackfill(SB), NOSPLIT, $0-32
	MOVQ data+0(FP), R10
	MOVQ table+8(FP), R11
	MOVQ pos+16(FP), R12
	MOVQ limit+24(FP), R13
	MOVQ $0x9e3779b1, R14
	MOVQ $0xffff, R15

hash_mul_loop:
	CMPQ R12, R13
	JGE hash_mul_done

	// multiply-shift hash: odd constant multiply, high bits, bucket mask
	MOVL (R10)(R12*4), AX
	IMULQ R14, AX
	SHRQ $0x10, AX
	ANDL R15, AX

	// bucket store of the current position
	MOVW R12, (R11)(AX*2)
	ADDQ $0x1, R12
	JMP hash_mul_loop

hash_mul_done:
	RET
