package main

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/prometheus/prometheus/model/labels"
	"github.com/prometheus/prometheus/storage"
)

type countingSource struct {
	exportSource
	opens int
}

func (c *countingSource) Open(name string) (io.ReadCloser, error) {
	c.opens++
	return c.exportSource.Open(name)
}

type trackingReadSource struct {
	exportSource
	bytes int64
}

func (t *trackingReadSource) Open(name string) (io.ReadCloser, error) {
	rc, err := t.exportSource.Open(name)
	if err != nil {
		return nil, err
	}
	return &trackingReadCloser{ReadCloser: rc, src: t}, nil
}

type trackingReadCloser struct {
	io.ReadCloser
	src *trackingReadSource
}

func (t *trackingReadCloser) Read(p []byte) (int, error) {
	n, err := t.ReadCloser.Read(p)
	t.src.bytes += int64(n)
	return n, err
}

func TestIndexReadsOneHeaderPerGroup(t *testing.T) {
	dir := t.TempDir()
	starts := []int64{synthT0Ms/1000 - 900, synthT0Ms / 1000, synthT0Ms/1000 + 900}
	for _, metric := range []string{"a_gauge", "b_gauge", "c_gauge"} {
		for i, cs := range starts {
			writeExportFile(t, dir, metric, cs, []synthSeries{{
				Labels:  map[string]string{"pod": "p1"},
				Samples: []synthSample{{T: cs*1000 + 1000, V: float64(i)}},
			}})
		}
	}
	base, err := openSource(dir)
	if err != nil {
		t.Fatalf("openSource: %v", err)
	}
	defer base.Close()
	cs := &countingSource{exportSource: base}
	idx, err := buildIndex(cs, dir, false, io.Discard)
	if err != nil {
		t.Fatalf("buildIndex: %v", err)
	}
	if len(idx.names) != 3 {
		t.Errorf("metrics = %d, want 3", len(idx.names))
	}
	if cs.opens != 3 {
		t.Errorf("index opened %d files, want 3 (one header per metric group)", cs.opens)
	}
}

func TestHeaderReadBoundedPrefixRetry(t *testing.T) {
	dir := t.TempDir()
	startSec := synthT0Ms / 1000
	mkSamples := func(n int) []synthSample {
		out := make([]synthSample, n)
		for i := range out {
			out[i] = synthSample{T: synthT0Ms + int64(i)*1000, V: float64(i)}
		}
		return out
	}
	// First series ends between the 16 KiB first prefix and the 256 KiB retry
	// prefix; the second series makes the whole member much larger than the
	// retry bound.
	path := writeExportFile(t, dir, "header_retry", startSec, []synthSeries{
		{Labels: map[string]string{"series": "first"}, Samples: mkSamples(2000)},
		{Labels: map[string]string{"series": "second"}, Samples: mkSamples(60000)},
	})
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	base, err := openSource(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer base.Close()
	ts := &trackingReadSource{exportSource: base}
	h, err := readHeaderFromSource(ts, filepath.Base(path), info.Size())
	if err != nil {
		t.Fatalf("readHeaderFromSource: %v", err)
	}
	if h.FirstName != "header_retry" {
		t.Errorf("FirstName = %q, want header_retry", h.FirstName)
	}
	const firstPrefix, retryPrefix = 16384, 256 << 10
	if ts.bytes <= firstPrefix {
		t.Errorf("read %d bytes, expected the 16 KiB prefix to be insufficient", ts.bytes)
	}
	if ts.bytes > firstPrefix+retryPrefix {
		t.Errorf("read %d bytes, want at most %d (16 KiB prefix + 256 KiB retry)", ts.bytes, firstPrefix+retryPrefix)
	}
	if ts.bytes >= info.Size() {
		t.Errorf("read %d bytes, whole member is %d: fell back to full read", ts.bytes, info.Size())
	}
}

func TestStrayJSONRefused(t *testing.T) {
	dir := t.TempDir()
	writeExportFile(t, dir, "m_a", synthT0Ms/1000, []synthSeries{{Labels: map[string]string{"pod": "p1"}, Samples: []synthSample{{T: synthT0Ms, V: 1}}}})
	if err := os.WriteFile(filepath.Join(dir, "notes.json"), []byte(`{}`), 0o644); err != nil {
		t.Fatal(err)
	}
	src, err := openSource(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer src.Close()
	_, err = buildIndex(src, dir, false, io.Discard)
	if err == nil || !strings.Contains(err.Error(), "is not named METRIC.CHUNKSTART.json") {
		t.Errorf("buildIndex error = %v, want converter's name refusal", err)
	}
}

func TestMissingChunkRefusedAtStartup(t *testing.T) {
	dir := t.TempDir()
	starts := []int64{synthT0Ms / 1000, synthT0Ms/1000 + 900}
	for _, metric := range []string{"m_a", "m_b"} {
		for _, cs := range starts {
			writeExportFile(t, dir, metric, cs, []synthSeries{{
				Labels:  map[string]string{"pod": "p1"},
				Samples: []synthSample{{T: cs*1000 + 1000, V: 1}},
			}})
		}
	}
	// Remove one chunk file.
	if err := os.Remove(filepath.Join(dir, exportFileName("m_b", starts[1]))); err != nil {
		t.Fatal(err)
	}
	src, err := openSource(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer src.Close()
	if _, err := buildIndex(src, dir, false, io.Discard); err == nil || !strings.Contains(err.Error(), "chunks have no file") {
		t.Errorf("buildIndex error = %v, want missing-chunk refusal", err)
	}
	var logBuf bytes.Buffer
	idx, err := buildIndex(src, dir, true, &logBuf)
	if err != nil {
		t.Fatalf("allowMissing buildIndex failed: %v", err)
	}
	if !strings.Contains(logBuf.String(), "missing chunk m_b.") {
		t.Errorf("allow-missing log = %q, want the gap named", logBuf.String())
	}
	if len(idx.metrics["m_a"].chunks) != 2 || len(idx.metrics["m_b"].chunks) != 1 {
		t.Errorf("chunk counts: m_a=%d m_b=%d, want 2 and 1", len(idx.metrics["m_a"].chunks), len(idx.metrics["m_b"].chunks))
	}
}

func TestEmptyListingRefused(t *testing.T) {
	dir := t.TempDir()
	src, err := openSource(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer src.Close()
	if _, err := buildIndex(src, dir, false, io.Discard); err == nil || !strings.Contains(err.Error(), "no planner-export JSON files") {
		t.Errorf("buildIndex error = %v, want empty-listing refusal", err)
	}
}

func writeRawMember(t *testing.T, dir, name string, content []byte) {
	t.Helper()
	if err := os.WriteFile(filepath.Join(dir, name), content, 0o644); err != nil {
		t.Fatal(err)
	}
}

func TestLazyContentChecksSurfaceAtQuery(t *testing.T) {
	startSec := synthT0Ms / 1000
	secondStart := startSec + 900
	goodSeries := []synthSeries{{Labels: map[string]string{"pod": "p1"}, Samples: []synthSample{{T: synthT0Ms, V: 1}}}}
	secondSeries := []synthSeries{{Labels: map[string]string{"pod": "p1"}, Samples: []synthSample{{T: secondStart * 1000, V: 2}}}}

	cases := []struct {
		name    string
		raw     func() []byte
		wantSub string
	}{
		{
			name: "status error",
			raw: func() []byte {
				return []byte(`{"status":"error","error":"boom","data":{"resultType":"matrix","result":[]}}`)
			},
			wantSub: "the query did not succeed: boom",
		},
		{
			name: "vector resultType",
			raw: func() []byte {
				return []byte(`{"status":"success","data":{"resultType":"vector","result":[]}}`)
			},
			wantSub: "resultType is \"vector\", not 'matrix'",
		},
		{
			name: "missing __name__",
			raw: func() []byte {
				d := synthDoc("bad_name_metric", []synthSeries{{Labels: map[string]string{"pod": "p1"}, Samples: secondSeries[0].Samples}})
				delete(d.Data.Result[0].Metric, "__name__")
				b, _ := json.Marshal(d)
				return b
			},
			wantSub: "a series has no __name__",
		},
		{
			name: "naming disagreement",
			raw: func() []byte {
				d := synthDoc("other_metric", secondSeries)
				b, _ := json.Marshal(d)
				return b
			},
			wantSub: "does not match this metric's name",
		},
		{
			name: "native histogram",
			raw: func() []byte {
				d := synthDoc("bad_name_metric", nil)
				d.Data.Result = []exportJSONSeries{{
					Metric:     map[string]string{"__name__": "bad_name_metric", "pod": "p1"},
					Values:     [][2]any{},
					Histograms: [][2]any{{float64(secondStart), map[string]any{"count": "1"}}},
				}}
				b, _ := json.Marshal(d)
				return b
			},
			wantSub: "native histogram",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			writeExportFile(t, dir, "bad_name_metric", startSec, goodSeries)
			writeRawMember(t, dir, exportFileName("bad_name_metric", secondStart), tc.raw())
			src, err := openSource(dir)
			if err != nil {
				t.Fatal(err)
			}
			defer src.Close()
			idx, err := buildIndex(src, dir, false, io.Discard)
			if err != nil {
				t.Fatalf("buildIndex should succeed on lazy checks, got: %v", err)
			}
			store := newExportStore(src, idx, 64, 240*time.Second)
			qs := newQueryState(store, 240*time.Second, time.Hour)
			_, _, _, err = qs.evalRange(context.Background(), "bad_name_metric",
				time.UnixMilli(synthT0Ms), time.UnixMilli(secondStart*1000+60_000), 15*time.Second, nil)
			if err == nil || !strings.Contains(err.Error(), tc.wantSub) {
				t.Errorf("query error = %v, want substring %q", err, tc.wantSub)
			}
		})
	}
}

func TestLookbackFirstChunkOnly(t *testing.T) {
	startSec := synthT0Ms / 1000
	dir := t.TempDir()
	// slow_a: 60 s gaps in the first chunk; 5 s gaps in the second (ignored).
	var firstChunk, secondChunk []synthSample
	for i := 0; i < 4; i++ {
		firstChunk = append(firstChunk, synthSample{T: synthT0Ms + int64(i*60)*1000, V: 1})
	}
	for i := 0; i < 100; i++ {
		secondChunk = append(secondChunk, synthSample{T: synthT0Ms + int64(900+i*5)*1000, V: 1})
	}
	writeExportFile(t, dir, "slow_a", startSec, []synthSeries{{Labels: map[string]string{"pod": "p1"}, Samples: firstChunk}})
	writeExportFile(t, dir, "slow_a", startSec+900, []synthSeries{{Labels: map[string]string{"pod": "p1"}, Samples: secondChunk}})
	// fast_b: 5 s gaps in both chunks.
	var fast []synthSample
	for i := 0; i < 100; i++ {
		fast = append(fast, synthSample{T: synthT0Ms + int64(i*5)*1000, V: 1})
	}
	writeExportFile(t, dir, "fast_b", startSec, []synthSeries{{Labels: map[string]string{"pod": "p1"}, Samples: fast}})
	writeExportFile(t, dir, "fast_b", startSec+900, []synthSeries{{Labels: map[string]string{"pod": "p1"}, Samples: fast}})

	src, err := openSource(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer src.Close()
	idx, err := buildIndex(src, dir, false, io.Discard)
	if err != nil {
		t.Fatal(err)
	}
	res, err := computeLookback(src, idx)
	if err != nil {
		t.Fatal(err)
	}
	if res.SlowestName != "slow_a" || res.SlowestInterval != 60 {
		t.Errorf("slowest = %s at %v s, want slow_a at 60 s (first chunk only)", res.SlowestName, res.SlowestInterval)
	}
	if res.FastestName != "fast_b" || res.FastestInterval != 5 {
		t.Errorf("fastest = %s at %v s, want fast_b at 5 s", res.FastestName, res.FastestInterval)
	}
	if res.Delta != 240*time.Second {
		t.Errorf("delta = %s, want 240s", res.Delta)
	}
}

func TestLookbackMedianHalfToEven(t *testing.T) {
	startSec := synthT0Ms / 1000
	dir := t.TempDir()
	// slow_half: gaps 4 s and 5 s -> median 4.5 s -> Python round() -> 4 -> 16 s.
	writeExportFile(t, dir, "slow_half", startSec, []synthSeries{{
		Labels: map[string]string{"pod": "p1"},
		Samples: []synthSample{
			{T: synthT0Ms, V: 1},
			{T: synthT0Ms + 4000, V: 1},
			{T: synthT0Ms + 9000, V: 1},
		},
	}})
	// fast_one: gaps 1 s -> median 1 s -> lookback 4 s.
	writeExportFile(t, dir, "fast_one", startSec, []synthSeries{{
		Labels: map[string]string{"pod": "p1"},
		Samples: []synthSample{
			{T: synthT0Ms, V: 1},
			{T: synthT0Ms + 1000, V: 1},
			{T: synthT0Ms + 2000, V: 1},
		},
	}})
	src, err := openSource(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer src.Close()
	idx, err := buildIndex(src, dir, false, io.Discard)
	if err != nil {
		t.Fatal(err)
	}
	res, err := computeLookback(src, idx)
	if err != nil {
		t.Fatal(err)
	}
	if res.SlowestInterval != 4.5 {
		t.Fatalf("slowest median = %v, want 4.5", res.SlowestInterval)
	}
	if res.Delta != 16*time.Second {
		t.Errorf("delta = %s, want 16s (round-half-to-even of 4.5 is 4)", res.Delta)
	}
	var buf bytes.Buffer
	printLookback(&buf, res)
	if !strings.Contains(buf.String(), "lookback 16s") {
		t.Errorf("printLookback = %q, want lookback 16s", buf.String())
	}
}

func TestLookbackSlowestFamilyTieBreak(t *testing.T) {
	startSec := synthT0Ms / 1000
	dir := t.TempDir()
	// Two families with equal medians: the converter's slowest key is
	// (median, name), so the lexicographically greater name wins (and the
	// lexicographically smaller name wins fastest).
	samples := []synthSample{
		{T: synthT0Ms, V: 1},
		{T: synthT0Ms + 30_000, V: 1},
		{T: synthT0Ms + 60_000, V: 1},
		{T: synthT0Ms + 90_000, V: 1},
	}
	writeExportFile(t, dir, "alpha", startSec, []synthSeries{{Labels: map[string]string{"pod": "p1"}, Samples: samples}})
	writeExportFile(t, dir, "zeta", startSec, []synthSeries{{Labels: map[string]string{"pod": "p1"}, Samples: samples}})
	src, err := openSource(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer src.Close()
	idx, err := buildIndex(src, dir, false, io.Discard)
	if err != nil {
		t.Fatal(err)
	}
	res, err := computeLookback(src, idx)
	if err != nil {
		t.Fatal(err)
	}
	if res.SlowestInterval != 30 || res.FastestInterval != 30 {
		t.Fatalf("intervals = slowest %v fastest %v, want 30 and 30", res.SlowestInterval, res.FastestInterval)
	}
	if res.SlowestName != "zeta" {
		t.Errorf("SlowestName = %q, want zeta (name-order tie-break)", res.SlowestName)
	}
	if res.FastestName != "alpha" {
		t.Errorf("FastestName = %q, want alpha (name-order tie-break)", res.FastestName)
	}
	if res.Delta != 120*time.Second {
		t.Errorf("delta = %s, want 120s", res.Delta)
	}
}

func TestSelfCheck(t *testing.T) {
	t.Run("good export passes", func(t *testing.T) {
		dir, _ := buildMainSynthExport(t)
		qs := newTestQueryState(t, dir, 240*time.Second, time.Hour)
		var buf bytes.Buffer
		if err := runSelfCheck(context.Background(), qs, &buf); err != nil {
			t.Fatalf("runSelfCheck: %v\n%s", err, buf.String())
		}
		for _, want := range []string{"stored-value check ok", "rate check ok", "histogram check ok"} {
			if !strings.Contains(buf.String(), want) {
				t.Errorf("self-check output missing %q:\n%s", want, buf.String())
			}
		}
	})

	t.Run("rate check fails without sample span", func(t *testing.T) {
		dir := t.TempDir()
		startSec := synthT0Ms / 1000
		writeExportFile(t, dir, "tiny_total", startSec, []synthSeries{{
			Labels:  map[string]string{"pod": "p1"},
			Samples: []synthSample{{T: synthT0Ms, V: 5}},
		}})
		qs := newTestQueryState(t, dir, 240*time.Second, time.Hour)
		var buf bytes.Buffer
		err := runSelfCheck(context.Background(), qs, &buf)
		if err == nil || !strings.Contains(err.Error(), "self-check (rate)") {
			t.Errorf("runSelfCheck error = %v, want rate failure", err)
		}
	})

	t.Run("no samples fails", func(t *testing.T) {
		dir := t.TempDir()
		writeExportFile(t, dir, "empty_gauge", synthT0Ms/1000, nil)
		qs := newTestQueryState(t, dir, 240*time.Second, time.Hour)
		var buf bytes.Buffer
		err := runSelfCheck(context.Background(), qs, &buf)
		if err == nil || !strings.Contains(err.Error(), "no metric in the export has any sample") {
			t.Errorf("runSelfCheck error = %v, want no-sample failure", err)
		}
	})

	t.Run("histogram check skipped without _bucket", func(t *testing.T) {
		dir := t.TempDir()
		startSec := synthT0Ms / 1000
		var samples []synthSample
		for i := 0; i < 120; i++ {
			samples = append(samples, synthSample{T: synthT0Ms + int64(i*5)*1000, V: float64(i)})
		}
		writeExportFile(t, dir, "only_total", startSec, []synthSeries{{
			Labels:  map[string]string{"pod": "p1"},
			Samples: samples,
		}})
		qs := newTestQueryState(t, dir, 240*time.Second, time.Hour)
		var buf bytes.Buffer
		if err := runSelfCheck(context.Background(), qs, &buf); err != nil {
			t.Fatalf("runSelfCheck: %v", err)
		}
		if !strings.Contains(buf.String(), "histogram check skipped") {
			t.Errorf("output = %q, want histogram check skipped", buf.String())
		}
	})

	t.Run("empty histogram result passes with a note", func(t *testing.T) {
		dir := t.TempDir()
		startSec := synthT0Ms / 1000
		// Samples 10 minutes apart: no 5-minute rate window contains two
		// samples, so histogram_quantile returns an empty matrix.
		writeExportFile(t, dir, "sparse_bucket", startSec, []synthSeries{{
			Labels: map[string]string{"le": "1"},
			Samples: []synthSample{
				{T: synthT0Ms, V: 1},
				{T: synthT0Ms + 600_000, V: 2},
			},
		}})
		qs := newTestQueryState(t, dir, 240*time.Second, time.Hour)
		var buf bytes.Buffer
		if err := runSelfCheck(context.Background(), qs, &buf); err != nil {
			t.Fatalf("runSelfCheck: %v\n%s", err, buf.String())
		}
		if !strings.Contains(buf.String(), "histogram check returned no values for sparse_bucket; empty result is ok") {
			t.Errorf("output = %q, want empty-histogram note", buf.String())
		}
		if !strings.Contains(buf.String(), "histogram check ok") {
			t.Errorf("output = %q, want histogram check ok", buf.String())
		}
	})

	t.Run("mixed finite and NaN histogram values refused", func(t *testing.T) {
		dir := t.TempDir()
		startSec := synthT0Ms / 1000
		var leOne, leInf []synthSample
		for i := 0; i <= 120; i++ {
			ts := synthT0Ms + int64(i*5)*1000
			leOne = append(leOne, synthSample{T: ts, V: 0})
			v := 0.0
			if i > 60 {
				v = float64(i - 60)
			}
			leInf = append(leInf, synthSample{T: ts, V: v})
		}
		writeExportFile(t, dir, "mixed_bucket", startSec, []synthSeries{
			{Labels: map[string]string{"le": "1"}, Samples: leOne},
			{Labels: map[string]string{"le": "+Inf"}, Samples: leInf},
		})
		qs := newTestQueryState(t, dir, 240*time.Second, time.Hour)
		var buf bytes.Buffer
		err := runSelfCheck(context.Background(), qs, &buf)
		if err == nil || !strings.Contains(err.Error(), "self-check (histogram)") || !strings.Contains(err.Error(), "non-finite") {
			t.Errorf("runSelfCheck error = %v, want histogram non-finite failure", err)
		}
	})
}

func TestLabelNamesAndValues(t *testing.T) {
	dir, _ := buildMainSynthExport(t)
	src, err := openSource(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer src.Close()
	idx, err := buildIndex(src, dir, false, io.Discard)
	if err != nil {
		t.Fatal(err)
	}
	store := newExportStore(src, idx, 64, 240*time.Second)
	q, err := store.Querier(synthT0Ms, synthT0Ms+1_800_000)
	if err != nil {
		t.Fatal(err)
	}
	defer q.Close()
	m, _ := labels.NewMatcher(labels.MatchEqual, "__name__", "vllm:kv_cache_usage_perc")
	names, _, err := q.LabelNames(context.Background(), nil, m)
	if err != nil {
		t.Fatal(err)
	}
	wantNames := []string{"__name__", "engine", "instance", "job", "model_name", "namespace", "pod"}
	if strings.Join(names, ",") != strings.Join(wantNames, ",") {
		t.Errorf("LabelNames = %v, want %v", names, wantNames)
	}
	vals, _, err := q.LabelValues(context.Background(), "pod", nil, m)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Join(vals, ",") != "p1,p2" {
		t.Errorf("LabelValues(pod) = %v, want [p1 p2]", vals)
	}
	// limit hint
	vals, _, err = q.LabelValues(context.Background(), "pod", &storage.LabelHints{Limit: 1}, m)
	if err != nil {
		t.Fatal(err)
	}
	if len(vals) != 1 {
		t.Errorf("limited LabelValues = %v, want 1 value", vals)
	}
	// matcher on another label
	pm, _ := labels.NewMatcher(labels.MatchEqual, "pod", "p2")
	vals, _, err = q.LabelValues(context.Background(), "pod", nil, m, pm)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Join(vals, ",") != "p2" {
		t.Errorf("LabelValues(pod, pod=p2) = %v, want [p2]", vals)
	}
}

func TestLRUEviction(t *testing.T) {
	c := newChunkCache(1) // 1 MB
	mk := func(size int) *decodedChunk {
		lset := &labelSet{lset: labels.FromStrings("__name__", "m"), key: `{__name__="m"}`}
		return &decodedChunk{size: int64(size), series: []compactSeries{{lset: lset, numSamples: 1, minT: 1, maxT: 1}}}
	}
	a := mk(400 << 10)
	b := mk(400 << 10)
	d := mk(400 << 10)
	c.Put("a", a)
	c.Put("b", b)
	if c.Get("b") == nil || c.Get("a") == nil {
		t.Fatal("both chunks should fit")
	}
	c.Put("d", d) // evicts the least recently used: b is LRU, a was used last
	if c.Get("a") == nil || c.Get("d") == nil {
		t.Errorf("after eviction a and d should be cached")
	}
	if c.Get("b") != nil {
		t.Errorf("b should have been evicted")
	}
	// evicted chunk's data stays valid (plain Go slices, no pooling)
	if len(b.series) != 1 || b.series[0].numSamples != 1 || b.series[0].lset == nil {
		t.Errorf("evicted chunk data corrupted")
	}
	zero := newChunkCache(0)
	zero.Put("a", a)
	if zero.Get("a") != nil {
		t.Errorf("cache-mb 0 should disable caching")
	}
	// oversized entry is not cached
	small := newChunkCache(1)
	big := mk(2 << 20)
	small.Put("big", big)
	if small.Get("big") != nil {
		t.Errorf("oversized chunk should not be cached")
	}
}
