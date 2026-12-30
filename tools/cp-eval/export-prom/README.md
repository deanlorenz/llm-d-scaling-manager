# export-prom

A standalone HTTP server that answers the Prometheus HTTP query API (instant and range
queries) directly from a planner-export folder: one JSON file per metric per time chunk,
holding raw samples. It embeds the upstream PromQL engine from
`github.com/prometheus/prometheus v0.54.1` — the same engine version as the Prometheus
2.54.1 server used by the documented old path — behind a file-backed
`storage.Queryable`, with no TSDB, no conversion and no `promtool` step.

The capacity planner (CP) is unchanged: `capacity-planner capture --prometheus
http://127.0.0.1:PORT` reads from the shim as it reads from any Prometheus, and produces
the same recording as the old path (converter → `promtool tsdb create-blocks-from
openmetrics` → local Prometheus 2.54.1 with `--query.lookback-delta`).

## Build and test

```
cd tools/cp-eval/export-prom
go build -o export-prom .
go vet ./...
go test ./...
```

The tests use synthetic data generated in the test code only. `TestVerifyPackedArchive` is
opt-in: set `EXPORT_PROM_VERIFY_ZIP` and `EXPORT_PROM_VERIFY_SOURCE` to verify a packed
archive against its source (bytes and CRC32).

## Run the server

```
export-prom --dir <planner-export directory | planner-export.zip> \
            [--listen 127.0.0.1:9092] [--listen-any] \
            [--lookback 240s] [--slice 1h] \
            [--cache-mb 256] [--max-decodes 4] [--mem-limit-mb 2560] \
            [--allow-missing-chunks] [--log-queries FILE] [--preflight]
```

| Flag | Meaning |
|---|---|
| `--dir` | Planner export: a directory or a `.zip` archive (required). |
| `--listen` | Listen address; default `127.0.0.1:9092`. Non-loopback addresses are refused unless `--listen-any` is given. |
| `--lookback` | Engine lookback delta. Omitted: computed by the converter's rule from the first chunk of each metric group and printed at startup. Given: nothing is read for it. |
| `--slice` | `query_range` slice length (default `1h`; `0` disables slicing). |
| `--cache-mb` | Bound on the decoded-chunk LRU in MB of real accounted bytes: XOR chunk bytes, series metadata, interned label sets and overhead (default `256`; `0` disables caching). |
| `--max-decodes` | Maximum concurrent chunk decodes (default `4`; at least `1`). Concurrent requests for the same chunk are coalesced by singleflight. |
| `--mem-limit-mb` | Go runtime soft memory limit in MB, applied with `debug.SetMemoryLimit` at startup (default `2560`; `0` disables). If `GOMEMLIMIT` is set in the environment, it takes precedence and the flag is ignored. The applied setting is printed at startup. |
| `--allow-missing-chunks` | Log each missing chunk instead of refusing to start. |
| `--log-queries FILE` | Append every query request as one JSON line (`endpoint`, `query`, `start`, `end`, `step`, `time`). |
| `--preflight` | Explicit opt-in full scan: print metric names, chunk count and coverage, series count, sample presence, then exit. |

The server fails fast before listening if the startup self-check fails:
(1) an instant query on one sample of a counter returns exactly the stored value
(labels and float64 bits), (2) `rate(<counter>[5m])` over a 10-minute window returns finite
values, and (3) `histogram_quantile` over a `_bucket` metric succeeds when the export has
one. Any failure prints the reason and exits non-zero.

On SIGINT/SIGTERM the server shuts down and prints the metric names that queries asked for
and the export does not have.

### CP command line

Keys in `window.txt` are read as data, never sourced:

```
E=<export dir>
while IFS='=' read -r k v; do
  case "$k" in NAMESPACE|CAPTURE_FROM|TO|ENGINE|DECODE_ARGS|PREFILL_ARGS) printf -v "$k" '%s' "$v";; esac
done < "$E/window.txt"
capacity-planner capture --prometheus http://127.0.0.1:9092 --namespace "$NAMESPACE" \
  --kube-state-metrics --from "$CAPTURE_FROM" --to "$TO" --engine "$ENGINE" \
  --engine-args "$DECODE_ARGS" --prefill-engine-args "$PREFILL_ARGS" \
  -o <out>.capture.jsonl.gz
```

## Data sources

- A directory, or a `.zip` archive read on demand (`archive/zip.NewReader` over
  `io.ReaderAt`; `File.Open` per member; members may be read concurrently). Members may sit
  at the archive root or under one top-level folder such as `planner-export/`; all `.json`
  members must be at the same level. `._*` files are skipped; non-`.json` files are ignored.
- `.tar`, `.tgz` and `.tar.gz` are refused with an explanation: they have no index and are
  not seekable (reading one member means reading every byte before it). Extract one or
  repack it as a `.zip` with `export-prom pack`.
- zstd-compressed zip members are supported: `klauspost/compress/zstd` (`v1.17.9`, already
  in the Prometheus module graph) registers its decompressor for WinZip method 93 and
  PKWARE method 20 on the zip reader. Deflate members use the standard library. The
  `exportSource` interface is the seam for another seekable archive format.

## On-demand reads and the index

The shim never parses the entire export unless `--preflight` (or `pack`) is asked to:

- **Index**: file names only. `METRIC.CHUNKSTART.json` (with `:` written as `_` in file
  names; the JSON `__name__` is always used for the metric name), the converter's chunk-set
  check, and one header read per file-name metric group to learn `__name__`. The header
  scan starts with a 16 KiB prefix, retries with a bounded 256 KiB prefix, and only if the
  first series still does not end within that falls back to reading that one member in
  full (still one file per group; query reads remain on demand).
- **Queries**: only the chunks whose time span overlaps what a selector needs are decoded
  (through the LRU cache).
- **Lookback auto**: one chunk per metric group.
- **Self-check**: a handful of chunks (typically 2–3 files).
- **Lazy content checks**: status, resultType, every series' `__name__`, native histograms
  and naming agreement within a metric group are validated on the first decode of a chunk
  and surface as HTTP 500 `internal` at query time. `--preflight` performs the same checks
  over every file up front.

### Memory behavior

Chunks are held compactly and queries read them without copying samples:

- **Decoded chunk representation**: each series is stored as Prometheus
  `chunkenc.XORChunk` bytes; label sets are interned and shared across chunks so a
  label set is stored once while any cached chunk references it. The LRU charges real
  bytes (XOR bytes, series metadata, shared labels and overhead) against `--cache-mb`
  and evicts least-recently-used chunks (and unreferenced label sets) to stay within it.
- **Streaming decode**: a member is parsed incrementally from the source reader through
  a fixed-size buffer (never read whole into memory). At most `--max-decodes` decodes run
  at once, and concurrent requests for one chunk key share a single decode (singleflight).
- **Direct iterators and clipping**: `Select` returns series whose iterators read the
  cached XOR chunks directly, merging chunk entries in chunk order with the converter's
  dedupe rule (a duplicate timestamp keeps the later chunk, or later series entry within
  one file) and exposing only samples inside the query's `[from, to]` window. No
  per-query sample copies or `[]chunks.Sample` boxing are built.
- **Runtime memory limit**: `--mem-limit-mb` (default `2560`) sets Go's soft memory limit
  with `debug.SetMemoryLimit` unless `GOMEMLIMIT` is present in the environment; the
  startup log prints the limit in effect. It is a GC target, not a hard allocation cap.
- `--preflight` and `pack` remain the explicit full-scan modes; `--preflight` streams
  each member through the same parser rather than buffering whole members.

The unit tests include synthetic tests for these mechanisms (singleflight, bounded
decode concurrency, clipping, cross-chunk dedupe through iterators, LRU byte accounting,
and streaming-parser errors/buffer boundaries).

## pack

```
export-prom pack --in <dir | .tgz | .tar.gz | .tar> --out <file.zip> \
                 [--method zstd|deflate] [--level ...] [--workers N] [--force]
```

`pack` streams the input once (a `.tgz`/`.tar` is read sequentially; this is the explicit
one-time conversion) and writes only the kit's files under `planner-export/` inside a zip:
metric files matching `^[A-Za-z_][A-Za-z0-9_]*\.[0-9]+\.json$` plus `window.txt`,
`window.export.txt`, `epp-config.yaml` and `restarts.txt`; `._*` and all other files are
skipped. An existing `--out` is refused unless `--force` is given. It prints the counts of
packed and skipped files, input and output sizes, method/level and time.

- Default: `--method zstd`, best klauspost level (`SpeedBestCompression`). klauspost
  `v1.17.9` level names and their documented zstd equivalents: `fastest` (fastest mode),
  `default` (roughly zstd level 3), `better` (roughly zstd level 7–8), `best` (best
  available compression). A number is also accepted and mapped with
  `EncoderLevelFromZstd`: `<3` fastest, `3–5` default, `6–9` better, `>=10` best.
- `deflate`: `--level` is a standard flate level in `-2..9` (default: flate default).
- Members are compressed in parallel (`--workers`, default `min(GOMAXPROCS, 4)`) with each
  worker compressing independently and `zip.Writer.CreateRaw` writing the results in
  order, so memory is bounded by the number of workers times a member's raw and compressed
  size.

`pack` stores each member with the CRC32 of its source bytes. `TestVerifyPackedArchive`
(env-gated) verifies a packed archive against its source: same kept member set, equal bytes
and equal CRC32.

## Endpoints

- `/api/v1/query` and `/api/v1/query_range`, GET and POST form.
- Parameters, limits and error codes follow Prometheus 2.54.1: `start`/`end`/`step`/`time`,
  `timeout`, `lookback_delta`, `end < start`, `step <= 0`, the 11,000-point limit;
  `bad_data` 400, `execution` 422, `timeout` 503, `internal` 500, `canceled` 499.
- Responses are the Prometheus JSON format (`status`, `data.resultType`, `data.result`,
  `warnings`/`infos` when present, `errorType`/`error` on failure); values are encoded as
  `NaN`, `+Inf`, `-Inf` strings exactly as Prometheus does.
- Every other path answers 404 with a Prometheus-style JSON error body and logs the path
  to stderr.
- CP's capture path only calls `query_range` on the HTTP API (its instant `Query` calls go
  through the CP wrapper to range queries); `/api/v1/query` is provided as well.

## Limits and known differences from the old path

- **Engine version pinned**: `github.com/prometheus/prometheus v0.54.1`, the Prometheus
  2.54.1 engine. Prometheus 3 engines differ at range-window boundaries (left-open ranges);
  parity is against 2.54.1 only.
- **Lookback and series ends**: what the lookback is: how far before an evaluation time a
  plain selector may take a series' latest sample (so 60 s scrapes carry across 15 s steps,
  and a series that ended lingers up to the lookback). The old path sets it on the server
  (`--query.lookback-delta`); the shim must use the same value or capture values between
  scrapes and phantom-series durations differ. The shim reproduces the old path and does
  not reconstruct staleness markers.
- **Auto-lookback uses the first chunk of each metric group only** (the converter uses
  every chunk and merges each series across files). Gaps are taken per series entry within
  that one chunk; the converter's gap multiset also includes boundary-spanning gaps between
  chunks. Scrape intervals are stationary, so the median matches in practice; the parity
  script asserts the shim's printed lookback equals the old server's flag before comparing.
- The converter's "no sample in N files" refusal is not enforced at startup (it would need
  reading every file); `--preflight` reports it. An export whose files are all empty answers
  queries with empty results.
- **Permissive-only divergences from the 2.54.1 server**: no `ActiveQueryTracker`, so no
  default 20-concurrent-query cap; the 2-minute timeout and 50,000,000 max-samples apply
  per slice of a `query_range`; lazy decode errors surface at query time rather than at
  startup (see on-demand reads).
- 404 bodies are JSON, not the server's plain-text `404 page not found`.
- Native histograms are refused.

## Parity test

`parity.sh` runs the old path and the shim side by side and compares parsed JSON results
(same series label sets, same timestamps, float64 bit patterns, NaN = NaN). It stops only
the processes it started. Outputs go in the given output directory.

Sweep parity (query level, capture level and `generate`):

```
parity.sh sweep <export-dir> <tsdb-dir> <prometheus-bin> <cp-bin> <out-dir> \
                <reference-capture.jsonl.gz> <reference-recording.jsonl.gz> \
                [--lookback 240s] [--shim-bin <export-prom>]
```

The script starts Prometheus 2.54.1 on the kept TSDB and the shim on the export (without
`--lookback`; it asserts the shim's printed lookback equals the old server's flag), runs the
reference `capture` against the shim, replays every logged request against both servers and
compares, then compares the capture with the reference and `generate` with the reference
recording.

24 h subset parity (a few metrics over all chunks, or the first N chunks):

```
parity.sh subset24h <export-dir> <converter.py> <promtool-bin> <prometheus-bin> <cp-bin> \
                    <out-dir> <metric1,metric2,...> [--lookback 240s] \
                    [--shim-bin <export-prom>] [--max-om-bytes N] [--chunks N]
```

It selects the chosen metrics' files over all chunks (or the first N chunk starts with
`--chunks N`), projects and prints the `.om` size before running the converter, builds
the old path (converter → promtool → Prometheus 2.54.1) for those metrics with
`/usr/bin/time -v` recording the converter and promtool RSS, then replays the fixed range
queries for the selected metrics at 15 s step against both servers and compares them. If
the projected cost exceeds what the 8 GB virtual-memory cap allows (the `.om` text repeats
the full label set per sample), it stops and reports the projected size and sample count
instead of exceeding the cap.

On the 24 h production export the four-metric all-chunks projection exceeds that cap
(recorded in the ledger), so 24 h subset parity was run in two labelled variants, both
under `ulimit -v 8000000` and both fully identical:

- **(a) 2 h window, 8 chunks, all four metric classes** (counter, gauge, histogram
  `_bucket`, kube-state-metrics): 8 identical / 8 total.
- **(b) full 24 h, counter + gauge + kube-state-metrics only** (no `_bucket`): 7
  identical / 7 total.

The projected `.om` sizes, sample counts and converter/promtool peak RSS are recorded in
the ledger (outputs under `.session/data/cp/shim/`).

Packed-archive parity (the shim on a directory vs the shim on a `pack`ed zip, replaying
logged requests):

```
parity.sh zip-parity <export-dir> <zip-file> <requests.jsonl> <out-dir> \
                     [--lookback 240s] [--shim-bin <export-prom>]
```

## Capture-level parity caveat

Query-level answers from the shim and from Prometheus 2.54.1 on the old path are
bit-identical (275/275 replayed requests on the sweep export, and 8/8 plus 7/7 queries in
the two 24 h subset checks). The capacity planner's `capture` output is not byte-stable
across CP runs: the capture/generate differences observed are numeric-only, and are of the
same kind and size as CP's own run-to-run (old-vs-old) differences. The cause is in CP,
not in the shim: `internal/collector/replica_metrics.go:578` iterates
`for instanceKey, data := range podData` (Go map, random order) to build `replicaMetrics`,
and `internal/collector/pod_collapse.go:71-95` preserves that order and sums weighted
fields in it (`:280-286`, `:348-349`, `:434`, `mergeBuckets`), so last-bit float sums vary
per run. `generate` is deterministic given a capture. Exact diff measurements are kept in
the ledger.
