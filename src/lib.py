"""RS momentum and position-sizing math, computed from real price history (not LLM-guessed)."""

import json
import math
import pathlib

import yfinance as yf

from twse_institutional import fetch_institutional_flow_range

BASE_DIR = pathlib.Path(__file__).resolve().parent.parent
SYMBOL_NAMES_PATH = BASE_DIR / "config" / "symbol_names.json"

_symbol_names = json.loads(SYMBOL_NAMES_PATH.read_text(encoding="utf-8"))

INSTITUTIONAL_WINDOW_DAYS = 5  # a calendar trading week's worth of sessions

# How many consecutive trailing NaN-Close rows we'll silently trim before treating it
# as a real data-feed gap instead of "today's close hasn't settled yet". A generous
# margin for a long weekend/holiday (at most 1-2 rows in practice) -- not a knob to
# raise casually. Found the hard way (2026-11): yfinance/Yahoo went on returning NaN
# Close for TWSE tickers for *weeks*, and an unbounded version of this loop kept
# trimming all the way back to the last genuinely valid row (2026-10-23) and silently
# reported that five-week-old data as current, because enough rows were still left to
# pass the length check below. Never again: past this bound, fail loudly instead.
MAX_UNSETTLED_TRIM = 3


def symbol_name(symbol: str) -> str:
    return _symbol_names.get(symbol, symbol)


def fetch_price_window(symbol: str, lookback_days: int):
    history = yf.Ticker(symbol).history(period=f"{lookback_days + 15}d")
    # Yahoo's feed settles the official EOD close for TW-listed ETFs (0050,
    # 00935, ...) later than for individual stocks — the most recent
    # session can already appear as a row with Open filled in but Close
    # still NaN. Drop any such not-yet-settled trailing rows and fall back
    # to the last settled day, instead of discarding the whole symbol.
    trimmed = 0
    while not history.empty and not math.isfinite(history["Close"].iloc[-1]):
        history = history.iloc[:-1]
        trimmed += 1
        if trimmed > MAX_UNSETTLED_TRIM:
            raise RuntimeError(
                f"price feed for {symbol} has more than {MAX_UNSETTLED_TRIM} consecutive "
                "unsettled/NaN trailing Close rows -- this looks like a real data-feed "
                "gap (e.g. yfinance/Yahoo not returning recent TWSE data), not just "
                "today's close not having settled yet. Refusing to silently fall back "
                "to older data; see the version history note above this constant."
            )
    window = history.tail(lookback_days + 1)
    if len(window) < lookback_days + 1:
        raise RuntimeError(
            f"not enough price history for {symbol}: need {lookback_days + 1} rows, got {len(window)}"
        )
    return window


def summarize_rs_return(symbol: str, window) -> dict:
    """RS 區間累積報酬率 = (最新收盤價 - 回看起始收盤價) / 回看起始收盤價 * 100."""
    baseline_close = float(window["Close"].iloc[0])
    latest_close = float(window["Close"].iloc[-1])
    # yfinance can return NaN for a single row (data-provider gap) without
    # raising anything — NaN silently survives the arithmetic below and, once
    # JSON-serialized as a bare `NaN` token, reads to the model like a missing
    # value, which it then renders as literal "NA" in the report. Treat it as
    # the same failure as not enough price history, not a value to pass on.
    if not (math.isfinite(baseline_close) and math.isfinite(latest_close)):
        raise RuntimeError(
            f"non-finite price data for {symbol} (baseline={baseline_close}, latest={latest_close})"
        )
    rs_pct = (latest_close - baseline_close) / baseline_close * 100

    return {
        # LINE auto-linkifies "NNNN.TW" as if it were a domain name (.TW is a
        # real ccTLD), turning stock codes into broken clickable links in the
        # message. Strip the yfinance suffix for display; the lookup above
        # still uses the full symbol so config/symbol_names.json keys match.
        "symbol": symbol.removesuffix(".TW").removesuffix(".TWO"),
        "name": symbol_name(symbol),
        "date_start": window.index[0].strftime("%Y-%m-%d"),
        "date_end": window.index[-1].strftime("%Y-%m-%d"),
        "baseline_close": round(baseline_close, 2),
        "latest_close": round(latest_close, 2),
        "rs_return_pct": round(rs_pct, 2),
    }


def rs_return(symbol: str, lookback_days: int) -> dict:
    window = fetch_price_window(symbol, lookback_days)
    return summarize_rs_return(symbol, window)


def compute_position(
    entry_price: float,
    capital_twd: float,
    risk_pct: float,
    stop_loss_pct: float,
    target_pct: float,
) -> dict:
    stop_loss_price = round(entry_price * (1 - stop_loss_pct / 100), 2)
    per_share_risk = round(entry_price - stop_loss_price, 2)
    risk_twd = round(capital_twd * risk_pct / 100, 2)
    max_shares = math.floor(risk_twd / per_share_risk) if per_share_risk > 0 else 0
    target_price = round(entry_price * (1 + target_pct / 100), 2)

    return {
        "capital_twd": capital_twd,
        "risk_pct": risk_pct,
        "risk_twd": risk_twd,
        "stop_loss_pct": stop_loss_pct,
        "stop_loss_price": stop_loss_price,
        "per_share_risk": per_share_risk,
        "max_shares": max_shares,
        "position_cost_twd": round(max_shares * entry_price, 2),
        "target_pct": target_pct,
        "target_price": target_price,
    }


def build_committee_data(
    main: str,
    compare: list[str],
    rs_lookback_days: int,
    rs_pass_threshold: int,
    capital_twd: float,
    risk_pct: float,
    stop_loss_pct: float,
    target_pct: float,
) -> dict:
    main_window = fetch_price_window(main, rs_lookback_days)
    main_data = summarize_rs_return(main, main_window)
    # Institutional flow only makes sense for MAIN (the committee's actual
    # subject), not the COMPARE basket — real TWSE data, never model-guessed.
    # TWSE only publishes one trading day at a time, never an aggregate, so
    # sum the most recent calendar trading week (independent of how long
    # rs_lookback_days is) rather than a single day, which would be an
    # unrepresentative one-day snapshot for a "recent flow" read.
    recent_dates = [d.strftime("%Y-%m-%d") for d in main_window.index[-INSTITUTIONAL_WINDOW_DAYS:]]
    main_data["institutional"] = fetch_institutional_flow_range(main_data["symbol"], recent_dates)

    compare_data = []
    for symbol in compare:
        try:
            compare_data.append(rs_return(symbol, rs_lookback_days))
        except RuntimeError as exc:
            print(f"warning: skipping COMPARE symbol {symbol}: {exc}")

    rs_pass_count = sum(1 for c in compare_data if main_data["rs_return_pct"] > c["rs_return_pct"])

    position = compute_position(
        entry_price=main_data["latest_close"],
        capital_twd=capital_twd,
        risk_pct=risk_pct,
        stop_loss_pct=stop_loss_pct,
        target_pct=target_pct,
    )

    return {
        "main": main_data,
        "compare": compare_data,
        "rs_lookback_days": rs_lookback_days,
        "rs_pass_threshold": rs_pass_threshold,
        "rs_pass_count": rs_pass_count,
        "rs_passed": rs_pass_count >= rs_pass_threshold,
        "risk": position,
    }
