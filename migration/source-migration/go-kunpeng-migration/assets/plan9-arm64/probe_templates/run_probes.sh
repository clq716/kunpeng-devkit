#!/bin/bash
# Run all probe templates on arm64 target machine.
# Usage: bash run_probes.sh [work_dir]
# Output: PASS/FAIL matrix per probe.
set -e
W="${1:-/tmp/probe-run}"
# Resolve the script's own directory BEFORE cd "$W": $0 is relative when
# invoked as `bash run_probes.sh` from the template dir, and after the cd
# it would resolve to the work dir itself (z5-b1: cp '*.s' not found).
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$W"
cd "$W"

# Create minimal Go module wrapping the probes
cat > go.mod <<'GOMOD'
module probetemplates

go 1.16
GOMOD

cp "$SCRIPT_DIR"/*.s .

# Generate test file
cat > probe_test.go <<'GOTEST'
package probetemplates

import "testing"

func TestCselGT(t *testing.T) {
    got := cselGT(5, 3)
    if got != 5 { t.Errorf("cselGT(5,3)=%d, want 5", got) }
    got = cselGT(3, 5)
    if got != 5 { t.Errorf("cselGT(3,5)=%d, want 5", got) }
}

func TestShiftImm(t *testing.T) {
    lo, _ := shiftImm(0x12345678)
    if lo != 0x12345678<<10 { t.Errorf("shiftImm lo=%x", lo) }
}

func TestShiftVarLSLV(t *testing.T) {
    if got := shiftVarLSLV(1, 4); got != 16 {
        t.Errorf("shiftVarLSLV(1,4)=%d, want 16", got)
    }
    if got := shiftVarLSLV(1, 64); got != 1 { // 920B: amount is mod 64
        t.Errorf("shiftVarLSLV(1,64)=%d, want 1", got)
    }
    if got := shiftVarLSLV(1, 65); got != 2 {
        t.Errorf("shiftVarLSLV(1,65)=%d, want 2", got)
    }
}

func TestVmovLane(t *testing.T) {
    // VDUP to B16 replicates the byte across all 16 lanes, so D[0] reads
    // back as the 8-byte pattern, not the single byte (920B-verified).
    if got := vmovLaneRead(0xAB); uint64(got) != 0xABABABABABABABAB {
        t.Errorf("vmovLaneRead(0xAB)=%#x, want 0xabab..ab", got)
    }
    if got := vmovLaneWrite(0x11, 0x22); got != 0x22 {
        t.Errorf("vmovLaneWrite(0x11,0x22)=%#x, want 0x22", got)
    }
}
GOTEST

# Build header stubs
cat > stubs.go <<'GOSTUB'
package probetemplates

// Declarations must be real funcs with //go:noescape on its own line —
// commented-out declarations leave the asm symbols invisible to Go
// (z5-b1: test compile failed with undefined: cselGT).
//go:noescape
func cselGT(a, b int64) int64

//go:noescape
func cselLT(a, b int64) int64

//go:noescape
func cselEQ(a, b int64) int64

//go:noescape
func cselHS(a, b int64) int64

//go:noescape
func shiftImm(val int64) (lo, hi int64)

//go:noescape
func shiftVarLSLV(val, sh int64) int64

//go:noescape
func vmovLaneRead(v int64) int64

//go:noescape
// int64, not uint8: sub-register args leave upper bits undefined
// under the register ABI (z5-b1: read-back saw the previous test's 0xab)
func vmovLaneWrite(v int64, b int64) int64
GOSTUB

echo "=== Probe compile check ==="
if go build ./... 2>&1; then
    echo "COMPILE: PASS"
else
    echo "COMPILE: FAIL"
    exit 1
fi

echo "=== Probe runtime check ==="
if go test -v -count=1 ./... 2>&1; then
    echo "RUNTIME: PASS"
else
    echo "RUNTIME: FAIL"
fi
