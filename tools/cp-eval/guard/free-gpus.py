#!/usr/bin/env python3
"""Wait gate: does a whole GPU set fit on the free GPUs right now?

Usage: free-gpus.py <set> [--avoid node1,node2] [--json]
  <set> = comma list of <pods>x<gpus-per-pod>, e.g. "1x1" or "1x2,1x2" (P/D, TP2 each)
Exit 0 = fits (prints a placement), 3 = does not fit, 2 = error.
Read-only: `oc get nodes` and `oc get pods -A` (cluster-scope reads, approved for cp-eval 2026-12-24).
Free GPUs per node = allocatable - requests of pods bound to it that are not Succeeded/Failed.
Skips unschedulable nodes and nodes with NoSchedule/NoExecute taints.
"""
import json
import subprocess
import sys
import time


def oc_json(*args, tries=4):
    """Read-only oc call with retries: a cluster-wide pod list is large and the
    connection sometimes drops mid-read ("http2: client connection lost")."""
    for i in range(tries):
        r = subprocess.run(["oc", *args, "-o", "json"], capture_output=True, text=True)
        if r.returncode == 0:
            return json.loads(r.stdout)
        print(f"oc {' '.join(args)} failed (try {i + 1}/{tries}): {r.stderr.strip()[:200]}", file=sys.stderr)
        time.sleep(5 * (i + 1))
    raise subprocess.CalledProcessError(r.returncode, "oc", stderr=r.stderr)


def gpus(res):
    return int(str((res or {}).get("nvidia.com/gpu", "0")) or 0)


def main(argv):
    if len(argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    want = []
    for part in argv[1].split(","):
        n, g = part.lower().split("x")
        want += [int(g)] * int(n)
    avoid = set()
    if "--avoid" in argv:
        avoid = set(argv[argv.index("--avoid") + 1].split(","))

    nodes = {}
    for n in oc_json("get", "nodes")["items"]:
        name = n["metadata"]["name"]
        alloc = gpus(n["status"].get("allocatable"))
        if alloc == 0:
            continue
        bad = n["spec"].get("unschedulable") or any(
            t.get("effect") in ("NoSchedule", "NoExecute") for t in n["spec"].get("taints", []))
        nodes[name] = {"alloc": alloc, "used": 0, "skip": bool(bad) or name in avoid}
    for p in oc_json("get", "pods", "-A", "--field-selector",
                     "status.phase!=Succeeded,status.phase!=Failed")["items"]:
        node = p["spec"].get("nodeName")
        if node in nodes:
            nodes[node]["used"] += sum(gpus(c.get("resources", {}).get("requests"))
                                       for c in p["spec"].get("containers", []))
    free = {k: v["alloc"] - v["used"] for k, v in nodes.items() if not v["skip"]}

    placement, left = [], dict(free)
    for g in sorted(want, reverse=True):  # largest pod first, best fit
        cands = sorted((f, n) for n, f in left.items() if f >= g)
        if not cands:
            placement = None
            break
        n = cands[0][1]
        left[n] -= g
        placement.append((g, n))
    report = {"want": want, "free_total": sum(free.values()), "free_per_node": free,
              "skipped": sorted(k for k, v in nodes.items() if v["skip"]), "placement": placement}
    if "--json" in argv:
        print(json.dumps(report, indent=1))
    else:
        print(f"want={want} free_total={report['free_total']} placement={placement}")
    return 0 if placement else 3


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except subprocess.CalledProcessError as e:
        print("oc failed:", e.stderr, file=sys.stderr)
        sys.exit(2)
