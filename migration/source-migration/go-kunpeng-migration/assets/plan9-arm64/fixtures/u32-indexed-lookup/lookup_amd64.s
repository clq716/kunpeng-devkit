// Recognition regression fixture: AVX2 vector-index gather over a uint32
// table (u32-indexed-lookup / vpgatherdd-lookup-chunk, recall tier) plus a
// scalar gather loop variant (scalar-gather-lookup-loop).
#include "textflag.h"

TEXT ·gatherVpgatherdd(SB), NOSPLIT, $0-32
	MOVQ table+0(FP), R10
	MOVQ indices+8(FP), R11
	MOVQ dst+16(FP), R12
	MOVQ n+24(FP), R13
	XORQ R14, R14

gather_vec_loop:
	CMPQ R14, R13
	JGE gather_vec_done
	VPBROADCASTD R14, Z2
	VPGATHERDD (R11)(Z2*4), Z1, K1
	VPTESTMD Z1, Z1, K1
	MOVL (R11)(R14*4), AX
	VPSCATTERDD Z1, K1, (R12)(Z2*4)
	ADDQ $0x1, R14
	JMP gather_vec_loop

gather_vec_done:
	RET

TEXT ·gatherScalar(SB), NOSPLIT, $0-32
	MOVQ table+0(FP), R10
	MOVQ indices+8(FP), R11
	MOVQ dst+16(FP), R12
	MOVQ n+24(FP), R13
	XORQ R14, R14

gather_scalar_loop:
	CMPQ R14, R13
	JGE gather_scalar_done

	// index element, then table entry at that index, stored to dst slot
	MOVL (R11)(R14*4), AX
	MOVL (R10)(AX*4), BX
	MOVL BX, (R12)(R14*4)
	ADDQ $0x1, R14
	JMP gather_scalar_loop

gather_scalar_done:
	RET
