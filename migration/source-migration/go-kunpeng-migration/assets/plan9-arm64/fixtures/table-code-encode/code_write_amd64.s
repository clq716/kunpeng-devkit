// Recognition regression fixture: table-driven variable-length code emission
// into an lsb-first bitstream (table-code-encode /
// table-entry-code-bitstream-chain, recall tier).
#include "textflag.h"

TEXT ·codeWriteLoop(SB), NOSPLIT, $0-40
	MOVQ table+0(FP), R10
	MOVQ input+8(FP), R11
	MOVQ buf+16(FP), R12
	MOVQ n+24(FP), R13
	MOVQ (R12), DX
	MOVQ 8(R12), BX
	MOVQ 16(R12), SI
	XORQ R14, R14

code_write_loop:
	CMPQ R14, R13
	JGE code_write_done

	// table entry: code in low bits, length above; lsb-first merge
	MOVL (R10)(R14*4), AX
	ANDL $0xffff, AX
	SHRQ $0x10, AX
	SHLQ CL, DX
	ORQ AX, DX
	ADDQ $0x8, BX
	MOVQ DX, (R12)
	ADDQ $0x1, R14
	JMP code_write_loop

code_write_done:
	RET
