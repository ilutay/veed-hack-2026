#!/usr/bin/env python3
"""
portfolio_metrics.py - 6-month fund-manager quant sheet for a stock portfolio.

Pulls daily OHLCV from a keyless public API and writes ONE CSV with the
quantitative columns a PM / risk desk actually looks at, per holding plus a
weighted PORTFOLIO row and the BENCHMARK row.

Data sources (no API key, no login):
  stooq  https://stooq.com/q/d/l/?s=<ticker>.us&i=d   (default, CSV)
  yahoo  https://query1.finance.yahoo.com/v8/finance/chart/<ticker>  (fallback, JSON)

Usage
  python3 scripts/portfolio_metrics.py                       # default sample portfolio
  python3 scripts/portfolio_metrics.py -t AAPL:0.3 MSFT:0.3 NVDA:0.2 JPM:0.2
  python3 scripts/portfolio_metrics.py --months 6 --benchmark SPY --rf 0.04 -o out.csv
  python3 scripts/portfolio_metrics.py --daily-out daily.csv  # also dump the daily panel

Nothing here needs a credential, so it is run directly, not via with-env.sh.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import math
import sys
import urllib.request
from datetime import date, timedelta

import numpy as np
import pandas as pd

TRADING_DAYS = 252
UA = "Mozilla/5.0 (portfolio_metrics.py; research use)"

DEFAULT_PORTFOLIO = {  # weights sum to 1.0
    "AAPL": 0.15, "MSFT": 0.15, "NVDA": 0.15, "AMZN": 0.10, "GOOGL": 0.10,
    "JPM": 0.10, "XOM": 0.10, "UNH": 0.05, "PG": 0.05, "COST": 0.05,
}

# --------------------------------------------------------------------------- fetch

def _get(url: str, timeout: int = 30) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def fetch_stooq(ticker: str, start: date, end: date) -> pd.DataFrame:
    url = (f"https://stooq.com/q/d/l/?s={ticker.lower()}.us"
           f"&d1={start:%Y%m%d}&d2={end:%Y%m%d}&i=d")
    raw = _get(url).decode("utf-8", "replace")
    if not raw.startswith("Date,"):
        raise ValueError(f"stooq returned no data for {ticker}: {raw[:80]!r}")
    df = pd.read_csv(io.StringIO(raw), parse_dates=["Date"])
    df = df.rename(columns=str.lower).set_index("date").sort_index()
    return df[["open", "high", "low", "close", "volume"]]


def fetch_yahoo(ticker: str, start: date, end: date) -> pd.DataFrame:
    p1 = int(pd.Timestamp(start).timestamp())
    p2 = int((pd.Timestamp(end) + pd.Timedelta(days=1)).timestamp())
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
           f"?period1={p1}&period2={p2}&interval=1d&events=div")
    js = json.loads(_get(url))
    res = js["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    adj = res["indicators"].get("adjclose", [{}])[0].get("adjclose")
    df = pd.DataFrame({
        "open": q["open"], "high": q["high"], "low": q["low"],
        "close": adj or q["close"], "volume": q["volume"],
    }, index=pd.to_datetime(res["timestamp"], unit="s").normalize())
    return df.dropna(subset=["close"]).sort_index()


def fetch(ticker: str, start: date, end: date, source: str) -> pd.DataFrame:
    order = {"stooq": [fetch_stooq, fetch_yahoo], "yahoo": [fetch_yahoo, fetch_stooq]}[source]
    errors = []
    for fn in order:
        try:
            df = fn(ticker, start, end)
            if len(df) >= 20:
                return df
            errors.append(f"{fn.__name__}: only {len(df)} rows")
        except Exception as e:  # noqa: BLE001 - we report and try the next source
            errors.append(f"{fn.__name__}: {e}")
    raise RuntimeError(f"{ticker}: all sources failed -> " + " | ".join(errors))


def synthetic_fixture(tickers: list[str], start: date, end: date, seed: int = 7) -> dict[str, pd.DataFrame]:
    """Deterministic fake prices for OFFLINE SELF-TESTS ONLY. Never for real output."""
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range(start, end)
    mkt = rng.normal(0.0004, 0.010, len(idx))
    out = {}
    for i, t in enumerate(tickers):
        beta = 0.6 + 0.2 * i
        r = beta * mkt + rng.normal(0.0002, 0.012, len(idx))
        close = 100 * np.exp(np.cumsum(r))
        out[t] = pd.DataFrame({
            "open": close * (1 + rng.normal(0, 0.003, len(idx))),
            "high": close * (1 + abs(rng.normal(0, 0.008, len(idx)))),
            "low": close * (1 - abs(rng.normal(0, 0.008, len(idx)))),
            "close": close,
            "volume": rng.integers(1_000_000, 50_000_000, len(idx)),
        }, index=idx)
    return out

# --------------------------------------------------------------------------- metrics

def max_drawdown(px: pd.Series) -> tuple[float, int]:
    peak = px.cummax()
    dd = px / peak - 1
    trough = dd.idxmin()
    recovered = px.loc[trough:]
    rec_days = int((recovered >= peak.loc[trough]).to_numpy().argmax()) if (recovered >= peak.loc[trough]).any() else -1
    return float(dd.min()), rec_days


def metrics(name: str, px: pd.Series, bench: pd.Series | None, rf: float,
            weight: float | None, volume: pd.Series | None) -> dict:
    r = px.pct_change().dropna()
    n = len(r)
    years = n / TRADING_DAYS
    total = px.iloc[-1] / px.iloc[0] - 1
    ann_ret = (1 + total) ** (1 / years) - 1 if years > 0 else float("nan")
    ann_vol = r.std(ddof=1) * math.sqrt(TRADING_DAYS)
    downside = r[r < 0].std(ddof=1) * math.sqrt(TRADING_DAYS)
    sharpe = (ann_ret - rf) / ann_vol if ann_vol else float("nan")
    sortino = (ann_ret - rf) / downside if downside else float("nan")
    mdd, rec = max_drawdown(px)
    calmar = ann_ret / abs(mdd) if mdd else float("nan")
    var95 = float(np.percentile(r, 5))
    cvar95 = float(r[r <= var95].mean())
    row = {
        "name": name,
        "weight": weight,
        "start_date": px.index[0].date().isoformat(),
        "end_date": px.index[-1].date().isoformat(),
        "trading_days": n + 1,
        "start_price": round(float(px.iloc[0]), 4),
        "end_price": round(float(px.iloc[-1]), 4),
        "total_return": total,
        "annualized_return": ann_ret,
        "annualized_volatility": ann_vol,
        "sharpe_ratio": sharpe,
        "sortino_ratio": sortino,
        "max_drawdown": mdd,
        "max_drawdown_recovery_days": rec,
        "calmar_ratio": calmar,
        "daily_var_95": var95,
        "daily_cvar_95": cvar95,
        "best_day": float(r.max()),
        "worst_day": float(r.min()),
        "pct_positive_days": float((r > 0).mean()),
        "skew": float(r.skew()),
        "kurtosis": float(r.kurt()),
        "avg_daily_volume": float(volume.mean()) if volume is not None else None,
    }
    if bench is not None and name != "BENCHMARK":
        br = bench.pct_change().dropna()
        a, b = r.align(br, join="inner")
        cov = np.cov(a, b, ddof=1)
        beta = cov[0, 1] / cov[1, 1] if cov[1, 1] else float("nan")
        b_total = bench.iloc[-1] / bench.iloc[0] - 1
        b_ann = (1 + b_total) ** (1 / years) - 1
        active = a - b
        te = active.std(ddof=1) * math.sqrt(TRADING_DAYS)
        row.update({
            "beta": beta,
            "correlation": float(a.corr(b)),
            "alpha_annualized": ann_ret - (rf + beta * (b_ann - rf)),   # CAPM / Jensen
            "excess_return_vs_benchmark": total - b_total,
            "tracking_error": te,
            "information_ratio": (ann_ret - b_ann) / te if te else float("nan"),
            "up_capture": _capture(a, b, up=True),
            "down_capture": _capture(a, b, up=False),
        })
    return row


def _capture(a: pd.Series, b: pd.Series, up: bool) -> float:
    mask = b > 0 if up else b < 0
    if mask.sum() == 0 or b[mask].mean() == 0:
        return float("nan")
    return float(a[mask].mean() / b[mask].mean())

# --------------------------------------------------------------------------- main

def parse_portfolio(items: list[str]) -> dict[str, float]:
    pf = {}
    for it in items:
        t, _, w = it.partition(":")
        pf[t.upper()] = float(w) if w else None
    if any(w is None for w in pf.values()):
        pf = {t: 1 / len(pf) for t in pf}           # equal-weight when no weights given
    s = sum(pf.values())
    return {t: w / s for t, w in pf.items()}         # normalise to 1.0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-t", "--tickers", nargs="+", metavar="TICKER[:WEIGHT]",
                    help="holdings; omit weights for equal-weight (default: sample 10-stock book)")
    ap.add_argument("--months", type=int, default=6)
    ap.add_argument("--benchmark", default="SPY")
    ap.add_argument("--rf", type=float, default=0.04, help="annual risk-free rate, e.g. 0.04")
    ap.add_argument("--source", choices=["stooq", "yahoo"], default="stooq")
    ap.add_argument("-o", "--out", default="artifacts/portfolio_metrics_6mo.csv")
    ap.add_argument("--daily-out", help="optional long CSV of date,ticker,close,volume,daily_return")
    ap.add_argument("--fixture", action="store_true",
                    help="OFFLINE SELF-TEST: synthetic prices, output is NOT real market data")
    args = ap.parse_args()

    pf = parse_portfolio(args.tickers) if args.tickers else dict(DEFAULT_PORTFOLIO)
    end = date.today()
    start = end - timedelta(days=round(args.months * 30.44))
    tickers = list(pf) + [args.benchmark.upper()]

    if args.fixture:
        print("!! FIXTURE MODE: synthetic data, not from any API", file=sys.stderr)
        frames = synthetic_fixture(tickers, start, end)
    else:
        frames = {}
        for t in tickers:
            print(f"fetching {t} {start}..{end} via {args.source}", file=sys.stderr)
            frames[t] = fetch(t, start, end, args.source)

    closes = pd.DataFrame({t: f["close"] for t, f in frames.items()}).dropna()
    volumes = pd.DataFrame({t: f["volume"] for t, f in frames.items()}).reindex(closes.index)
    bench_px = closes[args.benchmark.upper()]

    rows = []
    for t, w in pf.items():
        rows.append(metrics(t, closes[t], bench_px, args.rf, w, volumes[t]))
    # weighted, daily-rebalanced portfolio (standard for a quick PM snapshot)
    rets = closes[list(pf)].pct_change().dropna()
    port_r = (rets * pd.Series(pf)).sum(axis=1)
    port_px = pd.concat([pd.Series([1.0], index=[closes.index[0]]), (1 + port_r).cumprod()])
    rows.append(metrics("PORTFOLIO", port_px, bench_px, args.rf, 1.0, None))
    rows.append(metrics("BENCHMARK", bench_px, None, args.rf, None, volumes[args.benchmark.upper()]))
    rows[-1]["name"] = f"BENCHMARK ({args.benchmark.upper()})"

    cols = list(rows[0].keys())
    for r in rows:
        for c in r:
            if c not in cols:
                cols.append(c)
    df = pd.DataFrame(rows)[cols]
    # fund-manager readability: ratios to 4dp, percentages stay as fractions (0.1234 = 12.34%)
    df = df.round(6)

    import os
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    df.to_csv(args.out, index=False, quoting=csv.QUOTE_MINIMAL)
    print(f"wrote {args.out} ({len(df)} rows, {len(cols)} cols)", file=sys.stderr)

    if args.daily_out:
        long = (closes.stack().rename("close").to_frame()
                .join(volumes.stack().rename("volume"))
                .reset_index().rename(columns={"level_0": "date", "level_1": "ticker"}))
        long["daily_return"] = long.groupby("ticker")["close"].pct_change()
        long.to_csv(args.daily_out, index=False)
        print(f"wrote {args.daily_out} ({len(long)} rows)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
