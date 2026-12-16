"""Research-only entry and exit rules. No network or notification dependencies."""
from dataclasses import dataclass
from itertools import product
from math import prod, sqrt

from backtest import Session, trade
from strategy import Signal, band, pnl, rank, target

ENTRIES = ('pullback', 'trend', 'gap', 'recover')
MARKETS = ('all', 'broad')
EXITS = ('time', 'tp50', 'tp100')
RULES = ['-'.join(x) for x in product(ENTRIES, MARKETS, EXITS)]
BASE = 'pullback-tp50'
EARLY = 'pullback-all-tp50'


@dataclass(frozen=True, slots=True)
class Prior:
    momentum: float
    vol: float
    mean_gap: float
    gap_se: float
    mean_value: float


@dataclass(frozen=True, slots=True)
class Point:
    signal: Signal
    history: Prior | None


@dataclass(frozen=True, slots=True)
class Morning:
    first_high: float
    scheduled_open: float


def prior(history):
    """The caller appends today's observation only AFTER calling this function."""
    if len(history) != 20 or None in history:
        return None
    returns, gaps, values = zip(*history)
    avg = sum(returns)/20
    gap = sum(gaps)/20
    vol = sqrt(sum((x-avg)**2 for x in returns)/20)
    se = sqrt(sum((g-gap)**2 for g in gaps)/(20*19))
    return Prior(prod(1+x for x in returns)-1, vol, gap, se, sum(values)/20)


def score(pt, entry):
    s, h = pt.signal, pt.history
    if entry == 'pullback':
        return rank(s, 'pullback')
    if h is None:
        return None
    if entry == 'trend':
        if (h.momentum > 0 and h.vol <= .03 and .005 <= s.change <= .04
                and s.position >= .65 and s.turnover >= .8*h.mean_value):
            return h.momentum/max(.005, h.vol)
    elif entry == 'gap':
        if h.mean_gap > 0 and abs(s.change) <= .03 and s.position >= .5 and s.price >= 10:
            return h.mean_gap - .5*h.gap_se - .02/s.price
    elif entry == 'recover':
        if (h.momentum > 0 and -.04 <= s.change <= -.005
                and s.last >= .002 and s.position >= .35):
            return -s.change+s.last
    else:
        raise ValueError(entry)
    return None


def pick(points, entry, market):
    if market not in MARKETS or entry not in ENTRIES:
        raise ValueError((entry, market))
    if market == 'broad' and (len(points) < 10 or
                              2*sum(pt.signal.change > 0 for pt in points) < len(points)):
        return None
    rated = [(v, pt.signal.symbol, pt.signal) for pt in points
             if (v := score(pt, entry)) is not None]
    return max(rated, key=lambda t: t[:2])[2] if rated else None


def exit_price(buy, following: Session, morning: Morning, mode):
    if mode not in EXITS:
        raise ValueError(mode)
    if mode != 'time':
        limit = target(buy, mode)
        if following.op > limit+.0001:
            return following.op, 'auction'
        if not morning.first_high:
            return 0, 'missing_first_bar'
        if morning.first_high > limit+.0001:
            return limit, 'morning_target'
    if not morning.scheduled_open:
        return 0, 'missing_scheduled_bar'
    return morning.scheduled_open, 'scheduled'


def simulate_one(signal, day, tomorrow, current, following, morning, mode):
    # Share the original admission and blocked-exit logic, never its open-price
    # decision. An opening limit-down can still be tradable later in the morning.
    if not current.terminal or following is None:
        return trade(signal, day, tomorrow, current, following, 'open')
    _, up = band(signal.symbol, current.prev, current.st)
    if current.close >= min(signal.limit, up)-.0001:
        return trade(signal, day, tomorrow, current, following, 'open')
    buy = current.close
    sell, reason = exit_price(buy, following, morning, mode)
    down, _ = band(signal.symbol, following.prev, following.st)
    blocked = sell <= down+.0001
    if blocked:
        if sell:
            reason = 'limit_down'
        sell = min(buy, down)
    return dict(day=day, exit_day=tomorrow, symbol=signal.symbol, at1430=signal.price,
                limit=signal.limit, shares=signal.shares, buy=buy, sell=sell,
                status='blocked' if blocked else 'sold', reason=reason,
                net=pnl(signal.shares, buy, sell, day, tomorrow),
                stress=pnl(signal.shares, buy, sell, day, tomorrow, 2))


def simulate(days, data, rule):
    if rule == BASE:
        entry, market, mode = 'pullback', 'all', 'v1'
    elif rule in RULES:
        entry, market, mode = rule.split('-')
    else:
        raise ValueError(rule)
    rows = []
    for day, tomorrow in zip(days, days[1:]):
        selected = pick(data.points.get(day, []), entry, market)
        if not selected:
            continue
        key = (tomorrow, selected.symbol)
        current = data.sessions[day, selected.symbol]
        following = data.sessions.get(key)
        if mode == 'v1':
            row = trade(selected, day, tomorrow, current, following, 'tp50')
        else:
            row = simulate_one(selected, day, tomorrow, current, following,
                               data.mornings.get(key, Morning(0, 0)), mode)
        rows.append(row)
    return rows
