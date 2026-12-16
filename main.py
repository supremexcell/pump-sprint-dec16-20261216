"""Morning-window launch scalper for the make.fun pump.fun 6h replay.

How the wire works: the grader's first message is a hello that
pins down starting capital, position caps, fee fallbacks and a
two-slot fill latency. After that the grader streams one batch
per slot; each batch carries that slot's chain events, price
marks for anything already held or ordered, and the fills that
landed since the previous batch. The bot answers every batch
with a list of orders. An order chosen at slot N is executed at
slot N+2, so a launch entry must be picked while the coin is
still only a few slots old.

The idea: on pump.fun a launch's fate is mostly written in its
first handful of slots. This bot only buys inside that opening
window, and only when the opening tape reads healthy -- the
creator put real SOL into their own launch, the crowd in front
of us is still thin, the creator has not dumped, and the curve
holds enough real reserves. Exits are quick: a profit target, a
loss stop, an instant exit if the creator sells, and a short
time stop. Buy orders carry a slippage ceiling, so a coin that
ran away during the latency is skipped instead of chased; sell
orders are uncapped so exits always land. A refused buy may be
retried while the coin still passes the gate.

A pacing ladder protects the distinct-coins guardrail. It
compares finished round trips against the number due by the
current slot; falling behind relaxes the entry gate in steps,
ending in an emergency step that takes almost any liquid coin
at minimum size. New entries also stop entirely if marked
equity falls too far below its peak.

Everything here is deterministic: no clock reads, no random
draws, and every loop that can affect the emitted orders runs
in sorted order or in event order, so two runs over the same
batch stream emit byte-identical orders.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402  vendored kit SDK, byte-identical

LAMPORTS_PER_SOL = 1_000_000_000

# Shipped configuration, revised from the starting values after
# the morning-weighted backtest (see BUILD-NOTE): the strict gate
# requires momentum confirmation (spot already 1.28x the create
# price), a 0.8-1.5 SOL creator-buy band and 1.35 SOL reserves
# floor, full-size tickets for small-creator launches, a 5-slot
# maximum hold, and the 1/2/4 pacing ladder at pace 3400 so the
# guardrail count holds ~28 in morning-rate windows. That set
# beat both precedent parameter sets on the morning composite
# (+0.0074 SOL vs +0.0056 for the Dec-15 shipped set and -0.0166
# for the Dec-17 night set) and on the 4-window sum (+0.0212),
# with a positive real-harness grade (+0.0218 SOL).
PARAMS = {
    # strict entry gate (ladder tier 0)
    "entry_age": 4,                 # last slot after creation we may buy
    "creator_min": 800_000_000,     # creator create-slot buy, lamports
    "creator_max": 1_500_000_000,
    "crowd_max": 2,                 # distinct other buyers tolerated
    "runup_min": 1.28,              # spot / create-price band
    "runup_max": 1.45,
    "reserve_min": 1_350_000_000,   # real quote reserves, lamports
    # sizing
    "ticket_want": 100_000_000,     # clipped by the 1%-of-reserves cap
    "ticket_floor": 10_300_000,     # never send a buy below this
    "small_edge": 1_000_000_000,    # creator buy below this = small bucket
    "small_share": 1.0,             # ticket share for the small bucket
    # exits
    "take_profit": 0.25,
    "stop_loss": -0.15,
    "max_hold": 5,                  # slots from fill to forced exit
    "buy_slip": 550,                # bps
    "sell_slip": 10_000,            # bps: exits must land
    # pacing ladder
    "pace": 3400,                   # slots per completed round trip due
    "tier1_at": 1,                  # trip deficits that unlock each tier
    "tier2_at": 2,
    "tier3_at": 4,
    "t1_creator_max": 4_000_000_000,
    "t1_crowd_max": 8,
    "t1_runup_max": 3.0,
    "t1_age": 20,
    "t1_ticket": 12_000_000,
    "t2_creator_max": 6_000_000_000,
    "t2_crowd_max": 20,
    "t2_runup_max": 6.0,
    "t2_age": 120,
    "t2_ticket": 11_000_000,
    "t3_crowd_max": 1000,
    "t3_runup_min": 0.05,
    "t3_runup_max": 50.0,
    "t3_age": 5000,
    "t3_ticket": 11_000_000,
    "t3_reserve_min": 500_000_000,
    "t3_unknown_min": 1_030_000_000,
    # risk brake
    "brake_dd": 0.10,
}

_TX_FEE = 105_000       # base + priority fee per transaction, lamports
_KEEP_BPS = 9_875       # lamports kept per 10k after 95+30 bps curve fees


def curve_price(curve):
    """Quote per token implied by the virtual reserves (0 if unusable)."""
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def sell_proceeds(tokens, curve):
    """Net lamports a full sell would return at this curve, fees in."""
    if curve is None or tokens <= 0 or curve.virtual_token_reserves <= 0:
        return 0
    gross = tokens * curve.virtual_quote_reserves // (curve.virtual_token_reserves + tokens)
    if gross > curve.real_quote_reserves:
        gross = curve.real_quote_reserves
    return gross * _KEEP_BPS // 10_000 - _TX_FEE


class Tape:
    """Opening-tape facts for one coin, folded in event by event."""

    __slots__ = ("born_slot", "first_price", "creator", "creator_in", "others", "creator_out")

    def __init__(self, slot, price, creator):
        self.born_slot = slot
        self.first_price = price
        self.creator = creator
        self.creator_in = 0      # creator buys inside the creation slot
        self.others = set()      # distinct non-creator buyers seen
        self.creator_out = False


class Scalper:
    """Deterministic launch scalper driven one batch at a time."""

    def __init__(self, overrides=None):
        cfg = dict(PARAMS)
        if overrides:
            cfg.update(overrides)
        self.cfg = cfg
        self.tapes = {}          # mint -> Tape
        self.held_since = {}     # mint -> slot its buy filled
        self.attempted = set()   # mints with a filled or pending buy
        self.buy_inflight = set()
        self.sell_inflight = set()
        self.trips_done = 0
        self.origin_slot = None
        self.equity_peak = None
        self.braked = False

    # -- folding the batch into local state ---------------------------
    def _fold(self, batch):
        if self.origin_slot is None:
            self.origin_slot = batch["slot"]
        still_held = {p["mint"] for p in batch["account"]["positions"]}
        for fill in batch["fills"]:
            mint = fill["mint"]
            if fill["side"] == "buy":
                self.buy_inflight.discard(mint)
                if fill["status"] == "filled":
                    self.held_since.setdefault(mint, fill["slot"])
                else:
                    self.attempted.discard(mint)  # refused: may retry
            else:
                self.sell_inflight.discard(mint)
                if fill["status"] == "filled" and mint in self.held_since and mint not in still_held:
                    del self.held_since[mint]
                    self.trips_done += 1
        for ev in batch["events"]:
            mint = ev["mint"]
            kind = ev["event"]
            if kind == "CreateEvent":
                vt = int(ev["virtual_token_reserves"])
                vq = int(ev["virtual_quote_reserves"])
                self.tapes[mint] = Tape(ev["slot"], vq / vt if vt else 0.0,
                                        ev.get("creator", ""))
            elif kind == "TradeEvent":
                tape = self.tapes.get(mint)
                if tape is None:
                    continue
                if ev["is_buy"]:
                    if ev["user"] == tape.creator:
                        if ev["slot"] == tape.born_slot:
                            tape.creator_in += int(ev["quote_amount"])
                    else:
                        tape.others.add(ev["user"])
                elif ev["user"] == tape.creator:
                    tape.creator_out = True
            elif kind == "CompleteEvent":
                if mint in self.held_since:
                    del self.held_since[mint]
                    self.trips_done += 1

    def _equity(self, state):
        total = state.cash
        for mint in sorted(state.positions):
            value = sell_proceeds(state.positions[mint].token_amount,
                                  state.curves.get(mint))
            if value > 0:
                total += value
        return total

    # -- pacing ladder ---------------------------------------------------
    def _ladder_tier(self, state):
        cfg = self.cfg
        origin = self.origin_slot if self.origin_slot is not None else state.slot
        due = (state.slot - origin) // cfg["pace"]
        done = self.trips_done + len(state.positions) + len(self.buy_inflight)
        behind = due - done
        if behind >= cfg["tier3_at"]:
            return 3
        if behind >= cfg["tier2_at"]:
            return 2
        if behind >= cfg["tier1_at"]:
            return 1
        return 0

    def _gate_for(self, tier):
        """(creator_lo, creator_hi, crowd_cap, runup_lo, runup_hi, age_cap)."""
        cfg = self.cfg
        if tier == 0:
            return (cfg["creator_min"], cfg["creator_max"], cfg["crowd_max"],
                    cfg["runup_min"], cfg["runup_max"], cfg["entry_age"])
        if tier == 1:
            return (0, cfg["t1_creator_max"], cfg["t1_crowd_max"],
                    cfg["runup_min"], cfg["t1_runup_max"], cfg["t1_age"])
        if tier == 2:
            return (0, cfg["t2_creator_max"], cfg["t2_crowd_max"],
                    cfg["runup_min"], cfg["t2_runup_max"], cfg["t2_age"])
        return (0, 10 ** 15, cfg["t3_crowd_max"],
                cfg["t3_runup_min"], cfg["t3_runup_max"], cfg["t3_age"])

    def _admissible(self, tape, curve, tier):
        lo, hi, crowd_cap, run_lo, run_hi, _age = self._gate_for(tier)
        if tape.creator_out and tier != 3:
            return False
        if not lo <= tape.creator_in <= hi:
            return False
        if len(tape.others) > crowd_cap:
            return False
        floor = self.cfg["t3_reserve_min"] if tier == 3 else self.cfg["reserve_min"]
        if curve.real_quote_reserves < floor:
            return False
        price = curve_price(curve)
        if price <= 0 or tape.first_price <= 0:
            return False
        return run_lo <= price / tape.first_price <= run_hi

    def _ticket_size(self, tape, tier, cap):
        cfg = self.cfg
        if tier == 1:
            return min(cfg["t1_ticket"], cap)
        if tier == 2:
            return min(cfg["t2_ticket"], cap)
        if tier == 3:
            return min(cfg["t3_ticket"], cap)
        amount = min(cfg["ticket_want"], cap)
        if tape is not None and tape.creator_in < cfg["small_edge"]:
            shrunk = int(amount * cfg["small_share"])
            if amount >= cfg["ticket_floor"]:
                amount = max(cfg["ticket_floor"], shrunk)
        return amount

    # -- one batch in, orders out -----------------------------------------
    def on_batch(self, state, batch):
        cfg = self.cfg
        self._fold(batch)
        slot = state.slot
        orders = []
        budget = state.hello["caps"]["max_orders_per_batch"]
        tx = state.tx_fee_lamports()

        equity = self._equity(state)
        if self.equity_peak is None or equity > self.equity_peak:
            self.equity_peak = equity
        if self.equity_peak and equity < self.equity_peak * (1 - cfg["brake_dd"]):
            self.braked = True

        # exits first, sorted by mint so the order stream is stable
        for mint in sorted(state.positions):
            if len(orders) >= budget:
                break
            if mint in self.sell_inflight:
                continue
            curve = state.curves.get(mint)
            if curve is not None and curve.complete:
                continue
            holding = state.positions[mint]
            opened = self.held_since.setdefault(mint, slot)
            value = sell_proceeds(holding.token_amount, curve)
            gain = (value - holding.cost_lamports) / holding.cost_lamports \
                if holding.cost_lamports > 0 else 0.0
            tape = self.tapes.get(mint)
            creator_left = tape is not None and tape.creator_out
            if (creator_left or gain >= cfg["take_profit"]
                    or gain <= cfg["stop_loss"]
                    or slot - opened >= cfg["max_hold"]):
                if holding.token_amount > 0:
                    orders.append({"side": "sell", "mint": mint,
                                   "token_amount": holding.token_amount,
                                   "max_slippage_bps": cfg["sell_slip"]})
                    self.sell_inflight.add(mint)

        if self.braked:
            return orders

        tier = self._ladder_tier(state)
        age_cap = self._gate_for(tier)[5]
        spendable = state.free_cash_lamports()
        room = (state.hello["caps"]["max_open_positions"]
                - state.committed_position_count())
        seen = set()
        for ev in batch["events"]:
            if len(orders) >= budget or room <= 0:
                break
            if ev["event"] != "TradeEvent":
                continue
            mint = ev["mint"]
            if mint in seen:
                continue
            seen.add(mint)
            if mint in self.attempted or mint in state.positions:
                continue
            if mint in self.buy_inflight or mint in self.sell_inflight:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            tape = self.tapes.get(mint)
            if tape is None:
                if tier != 3 or curve.real_quote_reserves < cfg["t3_unknown_min"]:
                    continue
            else:
                if slot - tape.born_slot > age_cap:
                    continue
                if not self._admissible(tape, curve, tier):
                    continue
            amount = self._ticket_size(tape, tier, state.max_buy_lamports(mint))
            if amount < cfg["ticket_floor"] or spendable < amount + tx:
                continue
            orders.append({
                "side": "buy", "mint": mint, "quote_lamports": amount,
                "max_slippage_bps": 10_000 if tier == 3 else cfg["buy_slip"],
            })
            self.buy_inflight.add(mint)
            self.attempted.add(mint)
            spendable -= amount + tx
            room -= 1
        return orders


def main():
    makefun_bot.run(Scalper().on_batch)


if __name__ == "__main__":
    main()
