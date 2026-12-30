package main

import (
	"errors"
	"fmt"
	"io"
	"math"
	"path"
	"regexp"
	"sort"
	"strconv"
	"strings"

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
	startMs int64
	endMs   int64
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
	label        string
	metrics      map[string]*metricIndex
	names        []string
	groups       map[string]*groupInfo
	chunkStarts  []int64 // ms, sorted unique
	chunkLenMs   int64
	totalFiles   int
	coverageFrom int64
	coverageTo   int64
}

// buildIndex is the startup index pass: file names only, plus the JSON
// header (prefix) of one file per file-name metric group to learn __name__.
func buildIndex(src exportSource, label string, allowMissing bool, logw io.Writer) (*exportIndex, error) {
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

	// Chunk length from the spacing of consecutive chunk starts (the smallest
	// positive gap, so a missing chunk in the middle does not inflate it).
	var chunkLenMs int64
	if len(startsSec) >= 2 {
		minGap := int64(math.MaxInt64)
		for i := 1; i < len(startsSec); i++ {
			if g := startsSec[i] - startsSec[i-1]; g > 0 && g < minGap {
				minGap = g
			}
		}
		if minGap != math.MaxInt64 {
			chunkLenMs = minGap * 1000
		}
	}

	idx := &exportIndex{
		label:       label,
		metrics:     map[string]*metricIndex{},
		groups:      map[string]*groupInfo{},
		chunkLenMs:  chunkLenMs,
		totalFiles:  len(lm),
		chunkStarts: make([]int64, 0, len(startsSec)),
	}
	for _, s := range startsSec {
		idx.chunkStarts = append(idx.chunkStarts, s*1000)
	}
	if len(idx.chunkStarts) > 0 {
		idx.coverageFrom = idx.chunkStarts[0]
		idx.coverageTo = idx.chunkStarts[len(idx.chunkStarts)-1]
		if chunkLenMs > 0 {
			idx.coverageTo += chunkLenMs
		}
	}

	for _, k := range keys {
		chunks := make([]chunkRef, 0, len(byKey[k]))
		for _, s := range startsSec {
			pm, ok := byKey[k][s]
			if !ok {
				continue
			}
			endMs := int64(math.MaxInt64)
			if chunkLenMs > 0 {
				endMs = s*1000 + chunkLenMs
			}
			chunks = append(chunks, chunkRef{
				logical: pm.lm.logical,
				raw:     pm.lm.raw,
				startMs: s * 1000,
				endMs:   endMs,
				size:    pm.lm.size,
			})
		}
		g := &groupInfo{fileKey: k, chunks: chunks}
		// Read the JSON __name__ from one file of the group: the lowest-start
		// chunk, stepping over empty-result chunks (tiny headers) until one
		// has a series.
		for _, ref := range chunks {
			info, err := readHeaderFromSource(src, ref.raw, ref.size)
			if err != nil {
				return nil, fmt.Errorf("%s: %w", ref.raw, err)
			}
			if err := validateHeader(info); err != nil {
				return nil, fmt.Errorf("%s: %w", ref.raw, err)
			}
			if info.Empty {
				continue
			}
			if info.FirstName != "" {
				g.name = info.FirstName
				break
			}
		}
		idx.groups[k] = g
		if g.name == "" {
			continue // an all-empty group: no series to serve
		}
		if prev, dup := idx.metrics[g.name]; dup {
			return nil, fmt.Errorf("file-name metric groups %q and %q both name the metric %q; "+
				"rename the export files so each metric has one group", prev.fileKey, k, g.name)
		}
		idx.metrics[g.name] = &metricIndex{name: g.name, fileKey: k, chunks: chunks}
		idx.names = append(idx.names, g.name)
	}
	sort.Strings(idx.names)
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
