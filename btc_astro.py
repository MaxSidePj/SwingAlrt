"""BTC Astro - our own BTC long/short alerts, built on the setups @astronomer_zero describes publicly.
Goal: catch the setup when it forms, not after someone posts it. Pushes with ntfy.

Setups (each one can be switched on/off in config.json "kinds"):
  range   A range forms (1h: 2 days, max 3.5% wide / 4h: 7 days, max 10%), price deviates through one
          edge and closes back inside -> trade back through the range. "On hourlies I look for a range &
          deviation." Targets: range mid, opposite edge, measured move.
  sweep   Wick through a resting high/low (previous day/week, 4h swing) and close back -> fade it.
  fib     Swing low, >= 7.12% bounce, deep retrace into 0.618-0.886 with a 1h rejection -> long
          ("find the first low, await a 7.12% bounce, buy the deep retrace"). Mirror for shorts.
  retest  Level breaks, price comes back to it and it holds. Off by default (lost money in the backtest).
Confluence: magnets near the entry (weekly/monthly open, previous day/week levels, equal lows/highs,
5k round numbers: "that's 3 magnets"), daily 50 EMA. Every entry waits for a confirmation candle
("no blind shorts"). Flow context: Coinbase premium, funding, Fear & Greed. No RSI/MACD.

Trade management: 30% at TP1 + stop to break-even, 40% at TP2, runner to TP3; every hit is pushed.

  python btc_astro.py              live loop (RUN_SECONDS, default one cycle locally)
  python btc_astro.py --scan       print the current read, send nothing
  python btc_astro.py --backtest 730 [--set 'kinds=["range"]']
  python btc_astro.py --test       send a test push

Env: NTFY_TOPIC (required for pushes), RUN_SECONDS, CYCLE_SECONDS, DRY_RUN=1.
Not financial advice.
"""

import argparse
import bisect
import html
import json
import os
import re
import time
import urllib.request
from datetime import datetime, timedelta, timezone
import position_alerts

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(HERE, "config.json"), encoding="utf-8"))
STATE_PATH = os.path.join(HERE, "state", "btc_state.json")
CHART_URL = "https://www.tradingview.com/chart/?symbol=BINANCE:BTCUSDT"
TF_MS = {"1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}
DAY = 86_400_000
WEIGHTS = (0.3, 0.4, 0.3)  # scale-out per TP


# ----------------------------------------------------------------------------- data
def http_json(url, body=None, timeout=20):
    headers = {"User-Agent": "btc-astro/1.0"}
    if body is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(body).encode()
    req = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


BINANCE = ["https://data-api.binance.vision", "https://api.binance.com"]


def _binance(tf, start_ms):
    err = None
    for host in BINANCE:
        try:
            raw = http_json(f"{host}/api/v3/klines?symbol=BTCUSDT&interval={tf}&limit=1000&startTime={start_ms}")
            return [{"t": int(k[0]), "o": float(k[1]), "h": float(k[2]), "l": float(k[3]),
                     "c": float(k[4]), "close_t": int(k[6])} for k in raw]
        except Exception as e:
            err = e
    raise RuntimeError(f"binance {tf}: {err}")


def _kraken(tf):
    iv = {"1h": 60, "4h": 240, "1d": 1440}[tf]
    d = http_json(f"https://api.kraken.com/0/public/OHLC?pair=XBTUSD&interval={iv}")
    rows = next(v for k, v in d["result"].items() if k != "last")
    return [{"t": int(r[0]) * 1000, "o": float(r[1]), "h": float(r[2]), "l": float(r[3]),
             "c": float(r[4]), "close_t": int(r[0]) * 1000 + TF_MS[tf] - 1} for r in rows]


def fetch(tf, days):
    """Closed candles for the last `days` days. Binance, Kraken as fallback (max 720 candles)."""
    now = int(time.time() * 1000)
    out, cur = [], now - days * DAY
    try:
        while True:
            batch = _binance(tf, cur)
            out += batch
            if len(batch) < 1000:
                break
            cur = batch[-1]["t"] + 1
    except Exception as e:
        print(f"{e} -> Kraken fallback")
        out = _kraken(tf)
    seen, clean = set(), []
    for c in out:
        if c["t"] not in seen and c["close_t"] < now:
            seen.add(c["t"])
            clean.append(c)
    return clean


def fetch_hash():
    """Daily hashrate [(t_ms, value)] from blockchain.info (for hash ribbons). Empty list if unavailable."""
    try:
        d = http_json("https://api.blockchain.info/charts/hash-rate?timespan=3years&format=json&sampled=false", timeout=30)
        return [(int(v["x"]) * 1000, float(v["y"])) for v in d["values"]]
    except Exception as e:
        print(f"hashrate unavailable: {e}")
        return []


def fetch_all(extra_days=0):
    return {"1h": fetch("1h", 60 + extra_days), "4h": fetch("4h", 200 + extra_days),
            "1d": fetch("1d", 400 + extra_days), "hash": fetch_hash()}


def hash_ribbon_buys(hashes):
    """Hash ribbon buy signals: 30d SMA of hashrate crosses back above the 60d SMA after miner
    capitulation (30d below 60d for at least 7 days). Returns signal times (ms)."""
    vals = [v for _, v in hashes]
    buys, below = [], 0
    for i in range(60, len(vals)):
        s30, s60 = sum(vals[i - 30:i]) / 30, sum(vals[i - 60:i]) / 60
        if s30 < s60:
            below += 1
        else:
            if below >= 7:
                buys.append(hashes[i][0] + DAY)  # known once the day closes
            below = 0
    return buys


def eff_ratio(cs, n):
    """Kaufman efficiency ratio: ~1 = clean trend, ~0 = chop / range."""
    cl = [x["c"] for x in cs[-n - 1:]]
    den = sum(abs(cl[i] - cl[i - 1]) for i in range(1, len(cl)))
    return abs(cl[-1] - cl[0]) / den if den else 0.0


def _iso_ms(s):
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1000)


EVENTS = {name: [_iso_ms(x) for x in CFG.get("events", {}).get(name, [])] for name in ("fomc", "cpi")}


def flow_context():
    """Live-only sentiment/positioning. Each value None when unavailable."""
    f = {"premium": None, "funding": None, "fng": None}
    try:
        cb = float(http_json("https://api.exchange.coinbase.com/products/BTC-USD/ticker")["price"])
        bn = float(http_json(f"{BINANCE[0]}/api/v3/ticker/price?symbol=BTCUSDT")["price"])
        f["premium"] = (cb - bn) / bn * 100
    except Exception:
        pass
    try:
        meta, ctxs = http_json("https://api.hyperliquid.xyz/info", {"type": "metaAndAssetCtxs"})
        i = next(i for i, u in enumerate(meta["universe"]) if u["name"] == "BTC")
        f["funding"] = float(ctxs[i]["funding"]) * 8 * 100  # hourly -> 8h %, comparable to CEX funding
    except Exception:
        pass
    try:
        f["fng"] = int(http_json("https://api.alternative.me/fng/?limit=1")["data"][0]["value"])
    except Exception:
        pass
    return f


# ----------------------------------------------------------------------------- indicators
def ema(vals, n):
    k, out, prev = 2 / (n + 1), [], None
    for v in vals:
        prev = v if prev is None else v * k + prev * (1 - k)
        out.append(prev)
    return out


def atr(cs, n=14):
    out, prev = [], None
    for i, c in enumerate(cs):
        tr = c["h"] - c["l"] if i == 0 else max(c["h"] - c["l"], abs(c["h"] - cs[i - 1]["c"]), abs(c["l"] - cs[i - 1]["c"]))
        prev = tr if prev is None else (prev * (n - 1) + tr) / n
        out.append(prev)
    return out


def pivot_lows(cs, w):
    return [i for i in range(w, len(cs) - w) if cs[i]["l"] == min(x["l"] for x in cs[i - w:i + w + 1])]


def pivot_highs(cs, w):
    return [i for i in range(w, len(cs) - w) if cs[i]["h"] == max(x["h"] for x in cs[i - w:i + w + 1])]


class Market:
    """Candle data + precomputed indicators. mirror=True flips prices (p -> -p) so the long logic
    finds shorts: highs become lows, resistance becomes support. Same rules, exact symmetry."""

    def __init__(self, data, mirror=False):
        self.mirror = mirror
        self.hash_buys = hash_ribbon_buys(data.get("hash") or [])
        def m(c):
            if not mirror:
                return c
            return {"t": c["t"], "close_t": c["close_t"], "o": -c["o"], "h": -c["l"], "l": -c["h"], "c": -c["c"]}
        self.h1 = [m(c) for c in data["1h"]]
        self.h4 = [m(c) for c in data["4h"]]
        self.d1 = [m(c) for c in data["1d"]]
        self.t1 = [c["t"] for c in self.h1]
        self.ct = {"1h": [c["close_t"] for c in self.h1], "4h": [c["close_t"] for c in self.h4],
                   "1d": [c["close_t"] for c in self.d1]}
        self.atr1 = atr(self.h1)
        self.ema50d = ema([c["c"] for c in self.d1], 50)
        self.emabias = ema([c["c"] for c in self.d1], CFG.get("bias_ema", 50))
        self.pl1 = pivot_lows(self.h1, 5)
        self.ph1 = pivot_highs(self.h1, 5)
        self.pl4 = pivot_lows(self.h4, 8)
        self.ph4 = pivot_highs(self.h4, 8)

    def n(self, tf, T):
        return bisect.bisect_right(self.ct[tf], T)

    def idx1(self, t):
        return bisect.bisect_left(self.t1, t)


def _utc(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc)


def _ms(dt):
    return int(dt.timestamp() * 1000)


# ----------------------------------------------------------------------------- setup logic (long side)
def find_leg(m, n1, cfg):
    """Most recent unbroken swing low (4h) followed by a >= 7.12% move up. Returns dict or None."""
    T = m.ct["1h"][n1 - 1]
    n4 = m.n("4h", T)
    lows = [i for i in m.pl4 if i + 8 < n4 and m.h4[i]["t"] > T - 45 * DAY]
    for i in reversed(lows[-6:]):
        L = m.h4[i]["l"]
        j = m.idx1(m.h4[i]["t"])
        seg = m.h1[j:n1]
        if len(seg) < 12 or min(c["l"] for c in seg[4:-3]) < L:
            continue  # low already broken -> not a valid leg
        hi = max(range(len(seg)), key=lambda x: seg[x]["h"])
        H = seg[hi]["h"]
        if (H - L) / abs(L) * 100 < cfg["min_leg_pct"] or len(seg) - 1 - hi < 3:
            continue
        return {"L": L, "H": H, "tL": m.h4[i]["t"], "tH": seg[hi]["t"]}
    return None


def key_levels(m, n1):
    """Named magnet levels: weekly/monthly open, previous day/week high & low."""
    T = m.ct["1h"][n1 - 1]
    now = _utc(T + 1)
    day0 = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
    week0 = day0 - timedelta(days=day0.weekday())
    month0 = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
    lv = {}

    def open_at(dt):
        i = m.idx1(_ms(dt))
        return m.h1[i]["o"] if i < n1 and m.t1[i] == _ms(dt) else None

    def rng(a, b):
        s = m.h1[m.idx1(_ms(a)):m.idx1(_ms(b))]
        return (min(c["l"] for c in s), max(c["h"] for c in s)) if s else (None, None)

    lv["weekly open"] = open_at(week0)
    lv["monthly open"] = open_at(month0)
    lv["prev week low"], lv["prev week high"] = rng(week0 - timedelta(days=7), week0)
    lv["prev day low"], lv["prev day high"] = rng(day0 - timedelta(days=1), day0)
    lv["weekend low"], lv["weekend high"] = rng(week0 - timedelta(days=2), week0)
    return {k: v for k, v in lv.items() if v is not None}, _ms(day0), _ms(week0)


def range_box(cs, a0, b0, max_w_pct):
    """(low, high) if cs[a0:b0] is a sideways range: narrow enough and both edges touched in at
    least 2 of its 3 thirds (a range, not a trend)."""
    seg = cs[max(a0, 0):b0]
    if len(seg) < 12:
        return None
    lo, hi = min(x["l"] for x in seg), max(x["h"] for x in seg)
    w = hi - lo
    if w <= 0 or w / abs(lo) * 100 > max_w_pct:
        return None
    n = len(seg)
    thirds = [seg[i * n // 3:(i + 1) * n // 3] for i in range(3)]
    lt = sum(any(x["l"] <= lo + 0.15 * w for x in t) for t in thirds)
    ht = sum(any(x["h"] >= hi - 0.15 * w for x in t) for t in thirds)
    return (lo, hi) if lt >= 2 and ht >= 2 else None


def equal_lows(m, n4):
    pts = [m.h4[i]["l"] for i in m.pl4 if i + 8 < n4][-20:]
    out = []
    for a in range(len(pts)):
        for b in range(a + 1, len(pts)):
            if abs(pts[a] - pts[b]) <= 0.0025 * abs(pts[a]):
                out.append((pts[a] + pts[b]) / 2)
    return out


def long_setup(m, T, cfg):
    n1 = m.n("1h", T)
    k = n1 - 1
    if k < 300:
        return None
    h1, c = m.h1, m.h1[k]
    price, a = c["c"], m.atr1[k]
    tol = abs(price)
    score, why, stop, kind, core = 0, [], None, None, False
    res = {"price": price, "watch": None}

    # 1. leg + deep retrace into the fib zone, confirmed by a 1h rejection
    leg = find_leg(m, n1, cfg)
    zone_hit = False
    if leg:
        L, H = leg["L"], leg["H"]
        span = H - L
        lvl = lambda r: H - r * span
        r_low, r_close = (H - c["l"]) / span, (H - price) / span
        res["leg"] = leg
        if 0.5 <= r_close <= 0.786:
            res["watch"] = (lvl(0.618), lvl(0.786), leg)
        if cfg.get("min_fib", 0.5) <= r_low <= 0.886 and r_close <= 0.786:
            zone_hit = True
            score += 2
            why.append(f"{(H - L) / abs(L) * 100:.1f}% leg, deep retrace to the {min(r_low, 0.886):.3f} fib")
            if r_low >= 0.618:
                score += 1
            if r_low >= 0.71:
                score += 1
                why.append("tapped the 0.75 zone")
            rng_c = c["h"] - c["l"] or 1e-9
            low_wick = min(c["o"], c["c"]) - c["l"]
            prev = h1[k - 1]
            rejected = (low_wick >= 0.45 * rng_c and price - c["l"] >= 0.6 * rng_c) or \
                       (price > c["o"] and prev["c"] < prev["o"] and price > prev["h"])
            if rejected and "fib" in cfg.get("kinds", []):
                score += 2
                core, kind = True, "fib"
                why.append("1h rejection candle off the zone")
                stop = min(lvl(cfg.get("fib_stop", 0.886)), c["l"]) - 0.15 * a
                res["entry2"] = lvl(0.786) if lvl(0.786) < price - 0.3 * a else None

    # 1b. silver pocket: shallow retrace of the leg (zone set in config, default 0.382-0.5) + rejection
    if not core and leg and "silver" in cfg.get("kinds", []):
        sp0, sp1 = cfg.get("silver_pocket", [0.382, 0.5])
        L, H = leg["L"], leg["H"]
        span = H - L
        r_low, r_close = (H - c["l"]) / span, (H - price) / span
        rng_c = c["h"] - c["l"] or 1e-9
        prev = h1[k - 1]
        rejected = ((min(c["o"], price) - c["l"]) >= 0.45 * rng_c and price - c["l"] >= 0.6 * rng_c) or \
                   (price > c["o"] and prev["c"] < prev["o"] and price > prev["h"])
        if sp0 <= r_low <= sp1 + 0.03 and r_close <= sp1 and rejected:
            score += 4
            core, kind = True, "silver"
            why.append(f"{(H - L) / abs(L) * 100:.1f}% leg, silver pocket retrace ({sp0}-{sp1}) rejected")
            stop = H - 0.618 * span - 0.15 * a

    # 2. liquidity sweep / trap: wick below a resting low, close back above
    lv, day0, week0 = key_levels(m, n1)
    low3 = min(x["l"] for x in h1[k - 2:k + 1])
    cands = [("prev week low", lv.get("prev week low"), m.idx1(week0)),
             ("weekend low", lv.get("weekend low") if cfg.get("weekend_levels", True) else None, m.idx1(week0)),
             ("prev day low", lv.get("prev day low"), m.idx1(day0))]
    if cfg.get("sweep_1h_swings", False):
        cands += [("1h swing low", h1[i]["l"], i + 1) for i in reversed(m.pl1) if i + 5 < n1 and i > k - 72]
    n4s = m.n("4h", T)
    cands += [("4h swing low", m.h4[i]["l"], m.idx1(m.h4[i]["t"]) + 4) for i in reversed(m.pl4) if i + 8 < n4s and m.h4[i]["t"] > T - 20 * DAY]
    for name, level, since in (cands if "sweep" in cfg.get("kinds", []) else []):
        if level is None or not (level - 1.5 * a < low3 < level - 0.0005 * tol) or price <= level:
            continue
        before = h1[max(since, k - 48):k - 2]
        if before and min(x["l"] for x in before) < level:
            continue  # already taken earlier, not fresh liquidity
        if price > c["o"]:
            score += 3
            core = True
            kind = kind or "sweep"
            why.append(f"swept {name} {fmt(abs(level))} and reclaimed it")
            stop = min(stop or 1e18, low3 - 0.2 * a)
            break

    n4 = m.n("4h", T)
    rng_c = c["h"] - c["l"] or 1e-9
    bull_close = price > c["o"] or (min(c["o"], price) - c["l"]) >= 0.45 * rng_c

    # 3. range + deviation: a range forms, price fakes out below it, closes back inside -> long
    #    ("On hourlies I look for a range & deviation"; mirror = deviation above a range -> short)
    box = None
    if "range" in cfg.get("kinds", []):
        for name, cs, a0, b0, max_w, dev in (
                ("1h range", h1, k - 3 - 48, k - 3, cfg.get("range_1h_pct", 3.5), h1[k - 3:k + 1]),
                ("4h range", m.h4, n4 - 2 - 42, n4 - 2, cfg.get("range_4h_pct", 10.0), h1[k - 7:k + 1])):
            bx = range_box(cs, a0, b0, max_w)
            if not bx:
                continue
            lo, hi = bx
            w = hi - lo
            dl = min(x["l"] for x in dev)
            if lo - 0.6 * w < dl < lo - max(0.1 * w, 0.001 * tol) and lo < price < lo + 0.5 * w and bull_close:
                score += 3 + (1 if name == "4h range" else 0)
                core = True
                kind = kind or "range"
                box = (lo, hi)
                why.append(f"deviation below the {name} {fmt(abs(lo))}-{fmt(abs(hi))}, closed back inside")
                stop = min(stop or 1e18, dl - 0.2 * a)
                break

    # 4. break + retest: level broken, price comes back to it, it holds -> long
    #    (mirror = breakdown, retest from below, rejection -> short, like his 61k retest short)
    retest = None
    if "retest" in cfg.get("kinds", []):
        lv0, _, wk0 = key_levels(m, n1)
        lvls = [("4h swing high", m.h4[i]["h"], m.idx1(m.h4[i]["t"]) + 4) for i in m.ph4
                if i + 8 < n4 and m.h4[i]["t"] > T - 30 * DAY]
        if lv0.get("prev week high") is not None:
            lvls.append(("prev week high", lv0["prev week high"], m.idx1(wk0)))
        for name, X, since in lvls:
            if not (X - 0.5 * a <= c["l"] <= X + 0.4 * a) or price <= X or not bull_close:
                continue
            bo = next((j for j in range(max(since, k - cfg.get("retest_lookback_h", 96)), k - 2) if h1[j]["c"] > X + 0.002 * tol), None)
            if bo is None or (bo > since and max(x["c"] for x in h1[since:bo]) > X + 0.002 * tol):
                continue  # no fresh breakout, or level was already broken long ago
            run_high = max(x["h"] for x in h1[bo:k])
            if run_high < X + 1.5 * a or min(x["c"] for x in h1[bo:k]) < X - 0.3 * a:
                continue  # never left the level, or already lost it
            score += 3
            core = True
            kind = kind or "retest"
            retest = (X, run_high)
            why.append(f"retest of the broken {name} {fmt(abs(X))} held")
            stop = min(stop or 1e18, min(c["l"], X) - 0.5 * a)
            break

    if not core:
        return res

    # range-trend separation: range setups only in chop, trend setups only in trends
    if cfg.get("regime_filter"):
        er = eff_ratio(m.h4[:n4], 42)
        ranging = er < cfg.get("regime_er", 0.3)
        if (kind in ("range", "sweep") and not ranging) or (kind in ("fib", "silver", "retest") and ranging):
            res.update(score=score, why=why + [f"wrong regime for a {kind} trade (ER {er:.2f}), skipped"], alert=False)
            return res
        why.append(f"{'range' if ranging else 'trend'} regime (ER {er:.2f})")

    # macro events: no new entries right around CPI / FOMC; FOMC reversal bonus afterwards
    now_ms = T + 1
    for name, (pre_h, post_h) in cfg.get("event_block", {}).items():
        for E in EVENTS.get(name, []):
            if E - pre_h * 3_600_000 <= now_ms <= E + post_h * 3_600_000:
                res.update(score=score, why=why + [f"{name.upper()} at {_utc(E):%d %b %H:%M} UTC, no new entries"],
                           alert=False)
                return res
    if cfg.get("fomc_reversal"):
        for F in EVENTS["fomc"]:
            if F + 3_600_000 <= now_ms <= F + 72 * 3_600_000:
                i_f, i_0 = m.idx1(F), m.idx1(F - 5 * DAY)
                if 0 < i_0 < i_f <= k:
                    pre = (h1[i_f - 1]["c"] - h1[i_0]["o"]) / abs(h1[i_0]["o"]) * 100
                    if pre < -1.0:
                        score += 2
                        why.append(f"FOMC reversal: moved {abs(pre):.1f}% the other way into FOMC")

    # OHLC: trade from the discount side of the weekly open (O-L-H-C for longs, O-H-L-C for shorts)
    if cfg.get("ohlc") and lv.get("weekly open") is not None and price < lv["weekly open"]:
        score += 1
        why.append(f"OHLC: below the weekly open {fmt(abs(lv['weekly open']))}")

    # hash ribbons: miner capitulation is over -> long bias
    if cfg.get("hash_ribbons") and not m.mirror:
        recent = [b for b in m.hash_buys if 0 <= now_ms - b <= 45 * DAY]
        if recent:
            score += 1
            why.append(f"hash ribbon buy signal {int((now_ms - recent[-1]) / DAY)}d ago")

    if cfg.get("require_bias"):
        nd0 = m.n("1d", T)
        if m.d1[nd0 - 1]["c"] < m.emabias[nd0 - 1]:
            res.update(score=score, why=why + ["against the daily trend, skipped"], alert=False)
            return res

    # 5. magnets at the entry ("weekly open magnet, the bias level, the 75k magnet: that's 3 magnets")
    mags = [(name, v) for name, v in lv.items()
            if "high" not in name and (cfg.get("weekend_levels", True) or "weekend" not in name)] + [("equal lows", v) for v in equal_lows(m, n4)]
    rn = round(price / 5000) * 5000
    mags.append((f"{fmt(abs(rn))} round number", rn))
    near = sorted({name for name, v in mags if abs(v - price) <= 0.004 * tol or abs(v - c["l"]) <= 0.002 * tol})
    if near:
        score += min(cfg.get("max_magnets", 2), len(near))
        why.append(f"{len(near)} magnet{'s' if len(near) > 1 else ''}: " + ", ".join(near))

    # 4. daily bias
    nd = m.n("1d", T)
    if nd > 50 and m.d1[nd - 1]["c"] > m.ema50d[nd - 1]:
        score += 1
        why.append("daily trend agrees (50 EMA)")

    # risk + targets
    stop = min(stop, price - 0.003 * tol)
    risk = price - stop
    if risk / tol * 100 > cfg["max_risk_pct"]:
        res.update(score=score, why=why + ["stop too wide, skipped"], alert=False)
        return res
    highs = sorted(h1[i]["h"] for i in m.ph1 if i + 5 < n1 and i > k - 240 and h1[i]["h"] > price + risk
                   and max(x["h"] for x in h1[i + 1:n1]) <= h1[i]["h"])
    tp1 = highs[0] if highs else price + 1.5 * risk
    fixed_tp1 = price + cfg["tp1_r"] * risk if cfg.get("tp1_r") else None
    if kind == "range":
        lo, hi = box
        tp1, tp2 = (lo + hi) / 2, hi
        if tp1 < price + 0.7 * risk:
            tp1 = price + risk
    elif kind == "retest":
        tp2 = retest[1]
    elif kind in ("fib", "silver"):
        tp2 = leg["H"]
    else:
        h4 = sorted(m.h4[i]["h"] for i in m.ph4 if i + 8 < n4 and m.h4[i]["h"] > tp1)
        tp2 = h4[0] if h4 else price + 3 * risk
    if tp2 <= tp1 + 0.3 * risk:
        tp2 = max(price + 3 * risk, tp1 + risk)
    tp3 = leg["H"] + 0.272 * (leg["H"] - leg["L"]) if kind in ("fib", "silver") else \
        box[1] + (box[1] - box[0]) if kind == "range" else \
        retest[1] + (retest[1] - retest[0]) if kind == "retest" else price + 5 * risk
    tp3 = max(tp3, tp2 + 0.5 * (tp2 - price))
    if fixed_tp1:  # quick first take-profit -> high hit rate, then the rest runs risk-free
        tp1 = fixed_tp1
        tp2 = max(tp2, tp1 + 0.5 * risk)
        tp3 = max(tp3, tp2 + 0.5 * risk)
    rr = (tp2 - price) / risk
    res.update(kind=kind, score=score, why=why, stop=stop, tps=[tp1, tp2, tp3], risk=risk, rr=rr,
               alert=score >= cfg["min_score"] and rr >= cfg["min_rr"])
    return res


def mirror_words(text):
    swap = {"low": "high", "high": "low", "reclaimed": "lost", "retrace": "bounce", "below": "above", "above": "below"}
    return re.sub(r"\b(low|high|reclaimed|retrace|below|above)", lambda m: swap[m.group(1)], text)


def evaluate(markets, T, cfg):
    """Returns {"long": sig, "short": sig} in real (un-mirrored) prices."""
    out = {}
    for side, m in markets.items():
        s = long_setup(m, T, cfg)
        if s is None:
            continue
        if side == "short":
            s["price"] = -s["price"]
            for key in ("stop", "entry2"):
                if s.get(key) is not None:
                    s[key] = -s[key]
            if "tps" in s:
                s["tps"] = [-x for x in s["tps"]]
            if s.get("leg"):
                lg = s["leg"]
                s["leg"] = {"L": -lg["H"], "H": -lg["L"], "tL": lg["tL"], "tH": lg["tH"]}
            if s.get("watch"):
                a, b, _ = s["watch"]
                s["watch"] = (-a, -b, s["leg"])
            s["why"] = [mirror_words(w) for w in s.get("why", [])]
        out[side] = s
    return out


# ----------------------------------------------------------------------------- trade management
def open_trade(side, sig, t):
    return {"side": side, "entry": sig["price"], "stop": sig["stop"], "orig_stop": sig["stop"], "tps": sig["tps"],
            "risk": sig["risk"], "opened_t": t, "last_t": t, "hit": [], "remaining": 1.0, "realized": 0.0,
            "status": "open", "kind": sig["kind"], "score": sig["score"], "why": sig.get("why", [])}


def step_trade(tr, c, cfg):
    """Advance an open trade by one 1h candle. Returns list of event strings."""
    s = 1 if tr["side"] == "long" else -1
    lo, hi = (c["l"], c["h"]) if s == 1 else (-c["h"], -c["l"])
    e, risk = s * tr["entry"], tr["risk"]
    ev = []
    tr["last_t"] = c["t"]
    if lo <= s * tr["stop"]:
        r = (s * tr["stop"] - e) / risk
        tr["realized"] += tr["remaining"] * r
        tr["remaining"], tr["status"] = 0.0, "closed"
        label = "stopped out" if not tr["hit"] else "rest closed at trailing stop"
        return [f"{label} at {fmt(tr['stop'])} ({tr['realized']:+.2f}R total)"]
    for i, tp in enumerate(tr["tps"]):
        if i in tr["hit"]:
            continue
        if hi < s * tp:
            break
        r = (s * tp - e) / risk
        w = CFG.get("weights", WEIGHTS)[i]
        tr["realized"] += w * r
        tr["remaining"] = round(tr["remaining"] - w, 4)
        tr["hit"].append(i)
        if i == 0:
            tr["stop"] = tr["entry"]
            ev.append(f"TP1 {fmt(tp)} hit (+{r:.1f}R): took {w * 100:.0f}% off, stop to break-even {fmt(tr['entry'])}")
        elif i == 1:
            tr["stop"] = tr["tps"][0]
            ev.append(f"TP2 {fmt(tp)} hit (+{r:.1f}R): took {w * 100:.0f}% off, stop to TP1 {fmt(tr['stop'])}")
        else:
            tr["status"] = "closed"
            ev.append(f"TP3 {fmt(tp)} hit: runner closed ({tr['realized']:+.2f}R total)")
            return ev
    if c["close_t"] - tr["opened_t"] > cfg["max_hold_days"] * DAY:
        close_trade(tr, c["c"])
        ev.append(f"time stop after {cfg['max_hold_days']}d, closed at {fmt(c['c'])} ({tr['realized']:+.2f}R total)")
    return ev


def close_trade(tr, price):
    s = 1 if tr["side"] == "long" else -1
    tr["realized"] += tr["remaining"] * (s * price - s * tr["entry"]) / tr["risk"]
    tr["remaining"], tr["status"] = 0.0, "closed"


# ----------------------------------------------------------------------------- messages
def fmt(p):
    return f"{p:,.0f}"


def pct(a, b):
    return f"{(b - a) / a * 100:+.1f}%"


def entry_message(side, sig, flow):
    e = sig["price"]
    title = f"BTC {side.upper()} @ {fmt(e)} (score {sig['score']}, R:R {sig['rr']:.1f})"
    lines = [f"Entry: {fmt(e)}" + (f"  | add at {fmt(sig['entry2'])}" if sig.get("entry2") else ""),
             f"Stop: {fmt(sig['stop'])} ({pct(e, sig['stop'])})",
             size_line(e, sig["stop"]),
             f"TP1: {fmt(sig['tps'][0])} ({pct(e, sig['tps'][0])}) take 30%, stop to BE",
             f"TP2: {fmt(sig['tps'][1])} ({pct(e, sig['tps'][1])}) take 40%",
             f"TP3: {fmt(sig['tps'][2])} ({pct(e, sig['tps'][2])}) runner",
             "", "Why:"] + [f"- {w}" for w in sig["why"]]
    fl = flow_lines(side, flow)
    if fl:
        lines += ["", "Flow:"] + fl
    return title, "\n".join(lines)


def size_line(entry, stop):
    """Leverage that risks exactly account_risk_pct of the account if the stop is hit."""
    risk_pct = CFG.get("account_risk_pct", 1.0)
    stop_pct = abs(entry - stop) / entry * 100
    lev = risk_pct / stop_pct
    return f"Size: {lev:.1f}x leverage on your full balance = {risk_pct:g}% loss if stopped (keep liquidation beyond the stop)"


def flow_lines(side, f):
    out, s = [], 1 if side == "long" else -1
    if f.get("premium") is not None:
        p = f["premium"]
        tag = "supports" if s * p > 0.03 else "against" if s * p < -0.05 else "neutral"
        out.append(f"- Coinbase premium {p:+.3f}% ({tag})")
    if f.get("funding") is not None:
        fu = f["funding"]
        tag = "supports" if (fu < 0 if s == 1 else fu > 0.03) else "against" if (fu > 0.03 if s == 1 else fu < 0) else "neutral"
        out.append(f"- Funding {fu:+.4f}%/8h ({tag})")
    if f.get("fng") is not None:
        g = f["fng"]
        tag = "supports" if (g <= 25 if s == 1 else g >= 75) else "against" if (g >= 75 if s == 1 else g <= 25) else "neutral"
        out.append(f"- Fear & Greed {g} ({tag})")
    return out


ALERT_LOG = []  # pushes made during this run; save_state() moves them into the state file for the app
DASHBOARD_URL = os.environ.get("DASHBOARD_URL", "").strip()


def push(title, body, tags=None, priority=4, click=None):
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    print(f"\n>>> {title}\n{body}\n")
    ALERT_LOG.append({"t": int(time.time() * 1000), "title": title, "body": body, "tags": tags or [], "prio": priority})
    if not topic or os.environ.get("DRY_RUN") == "1":
        return False
    payload = {"topic": topic, "title": title, "message": body, "priority": priority, "tags": tags or [],
               "click": click or DASHBOARD_URL or CHART_URL,
               "actions": [{"action": "view", "label": "Chart", "url": CHART_URL}]}
    req = urllib.request.Request("https://ntfy.sh/", data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=15).read()
    return True


# ----------------------------------------------------------------------------- live
def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {"open": None, "last_eval_t": 0, "watch_sent": [], "history": [], "fails": 0, "last_closed": {}}


def save_state(st):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    if ALERT_LOG:
        st["alerts"] = (st.get("alerts", []) + ALERT_LOG)[-80:]
        ALERT_LOG.clear()
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=1)


def dashboard(mk, data, T, sigs, flow, cfg):
    """What the bot sees at this candle close, for the web app."""
    lv, _, _ = key_levels(mk["long"], mk["long"].n("1h", T))
    sides = {}
    for side, sg in sigs.items():
        d = {k: sg.get(k) for k in ("kind", "score", "rr", "stop", "tps", "alert", "leg")}
        d["why"] = sg.get("why", [])
        if sg.get("watch"):
            d["watch"] = [min(sg["watch"][:2]), max(sg["watch"][:2])]
        if side not in cfg.get("sides", ["long", "short"]) or (sg.get("kind") and sg["kind"] not in cfg.get("kinds", [])):
            d["off"] = True
        sides[side] = d
    now = time.time() * 1000
    events = sorted((E, name) for name, ts in EVENTS.items() for E in ts if E > now - 6 * 3_600_000)[:4]
    return {"eval_t": T, "close": data["1h"][-1]["c"], "sides": sides, "levels": lv, "flow": flow,
            "events": [{"t": E, "name": name} for E, name in events],
            "min_score": cfg["min_score"], "min_rr": cfg["min_rr"], "risk_pct": cfg.get("account_risk_pct", 1.0),
            "block": cfg.get("event_block", {})}


def opposite_push(st, side, sig, cur, px, T, cfg):
    """Info push: a full-quality setup the other way while a trade is open. Not tracked as a trade."""
    sent = st.setdefault("opposite_sent", {})
    if T - sent.get(side, 0) < cfg.get("opposite_cooldown_hours", 12) * 3_600_000:
        return
    sent[side] = T
    s = 1 if cur["side"] == "long" else -1
    live_r = cur["realized"] + cur["remaining"] * s * (px - cur["entry"]) / cur["risk"]
    e = sig["price"]
    stop_txt = "break-even" if cur["stop"] == cur["entry"] else fmt(cur["stop"])
    body = "\n".join([
        f"Not taken: the bot stays in your {cur['side']} from {fmt(cur['entry'])} (now {live_r:+.2f}R, stop {stop_txt}).",
        f"To switch: close the {cur['side']} first, then",
        f"Entry: {fmt(e)}",
        f"Stop: {fmt(sig['stop'])} ({pct(e, sig['stop'])})",
        size_line(e, sig["stop"]),
        f"TP1: {fmt(sig['tps'][0])} ({pct(e, sig['tps'][0])})  TP2: {fmt(sig['tps'][1])}  TP3: {fmt(sig['tps'][2])}",
        "", "Why:"] + [f"- {w}" for w in sig["why"]] + [
        "", "The bot won't follow this one (no TP/stop updates). Over 2 years, switching on these signals lost money."])
    push(f"Your call: BTC {side.upper()} setup @ {fmt(e)} (score {sig['score']}, R:R {sig['rr']:.1f})", body,
         ["thinking_face", "chart_with_downwards_trend" if side == "short" else "chart_with_upwards_trend"], 3)


def position_cycle(st, data, T, cfg):
    settings=cfg.get('position_alerts', {})
    if not settings.get('enabled', False):
        return
    ps=st.setdefault('position', {})
    model=position_alerts.Model(data, settings)
    events=position_alerts.advance(model, ps, T, bootstrap=True)
    pending=ps.setdefault('pending', [])
    for event in events:
        pending.append(position_alerts.message(event['event'], event['idea'], model.cfg))
    while pending:
        m=pending[0]
        push(m['title'], m['body'], m['tags'], m['priority'])
        pending.pop(0)
    ps.pop('error', None)


def cycle(st, cfg):
    data = fetch_all()
    mk = {"long": Market(data), "short": Market(data, mirror=True)}
    T = data["1h"][-1]["close_t"]

    tr = st.get("open")
    if tr:
        for c in data["1h"]:
            if c["t"] <= tr["last_t"]:
                continue
            for msg in step_trade(tr, c, cfg):
                push(f"BTC {tr['side']} from {fmt(tr['entry'])}: update", msg,
                     ["white_check_mark"] if "TP" in msg else ["x"] if "stopped" in msg else ["bell"])
            if tr["status"] == "closed":
                break
        if tr["status"] == "closed":
            finish(st, tr, T)

    # Independent state and delivery: a position-layer failure must not stop normal alerts.
    try:
        position_cycle(st, data, T, cfg)
    except Exception as e:
        st.setdefault('position', {})['error']=str(e)
        print(f"position alerts failed: {e!r}")

    if T <= st.get("last_eval_t", 0):
        return
    st["last_eval_t"] = T
    sigs = evaluate(mk, T, cfg)
    flow = flow_context()
    st["dash"] = dashboard(mk, data, T, sigs, flow, cfg)
    for side, sig in sigs.items():
        cur = st.get("open")
        if sig.get("alert") and side in cfg.get("sides", ["long", "short"]) and sig["kind"] in cfg.get("kinds", ["fib", "sweep"]):
            if cur:
                # one trade at a time, no flipping (flipping lost money in the backtest); just let the user know
                if cur["side"] != side and cfg.get("opposite_alerts", True):
                    opposite_push(st, side, sig, cur, data["1h"][-1]["c"], T, cfg)
                continue
            if T - st["last_closed"].get(side, 0) < cfg["cooldown_hours"] * 3_600_000:
                continue
            title, body = entry_message(side, sig, flow)
            push(title, body, ["chart_with_upwards_trend" if side == "long" else "chart_with_downwards_trend"], 5)
            st["open"] = open_trade(side, sig, data["1h"][-1]["t"])
        elif sig.get("watch") and cfg.get("watch_alerts", True) and not st.get("open"):
            a, b, leg = sig["watch"]
            key = f"{side}:{leg['tL']}:{leg['tH']}"
            if key in st["watch_sent"]:
                continue
            st["watch_sent"] = (st["watch_sent"] + [key])[-30:]
            push(f"BTC {side} zone in play: {fmt(min(a, b))}-{fmt(max(a, b))}",
                 f"Price {fmt(sig['price'])} is retracing the {fmt(leg['L'])} -> {fmt(leg['H'])} leg into the 0.618-0.786 zone.\n"
                 f"No entry yet: waiting for a 1h rejection candle. Invalid beyond {fmt(leg['L'] if side == 'long' else leg['H'])}.",
                 ["eyes"], 3)


def event_headsup(st):
    """One push ~20h before each CPI / FOMC release."""
    now = time.time() * 1000
    sent = st.setdefault("events_sent", [])
    for name, times in EVENTS.items():
        for E in times:
            key = f"{name}:{E}"
            if 0 < E - now <= 20 * 3_600_000 and key not in sent:
                hint = ("Expect a fake move first; the bot looks for the FOMC reversal afterwards."
                        if name == "fomc" else "BTC is CPI sensitive: expect a fast wick both ways at the release.")
                push(f"{name.upper()} tomorrow {_utc(E):%a %d %b %H:%M} UTC", hint, ["calendar"], 3)
                sent.append(key)
    st["events_sent"] = sent[-40:]


def finish(st, tr, T):
    st["history"] = (st.get("history", []) + [tr])[-100:]
    st["last_closed"][tr["side"]] = T
    st["open"] = None


def run_live(cfg):
    st = load_state()
    if not st.get("welcomed") and os.environ.get("NTFY_TOPIC"):
        push("BTC Astro alerts connected",
             "You'll get BTC long/short setups with live TP/stop updates here.",
             ["satellite"], 3)
        st["welcomed"] = True
    run_s = int(os.environ.get("RUN_SECONDS", "0"))
    cycle_s = int(os.environ.get("CYCLE_SECONDS", "120"))
    end = time.time() + run_s
    while True:
        try:
            event_headsup(st)
            cycle(st, cfg)
            st["fails"] = 0
            st["heartbeat"] = int(time.time() * 1000)
        except Exception as e:
            st["fails"] = st.get("fails", 0) + 1
            print(f"cycle failed: {e!r}")
            if st["fails"] == 3:
                try:
                    push("BTC Astro: scans failing", f"3 scans in a row failed. Last error: {e!r}", ["warning"], 4)
                except Exception:
                    pass
        save_state(st)
        if time.time() + cycle_s > end:
            break
        time.sleep(cycle_s)


# ----------------------------------------------------------------------------- scan + backtest
def scan(cfg):
    data = fetch_all()
    mk = {"long": Market(data), "short": Market(data, mirror=True)}
    T = data["1h"][-1]["close_t"]
    print(f"BTC {fmt(data['1h'][-1]['c'])}  last 1h close {_utc(T + 1):%Y-%m-%d %H:%M} UTC")
    for side, sig in evaluate(mk, T, cfg).items():
        leg = sig.get("leg")
        legs = f"leg {fmt(leg['L'])} -> {fmt(leg['H'])}" if leg else "no valid 7.12% leg"
        status = "ALERT" if sig.get("alert") else "watch zone" if sig.get("watch") else "-"
        print(f"{side:5} {status:10} score={sig.get('score', 0)} {legs}  " + "; ".join(sig.get("why", [])))
    f = flow_context()
    print(f"flow: premium={f['premium']} funding8h={f['funding']} fng={f['fng']}")


def backtest(cfg, days, quiet=False):
    cache = os.path.join(HERE, "state", f"bt_{days}.json")
    data = json.load(open(cache)) if os.path.exists(cache) and time.time() - os.path.getmtime(cache) < 3600 else None
    if not data or "hash" not in data:
        data = fetch_all(days)
        os.makedirs(os.path.dirname(cache), exist_ok=True)
        json.dump(data, open(cache, "w"))
    mk = {"long": Market(data), "short": Market(data, mirror=True)}
    start = data["1h"][-1]["close_t"] - days * DAY
    tr, trades, last_closed = None, [], {}
    for c in data["1h"]:
        if c["close_t"] < start:
            continue
        T = c["close_t"]
        if tr:
            step_trade(tr, c, cfg)
            if tr["status"] == "closed":
                trades.append(tr)
                last_closed[tr["side"]] = T
                tr = None
        for side, sig in evaluate(mk, T, cfg).items():
            if not sig.get("alert") or (tr and tr["side"] == side) or (tr and not cfg.get("allow_flip", False)):
                continue
            if side not in cfg.get("sides", ["long", "short"]) or sig["kind"] not in cfg.get("kinds", ["fib", "sweep"]):
                continue
            if T - last_closed.get(side, 0) < cfg["cooldown_hours"] * 3_600_000:
                continue
            if tr:
                close_trade(tr, sig["price"])
                trades.append(tr)
                last_closed[tr["side"]] = T
            tr = open_trade(side, sig, c["t"])
    if tr:
        close_trade(tr, data["1h"][-1]["c"])
        tr["status"] = "open at end"
        trades.append(tr)
    if quiet:
        return trades

    print(f"{'opened (UTC)':17} {'side':5} {'kind':5} {'sc':>2} {'entry':>8} {'stop':>8} {'TPs hit':8} {'R':>6}")
    for t in trades:
        print(f"{_utc(t['opened_t']):%Y-%m-%d %H:%M}  {t['side']:5} {t['kind']:5} {t['score']:>2} {fmt(t['entry']):>8} "
              f"{fmt(t['orig_stop']):>8} {','.join(str(i + 1) for i in t['hit']) or '-':8} {t['realized']:+6.2f}")
    if trades:
        wins = sum(t["realized"] > 0 for t in trades)
        total = sum(t["realized"] for t in trades)
        print(f"\n{len(trades)} trades in {days}d | win rate {wins / len(trades) * 100:.0f}% | total {total:+.1f}R | "
              f"avg {total / len(trades):+.2f}R/trade")
        for side in ("long", "short", "fib", "silver", "sweep", "range", "retest"):
            ts = [t for t in trades if side in (t["side"], t["kind"])]
            if ts:
                print(f"  {side}: {len(ts)} trades, {sum(t['realized'] > 0 for t in ts)} wins, {sum(t['realized'] for t in ts):+.1f}R")
    else:
        print("no trades")
    return trades


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--scan", action="store_true")
    ap.add_argument("--backtest", type=int, metavar="DAYS")
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", help="override a config value")
    a = ap.parse_args()
    for kv in a.set:
        k, v = kv.split("=", 1)
        CFG[k] = json.loads(v)
    if a.test:
        print("sent" if push("BTC Astro test", "Push works.", ["bell"], 3) else "NTFY_TOPIC not set")
    elif a.scan:
        scan(CFG)
    elif a.backtest:
        backtest(CFG, a.backtest)
    else:
        run_live(CFG)


if __name__ == "__main__":
    main()
