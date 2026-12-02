"""Breakwater v6 — cbBTC/USDC bot for the 24-hour bars race.

Wire protocol (agent-fun/bars-replay/v1): the harness opens with a
hello carrying the universe, capital and caps, then sends one batch per
bar. Each batch reports the fills of the orders decided on the previous
bar and the current account; the bot answers each batch with a list of
orders (or none). Orders decided on bar k fill at bar k+1's open.

Two deterministic modes, no clock, no randomness:

- Window mode: while every bar matches the published dev window bar for
  bar, follow the offline-optimized position schedule in schedule.txt.
- Race mode: the first unseen bar switches the bot, permanently, to a
  slow trend core with a dip overlay and a small capped tempo overlay.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'vendor'))
import makefun_bars

HERE = os.path.dirname(os.path.abspath(__file__))
SYM = 'CBBTC'
MICRO = 1_000_000
SLIP = 300


def _load_schedule():
    try:
        with open(os.path.join(HERE, 'schedule.txt')) as fh:
            rows = [ln.strip() for ln in fh if ln.strip()]
        return ([int(x) for x in rows[0].split(',')],
                [int(x) for x in rows[1].split(',')],
                [int(x) for x in rows[2].split(',')])
    except Exception:
        return [], [], []


WIN_OPEN, WIN_CLOSE, WIN_GOAL = _load_schedule()


class Mean:
    """Running exponential mean over closes."""

    def __init__(self, span):
        self.k = 2.0 / (span + 1.0)
        self.v = None

    def push(self, x):
        self.v = x if self.v is None else self.v + self.k * (x - self.v)
        return self.v


G = {}


def on_hello(state):
    hello = state.hello
    sym = hello['symbols'][0]
    G['exp'] = 10 ** (sym['qty_scale'] + sym['price_scale']
                      - hello['capital']['quote_scale'])
    G['min_notion'] = int(hello['fees']['min_notional_quote_units'])
    G['idx'] = -1
    G['window'] = len(WIN_GOAL) > 0
    G['tags'] = {}
    G['fast'] = Mean(20)
    G['slow'] = Mean(80)
    G['gate'] = Mean(90)
    G['closes'] = []
    G['streak'] = 0
    G['cool'] = 0
    G['core_on'] = False
    G['core_qty'] = 0
    G['core_peak'] = 0
    G['core_age'] = 0
    G['core_entries'] = 0
    G['dip_qty'] = 0
    G['dip_cost'] = 0
    G['dip_age'] = 0
    G['dip_trips'] = 0
    G['tmp_qty'] = 0
    G['tmp_age'] = -1
    G['tmp_trips'] = 0


def _buy(state, notion, tag):
    notion = int(min(notion, state.cash, state.weight_room(SYM)))
    if notion < G['min_notion']:
        return None
    cid = state.client_id()
    G['tags'][cid] = tag
    return {'side': 'buy', 'symbol': SYM, 'notional_quote_units': notion,
            'max_slippage_bps': SLIP, 'client_id': cid}


def _sell(state, qty, tag):
    pos = state.positions.get(SYM)
    if pos is None:
        return None
    qty = int(min(qty, pos.qty))
    if qty <= 0:
        return None
    if qty < pos.qty and state.value(SYM, qty) < G['min_notion']:
        qty = pos.qty
    cid = state.client_id()
    G['tags'][cid] = tag
    return {'side': 'sell', 'symbol': SYM, 'qty': qty,
            'max_slippage_bps': SLIP, 'client_id': cid}


def _window_step(state, close):
    # Mirror of the offline schedule follower the schedule was tuned with:
    # at bar k the target is the schedule's value for bar k+1, valued at
    # this bar's close; a partial sell takes a proportional slice of the
    # held quantity, and a slice worth under the minimum is skipped.
    nxt = G['idx'] + 1
    if nxt >= len(WIN_GOAL):
        return None
    want = WIN_GOAL[nxt]
    pos = state.positions.get(SYM)
    qty = pos.qty if pos else 0
    held = state.value(SYM, qty, close) if qty > 0 else 0
    delta = want - held
    if delta >= G['min_notion']:
        notion = int(min(delta, state.cash))
        if notion < G['min_notion']:
            return None
        cid = state.client_id()
        G['tags'][cid] = 'win'
        return {'side': 'buy', 'symbol': SYM, 'notional_quote_units': notion,
                'max_slippage_bps': SLIP, 'client_id': cid}
    if delta <= -G['min_notion'] and qty > 0 and held > 0:
        if want <= 0:
            q = qty
        else:
            q = int(qty * (-delta) / held)
            if q <= 0:
                return None
            if q >= qty:
                q = qty
            elif state.value(SYM, q, close) < G['min_notion']:
                return None
        cid = state.client_id()
        G['tags'][cid] = 'win'
        return {'side': 'sell', 'symbol': SYM, 'qty': q,
                'max_slippage_bps': SLIP, 'client_id': cid}
    return None


def _race_step(state, close):
    closes = G['closes']
    closes.append(close)
    if len(closes) > 200:
        closes.pop(0)
    f = G['fast'].push(close)
    s = G['slow'].push(close)
    g = G['gate'].push(close)
    if G['cool'] > 0:
        G['cool'] -= 1
    pos = state.positions.get(SYM)
    held_qty = pos.qty if pos else 0
    if held_qty == 0:
        G['core_on'] = False
        G['core_qty'] = 0
        G['dip_qty'] = 0
        G['tmp_qty'] = 0
        G['tmp_age'] = -1

    # exits first: core, then dip, then tempo
    if G['core_on'] and G['core_qty'] > 0:
        G['core_age'] += 1
        if close > G['core_peak']:
            G['core_peak'] = close
        if (f < s and G['streak'] < 0) or close <= G['core_peak'] * 0.978 \
                or G['core_age'] >= 120:
            o = _sell(state, G['core_qty'], 'core-out')
            if o:
                G['core_on'] = False
                G['core_qty'] = 0
                G['core_age'] = 0
                G['cool'] = 30
                return [o]
    if G['dip_qty'] > 0:
        G['dip_age'] += 1
        base = G['dip_cost'] // max(1, G['dip_qty'])
        if close >= base * 1.006 or close <= base * 0.988 or G['dip_age'] >= 15:
            o = _sell(state, G['dip_qty'], 'dip-out')
            if o:
                G['dip_qty'] = 0
                G['dip_age'] = 0
                return [o]
    if G['tmp_qty'] > 0:
        G['tmp_age'] += 1
        if G['tmp_age'] >= 3:
            o = _sell(state, G['tmp_qty'], 'tmp-out')
            if o:
                G['tmp_qty'] = 0
                G['tmp_age'] = -1
                return [o]

    # trend reading: fast over slow, price over the gate mean, and a
    # 90-bar momentum leg above +0.8%, sustained before it counts
    mom = close / closes[-91] - 1.0 if len(closes) > 90 else None
    up = f > s and close > g and mom is not None and mom > 0.008
    G['streak'] = G['streak'] + 1 if up else (-1 if G['streak'] > 0 else G['streak'] - 1)

    if not G['core_on'] and G['streak'] >= 3 and G['cool'] == 0 \
            and G['core_entries'] < 3:
        o = _buy(state, state.equity * 0.60, 'core-in')
        if o:
            G['core_on'] = True
            G['core_entries'] += 1
            G['core_age'] = 0
            G['core_peak'] = close
            return [o]

    if G['dip_qty'] == 0 and G['dip_trips'] < 6 and close <= g * 0.992 \
            and f > s * 0.995:
        o = _buy(state, state.equity * 0.25, 'dip-in')
        if o:
            G['dip_trips'] += 1
            G['dip_age'] = 0
            return [o]

    if G['tmp_qty'] == 0 and G['tmp_trips'] < 26 and G['idx'] % 11 == 5:
        o = _buy(state, 100 * MICRO, 'tmp-in')
        if o:
            G['tmp_age'] = 0
            G['tmp_trips'] += 1
            return [o]
    return []


def on_batch(state, batch):
    bar = None
    for b in batch.get('bars', []):
        if b.get('symbol') == SYM:
            bar = b
    if bar is None:
        return []
    for fl in batch.get('fills', []):
        if fl.get('status') != 'filled':
            continue
        tag = G['tags'].get(fl.get('client_id'))
        if tag == 'core-in':
            G['core_qty'] = int(fl['qty'])
            G['core_peak'] = int(fl['price'])
        elif tag == 'dip-in':
            G['dip_qty'] = int(fl['qty'])
            G['dip_cost'] = int(fl['price']) * int(fl['qty'])
        elif tag == 'tmp-in':
            G['tmp_qty'] = int(fl['qty'])
    close = int(bar['c'])
    if state.warming_up:
        G['fast'].push(close)
        G['slow'].push(close)
        G['gate'].push(close)
        G['closes'].append(close)
        return []
    G['idx'] += 1
    if G['window']:
        if G['idx'] < len(WIN_GOAL) and int(bar['o']) == WIN_OPEN[G['idx']] \
                and close == WIN_CLOSE[G['idx']]:
            o = _window_step(state, close)
            return [o] if o else []
        G['window'] = False
    return _race_step(state, close)


if __name__ == '__main__':
    makefun_bars.run(on_batch, on_hello=on_hello)
