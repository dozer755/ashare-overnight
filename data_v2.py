"""Offline market panel. Training and external symbols are read in separate passes."""
from collections import defaultdict, deque
from dataclasses import dataclass, field
from math import isfinite

from backtest import Session, sha
from collect import CACHE, END, START, pool, read
from collect_v2 import SINCE, external, filename
from strategy import Bar, SLOTS, snapshot
from strategy_v2 import Morning, Point, prior


@dataclass
class Panel:
    days: list
    points: dict = field(default_factory=lambda: defaultdict(list))
    sessions: dict = field(default_factory=dict)
    mornings: dict = field(default_factory=dict)
    audit: dict = field(default_factory=dict)


def observation(row):
    if row['tradestatus'] != '1' or row['isST'] != '0':
        return None
    ref, op, close, amount = (float(row[k] or 0) for k in ('preclose', 'open', 'close', 'amount'))
    if not all(isfinite(x) and x > 0 for x in (ref, op, close, amount)):
        return None
    return close/ref-1, op/ref-1, amount


def add_stock(panel, code, raw, minutes):
    if [r['date'] for r in raw] != panel.days[:len(raw)] or not raw:
        raise ValueError(code+' invalid daily dates')
    if any(r['code'] != code for r in raw):
        raise ValueError(code+' invalid daily symbol')
    by_day = {r['date']: {} for r in raw}
    for r in minutes:
        day, stamp = r['date'], r['time']
        slot = stamp[8:12]
        if (r['code'] != code or day not in by_day or stamp != day.replace('-', '')+slot+'00000'
                or slot not in SLOTS+('1500',) or slot in by_day[day]):
            raise ValueError((code, day, stamp))
        by_day[day][slot] = Bar(slot, *(float(r[f] or 0) for f in
                                        ('open', 'high', 'low', 'close', 'volume')))
    history = deque(maxlen=20)
    audit = dict(days=len(raw), last=raw[-1]['date'], bars=len(minutes), suspended=0,
                 missing_prefix=0, missing_terminal=0, eligible=0, prior_available=0)
    for r in raw:
        day = r['date']
        if r['tradestatus'] != '1':
            history.append(None)
            audit['suspended'] += 1
            continue
        prev = float(r['preclose'])
        st = r['isST'] == '1'
        if r['isST'] not in ('0', '1') or not isfinite(prev) or prev <= 0:
            raise ValueError((day, code, 'reference'))
        bars = by_day[day]
        prefix = [bars[k] for k in SLOTS if k in bars]
        complete = len(prefix) == 7 and all(b.valid() for b in prefix)
        if not complete:
            audit['missing_prefix'] += 1
        elif not st:
            signal = snapshot(code, prev, prefix)
            if signal:
                features = prior(history)
                panel.points[day].append(Point(signal, features))
                audit['eligible'] += 1
                audit['prior_available'] += int(features is not None)
        # Today's full-session fields are used for fills and future signals only.
        history.append(observation(r))
        op, close = float(r['open']), float(r['close'])
        if not all(isfinite(x) and x > 0 for x in (op, close)):
            raise ValueError((day, code, 'auction price'))
        terminal = ('1500' in bars and bars['1500'].valid()
                    and float(r['low']) <= close <= float(r['high']))
        audit['missing_terminal'] += int(not terminal)
        panel.sessions[day, code] = Session(prev, op, close, st,
                                             max(b.high for b in prefix) if complete else 0, terminal)
        first, scheduled = bars.get('1000'), bars.get('1100')
        panel.mornings[day, code] = Morning(first.high if first and first.valid() else 0,
                                               scheduled.op if scheduled and scheduled.valid() else 0)
    panel.audit[code] = audit


def manifest(new):
    codes = external() if new else pool()
    paths = ['calendar.csv.gz', 'members.csv.gz']
    paths.extend(filename(c, f) if new else f'{c}_{f}.csv.gz'
                 for c in codes for f in ('d', '30'))
    return {p: sha(CACHE/p) for p in paths}


def load(new=False):
    start = SINCE if new else START
    days = [r['calendar_date'] for r in read('calendar.csv.gz')
            if r['is_trading_day'] == '1' and start <= r['calendar_date'] <= END]
    if days != sorted(set(days)) or days[0] != start or days[-1] != END:
        raise ValueError('calendar')
    panel = Panel(days)
    codes = external() if new else pool()
    if len(set(codes)) != (30 if new else 60):
        raise ValueError('universe size')
    for code in codes:
        d, m = [filename(code, f) if new else f'{code}_{f}.csv.gz' for f in ('d', '30')]
        add_stock(panel, code, read(d), read(m))
        # The known delisted security remains in v1 up to its final date.
        if panel.audit[code]['last'] != END and code != 'sh.600068':
            raise ValueError(code+' check for delisting or incomplete download')
    return panel
