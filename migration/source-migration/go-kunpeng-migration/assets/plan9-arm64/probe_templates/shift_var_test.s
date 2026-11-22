// Variable-shift boundary probe (z07). LSLV/LSRV need WORD encoding;
// this probe verifies immediate-shift forms and documents the boundary.
#include "textflag.h"

TEXT ·shiftImm(SB), NOSPLIT, $0-16
	MOVD val+0(FP), R0
	LSL $10, R0, R1     // logical shift left by immediate
	LSR $8, R0, R2      // logical shift right by immediate
	MOVD R1, ret+0(FP)
	MOVD R2, ret+8(FP)
	RET

// Variable shift via WORD: lslv x1, x0, x2 → WORD $0x9ac02000|(R2<<16)|(R0<<5)|R1
// Verify: shift amount from register; >=64 → result 0 (unsigned)
TEXT ·shiftVarLSLV(SB), NOSPLIT, $0-16
	MOVD val+0(FP), R0
	MOVD amt+8(FP), R2
	WORD $0x9ac02041    // lslv x1, x0, x2 (pre-computed for R0,R1,R2)
	MOVD R1, ret+8(FP)
	RET
