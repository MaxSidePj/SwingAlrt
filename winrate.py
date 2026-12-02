"""Win-rate study: compute every setup once, then replay trades under many filters / take-profit plans.
usage: python tools/winrate.py DAYS"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import btc_astro as b  # noqa: E402

days = int(sys.argv[1]) if len(sys.argv) > 1 else 730
cache = os.path.join(b.HERE, "state", f"sigs_{days}.json")
cfg = dict(b.CFG, min_score=0, min_rr=0)

if os.path.exists(cache):
    data, sigs = json.load(open(cache))
else:
    data = json.load(open(os.path.join(b.HERE, "state", f"bt_{days}.json")))
    mk = {"long": b.Market(data), "short": b.Market(data, mirror=True)}
    start = data["1h"][-1]["close_t"] - days * b.DAY
    sigs = {}
    for c in data["1h"]:
        if c["close_t"] < start:
            continue
        for side, s in b.evaluate(mk, c["close_t"], cfg).items():
            if s.get("tps") and s["kind"] in b.CFG["kinds"]:
                sigs.setdefault(str(c["close_t"]), {})[side] = s
    json.dump([data, sigs], open(cache, "w"))


def simulate(min_score, min_rr=2.0, tp1_r=None, weights=(0.3, 0.4, 0.3), sides=("long", "short"), extra=None):
    b.CFG["weights"] = list(weights)
    start = data["1h"][-1]["close_t"] - days * b.DAY
    tr, trades, last_closed = None, [], {}
    for c in data["1h"]:
        T = c["close_t"]
        if T < start:
            continue
        if tr:
            b.step_trade(tr, c, b.CFG)
            if tr["status"] == "closed":
                trades.append(tr)
                last_closed[tr["side"]] = T
                tr = None
        if tr:
            continue
        for side, s in sigs.get(str(T), {}).items():
            if side not in sides or s["score"] < min_score or s["rr"] < min_rr:
                continue
            if extra and not extra(s):
                continue
            if T - last_closed.get(side, 0) < b.CFG["cooldown_hours"] * 3_600_000:
                continue
            s = dict(s)
            if tp1_r:
                sgn = 1 if side == "long" else -1
                tp1 = s["price"] + sgn * tp1_r * s["risk"]
                tps = [tp1] + [x if sgn * x > sgn * tp1 else tp1 + sgn * (i + 1) * 0.5 * s["risk"]
                               for i, x in enumerate(s["tps"][1:])]
                s["tps"] = tps
            tr = b.open_trade(side, s, c["t"])
            break
    if tr:
        b.close_trade(tr, data["1h"][-1]["c"])
        trades.append(tr)
    n = len(trades)
    if not n:
        return "0 trades"
    wins = sum(t["realized"] > 0.001 for t in trades)
    total = sum(t["realized"] for t in trades)
    streak = worst = 0
    for t in trades:
        streak = streak + 1 if t["realized"] <= 0.001 else 0
        worst = max(worst, streak)
    return f"{n:4d} trades ({n / days * 30:4.1f}/month) | win {wins / n * 100:3.0f}% | total {total:+6.1f}R | " \
           f"avg {total / n:+.2f}R | worst losing streak {worst}"


if __name__ == "__main__":
    print(f"=== {days} days")
    for ms in (6, 7, 8, 9, 10):
        print(f"\n-- min_score {ms}")
        print("  default TP plan (30/40/30)       ", simulate(ms))
        for r in (0.5, 0.75, 1.0):
            print(f"  TP1 at {r}R, 50% off, rest BE    ", simulate(ms, tp1_r=r, weights=(0.5, 0.25, 0.25)))
