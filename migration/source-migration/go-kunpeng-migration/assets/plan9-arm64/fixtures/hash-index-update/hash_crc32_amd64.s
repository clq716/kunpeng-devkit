// Recognition regression fixture: CRC32C hash-table index back-fill loop
// (hash-index-update / crc32-update-unrolled-loop, proof tier, positions=2,
// faithful fastgo update_4_hash steady-state layout: loads first, then the
// zero/CRC32/mask phase per position, then bucket stores with stride advance).
#include "textflag.h"

TEXT ·hashCrc32Backfill(SB), NOSPLIT, $0-32
	MOVQ data+0(FP), R10
	MOVQ table+8(FP), R11
	MOVQ pos+16(FP), R12
	MOVQ limit+24(FP), R13

hash_crc_loop:
	// phase 1: key loads (stride=2, disp = i*stride)
	MOVL (R10)(R12*1), BX
	MOVL 2(R10)(R12*1), BP
	// phase 2: zero-init CRC, CRC32 update, bucket mask
	XORQ R15, R15
	CRC32L BX, R15
	ANDL $+4095, R15
	XORQ BX, BX
	CRC32L BP, BX
	ANDL $+4095, BX
	// phase 3: bucket stores + stride advance
	MOVW R12, (R11)(R15*2)
	ADDQ $0x02, R12
	MOVW R12, (R11)(BX*2)
	ADDQ $0x02, R12
	CMPQ R12, R13
	JL hash_crc_loop
	RET
