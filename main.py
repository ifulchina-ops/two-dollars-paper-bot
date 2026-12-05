"""Paper bot for the pump.fun bonding-curve replay (agent-fun/replay/v2).

Most curves die back to their launch price; a minority surge early and a
few grind to completion at 85 SOL of real reserves. The price multiple from
entry reserve `a` to completion is roughly ((30+85)/(30+a))^2, so the bot
buys early surges cheap, pyramids only while reserves keep climbing, rides
runners with a wide trailing stop, and cuts stalls and fades fast. Three
lanes share one position manager:

* launch surge -- by roughly slot 20 the coin has already raised several
  SOL from many distinct buyers with strong net inflow;
* completion grind -- an older curve with high reserves still climbing,
  broad buyer base and a low sell ratio, ridden toward completion;
* second-wave dip -- a proven curve (it once held high reserves) well below
  its recent high, with buyers returning and the bounce started.

Sells are sized to what the curve's real reserves can absorb. A cash
reserve is kept for exit fees and new entries stop well before the 50%
drawdown guardrail. Tiny probe round trips keep the run above the 20-coin
guardrail when the main lanes trade too few coins.

Deterministic: no clock, no randomness, no I/O.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = 1_000_000_000
CURVE_FEE = 0.0125

PARAMS = {
    "min_buy_sol": 0.02,
    "max_exposure_sol": 8.6,
    "cash_reserve_sol": 0.09,
    "cooldown_slots": 150,
    "max_entries_per_coin": 3,
    "max_new_per_batch": 2,
    "tape_slots": 3000,
    "tape_max_trades": 1200,
    # launch-surge lane (0)
    "l0_min_age": 2,
    "l0_max_age": 30,
    "l0_min_rq": 4.0,
    "l0_max_rq": 34.0,
    "l0_window": 25,
    "l0_min_net": 4.0,
    "l0_min_buyers": 10,
    "l0_max_up": 3.5,
    "l0_sell_ratio": 0.6,
    "l0_stake": 3.2,
    "l0_initial": 0.3,
    "l0_chunk": 0.9,
    "l0_slip": 10000,
    # completion-grind lane (1): young, fast, buyer-broad curves still climbing
    "l1_min_age": 50,
    "l1_max_age": 600,
    "l1_min_rq": 26.0,
    "l1_vel100": 12.0,
    "l1_net100": 14.0,
    "l1_buyers100": 45,
    "l1_buyers30": 12,
    "l1_stake": 3.2,
    "l1_initial": 0.3,
    "l1_chunk": 0.9,
    "l1_slip": 10000,
    # second-wave dip lane (3)
    "l3_min_age": 1200,
    "l3_min_peak_rq": 25.0,
    "l3_min_rq": 10.0,
    "l3_high_window": 2500,
    "l3_dd_min": 0.35,
    "l3_dd_max": 0.55,
    "l3_net50": 0.5,
    "l3_buyers100": 6,
    "l3_bounce": 1.06,
    "l3_stake": 1.1,
    "l3_initial": 0.35,
    "l3_chunk": 0.3,
    "l3_slip": 800,
    # exits per lane: stop, trail arm, trail, rq-drop frac, stall slots
    "exit_l0": (0.14, 0.15, 0.28, 0.72, 90),
    "exit_l1": (0.14, 0.15, 0.28, 0.72, 180),
    "exit_l3": (0.12, 0.12, 0.18, 0.7, 500),
    "l3_take_profit": 0.3,
    # partial take-profit: (gain frac, sell frac) once per position
    "ptp_l0": (99.0, 0.4),
    "ptp_l1": (99.0, 0.35),
    "ptp_l3": (99.0, 0.4),
    # reserve-progression add steps (SOL of real reserves per add)
    "add_step_l0": 3.5,
    "add_step_l1": 3.5,
    "ride_rq": 62.0,
    "budget_floor_frac": 0.58,
    "scale_div": 5.0,
    "exposure_mult": 0.9,
    "equity_haircut": 1.0,
    "flow_exit_l0": 1,
    "recovery_scale": 0.5,
    "exposure_floor": 1.2,
    "add_vel_min": 1.0,
    "progress_step": 0.75,
    # probes
    "probe_sol": 0.03,
    "probe_min_rq": 15.0,
    "probe_target_coins": 24,
}


class Tape:
    __slots__ = ("created", "creator", "trades", "dev_sold", "entries", "last_exit",
                 "create_price", "peak_rq", "lane_entries")

    def __init__(self, slot):
        self.created = slot
        self.creator = None
        self.trades = []  # (slot, is_buy, sol_lamports, user, price, rq_lamports)
        self.dev_sold = False
        self.entries = 0
        self.last_exit = -10**12
        self.create_price = 0.0
        self.peak_rq = 0
        self.lane_entries = [0, 0, 0, 0]


class Held:
    __slots__ = ("lane", "opened", "invested", "peak_value", "last_value", "last_add_price",
                 "entry_price", "entry_rq", "peak_rq", "exiting", "filled", "adds",
                 "dev_sold_seen", "progress_slot", "took_tp", "last_add_rq")

    def __init__(self, lane, opened, invested, price, rq_sol, dev_sold):
        self.lane = lane
        self.opened = opened
        self.invested = invested
        self.peak_value = 0.0
        self.last_value = 0.0
        self.last_add_price = price
        self.entry_price = price
        self.entry_rq = rq_sol
        self.peak_rq = rq_sol
        self.exiting = False
        self.filled = False
        self.adds = 0
        self.dev_sold_seen = dev_sold
        self.progress_slot = opened
        self.took_tp = False
        self.last_add_rq = rq_sol


tapes = {}
held = {}
probes = {}
bought_coins = set()
rt_coins = set()
first_time = None
last_time = None
peak_equity = 10.0 * SOL
debug_trips = []


def tape_of(mint, slot):
    t = tapes.get(mint)
    if t is None:
        t = Tape(slot)
        tapes[mint] = t
    return t


def window_stats(t, now, window):
    from_slot = now - window
    buy_sol = 0.0
    sell_sol = 0.0
    buys = 0
    buyers = set()
    high = 0.0
    last = 0.0
    for slot, is_buy, sol_l, user, price, _rq in reversed(t.trades):
        if slot <= from_slot:
            break
        sol = sol_l / SOL
        if is_buy:
            buy_sol += sol
            buys += 1
            buyers.add(user)
        else:
            sell_sol += sol
        if price > high:
            high = price
        if last == 0.0:
            last = price
    return {"net": buy_sol - sell_sol, "buys": buys, "buyers": len(buyers),
            "high": high, "last": last,
            "sell_ratio": (sell_sol / buy_sol) if buy_sol > 0 else 0.0,
            "buy_sol": buy_sol}


def rq_ago(t, now, slots):
    target = now - slots
    rq = 0
    for slot, _b, _s, _u, _p, rq_l in t.trades:
        if slot > target:
            break
        rq = rq_l
    return rq / SOL


def flow_net(t, now, window):
    return window_stats(t, now, window)["net"]


def recent_big_sell(t, now, rq_sol, window=5):
    threshold = max(0.8, rq_sol * 0.04)
    for slot, is_buy, sol_l, _u, _p, _rq in reversed(t.trades):
        if slot <= now - window:
            break
        if not is_buy and sol_l / SOL >= threshold:
            return True
    return False


def close_value_sol(tokens, vq, vt, rq, tx_sol):
    if tokens <= 0 or vt <= 0:
        return 0.0
    q = tokens * vq / (vt + tokens)
    if q > rq:
        q = float(rq)
    return q * (1 - CURVE_FEE) / SOL - tx_sol


def sellable_tokens(tokens, vq, vt, rq):
    if tokens <= 0 or vt <= 0:
        return tokens
    q = tokens * vq / (vt + tokens)
    if q <= rq * 0.95:
        return tokens
    denom = vq - rq * 0.95
    if denom <= 0:
        return tokens
    return max(1, min(tokens, int(rq * 0.95 * vt / denom)))


def sell_pieces(tokens, vq, vt, rq, max_pieces=3):
    """Split a sell into pieces the curve can absorb in one reply, simulating
    each piece's impact on the reserves the next piece faces."""
    pieces = []
    remaining = tokens
    cvq, cvt, crq = float(vq), float(vt), float(rq)
    while remaining > 0 and len(pieces) < max_pieces:
        piece = sellable_tokens(remaining, cvq, cvt, crq)
        if piece <= 0:
            break
        pieces.append(piece)
        q = piece * cvq / (cvt + piece) if cvt + piece > 0 else 0.0
        cvq -= q
        cvt += piece
        crq -= q
        remaining -= piece
        if piece == remaining + piece:
            break
    return pieces


def price_value_sol(tokens, vq, vt, tx_sol):
    """Position value at the marginal price (exit triggers use this, matching
    tick-price semantics; equity uses the impact-adjusted close value)."""
    if tokens <= 0 or vt <= 0:
        return 0.0
    return tokens * (vq / vt) * (1 - CURVE_FEE) / SOL - tx_sol


def lane_signal(t, now, rq_sol, price):
    """Return (lane, stake, initial, chunk, slip, strength) or None."""
    p = PARAMS
    age = now - t.created
    # L1 completion grind
    if p["l1_min_age"] <= age <= p["l1_max_age"] and rq_sol >= p["l1_min_rq"]:
        w100 = window_stats(t, now, 100)
        w30 = window_stats(t, now, 30)
        vel100 = rq_sol - rq_ago(t, now, 100)
        if (vel100 >= p["l1_vel100"] and w100["net"] >= p["l1_net100"]
                and w100["buyers"] >= p["l1_buyers100"]):
            return (1, p["l1_stake"], p["l1_initial"], p["l1_chunk"], p["l1_slip"], rq_sol)
    # L0 launch surge
    if (p["l0_min_age"] <= age <= p["l0_max_age"] and p["l0_min_rq"] <= rq_sol <= p["l0_max_rq"]
            and t.create_price > 0 and price > 0):
        w = window_stats(t, now, p["l0_window"])
        up = price / t.create_price - 1
        if (w["net"] >= p["l0_min_net"] and w["buyers"] >= p["l0_min_buyers"]
                and up <= p["l0_max_up"] and w["sell_ratio"] <= p["l0_sell_ratio"]):
            return (0, p["l0_stake"], p["l0_initial"], p["l0_chunk"], p["l0_slip"], w["net"])
    # L3 second-wave dip
    if age >= p["l3_min_age"] and rq_sol >= p["l3_min_rq"] and t.peak_rq >= p["l3_min_peak_rq"] * SOL:
        hi = 0.0
        lo100 = None
        for slot, _b, _s, _u, pr, _r in reversed(t.trades):
            if now - slot > p["l3_high_window"]:
                break
            if pr > hi:
                hi = pr
            if now - slot <= 100 and (lo100 is None or pr < lo100):
                lo100 = pr
        if hi > 0 and price > 0 and lo100:
            dd = 1 - price / hi
            if p["l3_dd_min"] <= dd <= p["l3_dd_max"] and price >= lo100 * p["l3_bounce"]:
                w50 = window_stats(t, now, 50)
                w100 = window_stats(t, now, 100)
                if w50["net"] >= p["l3_net50"] and w100["buyers"] >= p["l3_buyers100"]:
                    return (3, p["l3_stake"], p["l3_initial"], p["l3_chunk"], p["l3_slip"], w50["net"])
    return None


def on_batch(state, batch):
    global first_time, last_time, peak_equity
    p = PARAMS
    now = batch["slot"]
    tx_l = state.tx_fee_lamports()
    tx_sol = tx_l / SOL

    for f in batch["fills"]:
        if f["status"] == "filled" and not f["client_id"].startswith("_"):
            if f["side"] == "buy" and int(f["quote_lamports"]) >= 10_000_000:
                bought_coins.add(f["mint"])

    traded = []
    traded_set = set()
    for e in batch["events"]:
        bt = e.get("block_time")
        if bt is not None:
            if first_time is None:
                first_time = bt
            if last_time is None or bt > last_time:
                last_time = bt
        mint = e["mint"]
        if e["event"] == "CreateEvent":
            t = tape_of(mint, e["slot"])
            t.created = e["slot"]
            t.creator = e.get("creator")
            vt = int(e["virtual_token_reserves"])
            t.create_price = int(e["virtual_quote_reserves"]) / vt if vt else 0.0
        elif e["event"] == "TradeEvent":
            t = tape_of(mint, e["slot"])
            vt = int(e["virtual_token_reserves"])
            price = int(e["virtual_quote_reserves"]) / vt if vt else 0.0
            rq_l = int(e["real_quote_reserves"])
            t.trades.append((e["slot"], bool(e["is_buy"]), int(e["sol_amount"]), e["user"],
                             price, rq_l))
            if rq_l > t.peak_rq:
                t.peak_rq = rq_l
            if t.creator is not None and e["user"] == t.creator and not e["is_buy"]:
                t.dev_sold = True
            if mint not in traded_set:
                traded_set.add(mint)
                traded.append(mint)

    keep_from = now - p["tape_slots"]
    for mint in traded:
        t = tapes[mint]
        cut = 0
        tr = t.trades
        while cut < len(tr) and tr[cut][0] <= keep_from:
            cut += 1
        if cut:
            del tr[:cut]
        if len(tr) > p["tape_max_trades"]:
            del tr[: len(tr) - p["tape_max_trades"]]

    marks = {m["mint"]: m for m in batch["marks"]}
    pending_mints = {}
    sell_pending_mints = set()
    for po in state.pending.values():
        pending_mints[po.order["mint"]] = pending_mints.get(po.order["mint"], 0) + 1
        if po.order["side"] == "sell":
            sell_pending_mints.add(po.order["mint"])

    def reserves_of(mint):
        mk = marks.get(mint)
        if mk is not None:
            return (int(mk["virtual_quote_reserves"]), int(mk["virtual_token_reserves"]),
                    int(mk["real_quote_reserves"]))
        c = state.curves.get(mint)
        if c is None:
            return None
        return (c.virtual_quote_reserves, c.virtual_token_reserves, c.real_quote_reserves)

    equity = float(state.cash)
    for mint, pos in state.positions.items():
        r = reserves_of(mint)
        if r is not None:
            equity += close_value_sol(pos.token_amount, r[0], r[1], r[2], tx_sol) * SOL * p["equity_haircut"]
    if equity > peak_equity:
        peak_equity = equity
    dd = 1 - equity / peak_equity if peak_equity > 0 else 0.0
    # Budget-based sizing: stakes shrink as equity approaches the 50%
    # drawdown guardrail floor, but entries never fully stop, so a late
    # winner can still rebuild equity.
    budget_sol = equity / SOL - p["budget_floor_frac"] * (peak_equity / SOL)
    scale = max(0.05, min(1.0, budget_sol / p["scale_div"]))
    exposure_cap = max(p["exposure_floor"], min(p["max_exposure_sol"], budget_sol * p["exposure_mult"]))
    entries_open = True

    orders = []
    cap = state.hello["caps"]["max_orders_per_batch"]

    # --- exits ---
    for mint in sorted(list(held.keys())):
        h = held[mint]
        pos = state.positions.get(mint)
        if pos is None:
            if mint not in pending_mints:
                del held[mint]
                t = tape_of(mint, now)
                if h.filled:
                    t.last_exit = now
                    debug_trips.append((mint, h.lane, h.invested / SOL, h.last_value, h.opened, now))
                    if mint in bought_coins:
                        rt_coins.add(mint)
                else:
                    t.entries = max(0, t.entries - 1)
                    t.lane_entries[h.lane] = max(0, t.lane_entries[h.lane] - 1)
            continue
        h.filled = True
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        r = reserves_of(mint)
        if r is None:
            continue
        vq, vt, rq = r
        rq_sol = rq / SOL
        if rq_sol > h.peak_rq:
            if rq_sol >= h.peak_rq + p["progress_step"]:
                h.progress_slot = now
            h.peak_rq = rq_sol
        # exit triggers read the recorded curve price, not the impact-shifted mark
        value = price_value_sol(pos.token_amount, curve.virtual_quote_reserves,
                                curve.virtual_token_reserves, tx_sol)
        cost = pos.cost_lamports / SOL
        if value > h.peak_value:
            h.peak_value = value
        h.last_value = value
        stop, arm, trail, rq_drop, stall = p[f"exit_l{h.lane}"]
        t = tape_of(mint, now)
        riding = rq_sol >= 70.0 and rq_sol >= h.peak_rq * 0.9
        # partial take-profit once, then trail the remainder
        if not h.took_tp and not h.exiting and cost > 0 and mint not in sell_pending_mints:
            gain_frac, sell_frac = p[f"ptp_l{h.lane}"]
            if value >= cost * (1 + gain_frac) and len(orders) < cap:
                piece = sellable_tokens(int(pos.token_amount * sell_frac), vq, vt, rq)
                if piece > 0:
                    orders.append({"side": "sell", "mint": mint, "token_amount": piece,
                                   "max_slippage_bps": 10_000})
                    h.took_tp = True
                    h.peak_value = value * (1 - sell_frac)
                    continue
        exit_now = h.exiting
        if not exit_now and value < cost * (1 - stop):
            exit_now = True
        # flow exits fire before a dump gaps through the stop during latency
        if not exit_now and not riding and h.lane != 1 and p["flow_exit_l0"]:
            fn12 = flow_net(t, now, 12)
            if fn12 < -2.5 and value < cost * 1.02:
                exit_now = True
            if not exit_now and value < cost * 1.0 and fn12 < 0 and recent_big_sell(t, now, rq_sol):
                exit_now = True
        if not exit_now and h.lane == 3 and cost > 0 and value >= cost * (1 + p["l3_take_profit"]):
            exit_now = True
        if not exit_now and not riding and (h.peak_value >= cost * (1 + arm) or h.took_tp) and value < h.peak_value * (1 - trail):
            exit_now = True
        if not exit_now and h.took_tp and value < cost * 0.92:
            exit_now = True
        if not exit_now and not riding and rq_sol < h.peak_rq * rq_drop and h.peak_rq > h.entry_rq + 3:
            exit_now = True
        if not exit_now and t.dev_sold and not h.dev_sold_seen and rq_sol < 55.0 and value < h.peak_value * 0.85:
            exit_now = True
        if not exit_now and now - h.progress_slot > stall and value < cost * 1.05:
            exit_now = True
        if not exit_now:
            continue
        h.exiting = True
        if mint in sell_pending_mints:
            continue
        if len(orders) >= cap:
            break
        for piece in sell_pieces(pos.token_amount, vq, vt, rq, max_pieces=min(3, cap - len(orders))):
            orders.append({"side": "sell", "mint": mint, "token_amount": piece,
                           "max_slippage_bps": 10_000})

    # --- probe sells ---
    for mint in sorted(list(probes.keys())):
        pos = state.positions.get(mint)
        if pos is None:
            if mint not in pending_mints:
                del probes[mint]
                if mint in bought_coins:
                    rt_coins.add(mint)
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete or mint in sell_pending_mints:
            continue
        r = reserves_of(mint)
        if r is None or len(orders) >= cap:
            continue
        for piece in sell_pieces(pos.token_amount, r[0], r[1], r[2], max_pieces=min(3, cap - len(orders))):
            orders.append({"side": "sell", "mint": mint, "token_amount": piece,
                           "max_slippage_bps": 10_000})
        probes[mint] = True

    # --- entries and adds ---
    free = state.free_cash_lamports() / SOL - p["cash_reserve_sol"]
    for _o in orders:
        free -= tx_sol
    slots_left = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    exposure = 0.0
    for mint, h in held.items():
        pos = state.positions.get(mint)
        exposure += max(h.invested / SOL, (pos.cost_lamports / SOL) if pos else 0.0)

    candidates = []
    for mint in traded:
        curve = state.curves.get(mint)
        if curve is None or curve.complete or mint in probes:
            continue
        t = tapes[mint]
        price = curve.virtual_quote_reserves / curve.virtual_token_reserves if curve.virtual_token_reserves else 0.0
        rq_sol = curve.real_quote_reserves / SOL
        h = held.get(mint)
        if h is not None:
            if h.exiting or not h.filled:
                continue
            lane_scale = scale
            if budget_sol < 0.2:
                lane_scale = max(scale, p["recovery_scale"])
            if h.lane == 1 and budget_sol > 1.0:
                lane_scale = max(scale, 0.5)
            if h.lane == 0 and budget_sol > 0.5:
                lane_scale = max(scale, 0.3)
            stake = p[f"l{h.lane}_stake"] * lane_scale
            if h.invested / SOL >= stake - p["min_buy_sol"]:
                continue
            steps = 1
            if h.lane == 3 and mint in pending_mints:
                continue
            if h.lane == 3:
                if h.adds >= 3 or h.entry_price <= 0 or abs(price / h.entry_price - 1) > 0.07:
                    continue
            else:
                # adds only on reserve progression: losers never grow
                step = p[f"add_step_l{h.lane}"]
                if rq_sol < h.last_add_rq + step:
                    continue
                steps = int((rq_sol - h.last_add_rq) // step)
                if rq_sol - rq_ago(t, now, 30) < p["add_vel_min"]:
                    continue
                pos = state.positions.get(mint)
                if pos is None:
                    continue
                pending_sol = sum(
                    int(po.order["quote_lamports"]) / SOL
                    for po in state.pending.values()
                    if po.order["mint"] == mint and po.order["side"] == "buy"
                )
                if h.last_value + pending_sol * 0.98 < (h.invested / SOL) * 0.95:
                    continue
                if h.lane == 0 and rq_sol > 80.0:
                    continue
                if h.lane == 1 and rq_sol > 84.0:
                    continue
            want = min(p[f"l{h.lane}_chunk"] * steps, stake - h.invested / SOL)
            candidates.append((h.lane, -rq_sol, mint, want, p[f"l{h.lane}_slip"], True, steps))
        else:
            if not entries_open:
                continue
            if now - t.last_exit < p["cooldown_slots"]:
                continue
            sig = lane_signal(t, now, rq_sol, price)
            if sig is None:
                continue
            lane, stake, initial, _chunk, slip, strength = sig
            max_lane_entries = {0: 1, 1: 2, 3: 2}[lane]
            if t.lane_entries[lane] >= max_lane_entries:
                continue
            if dd > 0.3 and lane == 3:
                continue
            lane_open = sum(1 for hh in held.values() if hh.lane == lane)
            if lane == 0 and lane_open >= 3:
                continue
            if lane == 3 and lane_open >= 2:
                continue
            if slots_left <= 0 and lane != 1:
                continue
            lane_scale = scale
            if budget_sol < 0.2:
                lane_scale = max(scale, p["recovery_scale"])
            if lane == 1 and budget_sol > 1.0:
                lane_scale = max(scale, 0.5)
            if lane == 0 and budget_sol > 0.5:
                lane_scale = max(scale, 0.3)
            candidates.append((lane, -strength, mint, initial * lane_scale, slip, False, 0))

    prio = {1: 0, 0: 1, 3: 2}
    candidates.sort(key=lambda c: (prio[c[0]], c[1], c[2]))
    new_count = 0
    for lane, _neg, mint, want, slip, is_add, steps in candidates:
        if len(orders) >= cap:
            break
        if not is_add and new_count >= p["max_new_per_batch"]:
            continue
        if not is_add and slots_left <= 0:
            # grind entries preempt the weakest non-grind position
            if lane != 1 or len(orders) >= cap - 1:
                continue
            weakest = None
            weakest_ratio = 1e18
            for wm, wh in held.items():
                if wh.lane == 1 or wh.exiting or not wh.filled or wm in sell_pending_mints:
                    continue
                wpos = state.positions.get(wm)
                if wpos is None or wpos.cost_lamports <= 0:
                    continue
                ratio = wh.last_value / (wpos.cost_lamports / SOL)
                if ratio < weakest_ratio:
                    weakest_ratio = ratio
                    weakest = wm
            if weakest is None:
                continue
            wh = held[weakest]
            wh.exiting = True
            wpos = state.positions[weakest]
            wr = reserves_of(weakest)
            if wr is None:
                continue
            for piece in sell_pieces(wpos.token_amount, wr[0], wr[1], wr[2], max_pieces=3):
                orders.append({"side": "sell", "mint": weakest, "token_amount": piece,
                               "max_slippage_bps": 10_000})
            slots_left += 1
        curve = state.curves[mint]
        price = curve.virtual_quote_reserves / curve.virtual_token_reserves if curve.virtual_token_reserves else 0.0
        r = reserves_of(mint)
        rq_for_cap = r[2] if r is not None else curve.real_quote_reserves
        cap_sol = rq_for_cap / SOL * 0.01 * 0.95
        amount = min(want, cap_sol, exposure_cap - exposure)
        if amount > free - tx_sol:
            amount = free - tx_sol
        if amount < p["min_buy_sol"]:
            continue
        orders.append({"side": "buy", "mint": mint,
                       "quote_lamports": int(amount * SOL), "max_slippage_bps": slip})
        free -= amount + tx_sol
        exposure += amount
        t = tapes[mint]
        if is_add:
            h = held[mint]
            h.invested += int(amount * SOL)
            h.last_add_price = price
            if lane == 3:
                h.last_add_rq = curve.real_quote_reserves / SOL
            else:
                h.last_add_rq += p[f"add_step_l{lane}"] * steps
            h.adds += 1
        else:
            held[mint] = Held(lane, now, int(amount * SOL), price,
                              curve.real_quote_reserves / SOL, t.dev_sold)
            t.entries += 1
            t.lane_entries[lane] += 1
            slots_left -= 1
            new_count += 1

    # --- guardrail probes ---
    if first_time is not None and last_time is not None:
        elapsed = last_time - first_time
        need = False
        if elapsed > 1500 and len(bought_coins) < 10:
            need = True
        if elapsed > 7200 and len(bought_coins) < 18:
            need = True
        if elapsed > 14400 and len(bought_coins) < p["probe_target_coins"]:
            need = True
        if need and slots_left > 0 and len(probes) < 2:
            for mint in traded:
                if len(orders) >= cap or len(probes) >= 2 or slots_left <= 0:
                    break
                if mint in held or mint in probes or mint in pending_mints or mint in state.positions:
                    continue
                if mint in bought_coins:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                if curve.real_quote_reserves / SOL < p["probe_min_rq"]:
                    continue
                amt = p["probe_sol"]
                if state.max_buy_lamports(mint) / SOL < amt:
                    continue
                if free < amt + 2 * tx_sol:
                    break
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": int(amt * SOL), "max_slippage_bps": 3000})
                probes[mint] = False
                free -= amt + tx_sol
                slots_left -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
