"""Research-only v3. Keep features separate from today's close and tomorrow's data."""
from collections import defaultdict, deque
from dataclasses import dataclass
from itertools import product
from math import isfinite
from statistics import median

from strategy import Signal, rank
from strategy_v2 import Morning, simulate_one

RULES = tuple(f'{style}-{a}{b}{c}' for style in ('pullback', 'rise')
              for a, b, c in product((0, 1), repeat=3))
BASE = 'v2'


@dataclass(frozen=True, slots=True)
class Candidate:
    signal: Signal
    ratio: float
    peers: int
    industry_move: float | None


@dataclass(frozen=True, slots=True)
class Snapshot:
    size: int
    breadth: float
    recent: float
    universe: tuple
    candidates: tuple


def volume_ratios(days, observations):
    """Use exactly the preceding 20 sessions, resetting on missing or halted bars."""
    prior = deque(maxlen=20)
    ratios = {}
    for day in days:
        current = observations.get(day)
        if current is None or not isfinite(current) or current <= 0:
            prior.clear()
            continue
        if len(prior) == prior.maxlen:
            ratios[day] = current / median(prior)
        prior.append(current)
    return ratios


def snapshot(signals, ratios, industries):
    group = defaultdict(list)
    n = len(signals)
    if len({s.symbol for s in signals}) != n:
        raise ValueError('duplicate stock')
    for s in signals:
        key = industries.get(s.symbol)
        if key:
            group[key].append(s)
    candidates = []
    for s in signals:
        ratio = ratios.get(s.symbol)
        if (s.price < 10 or s.spread > .06 or ratio is None
                or not isfinite(ratio) or ratio <= 0):
            continue
        peers = [p.change for p in group.get(industries.get(s.symbol), ())
                 if p.symbol != s.symbol]
        candidates.append(Candidate(s, ratio, len(peers), median(peers) if peers else None))
    return Snapshot(n, sum(s.change > 0 for s in signals)/max(1, n),
                    sum(s.last > 0 for s in signals)/max(1, n), tuple(signals), tuple(candidates))


def alternatives(rule):
    if rule not in RULES:
        raise ValueError(rule)
    style, flags = rule.split('-')
    arms = {'baseline': BASE, 'selected': rule}
    for index, label in enumerate(('industry', 'volume', 'market')):
        changed = flags[:index]+str(1-int(flags[index]))+flags[index+1:]
        arms[label] = style+'-'+changed
    arms['all_on'] = style+'-111'
    return arms


def choose(view, rule):
    if rule == BASE:
        values = [(v, s.symbol, s) for s in view.universe if (v := rank(s, 'pullback')) is not None]
        return max(values, key=lambda x: x[:2])[2] if values else None
    if rule not in RULES:
        raise ValueError(rule)
    style, flags = rule.split('-')
    industry, volume, market = (flag == '1' for flag in flags)
    if view.size < 10 or (market and (view.breadth < .45 or view.recent < .40)):
        return None
    rated = []
    for c in view.candidates:
        if industry and (c.industry_move is None or c.industry_move <= 0):
            continue
        s = c.signal
        if style == 'pullback':
            score = rank(s, style)
            if score is None or (volume and c.ratio > 1):
                continue
        else:
            if (not (.005 <= s.change <= .04 and .002 <= s.last <= .015 and s.position >= .70)
                    or (volume and c.ratio < 1.2)):
                continue
            score = s.change+s.last
        rated.append((score, s.symbol, s))
    return max(rated, key=lambda x: x[:2])[2] if rated else None


def simulate(days, data, views, rule):
    rows = []
    for day, tomorrow in zip(days, days[1:]):
        signal = choose(views[day], rule)
        if signal is None:
            continue
        key = tomorrow, signal.symbol
        row = simulate_one(signal, day, tomorrow, data.sessions[day, signal.symbol],
                           data.sessions.get(key), data.mornings.get(key, Morning(0, 0)), 'time')
        rows.append(row)
    return rows
