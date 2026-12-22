// Speed test for `ulpose bench`: the same source and compiler for every target, so only the way it runs differs.
package main

import (
	"bytes"
	"encoding/json"
	"io"
	"os"
	"os/exec"
	"sort"
	"time"
)

var sink float64

func compute() {
	const n = 220
	var a, b, c [n][n]float64
	for i := range a {
		for j := range a[i] {
			a[i][j], b[i][j] = float64(i*j%7), float64(i+j)
		}
	}
	h := uint64(1)
	for r := 0; r < 4; r++ {
		for i := 0; i < n; i++ {
			for j := 0; j < n; j++ {
				for k := 0; k < n; k++ {
					c[i][j] += a[i][k] * b[k][j]
				}
			}
		}
		for i := uint64(0); i < 30_000_000; i++ {
			h = (h ^ i) * 1099511628211
		}
	}
	sink = c[3][5] + float64(h&1)
}

func allocate() {
	for r := 0; r < 5; r++ {
		m := map[int][]byte{}
		for i := 0; i < 300_000; i++ {
			m[i%50_000] = make([]byte, 256+i%512)
		}
		sink = float64(len(m))
	}
}

func disk() {
	block := bytes.Repeat([]byte("0123456789abcdef"), 1<<16)
	f, err := os.Create("bench.tmp")
	check(err)
	for i := 0; i < 200; i++ {
		_, err = f.Write(block)
		check(err)
	}
	check(f.Sync())
	_, err = f.Seek(0, 0)
	check(err)
	_, err = io.Copy(io.Discard, f)
	check(err)
	check(f.Close())
	check(os.Remove("bench.tmp"))
}

func spawn() {
	self, err := os.Executable()
	check(err)
	for i := 0; i < 50; i++ {
		check(exec.Command(self, "nothing").Run())
	}
}

func check(err error) {
	if err != nil {
		panic(err)
	}
}

func main() {
	if len(os.Args) > 1 {
		return
	}
	out := map[string]float64{}
	for name, f := range map[string]func(){"compute": compute, "allocate": allocate, "disk": disk, "spawn": spawn} {
		var ms []float64
		for i := 0; i < 5; i++ {
			t := time.Now()
			f()
			ms = append(ms, float64(time.Since(t).Microseconds())/1000)
		}
		sort.Float64s(ms)
		out[name] = ms[2]
	}
	json.NewEncoder(os.Stdout).Encode(out)
}
