#include "textflag.h"

// func HashUpdate(table []uint16, data []byte, pos int, limit int)
// Positive case: 2-wide CRC32 hash table back-fill distilled from fastgo lz77
// update_4_hash (12 identical loops). The engine proves it as
// hash-index-update with mask=4095, stride=2, unroll=2 bound from the source.
TEXT ·HashUpdate(SB), NOSPLIT, $0-40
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
	ADDQ $2, R10
	MOVW R10, (R8)(R11*2)
	ADDQ $2, R10
	CMPQ R10, R9
	JL update
	RET
