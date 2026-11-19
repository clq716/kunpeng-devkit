#include "textflag.h"

// Count the common prefix of each pair of fixed-width keys and commit the length.
TEXT ·scanRecords(SB), NOSPLIT, $0-32
    MOVQ in+0(FP), SI
    MOVQ dst+8(FP), R8
    MOVQ count+16(FP), R9
    XORQ R10, R10
record:
    TESTQ R9, R9
    JE done
    LEAQ 32(SI), DI
    MOVQ $32, DX
    XORQ CX, CX
check:
    CMPQ CX, DX
    JGE commit
scan:
    MOVBLZX (SI)(CX*1), AX
    CMPB AL, (DI)(CX*1)
    JNE commit
    INCQ CX
    JMP check
commit:
    MOVB CL, (R8)
    ADDQ CX, R10
    INCQ R8
    ADDQ $64, SI
    DECQ R9
    JMP record
done:
    MOVQ R10, sum+24(FP)
    RET
