// VMOV vector↔GPR lane access probe (z07).
#include "textflag.h"

TEXT ·vmovLaneRead(SB), NOSPLIT, $0-16
	// (z5-b1: the original body read uninitialized registers and never
	// wrote the return slot — it passed vacuously. Broadcast the input and
	// read lane D[0] back; callers assert the round trip.)
	VDUP R0, V1.B16       // broadcast v to all 16 byte lanes
	VMOV V1.D[0], R2      // read D[0] back into a GPR
	MOVD R2, ret+8(FP)
	RET

TEXT ·vmovLaneWrite(SB), NOSPLIT, $0-24
	VDUP R0, V1.B16       // broadcast v to all lanes
	VMOV R1, V2.D[0]      // overwrite lane D[0] with b (GPR -> vector lane)
	VMOV V2.D[0], R3      // read the lane back (vector -> GPR)
	MOVD R3, ret+16(FP)
	RET
