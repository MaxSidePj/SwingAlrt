"""Which conditions predict winners? Every signal (score >= 5, R:R >= 2) is judged on its own:
does price reach +1R before the stop, within 5 days? Split by year to check stability."""
import json
import os
import re
import sys
from collections import defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import btc_astro as b  # noqa: E402

days = 730
data, sigs = json.load(open(os.path.join(b.HERE, "state", f"sigs_{days}.json")))
h1 = data["1h"]
idx = {c["close_t"]: i for i, c in enumerate(h1)}
mid = h1[-1]["close_t"] - 365 * b.DAY


def outcome(side, s, i, target_r=1.0):
    sg = 1 if side == "long" else -1
    tp = s["price"] + sg * target_r * s["risk"]
    for c in h1[i + 1:i + 1 + 120]:
        lo, hi = (c["l"], c["h"]) if sg == 1 else (-c["h"], -c["l"])
        if lo <= sg * s["stop"]:
            return 0
        if hi >= sg * tp:
            return 1
    return 0


def tags(side, s):
    out = {f"side:{side}", f"kind:{s['kind']}", f"score>={min(s['score'], 9)}"}
    for w in s["why"]:
        w = re.sub(r"[\d,.%()-]+", "#", w)
        out.add(w.split(":")[0] if ":" in w else w)
    return out


stats = defaultdict(lambda: [[0, 0], [0, 0]])  # tag -> [year1 [wins, n], year2 [wins, n]]
last = {}
for T, d in sigs.items():
    T = int(T)
    for side, s in d.items():
        if s["score"] < 5 or s["rr"] < 2:
            continue
        if T - last.get(side, 0) < 12 * 3_600_000:  # de-duplicate the same setup firing hour after hour
            continue
        last[side] = T
        win = outcome(side, s, idx[T])
        y = 0 if T < mid else 1
        for t in tags(side, s) | {"ALL"}:
            stats[t][y][0] += win
            stats[t][y][1] += 1

rows = sorted(stats.items(), key=lambda kv: -(kv[1][0][1] + kv[1][1][1]))
print(f"{'condition':62} {'year 1 hit +1R':>16} {'year 2 hit +1R':>16}")
for t, ((w1, n1), (w2, n2)) in rows:
    if n1 + n2 < 12:
        continue
    f = lambda w, n: f"{w / n * 100:3.0f}% of {n:3d}" if n else "   -      "
    print(f"{t[:62]:62} {f(w1, n1):>16} {f(w2, n2):>16}")
