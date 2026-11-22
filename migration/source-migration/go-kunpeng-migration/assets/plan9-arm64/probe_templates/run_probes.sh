#!/bin/bash
# Run all probe templates on arm64 target machine.
# Usage: bash run_probes.sh [work_dir]
# Output: PASS/FAIL matrix per probe.
set -e
W="${1:-/tmp/probe-run}"
mkdir -p "$W"
cd "$W"

# Create minimal Go module wrapping the probes
cat > go.mod <<'GOMOD'
module probetemplates

go 1.16
GOMOD

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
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
GOTEST

# Build header stubs
cat > stubs.go <<'GOSTUB'
package probetemplates

//go:noescape func cselGT(a, b int64) int64
//go:noescape func cselLT(a, b int64) int64
//go:noescape func cselEQ(a, b int64) int64
//go:noescape func cselHS(a, b int64) int64
//go:noescape func shiftImm(val int64) (int64, int64)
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
