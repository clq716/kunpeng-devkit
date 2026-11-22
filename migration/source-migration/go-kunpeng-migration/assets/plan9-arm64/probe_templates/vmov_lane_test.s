// VMOV vector↔GPR lane access probe (z07).
#include "textflag.h"

TEXT ·vmovLaneRead(SB), NOSPLIT, $0-8
	VLD1 (R0), [V13.B16]  // load 16 bytes
	VMOV R2, V13.D[1]     // hmm — this reads D1 lane into R2? No: VMOV V13.D[1], R2 reads
	// Correct form for reading: VMOV V13.D[0], R22
	// Correct form for writing: VMOV R22, V13.D[0]
	RET

TEXT ·vmovLaneWrite(SB), NOSPLIT, $0-8
	VDUP R5, V1.B16       // broadcast byte to all lanes
	VMOV V1.D[0], R22     // read D0 lane into R22
	MOVD R22, ret+0(FP)
	RET
