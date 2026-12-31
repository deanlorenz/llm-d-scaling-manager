package main

import (
	"archive/tar"
	"archive/zip"
	"bufio"
	"bytes"
	"compress/flate"
	"compress/gzip"
	"flag"
	"fmt"
	"hash/crc32"
	"io"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/klauspost/compress/zstd"
)

// packMetricRe is an export's metric chunk file name: METRIC.CHUNKSTART.json
// with ":" written as "_", and any other character except a dot (the guide's
// controller series also write a -own variant).
var packMetricRe = regexp.MustCompile(`^[^.]+\.\d+\.json$`)

// packKeep reports whether a basename is one of the files an export needs:
// metric chunk files plus the window, policy, epp-config and restarts files
// the description, check and load steps read.
func packKeep(base string) bool {
	if strings.HasPrefix(base, "._") {
		return false
	}
	if packMetricRe.MatchString(base) {
		return true
	}
	switch base {
	case "window.txt", "window.export.txt", "epp-config.yaml", "restarts.txt", "policy.yaml":
		return true
	}
	return false
}

type packConfig struct {
	method        uint16
	zstdLevel     zstd.EncoderLevel
	zstdLevelDesc string
	deflateLevel  int
	workers       int
}

func runPack(args []string) int {
	fs := flag.NewFlagSet("export-prom pack", flag.ContinueOnError)
	var (
		inPath   string
		outPath  string
		method   string
		levelStr string
		workers  int
		force    bool
	)
	fs.StringVar(&inPath, "in", "", "input: directory, .tgz, .tar.gz or .tar (required)")
	fs.StringVar(&outPath, "out", "", "output .zip file (required)")
	fs.StringVar(&method, "method", "zstd", "zip member method: zstd or deflate")
	fs.StringVar(&levelStr, "level", "", "compression level (zstd: fastest|default|better|best or a zstd level number; deflate: -2..9)")
	fs.IntVar(&workers, "workers", defaultPackWorkers(), "parallel compressors")
	fs.BoolVar(&force, "force", false, "overwrite an existing --out")
	if err := fs.Parse(args); err != nil {
		return 2
	}
	if fs.NArg() > 0 {
		fmt.Fprintf(os.Stderr, "export-prom pack: unexpected arguments: %v\n", fs.Args())
		return 2
	}
	if inPath == "" || outPath == "" {
		fmt.Fprintln(os.Stderr, "export-prom pack: --in and --out are required")
		return 2
	}
	if workers < 1 || workers > 64 {
		fmt.Fprintf(os.Stderr, "export-prom pack: --workers must be between 1 and 64, got %d\n", workers)
		return 2
	}
	cfg, err := resolvePackConfig(method, levelStr, workers)
	if err != nil {
		fmt.Fprintf(os.Stderr, "export-prom pack: %v\n", err)
		return 2
	}
	if _, err := os.Lstat(outPath); err == nil {
		if !force {
			fmt.Fprintf(os.Stderr, "export-prom pack: output %s already exists (use --force to overwrite)\n", outPath)
			return 1
		}
	} else if !os.IsNotExist(err) {
		fmt.Fprintf(os.Stderr, "export-prom pack: %v\n", err)
		return 1
	}
	info, err := os.Stat(inPath)
	if err != nil {
		fmt.Fprintf(os.Stderr, "export-prom pack: %v\n", err)
		return 1
	}
	lower := strings.ToLower(inPath)
	if !info.IsDir() && !strings.HasSuffix(lower, ".tgz") && !strings.HasSuffix(lower, ".tar.gz") && !strings.HasSuffix(lower, ".tar") {
		fmt.Fprintf(os.Stderr, "export-prom pack: --in must be a directory, .tgz, .tar.gz or .tar (got %s)\n", inPath)
		return 2
	}
	flags := os.O_CREATE | os.O_WRONLY
	if force {
		flags |= os.O_TRUNC
	} else {
		flags |= os.O_EXCL
	}
	out, err := os.OpenFile(outPath, flags, 0o644)
	if err != nil {
		fmt.Fprintf(os.Stderr, "export-prom pack: creating %s: %v\n", outPath, err)
		return 1
	}
	start := time.Now()
	stats, err := packInto(inPath, info.IsDir(), out, cfg)
	closeErr := out.Close()
	if err != nil {
		_ = os.Remove(outPath)
		fmt.Fprintf(os.Stderr, "export-prom pack: %v\n", err)
		return 1
	}
	if closeErr != nil {
		fmt.Fprintf(os.Stderr, "export-prom pack: closing %s: %v\n", outPath, closeErr)
		return 1
	}
	if stats.metricFiles == 0 {
		_ = os.Remove(outPath)
		fmt.Fprintf(os.Stderr, "export-prom pack: no export files found in %s (no METRIC.CHUNKSTART.json files; a directory input is not searched recursively)\n", inPath)
		return 1
	}
	outInfo, err := os.Stat(outPath)
	if err != nil {
		fmt.Fprintf(os.Stderr, "export-prom pack: %v\n", err)
		return 1
	}
	fmt.Printf("export-prom pack: packed %d members (%d metric files, %d kit files), skipped %d files; "+
		"input %d bytes, output %d bytes; method %s level %s workers %d; %.2fs\n",
		stats.members, stats.metricFiles, stats.kitFiles, stats.skipped,
		stats.inputBytes, outInfo.Size(), method, cfg.zstdLevelDesc, cfg.workers, time.Since(start).Seconds())
	return 0
}

func defaultPackWorkers() int {
	n := runtime.GOMAXPROCS(0)
	if n > 4 {
		n = 4
	}
	if n < 1 {
		n = 1
	}
	return n
}

// resolvePackConfig maps --method/--level to a zip method and encoder level.
// klauspost/compress v1.17.9 zstd levels (encoder_options.go doc comments):
// fastest ~ fastest zstd mode; default ~ zstd level 3; better ~ level 7-8;
// best = best available compression. EncoderLevelFromZstd: <3 fastest,
// 3-5 default, 6-9 better, >=10 best.
func resolvePackConfig(method, level string, workers int) (packConfig, error) {
	cfg := packConfig{workers: workers}
	switch strings.ToLower(method) {
	case "zstd":
		cfg.method = zstd.ZipMethodWinZip
		if level == "" {
			cfg.zstdLevel = zstd.SpeedBestCompression
			cfg.zstdLevelDesc = "best (default)"
			return cfg, nil
		}
		if n, err := strconv.Atoi(level); err == nil {
			lvl := zstd.EncoderLevelFromZstd(n)
			cfg.zstdLevel = lvl
			cfg.zstdLevelDesc = fmt.Sprintf("%d (%s)", n, lvl.String())
			return cfg, nil
		}
		ok, lvl := zstd.EncoderLevelFromString(level)
		if !ok {
			return cfg, fmt.Errorf("unknown zstd level %q (use fastest, default, better, best or a zstd level number)", level)
		}
		cfg.zstdLevel = lvl
		cfg.zstdLevelDesc = lvl.String()
		return cfg, nil
	case "deflate":
		cfg.method = zip.Deflate
		if level == "" {
			cfg.deflateLevel = flate.DefaultCompression
			cfg.zstdLevelDesc = "default"
			return cfg, nil
		}
		n, err := strconv.Atoi(level)
		if err != nil || n < flate.HuffmanOnly || n > flate.BestCompression {
			return cfg, fmt.Errorf("invalid deflate level %q (use -2..9)", level)
		}
		cfg.deflateLevel = n
		cfg.zstdLevelDesc = strconv.Itoa(n)
		return cfg, nil
	default:
		return cfg, fmt.Errorf("unknown --method %q (use zstd or deflate)", method)
	}
}

type packStats struct {
	members     int
	metricFiles int
	kitFiles    int
	skipped     int
	inputBytes  int64
}

type packJob struct {
	seq  int
	name string
	data []byte
}

type packResult struct {
	seq     int
	name    string
	dataLen int
	crc     uint32
	comp    []byte
	method  uint16
	err     error
}

var fixedZipTime = time.Date(1980, 1, 1, 0, 0, 0, 0, time.UTC)

// packInto streams the input once, compresses members in parallel and writes
// them to out as a zip under planner-export/. Memory is bounded by the number
// of workers times a member's raw and compressed size.
func packInto(inPath string, isDir bool, out io.Writer, cfg packConfig) (packStats, error) {
	bw := bufio.NewWriterSize(out, 1<<20)
	zw := zip.NewWriter(bw)

	jobs := make(chan packJob, cfg.workers)
	results := make(chan packResult, cfg.workers)
	stop := make(chan struct{})
	var stopOnce sync.Once
	stopFeed := func() { stopOnce.Do(func() { close(stop) }) }

	encoders := make([]*zstd.Encoder, cfg.workers)
	if cfg.method == zstd.ZipMethodWinZip {
		for i := range encoders {
			enc, err := zstd.NewWriter(nil,
				zstd.WithEncoderLevel(cfg.zstdLevel),
				zstd.WithEncoderConcurrency(1),
				zstd.WithEncoderCRC(true))
			if err != nil {
				zw.Close()
				return packStats{}, fmt.Errorf("zstd encoder: %w", err)
			}
			encoders[i] = enc
		}
	}
	defer func() {
		for _, enc := range encoders {
			if enc != nil {
				enc.Close()
			}
		}
	}()

	var wg sync.WaitGroup
	for i := 0; i < cfg.workers; i++ {
		wg.Add(1)
		go func(enc *zstd.Encoder) {
			defer wg.Done()
			for job := range jobs {
				results <- compressJob(cfg, enc, job)
			}
		}(encoders[i])
	}
	go func() {
		wg.Wait()
		close(results)
	}()

	feedCh := make(chan feedStats, 1)
	go func() {
		st := feedPack(inPath, isDir, jobs, stop)
		close(jobs)
		feedCh <- st
	}()

	var (
		nextSeq  int
		pending  = map[int]packResult{}
		writeErr error
		compErr  error
	)
	for res := range results {
		if res.err != nil {
			if compErr == nil {
				compErr = fmt.Errorf("compressing %s: %w", res.name, res.err)
			}
			stopFeed()
			continue
		}
		pending[res.seq] = res
		for {
			p, ok := pending[nextSeq]
			if !ok {
				break
			}
			delete(pending, nextSeq)
			nextSeq++
			if writeErr == nil {
				if err := writeZipMember(zw, p); err != nil {
					writeErr = err
					stopFeed()
				}
			}
		}
	}
	feedStats := <-feedCh
	if compErr != nil {
		zw.Close()
		return packStats{}, compErr
	}
	if writeErr != nil {
		zw.Close()
		return packStats{}, writeErr
	}
	if feedStats.err != nil {
		zw.Close()
		return packStats{}, feedStats.err
	}
	if err := zw.Close(); err != nil {
		return packStats{}, fmt.Errorf("writing zip: %w", err)
	}
	if err := bw.Flush(); err != nil {
		return packStats{}, fmt.Errorf("writing zip: %w", err)
	}
	feedStats.members = feedStats.metricFiles + feedStats.kitFiles
	return feedStats.packStats, nil
}

type feedStats struct {
	packStats
	err error
}

// feedPack reads the input sequentially, keeping only the kit's files, and
// sends each kept member to the compressors. It closes jobs when done.
func feedPack(inPath string, isDir bool, jobs chan<- packJob, stop <-chan struct{}) (st feedStats) {
	seq := 0
	send := func(base string, data []byte, isMetric bool) bool {
		select {
		case jobs <- packJob{seq: seq, name: base, data: data}:
			seq++
			st.inputBytes += int64(len(data))
			if isMetric {
				st.metricFiles++
			} else {
				st.kitFiles++
			}
			return true
		case <-stop:
			return false
		}
	}
	if isDir {
		entries, err := os.ReadDir(inPath)
		if err != nil {
			st.err = err
			return st
		}
		for _, e := range entries {
			if e.IsDir() {
				continue
			}
			base := e.Name()
			if !packKeep(base) {
				st.skipped++
				continue
			}
			data, err := os.ReadFile(filepath.Join(inPath, base))
			if err != nil {
				st.err = err
				return st
			}
			if !send(base, data, packMetricRe.MatchString(base)) {
				return st
			}
		}
		return st
	}

	f, err := os.Open(inPath)
	if err != nil {
		st.err = err
		return st
	}
	defer f.Close()
	var r io.Reader = f
	lower := strings.ToLower(inPath)
	var gz *gzip.Reader
	if strings.HasSuffix(lower, ".tgz") || strings.HasSuffix(lower, ".tar.gz") {
		gz, err = gzip.NewReader(f)
		if err != nil {
			st.err = fmt.Errorf("%s: %w", inPath, err)
			return st
		}
		defer gz.Close()
		r = gz
	}
	tr := tar.NewReader(r)
	seen := map[string]bool{}
	for {
		hdr, err := tr.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			st.err = fmt.Errorf("%s: %w", inPath, err)
			return st
		}
		if hdr.Typeflag != tar.TypeReg && hdr.Typeflag != 0 {
			continue
		}
		base := path.Base(hdr.Name)
		if !packKeep(base) {
			st.skipped++
			continue
		}
		if seen[base] {
			st.err = fmt.Errorf("%s: duplicate member %q", inPath, base)
			return st
		}
		seen[base] = true
		data, err := io.ReadAll(tr)
		if err != nil {
			st.err = fmt.Errorf("%s: reading %s: %w", inPath, base, err)
			return st
		}
		if !send(base, data, packMetricRe.MatchString(base)) {
			return st
		}
	}
	return st
}

func compressJob(cfg packConfig, enc *zstd.Encoder, job packJob) packResult {
	res := packResult{seq: job.seq, name: job.name, dataLen: len(job.data), method: cfg.method}
	res.crc = crc32.ChecksumIEEE(job.data)
	switch cfg.method {
	case zstd.ZipMethodWinZip:
		res.comp = enc.EncodeAll(job.data, nil)
	case zip.Deflate:
		var buf bytes.Buffer
		fw, err := flate.NewWriter(&buf, cfg.deflateLevel)
		if err != nil {
			res.err = err
			return res
		}
		if _, err := fw.Write(job.data); err != nil {
			res.err = err
			return res
		}
		if err := fw.Close(); err != nil {
			res.err = err
			return res
		}
		res.comp = append([]byte(nil), buf.Bytes()...)
	default:
		res.err = fmt.Errorf("unsupported zip method %d", cfg.method)
	}
	return res
}

func writeZipMember(zw *zip.Writer, res packResult) error {
	fh := &zip.FileHeader{
		Name:   "planner-export/" + res.name,
		Method: res.method,
	}
	fh.CRC32 = res.crc
	fh.CompressedSize64 = uint64(len(res.comp))
	fh.UncompressedSize64 = uint64(res.dataLen)
	fh.ReaderVersion = 20
	fh.CreatorVersion = 20
	fh.Modified = fixedZipTime
	// MS-DOS timestamp for 1980-01-01 00:00:00: date = ((0)<<9)|(1<<5)|1, time = 0.
	fh.ModifiedDate = 33
	fh.ModifiedTime = 0
	w, err := zw.CreateRaw(fh)
	if err != nil {
		return fmt.Errorf("creating zip member %s: %w", fh.Name, err)
	}
	if _, err := w.Write(res.comp); err != nil {
		return fmt.Errorf("writing zip member %s: %w", fh.Name, err)
	}
	return nil
}
