#!/usr/bin/env python3
"""Fetch GLD / QQQ option chains and write dealer-gamma levels to options/<SYM>.json.

Run by .github/workflows/options.yml a little before each scheduled analysis, so the analysis
task can read options/GLD.json and options/QQQ.json from the repo instead of the CBOE page
(which answers 403 to automated clients).

Source: Yahoo Finance via yfinance (no account; OI + IV, gamma computed here with Black-Scholes).
If TRADIER_TOKEN is set, Tradier is used instead (vendor gamma).

Env:
  TRADIER_TOKEN  optional, Tradier API access token (GitHub secret)
  TRADIER_BASE   optional, default https://sandbox.tradier.com/v1 (free developer sandbox, 15-min delayed);
                 set to https://api.tradier.com/v1 for a brokerage-account token
  SYMBOLS        optional, default "GLD,QQQ,USO" (USO = WTI ETF, used for Brent levels)
  MAX_DAYS       optional, expirations within this many days are used (default 45)

Conventions (same as the common "GEX" convention):
  dealers are assumed long calls / short puts, so call gamma counts +, put gamma counts −.
  GEX per strike = gamma × OI × 100 × spot² × 0.01  → dollars of delta change per 1% move.
  Reported in millions ($M per 1%).
Only the standard library is used, so the workflow needs no pip install.
"""
import json, math, os, sys, time, urllib.parse, urllib.request
from datetime import datetime, timezone, timedelta

BASE = (os.environ.get("TRADIER_BASE") or "https://sandbox.tradier.com/v1").rstrip("/")
TOKEN = os.environ.get("TRADIER_TOKEN", "")
SYMBOLS = [s.strip().upper() for s in os.environ.get("SYMBOLS", "GLD,QQQ,USO").split(",") if s.strip()]
MAX_DAYS = int(os.environ.get("MAX_DAYS", "45"))
OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "options")
ET = timezone(timedelta(hours=-5))  # close enough for time-to-expiry; DST error is < 1h


def api(path, **params):
    url = f"{BASE}{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {TOKEN}", "Accept": "application/json"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503) and attempt < 2:
                time.sleep(3 * (attempt + 1)); continue
            raise RuntimeError(f"Tradier {path} → HTTP {e.code}: {e.read()[:200]!r}") from None


def as_list(x):
    return [] if x is None else x if isinstance(x, list) else [x]


def bs_gamma(S, K, T, iv):
    if S <= 0 or K <= 0 or T <= 0 or not iv or iv <= 0:
        return 0.0
    d1 = (math.log(S / K) + 0.5 * iv * iv * T) / (iv * math.sqrt(T))
    return math.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi) / (S * iv * math.sqrt(T))


def years_to(exp, now):
    close = datetime.strptime(exp, "%Y-%m-%d").replace(hour=16, tzinfo=ET)
    return max((close - now).total_seconds(), 3600) / (365.25 * 86400)


def in_window(e, now):
    return 0 <= (datetime.strptime(e, "%Y-%m-%d").date() - now.date()).days <= MAX_DAYS


def fetch_tradier(sym, now):
    q = as_list(api("/markets/quotes", symbols=sym).get("quotes", {}).get("quote"))[0]
    spot = float(q.get("last") or q.get("close") or q.get("prevclose"))
    exps = as_list((api("/markets/options/expirations", symbol=sym, includeAllRoots="true").get("expirations") or {}).get("date"))
    exps = [e for e in exps if in_window(e, now)]
    rows = []  # (exp, strike, type, oi, gamma, iv)
    for e in exps:
        ch = (api("/markets/options/chains", symbol=sym, expiration=e, greeks="true").get("options") or {}).get("option")
        for o in as_list(ch):
            g = o.get("greeks") or {}
            iv = g.get("mid_iv") or g.get("smv_vol") or 0
            rows.append((e, float(o["strike"]), o["option_type"], int(o.get("open_interest") or 0), float(g.get("gamma") or 0), float(iv or 0)))
    return spot, exps, rows, "Tradier" + (" sandbox (15분 지연)" if "sandbox" in BASE else "")


def fetch_yahoo(sym, now):
    import yfinance as yf  # installed by the workflow
    t = yf.Ticker(sym)
    spot = float(t.fast_info["last_price"])
    exps = [e for e in t.options if in_window(e, now)]
    rows = []
    for e in exps:
        ch = t.option_chain(e)
        for typ, df in (("call", ch.calls), ("put", ch.puts)):
            for k, oi, iv in zip(df["strike"], df["openInterest"].fillna(0), df["impliedVolatility"].fillna(0)):
                # Yahoo IV is unreliable on dead strikes; drop gamma there rather than invent it
                iv = float(iv) if 0.03 <= float(iv) <= 3 else 0.0
                rows.append((e, float(k), typ, int(oi), 0.0, iv))
        time.sleep(0.3)
    return spot, exps, rows, "Yahoo Finance (OI 전일 기준, 감마는 IV로 계산)"


def analyse(sym):
    now = datetime.now(timezone.utc)
    spot, exps, rows, source = (fetch_tradier if TOKEN else fetch_yahoo)(sym, now)
    if not rows:
        raise RuntimeError(f"{sym}: no option rows returned")

    # GEX by strike at the current spot (vendor gamma where present, Black-Scholes otherwise)
    by_k = {}
    for e, k, t, oi, gm, iv in rows:
        if not gm:
            gm = bs_gamma(spot, k, years_to(e, now), iv)
        gex = gm * oi * 100 * spot * spot * 0.01 * (1 if t == "call" else -1)
        d = by_k.setdefault(k, {"strike": k, "gex": 0.0, "callOI": 0, "putOI": 0})
        d["gex"] += gex
        d["callOI" if t == "call" else "putOI"] += oi
    strikes = sorted(by_k.values(), key=lambda d: d["strike"])
    net = sum(d["gex"] for d in strikes)

    # gamma flip: re-price every option's gamma at hypothetical spots, find the zero crossing nearest spot
    def total_at(S):
        tot = 0.0
        for e, k, t, oi, gm, iv in rows:
            tot += bs_gamma(S, k, years_to(e, now), iv) * oi * 100 * S * S * 0.01 * (1 if t == "call" else -1)
        return tot
    grid = [spot * (1 + i / 400) for i in range(-60, 61)]  # ±15% in 0.25% steps
    vals = [total_at(S) for S in grid]
    flips = []
    for (s1, v1), (s2, v2) in zip(zip(grid, vals), zip(grid[1:], vals[1:])):
        if v1 == 0 or (v1 < 0) != (v2 < 0):
            flips.append(s1 + (s2 - s1) * (-v1 / (v2 - v1) if v2 != v1 else 0))
    flip = min(flips, key=lambda f: abs(f - spot)) if flips else None

    near = [d for d in strikes if abs(d["strike"] / spot - 1) <= 0.10]
    nodes = sorted(near, key=lambda d: -abs(d["gex"]))[:8]
    above = [d for d in near if d["strike"] >= spot]
    below = [d for d in near if d["strike"] <= spot]
    call_wall = max(above, key=lambda d: d["gex"], default=None)
    put_wall = min(below, key=lambda d: d["gex"], default=None)

    # max pain for the nearest 3 expirations plus the biggest-OI one (usually the monthly)
    oi_by_exp = {}
    for e, _, _, oi, _, _ in rows:
        oi_by_exp[e] = oi_by_exp.get(e, 0) + oi
    mp_exps = exps[:3] + [e for e in sorted(oi_by_exp, key=lambda e: -oi_by_exp[e])[:1] if e not in exps[:3]]
    max_pain = []
    for e in mp_exps:
        ex = [(k, t, oi) for ee, k, t, oi, _, _ in rows if ee == e]
        ks = sorted({k for k, _, _ in ex})
        if not ks:
            continue
        pain = lambda P: sum(oi * (max(0, P - k) if t == "call" else max(0, k - P)) for k, t, oi in ex)
        best = min(ks, key=pain)
        max_pain.append({"expiration": e, "strike": best, "oi": sum(oi for _, _, oi in ex)})

    band = [d for d in strikes if abs(d["strike"] / spot - 1) <= 0.15]
    c_oi, p_oi = sum(d["callOI"] for d in band), sum(d["putOI"] for d in band)

    M = lambda v: round(v / 1e6, 2)
    return {
        "symbol": sym,
        "source": source,
        "fetchedAt": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "spot": round(spot, 2),
        "expirations": exps,
        "unit": "GEX = $M per 1% move; dealers long calls / short puts (call +, put −)",
        "netGammaM": M(net),
        "regime": "positive" if net > 0 else "negative",
        "flip": round(flip, 2) if flip else None,
        "callWall": call_wall and {"strike": call_wall["strike"], "gexM": M(call_wall["gex"]), "callOI": call_wall["callOI"]},
        "putWall": put_wall and {"strike": put_wall["strike"], "gexM": M(put_wall["gex"]), "putOI": put_wall["putOI"]},
        "nodes": [{"strike": d["strike"], "gexM": M(d["gex"]), "callOI": d["callOI"], "putOI": d["putOI"]} for d in nodes],
        "maxPain": max_pain,
        "pcRatio15": round(p_oi / c_oi, 2) if c_oi else None,
        "byStrike": [{"strike": d["strike"], "gexM": M(d["gex"]), "callOI": d["callOI"], "putOI": d["putOI"]} for d in near],
    }


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    failed = []
    for sym in SYMBOLS:
        try:
            doc = analyse(sym)
        except Exception as e:  # keep the last good file; record the failure next to it
            failed.append(sym); print(f"{sym}: {e}", file=sys.stderr)
            path = os.path.join(OUT_DIR, f"{sym}.json")
            prev = json.load(open(path, encoding="utf-8")) if os.path.exists(path) else {"symbol": sym}
            prev["lastError"] = {"at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "message": str(e)[:300]}
            doc = prev
        with open(os.path.join(OUT_DIR, f"{sym}.json"), "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=1)
        print(f"{sym}: spot {doc.get('spot')} net {doc.get('netGammaM')}M flip {doc.get('flip')}")
    if failed and len(failed) == len(SYMBOLS):
        sys.exit(1)


if __name__ == "__main__":
    main()
