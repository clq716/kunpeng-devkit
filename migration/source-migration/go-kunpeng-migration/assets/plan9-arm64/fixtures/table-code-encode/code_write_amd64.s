// Recognition regression fixture: table-driven variable-length code emission
// into an lsb-first bitstream (table-code-encode /
// table-entry-code-bitstream-chain, recall tier). Length extraction copies the
// entry to a scratch register so the code value has a unique reaching def at
// the merge.
#include "textflag.h"

TEXT ·codeWriteLoop(SB), NOSPLIT, $0-40
	MOVQ table+0(FP), R10
	MOVQ input+8(FP), R11
	MOVQ buf+16(FP), R12
	MOVQ n+24(FP), R13
	MOVQ (R12), DX
	MOVQ 8(R12), BX

code_write_loop:
	// table entry: code in low bits, length above; lsb-first merge
	MOVL (R10)(R14*4), AX
	ANDL $0xffff, AX
	MOVQ AX, R9
	SHRQ $0x10, R9
	SHLQ CL, DX
	ORQ AX, DX
	ADDQ $0x8, BX
	MOVQ DX, (R12)
	ADDQ $0x1, R14
	CMPQ R14, R13
	JB code_write_loop
	RET
