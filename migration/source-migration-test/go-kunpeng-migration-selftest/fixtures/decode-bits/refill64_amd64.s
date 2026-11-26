#include "textflag.h"

// func ReadBits(in []byte, nbits int, rounds int) uint64
// Positive case: BMI2 bit-stream reader distilled from fastgo decode_amd64.s
// (decodeHuffmanAsmArchV3). Two recall families share this loop:
// bitbuf-refill64 (SHLX refill chain) and bitfield-extract-consume
// (MOVQ+BZHIQ+SHRXQ). The trailing refill keeps the 8-byte safety margin
// contract; it is never run out of bounds because rounds bounds the loop.
TEXT ·ReadBits(SB), NOSPLIT, $0-56
	MOVQ in_base+0(FP), BX
	MOVQ in_len+8(FP), CX
	LEAQ (BX)(CX*1), SI
	SUBQ $8, SI
	XORL DI, DI
	XORL R8, R8
	MOVQ nbits+24(FP), R9
	XORL R11, R11
loop:
	MOVQ DI, AX
	BZHIQ R9, AX, AX
	SHRXQ R9, DI, DI
	SUBQ R9, R8
	ADDQ AX, R11
	SHLXQ R8, (BX), DX
	ORQ DX, DI
	MOVQ $+64, DX
	SUBQ R8, DX
	SHRQ $+3, DX
	ADDQ DX, BX
	LEAQ (R8)(DX*8), R8
	INCQ R11
	CMPQ R11, rounds+32(FP)
	JL loop
	MOVQ R11, ret+48(FP)
	RET
