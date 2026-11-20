#include "textflag.h"

// func HashUpdateBadStride(table []uint16, data []byte, pos int, limit int)
// Negative case: the body unrolls two hash units but the position advances by
// four, so the constraint stride == times fails and neither engine may claim
// the loop (the skipped positions would leave stale bucket entries).
TEXT ·HashUpdateBadStride(SB), NOSPLIT, $0-40
	MOVQ table_base+0(FP), R8
	MOVQ data_base+24(FP), AX
	MOVQ limit+48(FP), R9
	XORL R10, R10
update:
	MOVL (AX)(R10*1), R11
	MOVL 2(AX)(R10*1), R12
	XORQ R13, R13
	CRC32L R11, R13
	ANDL $4095, R13
	XORQ R11, R11
	CRC32L R12, R11
	ANDL $4095, R11
	MOVW R10, (R8)(R13*2)
	ADDQ $4, R10
	MOVW R10, (R8)(R11*2)
	ADDQ $4, R10
	CMPQ R10, R9
	JL update
	RET
