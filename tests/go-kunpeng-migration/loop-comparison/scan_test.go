package recordscan

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io/ioutil"
	"os"
	"strings"
	"testing"
)

func fingerprint(data []byte) string { return fmt.Sprintf("%x", sha256.Sum256(data)) }

func input(tb testing.TB) []byte {
	tb.Helper()
	data, err := ioutil.ReadFile(os.Getenv("PLAN9_ENTRY_INPUT"))
	if err != nil || len(data) < 3*64 {
		tb.Fatal("missing multi-record workload", err)
	}
	return data
}

func TestScan(t *testing.T) {
	data := input(t)
	// Boundaries and early return use fresh storage and a reference written without the candidate.
	for _, size := range []int{0, 1, 63, 64, 127, 128, len(data)} {
		for _, capacity := range []int{0, 1, 5, size / 64} {
			out := bytes.Repeat([]byte{255}, capacity+1)
			count, sum := Scan(data[:size], out[:capacity])
			expected := append([]byte(nil), bytes.Repeat([]byte{255}, capacity+1)...)
			wantCount, wantSum := 0, 0
			for i := 0; i+64 <= size && wantCount < capacity; i += 64 {
				n := 0
				for n < 32 && data[i+n] == data[i+32+n] {
					n++
				}
				expected[wantCount] = byte(n)
				wantSum += n
				wantCount++
			}
			if !bytes.Equal(expected, out) || count != wantCount || sum != wantSum {
				t.Fatalf("len=%d cap=%d: output, sentinel or continuation differs", size, capacity)
			}
		}
	}
	out := bytes.Repeat([]byte{255}, len(data)/64)
	effects := strings.Fields(os.Getenv("PLAN9_LOOP_EFFECTS"))
	before, after := map[string]string{}, map[string]string{}
	for _, effect := range effects {
		before[effect] = fingerprint(out)
	}
	var observed progress
	boundary = func(p progress, dst []byte) {
		observed = p
		for _, effect := range effects {
			after[effect] = fingerprint(dst)
		}
	}
	localUnits := 0
	countLocal = &localUnits
	count, sum := Scan(data, out)
	countLocal = nil
	boundary = nil
	locals := []string{}
	if mode == "local" && localUnits > 0 {
		locals = strings.Fields(os.Getenv("PLAN9_LOOP_CHILDREN"))
	}
	event := map[string]interface{}{"mode": mode, "entry": "Scan", "input_sha256": fingerprint(data),
		"output_sha256": fingerprint(out), "state_sha256": fingerprint([]byte(fmt.Sprint(count, "/", sum))),
		"consumed": count * 64, "vector_units": 0, "local_units": localUnits, "local_region_ids": locals,
		"checkpoint": map[string]interface{}{"iterations": observed.count, "progress": observed.count * 64,
			"before": before, "after": after}}
	raw, err := json.Marshal(event)
	if err != nil {
		t.Fatal(err)
	}
	fmt.Printf("PLAN9_LOOP_TRIAL %s\n", raw)
}

var sink int

func BenchmarkScan(b *testing.B) {
	data := input(b)
	out := make([]byte, len(data)/64)
	b.SetBytes(int64(len(data)))
	b.ResetTimer()
	for i := 0; i < b.N; i++ {
		_, sink = Scan(data, out)
	}
	b.ReportMetric(float64(len(data)), "input-B/op")
}
