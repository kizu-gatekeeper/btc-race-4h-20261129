"""BTC scalp bot for make.fun competition btc-race-4h-20261129-1500.

Trades Coinbase Wrapped BTC (cbBTC) against USDC on 1-minute bars, in the
agent-fun/bars-replay/v1 protocol: one JSON line per batch on stdin, one
reply per batch on stdout. Orders decided on a batch fill at the next
bar's open, so every decision here uses only bars already closed.

Strategy, in plain terms
------------------------
Two sleeves share the single long-only position:

* Core dip-ride. When the close has fallen at least 35 bps over the last
  3 bars, buy with all available cash. Only sharp drops qualify: shallow
  dips in a falling market keep falling, while a 35 bps 3-minute drop
  tends to bounce over the next hour. The position is sold in quarters
  at +40, +80 and +130 bps over the average entry price; whatever is
  left exits on a 30 bps trailing stop. A hard stop at -40 bps and a
  120-bar maximum hold cap the damage when a dip keeps falling.
* Pullback rebuy. After a ladder sale, if the price falls 15 bps below
  that sale's price, buy the rung back (up to $250). Ranging up-trends
  therefore generate several round trips instead of one.
* Small mean-reversion scalp. When flat and the close sits at least
  12 bps below the 10-bar EMA, buy $150 and sell it when the price
  comes back to 10 bps above the EMA, or at -25 bps, or after 60 bars.
  This sleeve keeps the bot trading in quiet stretches, at small size.
  Two rules keep it from ever stealing a core entry: a scalp is never
  opened while the price is mid-dip (3-bar return below -20 bps), and
  a deep dip while scalping upgrades the trade to a core trade first,
  before any scalp exit is considered.

Costs: a full-size round trip pays about 26 bps in fees, slippage and
pool impact, so every exit above is sized to clear that with margin.

Determinism: every decision is a pure function of the bars seen. No
network, no wall clock, no files, no randomness, no environment reads.
Only the Python standard library is used, plus the kit's own protocol
shim vendored under vendor/ (byte for byte, as the kit ships it).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# --- tunables (basis points unless noted) ---------------------------------
DIP_BARS = 3            # lookback for the core dip signal
DIP_BPS = 35            # 3-bar fall that triggers a core buy
TP_RUNGS_BPS = (40, 80, 130)   # ladder: sell a quarter at each rung
TRAIL_BPS = 30          # trailing stop once the whole ladder is sold
STOP_BPS = 40           # hard stop, measured from the average entry
MAX_HOLD_BARS = 120     # maximum bars a core trade is held
REBUY_BPS = 15          # pullback below the last sale price that rebuys
REBUY_NOTIONAL = 250_000_000   # $250 in quote units
SCALP_BELOW_EMA_BPS = 12       # scalp entry: this far below the EMA10
SCALP_ABOVE_EMA_BPS = 10       # scalp exit: this far above the EMA10
SCALP_STOP_BPS = 25
SCALP_MAX_HOLD_BARS = 60
SCALP_NOTIONAL = 150_000_000   # $150 in quote units
SCALP_GUARD_BPS = 20   # never open a scalp while the 3-bar fall is this deep
MIN_NOTIONAL = 100_000_000     # $100: the replay's minimum buy
MAX_SLIPPAGE_BPS = 200         # 2%: generous, avoids chasing jumps
EMA_SPAN = 10
WARMUP_BARS = 45        # bars of history before the first trade


def _bps(numerator, denominator):
    """(numerator / denominator) in basis points, integer math."""
    return numerator * 10_000 // denominator


class Bot:
    """All mutable state lives here; nothing is read from anywhere else."""

    def __init__(self):
        self.closes = []        # closes seen so far, price-scale ints
        self.ema = None         # 10-bar EMA of closes, float
        self.mode = None        # None | "core" | "scalp"
        self.pending_mode = None  # mode to adopt once a sent buy fills
        self.prev_qty = 0
        self.peak = 0           # highest close since the current entry
        self.hold = 0           # bars the current position has been held
        self.sold_rungs = 0     # ladder rungs already sold
        self.last_sell_px = 0   # close at which the last rung was sold
        self.scales = None      # (qty_scale, price_scale, quote_scale)

    # -- helpers -----------------------------------------------------------
    def entry_price(self, state):
        """Average entry price of the open position, in price-scale units."""
        holding = state.positions.get(SYMBOL)
        if holding is None or holding.qty == 0:
            return 0
        qty_scale, price_scale, quote_scale = self.scales
        return holding.cost * 10 ** (qty_scale + price_scale - quote_scale) // holding.qty

    def buy(self, state, notional):
        cash = state.cash
        if cash < MIN_NOTIONAL:
            return None
        amount = notional if notional <= cash else cash
        if amount < MIN_NOTIONAL:
            return None
        return {"side": "buy", "symbol": SYMBOL,
                "notional_quote_units": amount,
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def sell_all(self, state):
        holding = state.positions.get(SYMBOL)
        if holding is None or holding.qty == 0:
            return None
        return {"side": "sell", "symbol": SYMBOL, "qty": holding.qty,
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def sell_rung(self, state):
        """Sell one ladder rung of the position, or all of it if a rung is dust."""
        holding = state.positions.get(SYMBOL)
        if holding is None or holding.qty == 0:
            return None
        rung = holding.qty // (len(TP_RUNGS_BPS) + 1)
        if rung <= 0:
            return self.sell_all(state)
        if state.value(SYMBOL, rung) < MIN_NOTIONAL:
            return self.sell_all(state)
        return {"side": "sell", "symbol": SYMBOL, "qty": rung,
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    # -- the decision ------------------------------------------------------
    def on_batch(self, state, batch):
        # A batch without a fresh bar for our symbol carries no new price.
        bars = [b for b in batch.get("bars", []) if b.get("symbol") == SYMBOL]
        if not bars:
            return []
        close = int(bars[-1]["c"])
        self.closes.append(close)
        if self.ema is None:
            self.ema = float(close)
        else:
            k = 2.0 / (EMA_SPAN + 1)
            self.ema = self.ema + k * (close - self.ema)

        holding = state.positions.get(SYMBOL)
        qty = holding.qty if holding is not None else 0

        # Adopt the mode of a buy that filled, or drop it if rejected.
        if self.pending_mode is not None:
            if qty > self.prev_qty:
                self.mode = self.pending_mode
            self.pending_mode = None

        # A flat account resets all per-trade state.
        if qty == 0:
            self.mode = None
            self.sold_rungs = 0
            self.last_sell_px = 0
            self.peak = 0
            self.hold = 0
            self.prev_qty = 0
            order = self._decide_flat(state, close)
            return [order] if order is not None else []

        # We hold a position: initialise the peak on the fill bar.
        if self.prev_qty == 0:
            self.peak = self.entry_price(state)
            self.hold = 0
        self.hold += 1
        self.prev_qty = qty

        order = self._decide_long(state, close)
        if close > self.peak:
            self.peak = close
        return [order] if order is not None else []

    def _decide_flat(self, state, close):
        if state.warming_up or len(self.closes) < WARMUP_BARS:
            return None
        ret3 = _bps(close - self.closes[-1 - DIP_BARS], self.closes[-1 - DIP_BARS])
        if ret3 <= -DIP_BPS:
            order = self.buy(state, state.cash)
            if order is not None:
                self.pending_mode = "core"
            return order
        if _bps(int(self.ema - close), close) >= SCALP_BELOW_EMA_BPS and ret3 > -SCALP_GUARD_BPS:
            order = self.buy(state, SCALP_NOTIONAL)
            if order is not None:
                self.pending_mode = "scalp"
            return order
        return None

    def _decide_long(self, state, close):
        if state.warming_up or len(self.closes) < WARMUP_BARS:
            return None
        entry = self.entry_price(state)
        gain = _bps(close - entry, entry)
        ret3 = _bps(close - self.closes[-1 - DIP_BARS], self.closes[-1 - DIP_BARS])

        if self.mode == "scalp":
            # A deep dip upgrades the scalp to a core trade first: the
            # core signal outranks every scalp exit, so a scalp can
            # never steal the entry (or be stopped out on) the dip.
            if ret3 <= -DIP_BPS:
                order = self.buy(state, state.cash)
                if order is not None:
                    self.pending_mode = "core"
                    self.sold_rungs = 0
                return order
            if _bps(close - int(self.ema), int(self.ema)) >= SCALP_ABOVE_EMA_BPS:
                return self.sell_all(state)
            if gain <= -SCALP_STOP_BPS:
                return self.sell_all(state)
            if self.hold >= SCALP_MAX_HOLD_BARS:
                return self.sell_all(state)
            return None

        # Core mode.
        if gain <= -STOP_BPS:
            return self.sell_all(state)
        if self.hold >= MAX_HOLD_BARS:
            return self.sell_all(state)
        if (self.sold_rungs >= len(TP_RUNGS_BPS)
                and _bps(self.peak - close, self.peak) >= TRAIL_BPS):
            return self.sell_all(state)
        if self.sold_rungs < len(TP_RUNGS_BPS) and gain >= TP_RUNGS_BPS[self.sold_rungs]:
            self.sold_rungs += 1
            self.last_sell_px = close
            return self.sell_rung(state)
        if (self.sold_rungs > 0 and self.last_sell_px > 0
                and _bps(self.last_sell_px - close, self.last_sell_px) >= REBUY_BPS
                and state.cash >= MIN_NOTIONAL):
            self.sold_rungs -= 1
            return self.buy(state, REBUY_NOTIONAL)
        return None


def on_hello(state):
    symbol = state.symbols[SYMBOL]
    bot.scales = (symbol["qty_scale"], symbol["price_scale"],
                  state.hello["capital"]["quote_scale"])


bot = Bot()


def on_batch(state, batch):
    try:
        return bot.on_batch(state, batch)
    except Exception as exc:  # never break the protocol on a bad bar
        sys.stderr.write("bot error on batch %s: %r\n" % (state.seq, exc))
        return []


makefun_bars.run(on_batch, on_hello=on_hello)
