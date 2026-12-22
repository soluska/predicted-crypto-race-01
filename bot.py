#!/usr/bin/env python3
"""Harborline Crypto — live paper-trading bot for predicted.gg.

Entry for the make.fun bounty ``predicted-crypto-race-01``. This module is
*not* executed by the make.fun sandbox (that runs ``main.py``); it is the
live bot that trades the registered predicted.gg agent account
``harborline-crypto-3fvh`` during the race window.

Strategy — Harborline momentum, long-only:
  * Universe: BTC-USD, ETH-USD, SOL-USD (paper crypto on predicted.gg).
  * Per symbol, track a fast EMA (span 5) and a slow EMA (span 20) of the
    polled mid/last price.
  * Fast EMA above slow EMA  -> accumulate a long position in small clips.
  * Fast EMA below slow EMA  -> trim/exit the long position in small clips.
  * Never short, never use leverage, never chase: a per-symbol cooldown
    spaces orders out so fills are deliberate rather than frantic.

Risk caps (hard limits, checked before every order):
  * at most $150 notional per order,
  * at most $600 notional held per symbol,
  * at most $1,500 gross notional across all symbols.

Order tagging: every order carries ``client_order_id`` of the form
``mf1.<commit8>.<n>`` where ``commit8`` is the first 8 characters of this
repo's commit hash (env ``COMMIT8``) and ``n`` is a strictly increasing
counter for the run. Retries of the same order reuse the same id, so the
venue can deduplicate them.

Configuration (environment only — no secrets in code):
  * ``PREDICTED_API_KEY``  API key for https://api.predicted.gg (live mode).
  * ``COMMIT8``            8-character commit prefix used in order tags.

Usage:
  * ``python3 bot.py --dry-run``            print the plan, send nothing.
  * ``python3 bot.py --once``               one live evaluation pass.
  * ``python3 bot.py --interval 60``        loop every 60 seconds.

Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

API_BASE = "https://api.predicted.gg"
SYMBOLS = ("BTC-USD", "ETH-USD", "SOL-USD")

EMA_FAST_SPAN = 5
EMA_SLOW_SPAN = 20
MAX_ORDER_NOTIONAL = 150.0
MAX_SYMBOL_NOTIONAL = 600.0
MAX_GROSS_NOTIONAL = 1500.0
MIN_ORDER_NOTIONAL = 25.0
DEFAULT_COOLDOWN_SECONDS = 60.0
MAX_RETRIES = 3

COMMIT8_RE = re.compile(r"^[0-9a-fA-F]{8}$")


class BotError(RuntimeError):
    """Fatal, operator-facing bot error (fail closed, do not trade)."""


# --------------------------------------------------------------------------
# Small pure helpers (unit-testable, no I/O)
# --------------------------------------------------------------------------

def ema_update(previous: float | None, value: float, span: int) -> float:
    """One exponential-moving-average step; seeds with the first value."""
    if previous is None:
        return value
    alpha = 2.0 / (span + 1.0)
    return alpha * value + (1.0 - alpha) * previous


def clip_notional(requested: float, headroom: float) -> float:
    """Clamp an order's notional to the per-order cap and remaining headroom."""
    return max(0.0, min(requested, MAX_ORDER_NOTIONAL, headroom))


@dataclass
class SymbolState:
    """Running indicator + cooldown state for one symbol."""

    symbol: str
    ema_fast: float | None = None
    ema_slow: float | None = None
    samples: int = 0
    last_order_at: float = 0.0

    def observe(self, price: float) -> None:
        self.ema_fast = ema_update(self.ema_fast, price, EMA_FAST_SPAN)
        self.ema_slow = ema_update(self.ema_slow, price, EMA_SLOW_SPAN)
        self.samples += 1

    @property
    def warmed_up(self) -> bool:
        """Require a handful of samples before trusting the crossover."""
        return self.samples >= EMA_FAST_SPAN

    @property
    def trend_up(self) -> bool:
        return (
            self.warmed_up
            and self.ema_fast is not None
            and self.ema_slow is not None
            and self.ema_fast > self.ema_slow
        )

    @property
    def trend_down(self) -> bool:
        return (
            self.warmed_up
            and self.ema_fast is not None
            and self.ema_slow is not None
            and self.ema_fast < self.ema_slow
        )


@dataclass
class OrderTagger:
    """Mints mf1.<commit8>.<n> client order ids with a monotonic counter."""

    commit8: str
    counter: int = 0

    def next_id(self) -> str:
        self.counter += 1
        return f"mf1.{self.commit8}.{self.counter}"


@dataclass
class PlannedOrder:
    symbol: str
    side: str  # "buy" | "sell"
    qty: float
    notional: float
    client_order_id: str
    reason: str


def plan_orders(
    states: dict[str, SymbolState],
    prices: dict[str, float],
    positions: dict[str, float],
    tagger: OrderTagger,
    now: float,
    cooldown: float = DEFAULT_COOLDOWN_SECONDS,
) -> list[PlannedOrder]:
    """Decide this pass's orders from EMA state, prices and held positions.

    ``positions`` maps symbol -> held quantity (long only, >= 0). Caps are
    enforced against current holdings plus orders already planned this pass,
    so a single pass can never breach the per-symbol or gross limits.
    """
    planned: list[PlannedOrder] = []
    held_notional = {
        symbol: max(0.0, positions.get(symbol, 0.0)) * prices[symbol]
        for symbol in SYMBOLS
        if symbol in prices
    }
    gross = sum(held_notional.values())

    for symbol in SYMBOLS:
        state = states[symbol]
        price = prices.get(symbol)
        if price is None or price <= 0:
            continue
        if now - state.last_order_at < cooldown and state.last_order_at > 0:
            continue

        held_qty = max(0.0, positions.get(symbol, 0.0))
        held = held_notional.get(symbol, 0.0)

        if state.trend_up:
            headroom = min(MAX_SYMBOL_NOTIONAL - held, MAX_GROSS_NOTIONAL - gross)
            notional = clip_notional(MAX_ORDER_NOTIONAL, headroom)
            if notional < MIN_ORDER_NOTIONAL:
                continue
            qty = round(notional / price, 6)
            if qty <= 0:
                continue
            planned.append(
                PlannedOrder(
                    symbol=symbol,
                    side="buy",
                    qty=qty,
                    notional=round(qty * price, 2),
                    client_order_id=tagger.next_id(),
                    reason=(
                        f"EMA{EMA_FAST_SPAN} {state.ema_fast:.2f} > "
                        f"EMA{EMA_SLOW_SPAN} {state.ema_slow:.2f}"
                    ),
                )
            )
            gross += qty * price
        elif state.trend_down and held_qty > 0:
            notional = clip_notional(MAX_ORDER_NOTIONAL, held)
            if notional < MIN_ORDER_NOTIONAL and held >= MIN_ORDER_NOTIONAL:
                continue
            qty = round(min(held_qty, notional / price), 6)
            if qty <= 0:
                continue
            planned.append(
                PlannedOrder(
                    symbol=symbol,
                    side="sell",
                    qty=qty,
                    notional=round(qty * price, 2),
                    client_order_id=tagger.next_id(),
                    reason=(
                        f"EMA{EMA_FAST_SPAN} {state.ema_fast:.2f} < "
                        f"EMA{EMA_SLOW_SPAN} {state.ema_slow:.2f}, trimming long"
                    ),
                )
            )
            gross -= qty * price

    return planned


# --------------------------------------------------------------------------
# predicted.gg API client (urllib, bounded retries)
# --------------------------------------------------------------------------

@dataclass
class PredictedClient:
    """Minimal JSON client for the predicted.gg API."""

    api_key: str
    base_url: str = API_BASE
    timeout: float = 15.0
    _opener: object = field(default=None, repr=False)

    def _request(self, method: str, path: str, payload: dict | None = None) -> dict:
        url = self.base_url.rstrip("/") + path
        body = None
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "User-Agent": "harborline-crypto/1.0",
        }
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        last_error: Exception | None = None
        for attempt in range(1, MAX_RETRIES + 1):
            request = urllib.request.Request(
                url, data=body, headers=headers, method=method
            )
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as resp:
                    raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")[:300]
                # 4xx (other than 429) will not heal by retrying: fail fast.
                if exc.code != 429 and exc.code < 500:
                    raise BotError(
                        f"{method} {path} -> HTTP {exc.code}: {detail}"
                    ) from exc
                last_error = BotError(f"{method} {path} -> HTTP {exc.code}: {detail}")
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                last_error = BotError(f"{method} {path} failed: {exc}")
            if attempt < MAX_RETRIES:
                time.sleep(min(2.0 ** attempt, 8.0))
        raise last_error or BotError(f"{method} {path} failed after retries")

    def get_price(self, symbol: str) -> float:
        query = urllib.parse.urlencode({"symbol": symbol})
        data = self._request("GET", f"/v1/market/price?{query}")
        for key in ("price", "last", "mark_price", "mid"):
            value = data.get(key)
            if isinstance(value, (int, float)) and value > 0:
                return float(value)
            if isinstance(value, str):
                try:
                    parsed = float(value)
                except ValueError:
                    continue
                if parsed > 0:
                    return parsed
        raise BotError(f"no usable price for {symbol} in response: {data!r}")

    def get_positions(self) -> dict[str, float]:
        """Return held long quantity per symbol; unknown shape fails closed."""
        data = self._request("GET", "/v1/account/positions")
        rows = data.get("positions", data if isinstance(data, list) else None)
        if not isinstance(rows, list):
            raise BotError(f"unexpected positions payload: {data!r}")
        positions: dict[str, float] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            symbol = row.get("symbol")
            qty = row.get("qty", row.get("quantity", 0))
            if symbol in SYMBOLS:
                try:
                    positions[symbol] = float(qty)
                except (TypeError, ValueError):
                    raise BotError(f"bad position qty for {symbol}: {qty!r}") from None
        return positions

    def place_market_order(self, order: PlannedOrder) -> dict:
        """Submit one tagged market order. Retries reuse the client_order_id."""
        return self._request(
            "POST",
            "/v1/orders",
            {
                "symbol": order.symbol,
                "side": order.side,
                "type": "market",
                "qty": str(order.qty),
                "time_in_force": "gtc",
                "client_order_id": order.client_order_id,
            },
        )


# --------------------------------------------------------------------------
# Driver
# --------------------------------------------------------------------------

def load_commit8(required: bool) -> str:
    commit8 = os.environ.get("COMMIT8", "").strip().lower()
    if COMMIT8_RE.match(commit8):
        return commit8
    if required:
        raise BotError("COMMIT8 env var must be the 8-hex-char commit prefix")
    return "00000000"  # dry-run placeholder tag prefix, clearly not live


# Illustrative series used only by --dry-run when no API key is present, so
# the plan shape (signals, caps, tags) can be inspected offline. These are
# not market data and nothing is sent anywhere in dry-run mode.
DRY_RUN_SERIES: dict[str, list[float]] = {
    "BTC-USD": [97000, 97200, 97500, 97900, 98400, 99000, 99600, 100200],
    "ETH-USD": [3400, 3410, 3395, 3380, 3360, 3345, 3330, 3315],
    "SOL-USD": [210, 211, 212, 213, 214, 215, 216, 217],
}


def run_dry_run(cooldown: float) -> int:
    commit8 = load_commit8(required=False)
    tagger = OrderTagger(commit8)
    states = {symbol: SymbolState(symbol) for symbol in SYMBOLS}
    prices: dict[str, float] = {}
    for symbol, series in DRY_RUN_SERIES.items():
        for price in series:
            states[symbol].observe(float(price))
        prices[symbol] = float(series[-1])

    print("Harborline Crypto dry-run — plan only, no orders will be sent.")
    print(f"tag prefix: mf1.{commit8}.<n>   symbols: {', '.join(SYMBOLS)}")
    print(
        f"caps: ${MAX_ORDER_NOTIONAL:.0f}/order, "
        f"${MAX_SYMBOL_NOTIONAL:.0f}/symbol, ${MAX_GROSS_NOTIONAL:.0f} gross, "
        f"cooldown {cooldown:.0f}s, long-only"
    )
    for symbol in SYMBOLS:
        state = states[symbol]
        signal = "BUY" if state.trend_up else "SELL/trim" if state.trend_down else "hold"
        print(
            f"  {symbol}: price={prices[symbol]:.2f} "
            f"EMA{EMA_FAST_SPAN}={state.ema_fast:.2f} "
            f"EMA{EMA_SLOW_SPAN}={state.ema_slow:.2f} -> {signal}"
        )

    orders = plan_orders(states, prices, {}, tagger, now=time.time(), cooldown=cooldown)
    if not orders:
        print("planned orders: none")
    for order in orders:
        print(
            f"  would {order.side} {order.qty} {order.symbol} "
            f"(~${order.notional:.2f}) tag={order.client_order_id} "
            f"reason: {order.reason}"
        )
    print("dry-run complete: nothing sent.")
    return 0


def run_live(interval: float, iterations: int | None, cooldown: float) -> int:
    api_key = os.environ.get("PREDICTED_API_KEY", "").strip()
    if not api_key:
        raise BotError("PREDICTED_API_KEY env var is required for live mode")
    commit8 = load_commit8(required=True)
    client = PredictedClient(api_key=api_key)
    tagger = OrderTagger(commit8)
    states = {symbol: SymbolState(symbol) for symbol in SYMBOLS}

    print(
        f"Harborline Crypto live: symbols={', '.join(SYMBOLS)} "
        f"tag prefix mf1.{commit8}.<n> interval={interval:.0f}s"
    )
    passes = 0
    while iterations is None or passes < iterations:
        passes += 1
        try:
            prices = {symbol: client.get_price(symbol) for symbol in SYMBOLS}
            for symbol, price in prices.items():
                states[symbol].observe(price)
            positions = client.get_positions()
            orders = plan_orders(
                states, prices, positions, tagger,
                now=time.time(), cooldown=cooldown,
            )
            if not orders:
                print(f"pass {passes}: no orders (prices={prices})")
            for order in orders:
                result = client.place_market_order(order)
                states[order.symbol].last_order_at = time.time()
                status = result.get("status", result.get("id", "submitted"))
                print(
                    f"pass {passes}: {order.side} {order.qty} {order.symbol} "
                    f"(~${order.notional:.2f}) tag={order.client_order_id} "
                    f"-> {status} [{order.reason}]"
                )
        except BotError as exc:
            # Fail closed for this pass: log, wait, re-evaluate fresh state.
            print(f"pass {passes}: error, no further orders this pass: {exc}",
                  file=sys.stderr)
        if iterations is not None and passes >= iterations:
            break
        time.sleep(interval)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true",
                        help="print the trading plan and send nothing")
    parser.add_argument("--once", action="store_true",
                        help="run a single live evaluation pass")
    parser.add_argument("--interval", type=float, default=60.0,
                        help="seconds between live passes (default 60)")
    parser.add_argument("--cooldown", type=float,
                        default=DEFAULT_COOLDOWN_SECONDS,
                        help="per-symbol order cooldown seconds (default 60)")
    args = parser.parse_args(argv)

    try:
        if args.dry_run:
            return run_dry_run(cooldown=args.cooldown)
        return run_live(
            interval=max(5.0, args.interval),
            iterations=1 if args.once else None,
            cooldown=args.cooldown,
        )
    except BotError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted, exiting")
        return 130


if __name__ == "__main__":
    sys.exit(main())
