package recordscan

func scanRecords(in, dst *byte, count int) (sum int)

func whole(src, dst []byte, count int) progress {
	return progress{count: count, sum: scanRecords(&src[0], &dst[0], count)}
}
