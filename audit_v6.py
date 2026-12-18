"""Re-derive signal eligibility from raw files and reconcile the published cash totals."""
from collections import Counter, defaultdict
import csv
from decimal import Decimal as D
import json
from math import isclose

from backtest import sha
from collect import CACHE, read
from collect_v6 import GROUPS, days, detail, path, symbols
from study_v6 import ARMS, DEST, RUNS, checked_plan, compare, digest, gates, load, periods


def require(condition, message):
    if not condition:
        raise ValueError(message)


def same_orders(audit, frozen):
    if len(audit) != len(frozen):
        return False
    for rebuilt, expected in zip(audit, frozen, strict=True):
        if rebuilt.keys() != expected.keys():
            return False
        for key, value in rebuilt.items():
            if key == 'turnover_ratio':
                # Python 3.12 sum and iterative addition differ by round-off.
                if not isclose(value, expected[key], rel_tol=1e-12):
                    return False
            elif value != expected[key]:
                return False
    return True


def ticks(value):
    return round(float(value or 0)*100)


def recompute(group, signal_days):
    """A second implementation using chronological rows, not the strategy's snapshots."""
    calendar = days(group)
    available, rising, choices = Counter(), Counter(), defaultdict(list)
    for code in symbols(group):
        daily = read(path(group, code, 'd'))
        require([r['date'] for r in daily] == calendar[:len(daily)], code+' dates')
        if not any(r['tradestatus'] == '1' for r in daily):
            continue
        bars = defaultdict(list)
        for r in read(path(group, code, '30')):
            if r['date'] in signal_days and r['time'][8:12] <= '1430':
                bars[r['date']].append(r)
        for i, today in enumerate(daily):
            d = today['date']
            if d not in signal_days or today['tradestatus'] != '1' or today['isST'] != '0':
                continue
            series = sorted(bars[d], key=lambda x: x['time'])
            if [r['time'][8:12] for r in series] != ['1000', '1030', '1100', '1130',
                                                       '1330', '1400', '1430']:
                continue
            if any(not (float(r['volume'] or 0) > 0 and float(r['amount'] or 0) > 0 and
                        0 < ticks(r['low']) <= ticks(r['open']) <= ticks(r['high']) and
                        ticks(r['low']) <= ticks(r['close']) <= ticks(r['high'])) for r in series):
                continue
            reference, price = ticks(today['preclose']), ticks(series[-1]['close'])
            if reference <= 0:
                continue
            available[d] += 1
            rising[d] += price > reference
            if i < 20 or price < 800 or price*20 < reference*21:
                continue
            previous = daily[i-20:i]
            if any(r['tradestatus'] != '1' or r['isST'] != '0' or
                   not float(r['amount'] or 0) > 0 for r in previous):
                continue
            if any(ticks(r['preclose']) <= 0 or ticks(r['high']) <= 0 for r in previous):
                continue
            if any(ticks(r['high']) >= (11*ticks(r['preclose'])+5)//10 for r in previous[-5:]):
                continue
            hi, lo = max(ticks(r['high']) for r in series), min(ticks(r['low']) for r in series)
            before = ticks(series[-2]['close'])
            upper = (reference*11+5)//10
            value = sum(float(r['amount']) for r in series)
            average = sum(float(r['amount']) for r in previous)/20
            if (hi >= upper or before >= price or (hi-price)*5 > hi-lo
                    or value < max(150_000_000, average)):
                continue
            limit = min(upper, price+price//100)
            qty = (99900//limit)*100
            if qty:
                choices[d].append((-price/reference, -price/before, -value/average,
                                   code, limit, qty, reference, price, before))
    orders = []
    for d in sorted(signal_days):
        if available[d] < 100 or rising[d]*3 < available[d] or not choices[d]:
            continue
        _, _, ratio, code, limit, qty, ref, price, before = min(choices[d])
        orders.append(dict(day=d, code=code, limit=limit, shares=qty, ref=ref, at1430=price,
                           at1400=before, turnover_ratio=-ratio))
    return orders


def cash(qty, buy, sell, day, following, slip):
    a, b = D(qty*buy)/100, D(qty*sell)/100
    fees = sum(max(D('5'), x/D('4000')) for x in (a, b))
    fees += a*(2 if day < '2022-04-29' else 1)/100000
    fees += b*(2 if following < '2022-04-29' else 1)/100000
    fees += b/(1000 if following < '2023-08-28' else 2000)
    return b-a-fees-D(2*qty*slip)/100


def check_trade(row, order, bar, close, tomorrow):
    q, limit = order['shares'], order['limit']
    require((row['code'], row['shares'], row['limit'], row['day'], row['close']) ==
            (order['code'], q, limit, order['day'], close), 'order changed')
    auction = row['arm'] == 'auction'
    if not auction and bar is None:
        require(row['status'] == 'unknown' and row['buy'] == row['sell'] == 0
                and row['net'] == row['stress'] == 0, 'entry lacks valid data')
        return
    first = close if auction else ticks(bar['open'])
    low = close if auction else ticks(bar['low'])
    if low >= limit:
        require(row['status'] == 'unfilled' and row['buy'] == row['sell'] == 0
                and row['net'] == row['stress'] == 0, 'incorrect fill')
        return
    paid = min(first, limit)
    require(row['buy'] == paid and row['status'] in ('sold', 'blocked'), 'purchase reference')
    if row['arm'] == 'primary':
        traded = tomorrow and tomorrow['tradestatus'] == '1' and ticks(tomorrow['preclose']) > 0
        ref = ticks(tomorrow['preclose']) if traded else paid
        pct = 95 if traded and tomorrow['isST'] == '1' else 90
        down = (ticks(tomorrow.get('down_limit')) if traded else 0) or (ref*pct+50)//100
        price = ticks(tomorrow['open']) if traded else 0
        blocked = price <= down
        require((row['status'] == 'blocked') == blocked, 'unrecorded exit failure')
        require(row['sell'] == (min(down, paid) if blocked else price), 'sell reference')
        high = ticks(tomorrow['high']) if traded else 0
        impossible = bool(not blocked and ref == close and high and
                          cash(q, paid, high, row['day'], row['exit_day'], 1) < D('0.005'))
        require(row['cannot_win'] == impossible, 'incorrect ceiling')
    for col, slip in [('net', 1), ('stress', 2), ('adverse', 2)]:
        buy = min(limit, ticks(bar['high'])) if col == 'adverse' and not auction else paid
        value = cash(q, buy, row['sell'], row['day'], row['exit_day'], slip)
        # The original cash routine rounds floats to the nearest fen.
        require(abs(value-D(str(row[col]))) <= D('0.00500001'), 'fee or slippage mismatch')


def parse_ledger(name):
    with (DEST/(name+'_trades.csv')).open(encoding='utf-8-sig', newline='') as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        for k in ('shares', 'at1430', 'limit', 'close', 'buy', 'sell', 'late', 'overnight', 'after_open'):
            r[k] = int(r[k])
        for k in ('net', 'stress', 'adverse', 'costs'):
            r[k] = float(r[k])
        for k in ('large', 'ref_change', 'cannot_win'):
            r[k] = {'True': True, 'False': False}[r[k]]
    return rows


def verify_run(group, stage, plan):
    name = f'{group}_{stage}'
    result = load(name)
    require(result['plan'] == digest(plan), 'plan mismatch')
    require(result['ledger'] == sha(DEST/(name+'_trades.csv')), 'ledger mismatch')
    ledger = parse_ledger(name)
    by_day = defaultdict(list)
    for r in ledger:
        by_day[r['day']].append(r)
    require(sorted(by_day) == [r['day'] for r in plan['orders']], 'dates changed')
    daily, input_hashes = {}, {}
    for order in plan['orders']:
        d, c = order['day'], order['code']
        if c not in daily:
            daily[c] = {x['date']: x for x in read(path(group, c, 'd'))}
        exit_day = plan['sales'][d]
        file = detail(group, c, d)
        input_hashes[file] = sha(CACHE/file)
        entries = [x for x in read(file) if x['time'] == d.replace('-', '')+'144500000']
        require(len(entries) <= 1, 'multiple entry bars')
        bar = entries[0] if entries else None
        current = daily[c][d]
        if bar and not (
                0 < ticks(current['low']) <= ticks(bar['low']) <= ticks(bar['high']) <= ticks(current['high'])
                and float(bar['volume'] or 0) > 0
                and ticks(bar['low']) <= min(ticks(bar['open']), ticks(bar['close']))
                <= max(ticks(bar['open']), ticks(bar['close'])) <= ticks(bar['high'])):
            bar = None
        close = ticks(current['close'])
        require(sorted(r['arm'] for r in by_day[d]) == sorted(ARMS), 'missing control')
        for row in by_day[d]:
            require(row['exit_day'] == exit_day, 'wrong exit day')
            check_trade(row, order, bar, close, daily[c].get(exit_day))
    require(input_hashes == result['entries'], 'entry inputs changed')
    rebuilt = compare(periods(group, stage), ledger, plan['uncertain_dates'])
    require(rebuilt == result['periods'], 'cash statistics changed')
    return rebuilt


def main():
    report = load('report')
    summaries, counts = {}, {}
    for group in GROUPS:
        plans = {s: checked_plan(g, s) for g, s in RUNS if g == group}
        expected = [r for p in plans.values() for r in p['orders']]
        eligible = {d for p in plans.values() for d in p['sales']}
        require(same_orders(recompute(group, eligible), expected), 'independent signal check failed')
        for stage, plan in plans.items():
            results = verify_run(group, stage, plan)
            name = group+'_'+stage
            counts[name] = len(plan['orders'])
            require(report['results'][name]['periods'] == results, 'inconsistent report')
            for window, arms in results.items():
                summaries[group, window] = arms['primary']
            print(name, 'verified', counts[name], 'orders', flush=True)
    require(gates(summaries, report['complete']) == (report['profit'], report['historical_mobile']),
            'gate mismatch')
    print(json.dumps(dict(verified=counts, report=sha(DEST/'report.json'))))


if __name__ == '__main__':
    main()
