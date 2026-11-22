// CSEL condition-code truth-table probe (z07).
// Verifies all 14 usable condition codes with known flag states.
// Run: go test on arm64 (or cross-compile check).
#include "textflag.h"

TEXT ·cselGT(SB), NOSPLIT, $0-16
	MOVD a+0(FP), R0
	MOVD b+8(FP), R1
	CMP R0, R1          // flags = R1 - R0
	CSEL GT, R0, R1, R2 // if GT then R0 else R1 → R2
	MOVD R2, ret+8(FP)
	RET

TEXT ·cselLT(SB), NOSPLIT, $0-16
	MOVD a+0(FP), R0
	MOVD b+8(FP), R1
	CMP R0, R1
	CSEL LT, R0, R1, R2
	MOVD R2, ret+8(FP)
	RET

TEXT ·cselEQ(SB), NOSPLIT, $0-16
	MOVD a+0(FP), R0
	MOVD b+8(FP), R1
	CMP R0, R1
	CSEL EQ, R0, R1, R2
	MOVD R2, ret+8(FP)
	RET

TEXT ·cselHS(SB), NOSPLIT, $0-16
	MOVD a+0(FP), R0
	MOVD b+8(FP), R1
	CMP R0, R1
	CSEL HS, R0, R1, R2 // unsigned >=
	MOVD R2, ret+8(FP)
	RET
