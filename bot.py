# SPDX-License-Identifier: MIT
"""Calm Crypto Tide: a small, steady crypto perpetuals bot for predicted.gg.

Strategy, in one breath: follow slow EMA momentum on BTC/ETH/SOL perpetuals
with tiny notionals, hard per-position take-profit/stop-loss, a daily loss
brake and profit lock, and a full flatten shortly before the deadline.
The scoring measure (MPPM, gamma=10) punishes variance hard, so this bot
would rather sit flat than chase noise.

Configuration comes from the environment provided by the runner:
  CT_API_KEY                  predicted.gg agent API key (required)
  RACE_COMMIT8 / COMMIT8      first 8 hex chars of the submitted commit
  RACE_DEADLINE / DEADLINE_UTC  race deadline, ISO-8601 UTC
  STATE_FILE / STATE_PATH / BOT_STATE  path of the JSON state file
  PREDICTED_API_URL / CT_API_URL       API base (default api.predicted.gg)
  BOT_DRY_READ=1              print account/positions once and exit

Every race order carries client_order_id "mf1.<commit8>.<n>" with a
monotonic counter persisted in the state file.
"""

from __future__ import annotations

import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

# --- strategy constants -------------------------------------------------
# symbol -> (kraken pair, kraken result key, qty step)
SYMBOLS = {
    "BTC-PERP.HYPERLIQUID": ("XBTUSD", "XXBTZUSD", 0.00001),
    "ETH-PERP.HYPERLIQUID": ("ETHUSD", "XETHZUSD", 0.0001),
    "SOL-PERP.HYPERLIQUID": ("SOLUSD", "SOLUSD", 0.01),
}
NOTIONAL_PER_SYMBOL = 2500.0     # USD per position, far below 25% of equity
GROSS_CAP = 7500.0               # USD total open notional ceiling
EMA_FAST = 8                     # samples (poll is ~60s, so ~8 minutes)
EMA_SLOW = 32                    # samples (~32 minutes)
WARMUP_SAMPLES = 32              # no entries before this many prices
ENTER_THRESHOLD = 0.0008         # |fast-slow|/slow needed to open (8 bp)
EXIT_THRESHOLD = 0.00015         # momentum faded below this: close
TAKE_PROFIT = 0.012              # +1.2% price move in our favour: close
STOP_LOSS = 0.006                # -0.6% price move against us: close
MAX_HOLD_SECONDS = 12 * 3600     # close stale positions after 12h
COOLDOWN_SECONDS = 30 * 60       # per-symbol pause after any exit
DAILY_LOSS_BRAKE = -120.0        # USD day PnL: flatten and stop for the day
DAILY_PROFIT_LOCK = 180.0        # USD day PnL: flatten and stop for the day
FLATTEN_BEFORE_DEADLINE = 30 * 60
POLL_SECONDS = 60

API_BASE = (
    os.environ.get("PREDICTED_API_URL", "").strip()
    or os.environ.get("CT_API_URL", "").strip()
    or "https://api.predicted.gg"
).rstrip("/")
API_KEY = os.environ.get("CT_API_KEY", "").strip()
COMMIT8 = (
    os.environ.get("RACE_COMMIT8", "").strip()
    or os.environ.get("COMMIT8", "").strip()
    or "00000000"
)[:8]
USER_AGENT = "calm-crypto-tide/1.0"


def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {message}", flush=True)


def parse_deadline() -> datetime | None:
    raw = (
        os.environ.get("RACE_DEADLINE", "").strip()
        or os.environ.get("DEADLINE_UTC", "").strip()
    )
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        log(f"unparsable deadline {raw!r}; ignoring")
        return None


def state_path() -> Path:
    raw = (
        os.environ.get("STATE_FILE", "").strip()
        or os.environ.get("STATE_PATH", "").strip()
        or os.environ.get("BOT_STATE", "").strip()
        or "bot-state.json"
    )
    return Path(raw)


def load_state() -> dict:
    path = state_path()
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError) as exc:
            log(f"state unreadable ({exc}); starting fresh")
    return {}


def save_state(state: dict) -> None:
    path = state_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        log(f"could not save state: {exc}")


def api_call(method: str, path: str, payload: dict | None = None) -> dict:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        API_BASE + path,
        data=data,
        method=method,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {API_KEY}",
            "User-Agent": USER_AGENT,
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_prices() -> dict[str, float]:
    """Last-trade prices from Kraken's public ticker (predicted.gg sends none)."""
    pairs = ",".join(cfg[0] for cfg in SYMBOLS.values())
    req = urllib.request.Request(
        f"https://api.kraken.com/0/public/Ticker?pair={pairs}",
        headers={"User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    result = body.get("result") or {}
    prices: dict[str, float] = {}
    for symbol, (_pair, key, _step) in SYMBOLS.items():
        entry = result.get(key)
        if entry is None:  # key spelling drift: find by base asset
            base = symbol.split("-")[0]
            for cand_key, cand in result.items():
                if base in cand_key or (base == "BTC" and "XBT" in cand_key):
                    entry = cand
                    break
        if entry and entry.get("c"):
            prices[symbol] = float(entry["c"][0])
    return prices


def parse_positions(body: dict) -> dict[str, dict]:
    """Positions live under `items` with `avg_cost` (verified live)."""
    positions: dict[str, dict] = {}
    for item in body.get("items") or []:
        symbol = item.get("symbol")
        if not symbol:
            continue
        try:
            qty = float(item.get("qty") or 0)
            avg_cost = float(item.get("avg_cost") or 0)
        except (TypeError, ValueError):
            continue
        if qty != 0:
            positions[symbol] = {"qty": qty, "avg_cost": avg_cost}
    return positions


def floor_to_step(qty: float, step: float) -> float:
    return math.floor(qty / step + 1e-9) * step


def format_qty(qty: float, step: float) -> str:
    decimals = max(0, -int(math.floor(math.log10(step)))) if step < 1 else 0
    text = f"{qty:.{decimals}f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


class Bot:
    def __init__(self) -> None:
        self.state = load_state()
        self.state.setdefault("counter", 0)
        self.state.setdefault("orders_placed", 0)
        self.state.setdefault("cooldown_until", {})
        self.state.setdefault("entry_time", {})
        self.deadline = parse_deadline()
        self.samples: dict[str, list[float]] = {s: [] for s in SYMBOLS}
        self.ema_fast: dict[str, float] = {}
        self.ema_slow: dict[str, float] = {}

    # -- order plumbing --------------------------------------------------
    def place_order(self, symbol: str, side: str, qty: float,
                    position_effect: str) -> bool:
        step = SYMBOLS[symbol][2]
        qty = floor_to_step(abs(qty), step)
        if qty <= 0:
            return False
        self.state["counter"] = int(self.state.get("counter", 0)) + 1
        client_id = f"mf1.{COMMIT8}.{self.state['counter']}"
        payload = {
            "client_order_id": client_id,
            "symbol": symbol,
            "asset_class": "crypto",
            "side": side,
            "type": "market",
            "qty": format_qty(qty, step),
            "time_in_force": "gtc",
            "position_effect": position_effect,
        }
        save_state(self.state)  # counter must survive a crash mid-order
        try:
            accepted = api_call("POST", "/v1/orders", payload)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            log(f"order rejected {client_id} {side} {symbol}: HTTP {exc.code} {detail}")
            return False
        order = accepted.get("order") or {}
        self.state["orders_placed"] = int(self.state.get("orders_placed", 0)) + 1
        log(
            f"order {client_id} {side} {format_qty(qty, step)} {symbol} "
            f"({position_effect}) status={order.get('status')} "
            f"filled={order.get('filled_qty')}"
        )
        save_state(self.state)
        return True

    def close_position(self, symbol: str, qty: float, reason: str) -> None:
        side = "sell" if qty > 0 else "buy"
        log(f"closing {symbol} qty={qty} ({reason})")
        if self.place_order(symbol, side, qty, "close"):
            self.state["cooldown_until"][symbol] = time.time() + COOLDOWN_SECONDS
            self.state["entry_time"].pop(symbol, None)
            save_state(self.state)

    # -- signal ----------------------------------------------------------
    def update_ema(self, symbol: str, price: float) -> float | None:
        """Feed one price; return (fast-slow)/slow once warmed up."""
        self.samples[symbol].append(price)
        for span, store in ((EMA_FAST, self.ema_fast), (EMA_SLOW, self.ema_slow)):
            alpha = 2.0 / (span + 1)
            prev = store.get(symbol)
            store[symbol] = price if prev is None else prev + alpha * (price - prev)
        if len(self.samples[symbol]) < WARMUP_SAMPLES:
            return None
        slow = self.ema_slow[symbol]
        return (self.ema_fast[symbol] - slow) / slow if slow else None

    # -- main cycle ------------------------------------------------------
    def cycle(self) -> bool:
        """One poll. Returns False when the bot should stop for good."""
        now = datetime.now(timezone.utc)
        account = api_call("GET", "/v1/account")
        equity = float(account.get("equity") or 0)
        long_mv = abs(float(account.get("long_market_value") or 0))
        short_mv = abs(float(account.get("short_market_value") or 0))
        positions = parse_positions(api_call("GET", "/v1/positions"))
        prices = fetch_prices()

        # Daily bookkeeping (UTC day splits are what gets scored).
        today = now.strftime("%Y-%m-%d")
        if self.state.get("day") != today:
            self.state["day"] = today
            self.state["day_start_equity"] = equity
            self.state.pop("halted_day", None)
        day_pnl = equity - float(self.state.get("day_start_equity") or equity)
        self.state["day_pnl"] = round(day_pnl, 2)
        self.state["equity"] = equity

        pos_text = ", ".join(
            f"{s}:{p['qty']}@{p['avg_cost']}" for s, p in sorted(positions.items())
        ) or "flat"
        log(f"equity={equity:.2f} day_pnl={day_pnl:+.2f} positions=[{pos_text}]")

        signals = {}
        for symbol, price in prices.items():
            signals[symbol] = self.update_ema(symbol, price)

        # End of race: flatten and stop so the watchdog leaves us alone.
        if self.deadline and now >= self.deadline - timedelta(
            seconds=FLATTEN_BEFORE_DEADLINE
        ):
            for symbol, pos in positions.items():
                if symbol in SYMBOLS:
                    self.close_position(symbol, pos["qty"], "deadline flatten")
            self.state["stopped"] = True
            save_state(self.state)
            log("deadline flatten done; stopping")
            return False

        # Daily brake / profit lock: flatten everything, sit out the day.
        halted = self.state.get("halted_day") == today
        if not halted and (day_pnl <= DAILY_LOSS_BRAKE or day_pnl >= DAILY_PROFIT_LOCK):
            reason = "daily loss brake" if day_pnl <= DAILY_LOSS_BRAKE else "profit lock"
            log(f"{reason} hit at day_pnl={day_pnl:+.2f}; flattening for the day")
            for symbol, pos in positions.items():
                if symbol in SYMBOLS:
                    self.close_position(symbol, pos["qty"], reason)
            self.state["halted_day"] = today
            halted = True
        save_state(self.state)
        if halted:
            return True

        # Fail-safe: account shows exposure but positions parsed empty means
        # we are blind; never add risk in that state.
        blind = (long_mv + short_mv) > 100 and not positions
        if blind:
            log("blind-entry guard: market value present but no parsed "
                "positions; skipping entries this cycle")

        gross = sum(
            abs(pos["qty"]) * prices.get(sym, pos["avg_cost"])
            for sym, pos in positions.items() if sym in SYMBOLS
        )

        for symbol in SYMBOLS:
            price = prices.get(symbol)
            signal = signals.get(symbol)
            if not price or signal is None:
                continue
            pos = positions.get(symbol)

            if pos:  # manage the open position first
                qty, avg = pos["qty"], pos["avg_cost"]
                move = (price - avg) / avg if avg else 0.0
                pnl_move = move if qty > 0 else -move
                held = time.time() - float(self.state["entry_time"].get(symbol, 0) or 0)
                if pnl_move >= TAKE_PROFIT:
                    self.close_position(symbol, qty, f"take-profit {pnl_move:+.2%}")
                elif pnl_move <= -STOP_LOSS:
                    self.close_position(symbol, qty, f"stop-loss {pnl_move:+.2%}")
                elif held > MAX_HOLD_SECONDS:
                    self.close_position(symbol, qty, "max hold reached")
                elif (qty > 0 and signal < -EXIT_THRESHOLD) or (
                    qty < 0 and signal > EXIT_THRESHOLD
                ):
                    self.close_position(symbol, qty, f"momentum flipped {signal:+.4f}")
                continue

            # Flat: consider a fresh entry.
            if blind or gross + NOTIONAL_PER_SYMBOL > GROSS_CAP:
                continue
            if time.time() < float(self.state["cooldown_until"].get(symbol, 0) or 0):
                continue
            # Late in the race with few fills, accept weaker signals so the
            # minimum-fill gate is never the reason we lose.
            threshold = ENTER_THRESHOLD
            if (
                self.deadline
                and self.deadline - now < timedelta(hours=72)
                and int(self.state.get("orders_placed", 0)) < 14
            ):
                threshold = ENTER_THRESHOLD / 2
            if abs(signal) < threshold:
                continue
            side = "buy" if signal > 0 else "sell"
            qty = NOTIONAL_PER_SYMBOL / price
            log(f"entry signal {symbol} {signal:+.4f} -> {side} ~${NOTIONAL_PER_SYMBOL:.0f}")
            if self.place_order(symbol, side, qty, "open"):
                self.state["entry_time"][symbol] = time.time()
                gross += NOTIONAL_PER_SYMBOL
                save_state(self.state)
        return True

    def run(self) -> int:
        if not API_KEY:
            log("CT_API_KEY is not set; cannot trade")
            return 2
        if os.environ.get("BOT_DRY_READ") == "1":
            account = api_call("GET", "/v1/account")
            positions = parse_positions(api_call("GET", "/v1/positions"))
            log(f"dry-read equity={account.get('equity')} "
                f"long_mv={account.get('long_market_value')} "
                f"short_mv={account.get('short_market_value')} "
                f"positions={positions}")
            return 0
        log(f"Calm Crypto Tide starting; commit8={COMMIT8} "
            f"deadline={self.deadline} state={state_path()}")
        while True:
            try:
                keep_going = self.cycle()
            except Exception as exc:  # transient network/API errors: retry
                log(f"cycle error ({type(exc).__name__}: {exc}); retrying next poll")
                keep_going = True
            if not keep_going:
                return 0
            time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    sys.exit(Bot().run())
