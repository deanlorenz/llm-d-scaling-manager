"""Write a small MADE-UP Mooncake trace for check C5 (no production data): 10 shared prefixes of 8 blocks
(block_size 128 -> 1024 tokens) plus a unique tail of about 200 tokens per row; 50 output tokens.
Ideal (infinite-cache) prefix hit rate in tokens is about 1024/1224 for every row after the first of its group."""
import json, random, sys
rng = random.Random(7)
rows, groups, blocks, bs = int(sys.argv[2]), 10, 8, 128
with open(sys.argv[1], "w") as f:
    for i in range(rows):
        g = rng.randrange(groups)
        tail = rng.randint(180, 220)
        f.write(json.dumps({"timestamp": i * 200, "input_length": blocks * bs + tail, "output_length": 50,
                            "hash_ids": [g * blocks + k for k in range(blocks)]}) + "\n")
