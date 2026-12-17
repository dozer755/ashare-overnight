"""Attach point-in-time features and keep the future execution data separate."""
from collections import defaultdict, deque
from dataclasses import dataclass

from backtest import sha
from collect import CACHE, END, read
from collect_v4 import SPANS, path as previous_path, references, stocks
from collect_v5 import START, evaluation_symbols, path
from data_v2 import Panel, add_stock, observation
from model_v5 import History, features, past
from strategy import Bar, Signal
from strategy_v4 import Point as BaselinePoint, Quote, scores

# Last cached daily record, verified against the exchange-status data in BaoStock.
LAST_DAILY = {('original','sh.600068'):'2021-09-13', ('new','sh.601989'):'2025-09-04'}

def inputs(group):
    if group not in ('original','early','new'):
        raise ValueError(group)
    names = evaluation_symbols() if group=='new' else stocks(group)
    start,end = (START,END) if group=='new' else SPANS[group]
    source = path if group=='new' else lambda code,freq: previous_path(group,code,freq)
    return names,start,end,source


def manifest(group):
    names,_,_,source = inputs(group)
    paths = set(references(group))
    paths.update(source(c,f) for c in names for f in ('30','d'))
    return {f:sha(CACHE/f) for f in sorted(paths)}


def histories(series):
    history = deque(maxlen=20)
    values = {}
    for row in series:
        values[row['date']] = past(history)
        history.append(observation(row))
    return values


def morning(mins):
    values = {}
    for row in mins:
        if row['time'][8:12]=='1100':
            bar = Bar('1100',*(float(row.get(k) or 0) for k in ('open','high','low','close','volume')))
            if bar.valid():
                values[row['date']] = Quote(0,bar.op)
    return values


@dataclass(frozen=True, slots=True)
class HistoricalPoint:
    signal: Signal
    history: History | None


def load(group):
    names,start,end,source = inputs(group)
    calendar = [x['calendar_date'] for x in read(references(group)[0])
                if x['is_trading_day']=='1' and start<=x['calendar_date']<=end]
    if not calendar or calendar != sorted(set(calendar)) or (calendar[0],calendar[-1])!=(start,end):
        raise ValueError('calendar mismatch')
    panel = Panel(calendar)
    history, quotes = {}, {}
    baseline = defaultdict(list)
    for code in names:
        daily = read(source(code,'d'))
        intraday = read(source(code,'30'))
        add_stock(panel,code,daily,intraday)
        if daily[-1]['date']!=LAST_DAILY.get((group,code),end):
            raise ValueError(f'{code}: check end of daily history')
        if max(panel.audit[code]['missing_prefix'],panel.audit[code]['missing_terminal'])>10:
            raise ValueError(f'{code}: missing intraday bars')
        history[code] = histories(daily)
        quotes.update({(d,code):q for d,q in morning(intraday).items()})
        # The v4 baseline ranks relative strength and uses 60 prior normal observations.
        count = 0
        for row in daily:
            if count >= 60:
                baseline[row['date']].append(code)
            count = count+1 if observation(row) is not None else 0
    points, picks = {}, {}
    ready = {d:set(c) for d,c in baseline.items()}
    for day in calendar:
        raw = panel.points.get(day,[])
        points[day] = features([HistoricalPoint(p.signal,history[p.signal.symbol][day]) for p in raw])
        eligible = ready.get(day,set())
        picks[day] = scores([BaselinePoint(p.signal,0 if p.signal.symbol in eligible else None)
                             for p in raw])['strength']
    return panel,points,quotes,picks
