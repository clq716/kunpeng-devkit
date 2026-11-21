// Recognition regression fixture: CRC32C hash-table index back-fill loop
// (hash-index-update / crc32-update-unrolled-loop, proof tier, positions=1,
// phased layout mirrors the fastgo lz77 update_4_hash steady state).
#include "textflag.h"

TEXT ·hashCrc32Backfill(SB), NOSPLIT, $0-32
	MOVQ data+0(FP), R10
	MOVQ table+8(FP), R11
	MOVQ pos+16(FP), R12
	MOVQ limit+24(FP), R13
	MOVQ $0xfff0, R14
	MOVQ $0x0, R15

hash_crc_loop:
	CMPQ R12, R13
	JGE hash_crc_done

	// phase 1: key load
	MOVL (R10)(R12*4), BX

	// phase 2: zero-init CRC, CRC32 update, bucket mask
	XORQ R15, R15
	CRC32L BX, R15
	ANDL R14, R15

	// phase 3: bucket store + position advance
	MOVW R12, (R11)(R15*2)
	ADDQ $0x1, R12
	JMP hash_crc_loop

hash_crc_done:
	RET
