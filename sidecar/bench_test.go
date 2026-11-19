package main

import (
	"bytes"
	"fmt"
	"io"
	"testing"

	"github.com/charmbracelet/x/vt"
)

func BenchmarkEmulatorLines(b *testing.B) {
	var buf bytes.Buffer
	for i := 0; i < 10000; i++ {
		fmt.Fprintf(&buf, "%d\r\n", i)
	}
	em := vt.NewEmulator(120, 40)
	em.SetScrollbackSize(10000)
	go io.Copy(io.Discard, em)
	b.SetBytes(int64(buf.Len()))
	b.ResetTimer()
	for i := 0; i < b.N; i++ {
		em.Write(buf.Bytes())
	}
}
