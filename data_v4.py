"""Use the existing bar validator and compute features from older daily data."""
from collections import defaultdict, deque

from backtest import sha
from collect import CACHE, read
from collect_v4 import SPANS, path, references, stocks
from data_v2 import Panel, add_stock, observation
from strategy import Bar
from strategy_v4 import Point, Quote, overnight_edge, scores


def manifest(group):
    files = list(references(group))
    files.extend(path(group, c, f) for c in stocks(group) for f in ('d', '30'))
    return {f:sha(CACHE/f) for f in files}


def annotate(days, daily, mins):
    history = deque(maxlen=60)
    edge = {}
    brackets = defaultdict(dict)
    for row in daily:
        day = row['date']
        edge[day] = overnight_edge(history)
        obs = observation(row)
        history.append(obs[1] if obs else None)
    for row in mins:
        slot = row['time'][8:12]
        if slot not in ('1030', '1100'):
            continue
        bar = Bar(slot, *(float(row.get(k) or 0) for k in
                          ('open', 'high', 'low', 'close', 'volume')))
        if bar.valid():
            brackets[row['date']][slot] = bar.op
    morning = {d:Quote(brackets[d].get('1030',0), brackets[d].get('1100',0)) for d in days}
    return edge, morning


def load(group):
    start, end = SPANS[group]
    calendar = read(references(group)[0])
    days = [r['calendar_date'] for r in calendar if r['is_trading_day']=='1'
            and start <= r['calendar_date'] <= end]
    if days != sorted(set(days)) or days[0] != start or days[-1] != end:
        raise ValueError('calendar mismatch')
    panel = Panel(days)
    all_edges, all_quotes = {}, {}
    codes = stocks(group)
    for code in codes:
        daily = read(path(group, code, 'd'))
        mins = read(path(group, code, '30'))
        add_stock(panel, code, daily, mins)
        if daily[-1]['date'] != end and not (group=='original' and code=='sh.600068'):
            raise ValueError(code+' inspect source end date')
        if max(panel.audit[code]['missing_prefix'],panel.audit[code]['missing_terminal']) > 10:
            raise ValueError(code+' incomplete half-hour history')
        edge, morning = annotate(days, daily, mins)
        all_edges[code] = edge
        all_quotes.update({(d,code):q for d,q in morning.items()})
    selections = {d:scores([Point(p.signal, all_edges[p.signal.symbol][d]) for p in panel.points[d]])
                  for d in days}
    quality = dict(codes=len(codes), days=len(days), bars=sum(x['bars'] for x in panel.audit.values()),
                   stocks=panel.audit)
    return panel, selections, all_quotes, quality
