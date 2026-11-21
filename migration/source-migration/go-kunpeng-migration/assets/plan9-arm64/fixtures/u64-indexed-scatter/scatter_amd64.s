// Recognition regression fixture: AVX-512 masked scatter through 64-bit
// indices (u64-indexed-scatter / vpscatterqq-chunk, recall tier; corpus
// V118 restricted contract) plus a scalar scatter loop variant.
#include "textflag.h"

TEXT ·scatterVpscatterqq(SB), NOSPLIT, $0-32
	MOVQ values+0(FP), R10
	MOVQ indices+8(FP), R11
	MOVQ dst+16(FP), R12
	MOVQ n+24(FP), R13
	XORQ R14, R14

scatter_vec_loop:
	CMPQ R14, R13
	JGE scatter_vec_done
	VMOVDQU64 (R10)(R14*8), Z10
	VMOVDQU64 (R11)(R14*8), Z9
	KXORQ K0, K0, K6
	VPSCATTERQQ Z10, K6, (R12)(Z9*1)
	ADDQ $0x1, R14
	JMP scatter_vec_loop

scatter_vec_done:
	RET

TEXT ·scatterScalar(SB), NOSPLIT, $0-32
	MOVQ values+0(FP), R10
	MOVQ indices+8(FP), R11
	MOVQ dst+16(FP), R12
	MOVQ n+24(FP), R13
	XORQ R14, R14

scatter_scalar_loop:
	CMPQ R14, R13
	JGE scatter_scalar_done

	// value element and index element, stored through the index
	MOVQ (R10)(R14*8), AX
	MOVQ (R11)(R14*8), BX
	MOVQ AX, (R12)(BX*8)
	ADDQ $0x1, R14
	JMP scatter_scalar_loop

scatter_scalar_done:
	RET
