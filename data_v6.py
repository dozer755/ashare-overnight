"""Stream each security separately. Signal generation has no access to exit prices."""
from collections import Counter, defaultdict, deque
from dataclasses import asdict
from math import isfinite

from backtest import sha
from collect import CACHE, read
from collect_v6 import CALENDAR, MEMBERS, days, detail, path, symbols
from strategy import SLOTS
from strategy_v6 import Bar, NextDay, Order, Prior, Snapshot, band, candidate, choose, execute, ARMS

HALF_SLOTS = SLOTS+('1500',)
FIVE_SLOTS = tuple(f'{minute//60:02d}{minute%60:02d}'
                   for start in (570, 780) for minute in range(start+5, start+121, 5))


def fen(value):
    f = float(value or 0)*100
    if not isfinite(f) or abs(f-round(f)) > 1e-5:
        raise ValueError('price not in fen')
    return round(f)


def parse_bar(row):
    volume = float(row['volume'] or 0)
    if not volume.is_integer():
        raise ValueError('volume is not in shares')
    return Bar(*(fen(row[k]) for k in ('open', 'high', 'low', 'close')), int(volume))


def by_date(code, rows, allowed_days, slots):
    output = defaultdict(dict)
    for row in rows:
        day, stamp = row['date'], row['time']
        slot = stamp[8:12]
        if (row['code'] != code or day not in allowed_days or slot not in slots or
                stamp != day.replace('-', '')+slot+'00000' or slot in output[day]):
            raise ValueError((code, day, stamp, 'invalid or duplicate bar'))
        output[day][slot] = row
    return output


def prefix(day, code, ref, bars):
    if ref <= 0 or any(k not in bars for k in SLOTS):
        return None
    prices, amount = [], 0.0
    for k in SLOTS:
        b = parse_bar(bars[k])
        value = float(bars[k]['amount'] or 0)
        if not b.valid() or not isfinite(value) or value <= 0:
            return None
        prices.append(b)
        amount += value
    return Snapshot(day, code, ref, max(b.high for b in prices), min(b.low for b in prices),
                    prices[-2].close, prices[-1].close, amount)


def history_item(row):
    if row['tradestatus'] != '1' or row['isST'] != '0':
        return None
    amount = float(row['amount'] or 0)
    ref, high = fen(row['preclose']), fen(row['high'])
    if not isfinite(amount) or amount <= 0 or min(ref, high) <= 0:
        return None
    return Prior(amount, high >= band(ref)[1])


def files(group):
    sources = {CALENDAR, MEMBERS['hs300'], MEMBERS[group]}
    for code in symbols(group):
        for freq in ('d', '30', 'basic'):
            name = path(group, code, freq)
            if freq == 'd' or (CACHE/name).exists():
                sources.add(name)
    return sources


def manifest(group):
    return {name: sha(CACHE/name) for name in sorted(files(group))}


def archive(group, code, calendar):
    raw = read(path(group, code, 'd'))
    dates = [r['date'] for r in raw]
    if (dates != calendar[:len(dates)] or any(r['code'] != code for r in raw)
            or any(r['tradestatus'] not in ('0', '1') or
                   r['tradestatus'] == '1' and r['isST'] not in ('0', '1') for r in raw)):
        raise ValueError(code+' invalid daily archive')
    delisted = None
    if len(raw) != len(calendar):
        basic = read(path(group, code, 'basic'))
        if len(basic) != 1 or basic[0]['code'] != code:
            raise ValueError(code+' missing delisting evidence')
        delisted = basic[0]['outDate']
        if not delisted or delisted > calendar[len(raw)] or (dates and delisted < dates[-1]):
            raise ValueError((code, dates[-1:] or None, delisted, 'unexplained missing dates'))
    records = read(path(group, code, '30')) if any(r['tradestatus'] == '1' for r in raw) else []
    bars = by_date(code, records, set(dates), HALF_SLOTS)
    return raw, bars, delisted


def accumulate(raw, bars, available, rising, options, cutoff, gaps=None):
    history = deque(maxlen=20)
    audit = Counter()
    for row in raw:
        d, code = row['date'], row['code']
        if d > cutoff:
            break
        if row['tradestatus'] != '1' or row['isST'] == '1':
            audit['suspended' if row['tradestatus'] != '1' else 'st'] += 1
        else:
            audit['normal'] += 1
            view = prefix(d, code, fen(row['preclose']), bars.get(d, {}))
            if view is None:
                audit['invalid_prefix'] += 1
                if gaps is not None:
                    ref, high = fen(row['preclose']), fen(row['high'])
                    previous = list(history)
                    plausible = (len(previous) == 20 and None not in previous and
                                 not any(p.touched for p in previous[-5:]) and high >= 800 and
                                 (ref <= 0 or high*100 >= ref*105) and
                                 float(row['amount'] or 0) >= 150_000_000)
                    gaps[d].append((code, ref, high, plausible))
            else:
                available[d] += 1
                rising[d] += view.at1430 > view.ref
                order = candidate(view, history)
                if order:
                    options[d].append(order)
                    audit['candidates'] += 1
            # Closing discrepancies are diagnostics, never a filter on today's order.
            terminal = bars.get(d, {}).get('1500')
            if not terminal or not parse_bar(terminal).valid():
                audit['invalid_terminal'] += 1
            elif fen(terminal['close']) != fen(row['close']):
                audit['close_mismatch'] += 1
        history.append(history_item(row))
    return audit


def schedule(group, eligible, cutoff):
    calendar = days(group)
    available, rising, options = Counter(), Counter(), defaultdict(list)
    quality, delisted = Counter(), {}
    gaps = defaultdict(list)
    for code in symbols(group):
        raw, bars, out = archive(group, code, calendar)
        info = accumulate(raw, bars, available, rising, options, cutoff, gaps)
        if out:
            delisted[code] = out
        quality.update(info)
    quality['universe'] = len(symbols(group))
    quality['possible_dates'] = len(eligible)
    orders = []
    uncertain = []
    for d in sorted(eligible):
        if available[d] < 100:
            quality['short_panel'] += 1
        elif 3*rising[d] < available[d]:
            quality['low_breadth'] += 1
        elif not options[d]:
            quality['no_candidate'] += 1
        selected = choose(available[d], rising[d], options[d])
        missing = gaps.get(d, ())
        if missing:
            roster = available[d]+len(missing)
            market_ok = available[d] >= 100 and rising[d]*3 >= available[d]
            uncertain_breadth = (rising[d]*3 < roster if market_ok else
                                 roster >= 100 and (rising[d]+len(missing))*3 >= roster)
            possible_better = any(plausible and (not selected or not ref or
                                  high*selected.ref >= selected.at1430*ref)
                                  for _, ref, high, plausible in missing)
            quality['gap_days'] += 1
            quality['possible_breadth_changes'] += uncertain_breadth
            quality['possible_rank_changes'] += possible_better
            if uncertain_breadth or possible_better:
                uncertain.append(d)
        if selected:
            orders.append(asdict(selected))
    return dict(orders=orders, quality=dict(quality), delisted=delisted, uncertain_dates=uncertain)


def next_session(row, bars):
    if not row or row['tradestatus'] != '1':
        return None
    ref = fen(row['preclose'])
    if ref <= 0:
        return None
    first = parse_bar(bars['1000']) if '1000' in bars else None
    scheduled = parse_bar(bars['1100']) if '1100' in bars else None
    op, high = fen(row['open']), fen(row['high'])
    if high and high < op:
        raise ValueError('inconsistent next-day high')
    return NextDay(ref, row['isST'] == '1', op, high,
                   first.high if first and first.valid() else 0,
                   scheduled.op if scheduled and scheduled.valid() else 0, fen(row.get('down_limit')))


def replay(group, orders, sales):
    calendar = days(group)
    by_code = defaultdict(list)
    for item in orders:
        by_code[item['code']].append(Order(**item))
    records, inputs, audit = [], {}, Counter()
    for code, subset in sorted(by_code.items()):
        raw, bars, _ = archive(group, code, calendar)
        daily = {r['date']: r for r in raw}
        for order in subset:
            day = order.day
            tomorrow = sales[day]
            name = detail(group, code, day)
            inputs[name] = sha(CACHE/name)
            five = by_date(code, read(name), {day}, FIVE_SLOTS).get(day, {})
            audit['days_checked'] += 1
            audit['snapshot_disagreement'] += '1430' not in five or fen(five['1430']['close']) != order.at1430
            audit['short_day'] += len(five) < 48
            entry = parse_bar(five['1445']) if '1445' in five else None
            close = fen(daily[day]['close'])
            if entry is not None and not (
                    entry.valid() and fen(daily[day]['low']) <= entry.low <= entry.high <= fen(daily[day]['high'])):
                audit['entry_conflict'] += 1
                entry = None
            audit['entry_unverified'] += entry is None
            following = next_session(daily.get(tomorrow), bars.get(tomorrow, {}))
            for arm in ARMS:
                records.append(execute(order, tomorrow, entry, close, following, arm))
    records.sort(key=lambda row: (row['day'], row['arm']))
    return records, inputs, dict(audit)
