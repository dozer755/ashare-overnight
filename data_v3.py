"""Build a point-in-time feature panel from validated BaoStock archives."""
from collections import defaultdict
from math import isfinite
import re

from backtest import sha
from collect import CACHE, END, START, read
from collect_v3 import PERIODS, path, stocks
from data_v2 import Panel, add_stock
from strategy_v3 import snapshot, volume_ratios


def sources(group):
    if group not in ('original', 'new', 'early'):
        raise ValueError('unknown cohort')
    early = group == 'early'
    info = {k: path('early', k) if early else k+'.csv.gz' for k in ('calendar', 'members')}
    info['industry'] = path('early' if early else 'new', 'industry')
    for code in stocks(group):
        for frequency in ('d', '30'):
            stem = code+'_'+frequency
            info[stem] = stem+'.csv.gz' if group == 'original' else path(group, stem)
    return info


def manifest(group):
    return {name: sha(CACHE/name) for name in sources(group).values()}


def industry_map(records, codes, asof):
    mapping = {}
    for r in records:
        code = r['code']
        if code not in codes:
            continue
        if not r['updateDate'] or r['updateDate'] > asof or code in mapping:
            raise ValueError('industry as-of or duplicate')
        match = re.match(r'^[A-Z]\d{2}', r['industry'])
        mapping[code] = match[0] if match else None
    if set(mapping) != set(codes):
        raise ValueError('missing industry snapshot')
    return mapping


def volumes(days, daily, minutes):
    normal = {x['date'] for x in daily if x['tradestatus'] == '1' and x['isST'] == '0'}
    values = {}
    for x in minutes:
        d = x['date']
        if d in normal and x['time'][8:12] == '1430':
            if d in values:
                raise ValueError('duplicate 14:30 bar')
            v = float(x['volume'] or 0)
            if isfinite(v) and v > 0:
                values[d] = v
    return volume_ratios(days, values)


def read_panel(group):
    files = sources(group)
    codes = stocks(group)
    start, end = (START, END) if group == 'original' else PERIODS[group]
    asof = start if group == 'early' else START
    if group == 'early':
        # All 30 intraday series start in 2020. Never fill earlier bars with daily data.
        start = '2020-01-02'
    days = [r['calendar_date'] for r in read(files['calendar'])
            if r['is_trading_day'] == '1' and start <= r['calendar_date'] <= end]
    if days != sorted(set(days)) or days[0] != start or days[-1] != end:
        raise ValueError('calendar mismatch')
    sectors = industry_map(read(files['industry']), codes, asof)
    data = Panel(days)
    ratios = defaultdict(dict)
    for code in codes:
        daily = [r for r in read(files[code+'_d']) if r['date'] >= start]
        intraday = [r for r in read(files[code+'_30']) if r['date'] >= start]
        add_stock(data, code, daily, intraday)
        if daily[-1]['date'] != end and code not in ('sh.600068', 'sz.000671'):
            raise ValueError(code+' verify end of daily series')
        if data.audit[code]['missing_prefix'] > 10 or data.audit[code]['missing_terminal'] > 10:
            raise ValueError(code+' incomplete intraday series')
        for d, ratio in volumes(days, daily, intraday).items():
            ratios[d][code] = ratio
    views = {d: snapshot([pt.signal for pt in data.points[d]], ratios[d], sectors) for d in days}
    quality = dict(stocks=data.audit, groups=len(set(sectors.values())-{None}),
                   covered=sum(bool(x) for x in sectors.values()),
                   bars=sum(x['bars'] for x in data.audit.values()),
                   eligible=sum(len(v.candidates) for v in views.values()),
                   with_peers=sum(c.peers > 0 for v in views.values() for c in v.candidates),
                   small_pool_days=sum(v.size < 10 for v in views.values()))
    return data, views, quality
