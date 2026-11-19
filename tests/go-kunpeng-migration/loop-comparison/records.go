package recordscan

import "os"

var mode = os.Getenv("RECORD_SCAN_MODE")

type progress struct {
	count int
	sum   int
}

// Used only by the differential driver to inspect the state at the return to Go.
var boundary func(progress, []byte)
var countLocal *int

func prefix(a, b []byte) int {
	for i := range a {
		if a[i] != b[i] {
			return i
		}
	}
	return len(a)
}

//go:noinline
func local(a, b []byte) int {
	if countLocal != nil {
		*countLocal++
	}
	return prefix(a, b)
}

func one(src, dst []byte, p *progress, separate bool) {
	base := 64 * p.count
	a, b := src[base:base+32], src[base+32:base+64]
	var n int
	if separate {
		n = local(a, b)
	} else {
		n = prefix(a, b)
	}
	dst[p.count] = byte(n)
	p.count++
	p.sum += n
}

func Scan(src, dst []byte) (int, int) {
	records := len(src) / 64
	if len(dst) < records {
		records = len(dst)
	}
	// Leave one complete record for the host so the differential also observes resumption.
	limit := records - 1
	p := progress{}
	if limit > 0 {
		switch mode {
		case "whole":
			p = whole(src, dst, limit)
		default:
			for p.count < limit {
				one(src, dst, &p, mode == "local")
			}
		}
		if boundary != nil {
			boundary(p, dst)
		}
	}
	for p.count < records {
		one(src, dst, &p, false)
	}
	return p.count, p.sum
}
