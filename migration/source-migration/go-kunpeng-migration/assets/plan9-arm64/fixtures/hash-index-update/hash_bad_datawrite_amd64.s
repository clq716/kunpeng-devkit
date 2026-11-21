// Negative fixture for hash-index-update: the loop body writes the data
// segment register through the hash accumulator, violating the read-only
// data contract. Both engines must refuse matched takeover here.
#include "textflag.h"

TEXT ·hashBadDataWrite(SB), NOSPLIT, $0-32
	MOVQ data+0(FP), R10
	MOVQ table+8(FP), R11
	MOVQ pos+16(FP), R12
	MOVQ limit+24(FP), R13
	MOVQ $0x9e3779b1, R14
	MOVQ $0xffff, R15

hash_bad_loop:
	CMPQ R12, R13
	JGE hash_bad_done

	MOVL (R10)(R12*4), AX
	IMULQ R14, AX
	SHRQ $0x10, AX
	ANDL R15, AX
	// contract violation: the index accumulator feeds a write into data
	ADDQ AX, R10
	MOVW R12, (R11)(AX*2)
	ADDQ $0x1, R12
	JMP hash_bad_loop

hash_bad_done:
	RET
