# Build N synthetic_agentic sessions offline and report per-request prompt/output sizes,
# the new (not-shared-with-predecessor) prompt fraction, and the gaps, without any server.
# Runs inside the pinned inference-perf image; the config needs a top-level `tokenizer:` block:
#   podman run --rm -v <dir>:/w:Z -v <this dir>:/t:ro,Z -e HF_HOME=/w/hf --entrypoint python <image> \
#     -I /t/agentic-measure.py /w/<config-with-data-and-tokenizer>.yml <sessions>
# Prompt sizes are counted on the JSON of the messages (no chat template), so they are approximate (a few %).
# Slow for long sessions: it re-tokenizes every request's whole prompt.
import json, sys, statistics as st
from inference_perf.config import read_config
from inference_perf.utils.custom_tokenizer import CustomTokenizer
from inference_perf.datagen.synthetic_agentic.synthetic_agentic_to_replay_graph import build_graph_for_session, load_theme, GENERIC_THEME
cfgp, n = sys.argv[1], int(sys.argv[2])
config = read_config(cfgp); cfg = config.data.synthetic_agentic
tok = CustomTokenizer(config.tokenizer)
name = next(iter(cfg.theme_mix)); theme = GENERIC_THEME if name == "generic" else load_theme(name)
isl, osl, new, waits, nev, dur = [], [], [], [], [], []
for i in range(n):
    g = build_graph_for_session(cfg, theme, tok, i)
    prev = {}
    for eid, e in g.events.items() if isinstance(g.events, dict) else [(x.event_id, x) for x in g.events]:
        msgs = e.call.messages
        text = "".join(json.dumps(m, ensure_ascii=False) for m in msgs)
        t = len(tok.get_tokenizer().encode(text)) if hasattr(tok, "get_tokenizer") else tok.count_tokens(text)
        isl.append(t); osl.append(e.call.expected_output_tokens); waits.append(e.wait_ms / 1000)
        prev[eid] = t
        preds = e.predecessor_event_ids
        if preds:
            p = max(prev.get(x, 0) for x in preds)
            new.append(max(t - p, 0) / max(t, 1))
    nev.append(len(g.events))
q = lambda xs, p: sorted(xs)[min(len(xs) - 1, int(p * len(xs)))]
print(json.dumps({"sessions": n, "requests": len(isl), "events_per_session_mean": st.mean(nev),
  "isl_mean": round(st.mean(isl)), "isl_p50": q(isl, .5), "isl_p95": q(isl, .95), "isl_max": max(isl),
  "osl_mean": round(st.mean(osl)), "osl_p50": q(osl, .5), "osl_p95": q(osl, .95),
  "new_frac_mean_tokenweighted_approx": round(1 - sum((1 - f) * 1 for f in new) / max(len(new), 1), 4),
  "wait_mean_s": round(st.mean(waits), 1), "wait_p95_s": q(waits, .95)}, indent=1))
