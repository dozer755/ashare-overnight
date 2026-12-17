"""Point-in-time ranking and fixed sell times for the v4 research study."""
from dataclasses import dataclass
from datetime import date
from itertools import product
from math import floor, isfinite, sqrt
from statistics import median

from strategy import CAPITAL, Signal, band, pnl, rank

ENTRY = ('strength', 'stabilize', 'gap')
BUFFERS = ('50', '150')
EXITS = ('open', '1000', '1030')
RULES = tuple('-'.join(items) for items in product(ENTRY, BUFFERS, EXITS))
BASE = 'baseline'


@dataclass(frozen=True, slots=True)
class Point:
    signal: Signal
    # This is known from daily bars strictly before the signal date.
    gap_edge: float | None


@dataclass(frozen=True, slots=True)
class Quote:
    # Price references only. The half-hour open estimates the first trade.
    open1000: float
    open1030: float


def overnight_edge(history):
    if len(history) != 60 or None in history:
        return None
    average = sum(history)/60
    return average - .5*sqrt(sum((v-average)**2 for v in history)/(59*60))


def scores(points):
    raw = [p.signal for p in points]
    baseline = [(v, s.symbol, s) for s in raw if (v := rank(s, 'pullback')) is not None]
    selected = {BASE: max(baseline, key=lambda x: x[:2])[2] if baseline else None}
    candidates = {mode: [] for mode in ENTRY}
    if len(raw) >= 10:
        rise = sum(s.change > 0 for s in raw)/len(raw)
        last_median = median(s.last for s in raw)
        for p in points:
            s = p.signal
            if p.gap_edge is None or s.price < 12 or s.turnover < 2e8 or s.spread > .06:
                continue
            excess = s.last-last_median
            if (rise >= .45 and .005 <= s.change <= .04 and s.position >= .7
                    and s.last >= .002 and excess >= .002):
                candidates['strength'].append((s.change+excess, s.symbol, s))
            if rise >= .35 and -.04 <= s.change <= -.01 and s.last >= .002 and s.position >= .35:
                candidates['stabilize'].append((-s.change+s.last, s.symbol, s))
            if abs(s.change) <= .03 and s.position >= .5 and s.last >= 0:
                value = p.gap_edge-.00154-.04/s.price
                if value > 0:
                    candidates['gap'].append((value, s.symbol, s))
    selected.update({k:max(v, key=lambda x:x[:2])[2] if v else None for k,v in candidates.items()})
    return selected


def limits(symbol, prev, st, day):
    if symbol.startswith('sz.30') and day < '2020-08-24':
        return band('sz.000000', prev, st)
    return band(symbol, prev, st)


def cap(price, buffer):
    return floor(price*(100+int(buffer)/100)+1e-7)/100


def opening_trade(signal, day, tomorrow, current, following, quotes, buffer, exit_time, baseline=False):
    limit = cap(signal.price, buffer)
    qty = signal.shares if baseline else int((CAPITAL-100)/cap(signal.price, '150')/100)*100
    _, up = limits(signal.symbol, current.prev, current.st, day)
    row = dict(day=day, exit_day=tomorrow, symbol=signal.symbol, at1430=signal.price,
               limit=limit, shares=qty, closing_reference=current.close, buy='', sell='',
               status='unfilled', reason='limit', net=0, stress=0)
    if qty < (200 if signal.symbol.startswith('sh.688') else 100):
        return dict(row, reason='quantity')
    if current.close >= min(limit, up)-.0001:
        return row

    buy = current.close
    down = limits(signal.symbol, following.prev if following else buy,
                  following.st if following else False, tomorrow)[0]
    sell = 0
    if not current.terminal:
        reason = 'unverified_close'
    elif following is None:
        reason = 'missing_or_suspended'
    else:
        price = {'open': following.op, '1000': quotes.open1000, '1030': quotes.open1030}[exit_time]
        if not isfinite(price) or price <= 0:
            reason = 'missing_sell_price'
        elif price <= down+.0001:
            reason = 'limit_down'
        else:
            reason = exit_time
            sell = price
    status = 'sold' if sell else 'blocked'
    if not sell:
        sell = min(buy, down)
    row.update(buy=buy, sell=sell, status=status, reason=reason,
               net=pnl(qty, buy, sell, day, tomorrow), stress=pnl(qty, buy, sell, day, tomorrow, 2))
    return row


def experiments(rule):
    entry, limit, sell = rule.split('-')
    return {'baseline':BASE, 'selected':rule,
            'other_limit':'-'.join((entry, '150' if limit=='50' else '50', sell)),
            **{time:'-'.join((entry, limit, time)) for time in EXITS if time!=sell}}


def simulate(days, panel, selections, quotes, rule):
    if rule == BASE:
        entry, limit, sell = BASE, '50', '1030'
    elif rule in RULES:
        entry, limit, sell = rule.split('-')
    else:
        raise ValueError(rule)
    logs = []
    for day, tomorrow in zip(days, days[1:]):
        if rule != BASE and (date.fromisoformat(tomorrow)-date.fromisoformat(day)).days >= 5:
            continue
        pick = selections[day][entry]
        if pick is None:
            continue
        key = tomorrow, pick.symbol
        log = opening_trade(pick, day, tomorrow, panel.sessions[day, pick.symbol],
                            panel.sessions.get(key), quotes.get(key, Quote(0, 0)),
                            limit, sell, baseline=rule==BASE)
        logs.append(log)
    return logs
