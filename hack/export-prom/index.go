package main

import (
	"errors"
	"fmt"
	"io"
	"path"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/prometheus/prometheus/model/labels"
)

// chunkFileRe is the converter's file-name pattern (promjson-to-openmetrics.py:44).
var chunkFileRe = regexp.MustCompile(`^([^.]+)\.(\d+)\.json$`)

type logicalMember struct {
	logical string // basename, e.g. METRIC.CHUNKSTART.json
	raw     string // name in the source
	size    int64
}

// normalizeMembers applies the export's member-name rules: skip macOS ._*
// files, ignore non-.json members, require all .json members at one directory
// level (root or one top-level folder, e.g. planner-export/), and require the
// converter's basename pattern.
func normalizeMembers(members []sourceMember) ([]logicalMember, error) {
	type rawJSON struct {
		raw  string
		base string
		dir  string
		size int64
	}
	var jsons []rawJSON
	dirs := map[string]bool{}
	for _, m := range members {
		name := strings.TrimPrefix(m.Name, "./")
		base := path.Base(name)
		if strings.HasPrefix(base, "._") {
			continue // macOS AppleDouble (converter :147-150)
		}
		if !strings.HasSuffix(base, ".json") {
			continue
		}
		dir := path.Dir(name)
		if dir == "." {
			dir = ""
		}
		if strings.HasPrefix(name, "/") || dir == ".." || strings.HasPrefix(dir, "../") ||
			strings.Contains(dir, "../") || strings.Contains(dir, "/") {
			return nil, fmt.Errorf("export JSON member %q is nested too deep; put the export files "+
				"at the archive root or under one top-level folder", m.Name)
		}
		dirs[dir] = true
		jsons = append(jsons, rawJSON{raw: m.Name, base: base, dir: dir, size: m.Size})
	}
	if len(jsons) == 0 {
		return nil, errors.New("no planner-export JSON files found")
	}
	if len(dirs) > 1 {
		names := make([]string, 0, len(dirs))
		for d := range dirs {
			if d == "" {
				d = "."
			}
			names = append(names, d)
		}
		sort.Strings(names)
		return nil, fmt.Errorf("export JSON members are in more than one directory (%s); "+
			"put them at the root or under one top-level folder", strings.Join(names, ", "))
	}
	out := make([]logicalMember, 0, len(jsons))
	seen := map[string]bool{}
	for _, j := range jsons {
		logical := j.base
		// dir is either "" or the single top-level folder; the basename is the
		// logical name in both cases.
		if seen[logical] {
			return nil, fmt.Errorf("duplicate export member %q", logical)
		}
		seen[logical] = true
		out = append(out, logicalMember{logical: logical, raw: j.raw, size: j.size})
	}
	sort.Slice(out, func(a, b int) bool { return out[a].logical < out[b].logical })
	return out, nil
}

type chunkRef struct {
	logical string
	raw     string
	startMs int64 // file-name chunk start (ms)
	minT    int64 // measured minimum sample timestamp (ms); valid when samples > 0
	maxT    int64 // measured maximum sample timestamp (ms); valid when samples > 0
	samples int64 // measured sample count in this file
	series  int   // measured series count in this file
	size    int64
}

type metricIndex struct {
	name    string // JSON __name__
	fileKey string // file-name metric part (: written as _)
	chunks  []chunkRef
}

type groupInfo struct {
	fileKey string
	name    string // JSON __name__ ("" when every chunk of the group is empty)
	chunks  []chunkRef
}

type exportIndex struct {
	label         string
	metrics       map[string]*metricIndex
	names         []string
	groups        map[string]*groupInfo
	chunkStarts   []int64 // ms, sorted unique file-name chunk starts
	totalFiles    int
	coverageFrom  int64
	coverageTo    int64
	hasCoverage   bool
	indexDuration time.Duration
}

type indexJob struct {
	group   string
	lm      logicalMember
	startMs int64
}

type indexScanResult struct {
	metric      string
	seriesCount int
	sampleCount int64
	minT        int64
	maxT        int64
	err         error
}

// scanIndexFile streams one metric file once, validating the converter's
// file-level checks on it and recording its measured sample extent and counts.
func scanIndexFile(src exportSource, raw string) (indexScanResult, error) {
	rc, err := src.Open(raw)
	if err != nil {
		return indexScanResult{}, err
	}
	defer rc.Close()
	parsed, err := parseMemberStream(rc, streamOptions{wantLabels: true, wantExtent: true})
	if err != nil {
		return indexScanResult{}, err
	}
	return indexScanResult{
		metric:      parsed.Metric,
		seriesCount: parsed.SeriesCount,
		sampleCount: parsed.SampleCount,
		minT:        parsed.MinT,
		maxT:        parsed.MaxT,
	}, nil
}

// buildIndex is the startup index pass with the default decode concurrency.
func buildIndex(src exportSource, label string, allowMissing bool, logw io.Writer) (*exportIndex, error) {
	return buildIndexWithDecodes(src, label, allowMissing, 4, logw)
}

// buildIndexWithDecodes is the startup index pass: it reads every metric file
// once, streaming, recording each file's measured sample timestamp range,
// series count and sample count, and validates the converter's file-level
// checks (status, resultType, __name__, no native histograms, naming
// agreement within a file-name metric group) on every file. maxDecodes bounds
// concurrent file scans; only the per-file numbers are retained.
func buildIndexWithDecodes(src exportSource, label string, allowMissing bool, maxDecodes int, logw io.Writer) (*exportIndex, error) {
	start := time.Now()
	members, err := src.List()
	if err != nil {
		return nil, err
	}
	lm, err := normalizeMembers(members)
	if err != nil {
		return nil, err
	}
	type parsedName struct {
		lm  logicalMember
		key string
		sec int64
	}
	byKey := map[string]map[int64]parsedName{}
	startSet := map[int64]bool{}
	for _, m := range lm {
		mm := chunkFileRe.FindStringSubmatch(m.logical)
		if mm == nil {
			return nil, fmt.Errorf("%s is not named METRIC.CHUNKSTART.json, so a chunk missing "+
				"beside it cannot be found; give it the name the guide's fetch gives", m.raw)
		}
		sec, err := strconv.ParseInt(mm[2], 10, 64)
		if err != nil {
			return nil, fmt.Errorf("%s: invalid chunk start %q: %w", m.raw, mm[2], err)
		}
		key := mm[1]
		if byKey[key] == nil {
			byKey[key] = map[int64]parsedName{}
		}
		if _, dup := byKey[key][sec]; dup {
			return nil, fmt.Errorf("%s: duplicate chunk start %d for metric group %s", m.raw, sec, key)
		}
		byKey[key][sec] = parsedName{lm: m, key: key, sec: sec}
		startSet[sec] = true
	}

	startsSec := make([]int64, 0, len(startSet))
	for s := range startSet {
		startsSec = append(startsSec, s)
	}
	sort.Slice(startsSec, func(a, b int) bool { return startsSec[a] < startsSec[b] })

	// Missing-chunk check, as the converter's check_chunks (promjson-to-openmetrics.py:80-93).
	keys := make([]string, 0, len(byKey))
	for k := range byKey {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	var missing []string
	for _, k := range keys {
		for _, s := range startsSec {
			if _, ok := byKey[k][s]; !ok {
				missing = append(missing, fmt.Sprintf("%s.%d", k, s))
			}
		}
	}
	if len(missing) > 0 && !allowMissing {
		shown := missing
		more := ""
		if len(shown) > 5 {
			shown = shown[:5]
			more = fmt.Sprintf(" and %d more", len(missing)-len(shown))
		}
		return nil, fmt.Errorf("%d chunks have no file: %s%s; fetch them again",
			len(missing), strings.Join(shown, ", "), more)
	}
	if len(missing) > 0 && allowMissing && logw != nil {
		for _, m := range missing {
			fmt.Fprintf(logw, "export-prom: missing chunk %s (allowed)\n", m)
		}
	}

	// Read every metric file once, in bounded parallelism, recording only the
	// per-file numbers.
	jobs := make([]indexJob, 0, len(lm))
	jobsByGroup := make(map[string][]int, len(keys))
	for _, k := range keys {
		for _, s := range startsSec {
			pm, ok := byKey[k][s]
			if !ok {
				continue
			}
			jobsByGroup[k] = append(jobsByGroup[k], len(jobs))
			jobs = append(jobs, indexJob{group: k, lm: pm.lm, startMs: s * 1000})
		}
	}
	results := make([]indexScanResult, len(jobs))
	if len(jobs) > 0 {
		workers := maxDecodes
		if workers < 1 {
			workers = 1
		}
		if workers > len(jobs) {
			workers = len(jobs)
		}
		if logw != nil {
			fmt.Fprintf(logw, "export-prom: indexing %d files...\n", len(jobs))
		}
		const progressEvery = 1000
		var done atomic.Int64
		var logMu sync.Mutex
		jobCh := make(chan int)
		var wg sync.WaitGroup
		for i := 0; i < workers; i++ {
			wg.Add(1)
			go func() {
				defer wg.Done()
				for ji := range jobCh {
					res, err := scanIndexFile(src, jobs[ji].lm.raw)
					if err != nil {
						res = indexScanResult{err: err}
					}
					results[ji] = res
					n := done.Add(1)
					if logw != nil && (n%progressEvery == 0 || n == int64(len(jobs))) {
						logMu.Lock()
						fmt.Fprintf(logw, "export-prom: indexing: %d/%d files\n", n, len(jobs))
						logMu.Unlock()
					}
				}
			}()
		}
		for ji := range jobs {
			jobCh <- ji
		}
		close(jobCh)
		wg.Wait()
	}

	idx := &exportIndex{
		label:       label,
		metrics:     map[string]*metricIndex{},
		groups:      map[string]*groupInfo{},
		totalFiles:  len(lm),
		chunkStarts: make([]int64, 0, len(startsSec)),
	}
	for _, s := range startsSec {
		idx.chunkStarts = append(idx.chunkStarts, s*1000)
	}

	for _, k := range keys {
		chunks := make([]chunkRef, 0, len(jobsByGroup[k]))
		var groupName string
		for _, ji := range jobsByGroup[k] {
			job := jobs[ji]
			res := results[ji]
			if res.err != nil {
				return nil, fmt.Errorf("%s: %w", job.lm.raw, res.err)
			}
			if res.metric != "" {
				if groupName == "" {
					groupName = res.metric
				} else if res.metric != groupName {
					return nil, fmt.Errorf("%s: series __name__ %q does not match this metric's name %q",
						job.lm.raw, res.metric, groupName)
				}
			}
			chunks = append(chunks, chunkRef{
				logical: job.lm.logical,
				raw:     job.lm.raw,
				startMs: job.startMs,
				minT:    res.minT,
				maxT:    res.maxT,
				samples: res.sampleCount,
				series:  res.seriesCount,
				size:    job.lm.size,
			})
			if res.sampleCount > 0 {
				if !idx.hasCoverage {
					idx.coverageFrom, idx.coverageTo, idx.hasCoverage = res.minT, res.maxT, true
				} else {
					if res.minT < idx.coverageFrom {
						idx.coverageFrom = res.minT
					}
					if res.maxT > idx.coverageTo {
						idx.coverageTo = res.maxT
					}
				}
			}
		}
		g := &groupInfo{fileKey: k, name: groupName, chunks: chunks}
		idx.groups[k] = g
		if g.name == "" {
			continue // an empty-result group: no series to serve
		}
		if prev, dup := idx.metrics[g.name]; dup {
			return nil, fmt.Errorf("file-name metric groups %q and %q both name the metric %q; "+
				"rename the export files so each metric has one group", prev.fileKey, k, g.name)
		}
		idx.metrics[g.name] = &metricIndex{name: g.name, fileKey: k, chunks: chunks}
		idx.names = append(idx.names, g.name)
	}
	sort.Strings(idx.names)
	idx.indexDuration = time.Since(start)
	return idx, nil
}

// validateHeader applies the converter's header-level checks.
func validateHeader(info headerInfo) error {
	if info.Status != "success" {
		msg := info.Error
		if msg == "" {
			msg = "no status"
		}
		return fmt.Errorf("the query did not succeed: %s", msg)
	}
	if info.ResultType != "matrix" {
		return fmt.Errorf("resultType is %q, not 'matrix'; ask an instant query with a range selector, metric{...}[RANGE]", info.ResultType)
	}
	if !info.Empty && info.FirstName == "" {
		return errors.New("a series has no __name__; select the metric by name, not by a function of it")
	}
	if info.HasHist {
		return fmt.Errorf("%s has native histogram samples, which cannot be served; use a TSDB snapshot for this window", info.FirstName)
	}
	return nil
}

func readHeaderFromSource(src exportSource, name string, size int64) (headerInfo, error) {
	const (
		prefix      = 16384
		retryPrefix = 256 << 10
	)
	data, truncated, err := readMemberPrefix(src, name, size, prefix)
	if err != nil {
		return headerInfo{}, err
	}
	info, err := parseHeader(data)
	if err == nil {
		return info, nil
	}
	if errors.Is(err, errTruncated) && truncated {
		data, truncated, err = readMemberPrefix(src, name, size, retryPrefix)
		if err != nil {
			return headerInfo{}, err
		}
		info, err = parseHeader(data)
		if err == nil {
			return info, nil
		}
	}
	if errors.Is(err, errTruncated) && truncated {
		full, err2 := readMemberAll(src, name)
		if err2 != nil {
			return headerInfo{}, err2
		}
		info, err = parseHeader(full)
		if err == nil {
			return info, nil
		}
	}
	return headerInfo{}, err
}

// metricCandidates returns the indexed metric names that match all __name__
// matchers (all names when there is no __name__ matcher).
func (idx *exportIndex) metricCandidates(matchers []*labels.Matcher) []string {
	var nameMatchers []*labels.Matcher
	var eqVals []string
	for _, m := range matchers {
		if m.Name != "__name__" {
			continue
		}
		nameMatchers = append(nameMatchers, m)
		if m.Type == labels.MatchEqual {
			eqVals = append(eqVals, m.Value)
		}
	}
	if len(nameMatchers) == 0 {
		return idx.names
	}
	matchesAll := func(name string) bool {
		for _, m := range nameMatchers {
			if !m.Matches(name) {
				return false
			}
		}
		return true
	}
	if len(eqVals) > 0 {
		out := make([]string, 0, len(eqVals))
		for _, v := range eqVals {
			if _, ok := idx.metrics[v]; !ok {
				continue
			}
			if matchesAll(v) {
				out = append(out, v)
			}
		}
		sort.Strings(out)
		return out
	}
	out := make([]string, 0, len(idx.names))
	for _, n := range idx.names {
		if matchesAll(n) {
			out = append(out, n)
		}
	}
	return out
}
