#!/usr/bin/env python3
"""Live paper-trading bot for a five-session US equities race.

Design summary
--------------
The score that matters is an annualised MPPM with gamma = 10 computed over
five daily equity splits.  That utility function punishes variance and
drawdowns far more than it rewards raw profit, so this bot is deliberately
boring:

* long only, liquid large-cap names and index ETFs, at most six at a time;
* gross exposure capped at 25% of equity in a strong tape and scaled down
  towards 8-12% when the regime is mixed or weak;
* positions are built in slices -- each cycle moves at most halfway to its
  target -- which also spreads fills across the week;
* hard drawdown brakes flatten the book long before a bad week can turn
  into a deeply negative MPPM.

Only the Python standard library is used.  Market data for signals comes
from Yahoo's public chart endpoint (no key needed); orders go to the
predicted.gg paper API.  Nothing here ever trades crypto: every order is
checked against the stock instruments list returned by the API first.
"""

import argparse
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, time as dtime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - zoneinfo is stdlib since 3.9
    ZoneInfo = None

API_BASE = "https://api.predicted.gg"
YAHOO_BASE = "https://query1.finance.yahoo.com/v8/finance/chart/"

UNIVERSE = [
    "SPY", "QQQ", "AAPL", "MSFT", "NVDA", "AMZN", "META", "GOOGL",
    "AVGO", "JPM", "COST", "LLY", "MA", "UNH", "HD", "WMT",
    "XOM", "NFLX", "AMD", "CRM",
]

MAX_NAMES = 6
MAX_GROSS_STRONG = 0.25
MAX_GROSS_MIXED = 0.16
MAX_GROSS_WEAK = 0.10
MAX_PER_NAME = 0.06
DEADBAND_FRAC = 0.0035          # ignore drifts smaller than 0.35% of equity
DEADBAND_LATE_FRAC = 0.0010     # relaxed near the end for the fill gate
STEP_FRAC = 0.5                 # move at most halfway to target per cycle
MIN_ORDER_USD = 25.0
STOP_LOSS_FRAC = 0.06           # per-name stop versus average cost
DD_HALVE = 0.012                # drawdown from peak: halve all targets
DD_FLATTEN_DAY = 0.02           # drawdown from peak: flatten, halt today
DD_FLATTEN_FOREVER = 0.03       # drawdown from peak: flatten, halt for good

# NYSE calendar facts that matter for this race window.
NYSE_HOLIDAYS = {date(2026, 12, 25)}
NYSE_EARLY_CLOSE = {date(2026, 12, 24): dtime(13, 0)}
FINAL_DAY = date(2026, 12, 30)
FILL_GATE_DAY = date(2026, 12, 29)


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def log(message):
    line = "%s %s" % (datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                      message)
    print(line, flush=True)
    log_path = os.environ.get("BOT_LOG")
    if log_path:
        try:
            with open(log_path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:
            pass


def as_float(value, default=0.0):
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def decimal_string(value, places=2):
    """Format a number as the decimal string the order API expects."""
    text = "%.*f" % (places, value)
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text if text else "0"


def now_eastern():
    """Current time in New York; BOT_NOW_ISO overrides it for rehearsals."""
    override = os.environ.get("BOT_NOW_ISO")
    if ZoneInfo is not None:
        eastern = ZoneInfo("America/New_York")
    else:  # fixed EST fallback; the race runs in winter so this is exact
        from datetime import tzinfo

        class Eastern(tzinfo):
            def utcoffset(self, dt):
                return timedelta(hours=-5)

            def tzname(self, dt):
                return "EST"

            def dst(self, dt):
                return timedelta(0)

        eastern = Eastern()
    if override:
        parsed = datetime.fromisoformat(override.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=eastern)
        return parsed.astimezone(eastern)
    return datetime.now(eastern)


def session_close(day):
    """Closing time for a date, or None when the NYSE is shut that day."""
    if day.weekday() >= 5 or day in NYSE_HOLIDAYS:
        return None
    return NYSE_EARLY_CLOSE.get(day, dtime(16, 0))


def market_is_open(moment):
    close = session_close(moment.date())
    if close is None:
        return False
    return dtime(9, 30) <= moment.time() < close


# --------------------------------------------------------------------------
# persistent state
# --------------------------------------------------------------------------

def state_path():
    return os.environ.get("BOT_STATE") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "bot_state.json")


def load_state():
    path = state_path()
    state = {
        "counter": 0,
        "orders_sent": 0,
        "peak_equity": 0.0,
        "halt_day": None,
        "halt_permanent": False,
        "stopped": {},
        "last_topup": None,
        "last_cycle": None,
    }
    try:
        with open(path, "r", encoding="utf-8") as handle:
            saved = json.load(handle)
        if isinstance(saved, dict):
            state.update(saved)
    except (OSError, ValueError):
        pass
    return state


def save_state(state):
    path = state_path()
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(tmp_path, path)


# --------------------------------------------------------------------------
# predicted.gg API (transport is a module global so it can be swapped)
# --------------------------------------------------------------------------

class ApiError(Exception):
    pass


def _urllib_transport(method, url, headers, body_bytes):
    request = urllib.request.Request(url, data=body_bytes, method=method)
    for key, value in headers.items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise ApiError("HTTP %s on %s %s: %s" % (exc.code, method, url, detail))
    except (urllib.error.URLError, OSError) as exc:
        raise ApiError("network error on %s %s: %s" % (method, url, exc))
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        raise ApiError("non-JSON response from %s %s" % (method, url))


transport = _urllib_transport


def api_call(method, path, payload=None):
    api_key = os.environ.get("PREDICTED_API_KEY", "")
    if not api_key:
        raise ApiError("PREDICTED_API_KEY is not set")
    headers = {
        "Authorization": "Bearer " + api_key,
        "Accept": "application/json",
        "User-Agent": "makefun-stocks-week-bot/1.0",
    }
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    return transport(method, API_BASE + path, headers, body)


def unwrap_list(payload, *keys):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in keys:
            value = payload.get(key)
            if isinstance(value, list):
                return value
        nested = payload.get("data")
        if isinstance(nested, list):
            return nested
        if isinstance(nested, dict):
            return unwrap_list(nested, *keys)
    return []


def fetch_account():
    payload = api_call("GET", "/v1/account")
    account = payload
    if isinstance(payload, dict):
        for key in ("account", "data"):
            if isinstance(payload.get(key), dict):
                account = payload[key]
                break
    equity = 0.0
    for key in ("equity", "portfolio_value", "net_liquidation_value",
                "account_value", "balance"):
        equity = as_float(account.get(key))
        if equity > 0:
            break
    cash = as_float(account.get("cash"), default=equity)
    if cash == 0.0 and equity > 0:
        cash = equity
    return {"equity": equity, "cash": cash, "raw": account}


def fetch_positions():
    payload = api_call("GET", "/v1/positions")
    positions = {}
    for row in unwrap_list(payload, "positions", "items"):
        if not isinstance(row, dict):
            continue
        symbol = str(row.get("symbol") or "").upper()
        if not symbol:
            continue
        qty = as_float(row.get("qty", row.get("quantity")))
        price = as_float(row.get("current_price", row.get("market_price",
                                                           row.get("price"))))
        market_value = as_float(row.get("market_value"))
        if market_value == 0.0 and qty and price:
            market_value = qty * price
        avg_cost = as_float(row.get("avg_entry_price",
                                    row.get("avg_cost",
                                            row.get("average_cost"))))
        positions[symbol] = {
            "symbol": symbol,
            "qty": qty,
            "price": price,
            "market_value": market_value,
            "avg_cost": avg_cost,
            "asset_class": str(row.get("asset_class") or "").lower(),
        }
    return positions


def fetch_tradable_stocks():
    """All symbols the API lists as tradable stocks, following pagination."""
    tradable = set()
    cursor = None
    for _ in range(50):  # generous page cap; the loop breaks on has_more
        path = "/v1/instruments?limit=500"
        if cursor:
            path += "&cursor=" + urllib.parse.quote(str(cursor), safe="")
        payload = api_call("GET", path)
        for row in unwrap_list(payload, "items", "instruments"):
            if not isinstance(row, dict):
                continue
            symbol = str(row.get("symbol") or "").upper()
            asset_class = str(row.get("asset_class") or "").lower()
            if not symbol or (asset_class and asset_class != "stock"):
                continue
            if row.get("tradable") is False:
                continue
            status = str(row.get("status") or "").lower()
            if status and status not in ("active", "tradable", "open"):
                continue
            tradable.add(symbol)
        if not isinstance(payload, dict) or not payload.get("has_more"):
            break
        cursor = payload.get("next_cursor")
        if not cursor:
            break
    return tradable


def commit_tag():
    raw = (os.environ.get("RACE_COMMIT8") or "00000000").strip()
    cleaned = "".join(ch for ch in raw if ch.isalnum())[:8]
    return (cleaned or "00000000").ljust(8, "0")


def place_order(state, symbol, side, notional=None, qty=None):
    """Send one tagged market order.

    The counter is bumped and persisted *before* the request goes out, so a
    timeout or any other ambiguous failure can never cause a client order
    id to be reused on a later attempt.
    """
    state["counter"] = int(state.get("counter", 0)) + 1
    state["orders_sent"] = int(state.get("orders_sent", 0)) + 1
    save_state(state)
    client_order_id = "mf1.%s.%d" % (commit_tag(), state["counter"])
    payload = {
        "symbol": symbol,
        "asset_class": "stock",
        "side": side,
        "type": "market",
        "time_in_force": "day",
        "client_order_id": client_order_id,
    }
    if qty is not None:
        payload["qty"] = decimal_string(abs(qty), places=6)
    else:
        payload["notional"] = decimal_string(abs(notional), places=2)
    log("order %s %s %s id=%s" % (
        side, symbol,
        ("qty=" + payload["qty"]) if qty is not None
        else ("notional=" + payload["notional"]),
        client_order_id))
    result = api_call("POST", "/v1/orders", payload)
    status = ""
    if isinstance(result, dict):
        status = str(result.get("status") or
                     (result.get("order") or {}).get("status") or "")
    log("order accepted id=%s status=%s" % (client_order_id, status or "?"))
    return result


# --------------------------------------------------------------------------
# Yahoo price history (free, no key)
# --------------------------------------------------------------------------

def fetch_chart(symbol, range_, interval):
    url = "%s%s?range=%s&interval=%s" % (
        YAHOO_BASE, urllib.parse.quote(symbol), range_, interval)
    request = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; makefun-stocks-week/1.0)",
        "Accept": "application/json",
    })
    with urllib.request.urlopen(request, timeout=15) as response:
        payload = json.loads(response.read().decode("utf-8"))
    results = (payload.get("chart") or {}).get("result") or []
    if not results:
        raise ValueError("empty chart for %s" % symbol)
    return results[0]


def fetch_daily_closes(symbol):
    chart = fetch_chart(symbol, "3mo", "1d")
    quote = ((chart.get("indicators") or {}).get("quote") or [{}])[0]
    closes = [float(c) for c in (quote.get("close") or []) if c]
    if len(closes) < 21:
        raise ValueError("only %d closes for %s" % (len(closes), symbol))
    meta_price = as_float((chart.get("meta") or {}).get("regularMarketPrice"))
    if meta_price > 0:
        closes[-1] = meta_price
    return closes


def fetch_intraday_last(symbol):
    chart = fetch_chart(symbol, "1d", "5m")
    quote = ((chart.get("indicators") or {}).get("quote") or [{}])[0]
    closes = [float(c) for c in (quote.get("close") or []) if c]
    if not closes:
        raise ValueError("no intraday bars for %s" % symbol)
    return closes[-1]


# --------------------------------------------------------------------------
# signal scoring
# --------------------------------------------------------------------------

def _ret(closes, days):
    if len(closes) <= days or closes[-1 - days] <= 0:
        return 0.0
    return closes[-1] / closes[-1 - days] - 1.0


def _sma(closes, days):
    window = closes[-days:] if len(closes) >= days else closes
    return sum(window) / len(window)


def _realised_vol(closes, days=20):
    window = closes[-(days + 1):]
    returns = [math.log(window[i] / window[i - 1])
               for i in range(1, len(window))
               if window[i] > 0 and window[i - 1] > 0]
    if len(returns) < 5:
        return 0.20
    mean = sum(returns) / len(returns)
    variance = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
    annualised = math.sqrt(variance) * math.sqrt(252.0)
    return min(max(annualised, 0.08), 1.0)


def score_symbol(symbol, closes):
    price = closes[-1]
    sma20 = _sma(closes, 20)
    sma50 = _sma(closes, 50)
    vol = _realised_vol(closes, 20)
    ret5, ret20, ret60 = _ret(closes, 5), _ret(closes, 20), _ret(closes, 60)
    # Momentum across three horizons plus trend distance, lightly taxed for
    # volatility.  Units are roughly percent, so a score near zero means
    # "no edge worth paying variance for" under a gamma=10 utility.
    score = 100.0 * (0.22 * ret5 + 0.33 * ret20 + 0.25 * ret60
                     + 0.10 * (price / sma20 - 1.0)
                     + 0.10 * (price / sma50 - 1.0)) - 1.5 * vol
    return {
        "symbol": symbol,
        "price": price,
        "score": score,
        "vol": vol,
        "ret5": ret5,
        "ret20": ret20,
        "ret60": ret60,
        "above_sma50": price > sma50,
        "above_sma20": price > sma20,
    }


def collect_scores(symbols):
    scores = {}
    for symbol in symbols:
        try:
            closes = fetch_daily_closes(symbol)
        except Exception as exc:  # one bad symbol must not kill the cycle
            log("skip %s: price fetch failed (%s)" % (symbol, exc))
            continue
        scores[symbol] = score_symbol(symbol, closes)
    return scores


def regime_and_gross(scores):
    spy = scores.get("SPY")
    if scores:
        breadth = sum(1 for s in scores.values()
                      if s["above_sma50"] and s["score"] > 0) / len(scores)
    else:
        breadth = 0.0
    spy_strong = bool(spy and spy["above_sma50"] and spy["score"] > 0)
    if spy_strong and breadth >= 0.55:
        return "strong", MAX_GROSS_STRONG, breadth
    if spy_strong or breadth >= 0.45:
        return "mixed", MAX_GROSS_MIXED, breadth
    return "weak", MAX_GROSS_WEAK, breadth


def build_targets(scores, equity, gross_frac, excluded):
    """Dollar targets for the best names, inverse-vol weighted and capped."""
    regime_positive = gross_frac >= MAX_GROSS_MIXED
    candidates = [
        s for s in scores.values()
        if s["score"] > 0
        and s["symbol"] not in excluded
        and (s["above_sma50"] or regime_positive)
    ]
    candidates.sort(key=lambda s: s["score"], reverse=True)
    picked = candidates[:MAX_NAMES]
    if not picked or equity <= 0:
        return {}, picked
    # A rehearsal run showed the strongest names can also be the wildest
    # ones, with realised vol near 0.60 annualised.  Inverse-vol weights
    # alone still leave the whole book swinging harder than a gamma=10
    # score can afford, so when the average pick is that jumpy the entire
    # gross budget shrinks in proportion, down to a floor of 60% of the
    # regime budget.  Calm picks keep the full budget.
    average_vol = sum(s["vol"] for s in picked) / len(picked)
    if average_vol > 0.35:
        gross_frac *= max(0.60, 0.35 / average_vol)
    budget = equity * gross_frac
    cap = equity * MAX_PER_NAME
    weights = {s["symbol"]: 1.0 / s["vol"] for s in picked}
    targets = {}
    remaining = budget
    active = dict(weights)
    # Water-filling: hand out the budget by inverse vol, pinning any name
    # that would exceed the per-name cap and redistributing the rest.
    while active and remaining > 0:
        total_weight = sum(active.values())
        capped = []
        for symbol, weight in list(active.items()):
            share = remaining * weight / total_weight
            if targets.get(symbol, 0.0) + share >= cap:
                add = cap - targets.get(symbol, 0.0)
                targets[symbol] = cap
                remaining -= add
                capped.append(symbol)
        if not capped:
            for symbol, weight in active.items():
                targets[symbol] = targets.get(symbol, 0.0) + \
                    remaining * weight / total_weight
            remaining = 0.0
            break
        for symbol in capped:
            del active[symbol]
    return targets, picked


# --------------------------------------------------------------------------
# trading actions
# --------------------------------------------------------------------------

def flatten(state, positions, fraction=1.0, reason="flatten"):
    sent = 0
    for symbol in sorted(positions):
        position = positions[symbol]
        if position["asset_class"] and position["asset_class"] != "stock":
            log("not touching non-stock position %s" % symbol)
            continue
        qty = position["qty"] * fraction
        if abs(qty) < 1e-9:
            continue
        side = "sell" if qty > 0 else "buy"
        try:
            place_order(state, symbol, side, qty=abs(qty))
            sent += 1
        except ApiError as exc:
            log("flatten order failed for %s (%s): %s" % (symbol, reason, exc))
    return sent


def print_status(state):
    try:
        account = fetch_account()
        positions = fetch_positions()
    except ApiError as exc:
        log("status unavailable: %s" % exc)
        print(json.dumps({"state": state}, indent=2, sort_keys=True))
        return 1
    summary = {
        "equity": round(account["equity"], 2),
        "cash": round(account["cash"], 2),
        "positions": {
            symbol: {
                "qty": p["qty"],
                "market_value": round(p["market_value"], 2),
                "avg_cost": p["avg_cost"],
            } for symbol, p in sorted(positions.items())
        },
        "peak_equity": state.get("peak_equity"),
        "orders_sent": state.get("orders_sent"),
        "counter": state.get("counter"),
        "halt_day": state.get("halt_day"),
        "halt_permanent": state.get("halt_permanent"),
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


def run_once(state, force_flatten=False):
    moment = now_eastern()
    today = moment.date()
    log("cycle start %s ET market_open=%s" % (
        moment.strftime("%Y-%m-%d %H:%M"), market_is_open(moment)))

    if not market_is_open(moment):
        log("market closed; status only, no orders")
        return print_status(state)

    # Account and positions are load-bearing: if either read fails we stop
    # rather than trade against an imagined flat book.
    try:
        account = fetch_account()
        positions = fetch_positions()
    except ApiError as exc:
        log("ABORT cycle, account/positions read failed: %s" % exc)
        return 1
    equity = account["equity"]
    if equity <= 0:
        log("ABORT cycle, equity not readable")
        return 1

    peak = max(as_float(state.get("peak_equity")), equity)
    state["peak_equity"] = peak
    drawdown = (peak - equity) / peak if peak > 0 else 0.0
    save_state(state)
    log("equity=%.2f cash=%.2f peak=%.2f drawdown=%.3f%% positions=%s" % (
        equity, account["cash"], peak, drawdown * 100.0,
        ",".join(sorted(positions)) or "none"))

    late_flatten = today == FINAL_DAY and moment.time() >= dtime(15, 50)
    staged_flatten = today == FINAL_DAY and moment.time() >= dtime(15, 30)
    if force_flatten or os.environ.get("BOT_FLATTEN") == "1" or late_flatten:
        sent = flatten(state, positions, 1.0, "scheduled/manual flatten")
        log("flatten complete, %d orders sent" % sent)
        return 0
    if staged_flatten:
        sent = flatten(state, positions, 0.5, "final-day staged flatten")
        log("staged flatten sent %d orders" % sent)
        return 0

    if drawdown > DD_FLATTEN_FOREVER:
        state["halt_permanent"] = True
        save_state(state)
        log("drawdown %.2f%% exceeds permanent brake; flattening"
            % (drawdown * 100.0))
        flatten(state, positions, 1.0, "permanent drawdown brake")
        return 0
    if state.get("halt_permanent"):
        if positions:
            log("permanent halt active; clearing residual positions")
            flatten(state, positions, 1.0, "permanent halt residual")
        else:
            log("permanent halt active; staying flat")
        return 0
    if drawdown > DD_FLATTEN_DAY:
        state["halt_day"] = today.isoformat()
        save_state(state)
        log("drawdown %.2f%% exceeds daily brake; flattening for today"
            % (drawdown * 100.0))
        flatten(state, positions, 1.0, "daily drawdown brake")
        return 0
    if state.get("halt_day") == today.isoformat():
        if positions:
            flatten(state, positions, 1.0, "daily halt residual")
        log("daily halt active; no new risk today")
        return 0

    # Per-name stops: cut anything down more than the stop versus cost and
    # keep it out of today's candidate list so we do not buy it straight back.
    stopped_today = set(state.get("stopped", {}).get(today.isoformat(), []))
    for symbol in sorted(positions):
        position = positions[symbol]
        if position["qty"] > 0 and position["avg_cost"] > 0 \
                and position["price"] > 0:
            loss = position["price"] / position["avg_cost"] - 1.0
            if loss < -STOP_LOSS_FRAC:
                log("stop-loss %s at %.2f%% versus cost" % (symbol, loss * 100))
                try:
                    place_order(state, symbol, "sell", qty=position["qty"])
                    stopped_today.add(symbol)
                    del positions[symbol]
                except ApiError as exc:
                    log("stop-loss order failed for %s: %s" % (symbol, exc))
    stopped_map = state.get("stopped", {})
    stopped_map[today.isoformat()] = sorted(stopped_today)
    state["stopped"] = stopped_map
    save_state(state)

    try:
        tradable = fetch_tradable_stocks()
    except ApiError as exc:
        log("ABORT cycle, instruments read failed: %s" % exc)
        return 1
    symbols = [s for s in UNIVERSE if s in tradable]
    if not symbols:
        log("ABORT cycle, no universe symbol is tradable right now")
        return 1

    scores = collect_scores(symbols)
    if not scores:
        log("ABORT cycle, no usable price history")
        return 1
    regime, gross_frac, breadth = regime_and_gross(scores)
    if drawdown > DD_HALVE:
        gross_frac *= 0.5
        log("drawdown %.2f%% past halve threshold; gross target cut to %.1f%%"
            % (drawdown * 100.0, gross_frac * 100.0))
    targets, picked = build_targets(scores, equity, gross_frac, stopped_today)
    log("regime=%s breadth=%.2f gross_target=%.1f%% picks=%s" % (
        regime, breadth, gross_frac * 100.0,
        ",".join("%s(%.2f)" % (s["symbol"], s["score"]) for s in picked)
        or "none"))

    late = today >= FILL_GATE_DAY
    deadband = equity * (DEADBAND_LATE_FRAC if late else DEADBAND_FRAC)
    sells, buys = [], []
    for symbol in sorted(set(targets) | set(positions)):
        if symbol not in tradable:
            continue
        current = positions.get(symbol, {}).get("market_value", 0.0)
        delta = targets.get(symbol, 0.0) - current
        if abs(delta) <= deadband:
            continue
        step = delta * STEP_FRAC
        if abs(step) < MIN_ORDER_USD:
            continue
        (buys if step > 0 else sells).append((symbol, step))

    sent = 0
    for symbol, step in sells:  # free up cash before adding risk
        held = positions.get(symbol, {}).get("qty", 0.0)
        try:
            if held > 0 and abs(step) >= 0.95 * positions[symbol]["market_value"]:
                place_order(state, symbol, "sell", qty=held)
            else:
                place_order(state, symbol, "sell", notional=abs(step))
            sent += 1
        except ApiError as exc:
            log("sell failed for %s: %s" % (symbol, exc))

    cash_budget = max(account["cash"] * 0.98, 0.0)
    for symbol, step in buys:
        spend = min(step, cash_budget)
        if spend < MIN_ORDER_USD:
            log("skip buy %s, cash budget exhausted" % symbol)
            continue
        try:
            place_order(state, symbol, "buy", notional=spend)
            cash_budget -= spend
            sent += 1
        except ApiError as exc:
            log("buy failed for %s: %s" % (symbol, exc))

    # Fill-gate insurance: the entry needs at least ten fills in the window.
    # Sliced entries normally clear that easily, but if the count is still
    # short on the penultimate day we add one small alternating index slice,
    # always inside the per-name cap, rather than discover the shortfall
    # after the final close.
    if late and int(state.get("orders_sent", 0)) < 14 \
            and drawdown <= DD_HALVE:
        topup = "QQQ" if state.get("last_topup") == "SPY" else "SPY"
        if topup in tradable and topup not in stopped_today:
            current = positions.get(topup, {}).get("market_value", 0.0)
            room = equity * MAX_PER_NAME - current
            slice_usd = min(600.0, room, cash_budget)
            if slice_usd >= MIN_ORDER_USD:
                try:
                    place_order(state, topup, "buy", notional=slice_usd)
                    state["last_topup"] = topup
                    save_state(state)
                    sent += 1
                    log("fill-gate top-up slice sent for %s" % topup)
                except ApiError as exc:
                    log("fill-gate top-up failed for %s: %s" % (topup, exc))

    state["last_cycle"] = moment.isoformat()
    save_state(state)
    log("cycle done, %d orders sent, orders_sent_total=%d"
        % (sent, int(state.get("orders_sent", 0))))
    return 0


def run_dry():
    """Signals and targets from public prices only; never touches the API."""
    equity = 100000.0
    scores = collect_scores(UNIVERSE)
    if not scores:
        log("dry-run: no price history available")
        return 1
    regime, gross_frac, breadth = regime_and_gross(scores)
    targets, picked = build_targets(scores, equity, gross_frac, set())
    print("dry-run regime=%s breadth=%.2f gross_target=%.1f%% of $%.0f"
          % (regime, breadth, gross_frac * 100.0, equity))
    print("%-6s %9s %7s %7s %7s %6s %6s %12s" % (
        "symbol", "price", "ret5", "ret20", "ret60", "vol", "score",
        "target_usd"))
    for symbol in sorted(scores, key=lambda s: scores[s]["score"],
                         reverse=True):
        s = scores[symbol]
        print("%-6s %9.2f %6.2f%% %6.2f%% %6.2f%% %6.2f %6.2f %12.2f%s" % (
            symbol, s["price"], s["ret5"] * 100, s["ret20"] * 100,
            s["ret60"] * 100, s["vol"], s["score"],
            targets.get(symbol, 0.0),
            "  <- pick" if symbol in targets else ""))
    print("effective gross after volatility scaling: %.2f%%"
          % (100.0 * sum(targets.values()) / equity))
    print("picks: %s" % (", ".join(s["symbol"] for s in picked) or "none"))
    print("first-cycle slices (halfway to target): %s" % ", ".join(
        "%s $%.0f" % (symbol, value * STEP_FRAC)
        for symbol, value in sorted(targets.items())))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--once", action="store_true",
                       help="run one trading cycle (default)")
    group.add_argument("--flatten", action="store_true",
                       help="sell every stock position (session hours only)")
    group.add_argument("--status", action="store_true",
                       help="print account, positions and bot state")
    group.add_argument("--dry-run", action="store_true",
                       help="print signals/targets from public prices only")
    args = parser.parse_args(argv)

    if args.dry_run:
        return run_dry()

    state = load_state()
    if args.status:
        return print_status(state)
    if args.flatten:
        moment = now_eastern()
        if not market_is_open(moment):
            log("market closed; cannot flatten now, reporting positions")
            return print_status(state)
        try:
            positions = fetch_positions()
        except ApiError as exc:
            log("flatten aborted, positions read failed: %s" % exc)
            return 1
        sent = flatten(state, positions, 1.0, "manual --flatten")
        log("manual flatten sent %d orders" % sent)
        return 0
    return run_once(state)


if __name__ == "__main__":
    sys.exit(main())
