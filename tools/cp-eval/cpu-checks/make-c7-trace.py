#!/usr/bin/env python3
"""C7: a made-up Mooncake trace for the chunked trace carrier and trace_replay timing (no production data).
    python3 -I make-c7-trace.py <out.jsonl.gz> [rows=2400] [seconds=120]
Arrivals: Poisson at rows/seconds; input 8000 tokens; first 32 blocks shared by groups of 8 rows."""
import gzip, json, random, sys
out = sys.argv[1]; rows = int(sys.argv[2]) if len(sys.argv) > 2 else 2400; secs = float(sys.argv[3]) if len(sys.argv) > 3 else 120
r = random.Random(7); t = 0.0; nid = 10**8
with gzip.open(out, "wt") as f:
    for i in range(rows):
        t += r.expovariate(rows / secs)
        g = i // 8
        ids = [g * 1000 + k for k in range(32)] + [nid + k for k in range(30)]
        nid += 30
        f.write(json.dumps({"timestamp": int(t * 1000), "input_length": 8000, "output_length": 8, "hash_ids": ids}) + "\n")
