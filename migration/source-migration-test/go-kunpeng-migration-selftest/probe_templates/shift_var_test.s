// Variable-shift boundary probe (z07). LSLV/LSRV need WORD encoding;
// this probe verifies immediate-shift forms and documents the boundary.
#include "textflag.h"

TEXT ·shiftImm(SB), NOSPLIT, $0-24
	MOVD val+0(FP), R0
	LSL $10, R0, R1     // logical shift left by immediate
	LSR $8, R0, R2      // logical shift right by immediate
	MOVD R1, lo+8(FP)   // (z5-b1: returns follow args — ret+0 clobbered val)
	MOVD R2, hi+16(FP)
	RET

// Variable shift via WORD: lslv x1, x0, x2 → WORD $0x9ac02000|(Rm<<16)|(Rn<<5)|Rd
// (z5-b1: the old constant 0x9ac02041 had Rn/Rm swapped — it encoded
// lslv x1, x2, x0, i.e. amt<<val. 920B hardware-verified the fix below.)
// Empirical semantics on 920B: shift amount is amt mod 64 (NOT zeroed at
// >=64 — 1<<64 gives 1, 1<<65 gives 2).
TEXT ·shiftVarLSLV(SB), NOSPLIT, $0-24
	MOVD val+0(FP), R0
	MOVD amt+8(FP), R2
	WORD $0x9ac22001    // lslv x1, x0, x2 (Rn=R0 val, Rm=R2 amt, Rd=R1)
	MOVD R1, ret+16(FP)
	RET
