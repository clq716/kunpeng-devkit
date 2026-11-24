// Recognition regression fixture: AVX2 vector-index gather over a uint32
// table (u32-indexed-lookup / vpgatherdd-lookup-chunk, recall tier) plus a
// scalar gather loop variant (scalar-gather-lookup-loop).
#include "textflag.h"

TEXT ·gatherVpgatherdd(SB), NOSPLIT, $0-32
	MOVQ table+0(FP), R10
	MOVQ indices+8(FP), R11
	MOVQ dst+16(FP), R12
	MOVQ n+24(FP), R13
	MOVQ $0x55555555, R15
	VPBROADCASTD R15, Z2

gather_vec_loop:
	MOVL (R11)(R14*4), AX
	VPGATHERDD (R10)(Z2*4), Z1, K1
	MOVL AX, (R12)(R14*4)
	ADDQ $0x1, R14
	CMPQ R14, R13
	JB gather_vec_loop
	RET

TEXT ·gatherScalar(SB), NOSPLIT, $0-32
	MOVQ table+0(FP), R10
	MOVQ indices+8(FP), R11
	MOVQ dst+16(FP), R12
	MOVQ n+24(FP), R13

gather_scalar_loop:
	// index element, then table entry at that index, stored to dst slot
	MOVL (R11)(R14*4), AX
	MOVL (R10)(AX*4), BX
	MOVL BX, (R12)(R14*4)
	ADDQ $0x1, R14
	CMPQ R14, R13
	JB gather_scalar_loop
	RET
