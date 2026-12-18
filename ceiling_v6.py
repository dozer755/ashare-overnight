"""Post-hoc diagnostic on earlier frozen trades. No new trade or sales rule."""
from collections import defaultdict
import csv
import json

from backtest import OUT
from collect import read
from collect_v2 import filename
from collect_v3 import path as v3
from collect_v4 import path as v4
from collect_v5 import path as v5
from strategy import pnl


def rows(name):
    with (OUT/name).open(encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))


def cohorts():
    yield 'v1', rows('validation.csv')+rows('holdout.csv'), lambda c: c+'_d.csv.gz'
    yield 'v2', rows('v2/external_selected.csv'), lambda c: filename(c, 'd')
    yield 'v3', [r for r in rows('v3/new_trades.csv') if r['rule'] == 'pullback-000'], \
        lambda c: v3('new', c+'_d')
    yield 'v4', [r for r in rows('v4/new_trades.csv') if r['arm'] == 'selected'], \
        lambda c: v4('new', c, 'd')
    yield 'v5', rows('v5/new_trades.csv'), lambda c: v5(c, 'd')


def classify(row, exit_bar):
    # Count missing, corporate-action and blocked cases as possible winners.
    if (row['status'] != 'sold' or not exit_bar or exit_bar['tradestatus'] != '1' or
            float(exit_bar['preclose'] or 0) != float(row['buy']) or float(exit_bar['high'] or 0) <= 0):
        return 'ambiguous'
    high = float(exit_bar['high'])
    if high < float(row['sell']):
        return 'ambiguous'
    args = (int(row['shares']), float(row['buy']), high, row['day'], row['exit_day'])
    if pnl(*args) <= 0:
        return 'cannot_win'
    return 'possible'


def audit(ledger, source):
    filled = [r for r in ledger if r['status'] != 'unfilled']
    if not filled or len({r['day'] for r in ledger}) != len(ledger):
        raise ValueError('missing or duplicate records')
    by_code = defaultdict(list)
    for row in filled:
        by_code[row['symbol']].append(row)
    for code, subset in by_code.items():
        daily = {r['date']: r for r in read(source(code))}
        for row in subset:
            if float(daily[row['day']]['close']) != float(row['buy']):
                raise ValueError('not an auction purchase')
            row['ceiling'] = classify(row, daily.get(row['exit_day']))
    return [summarize([r for r in filled if (r['day'][:4] == '2026') == latest])
            for latest in (False, True)]


def summarize(fills):
    n = len(fills)
    impossible = sum(r['ceiling'] == 'cannot_win' for r in fills)
    ambiguous = sum(r['ceiling'] == 'ambiguous' for r in fills)
    return dict(n=n, wins=sum(float(r['net']) > 0 for r in fills), ambiguous=ambiguous,
                impossible=impossible, ceiling=(n-impossible)/n if n else None)


if __name__ == '__main__':
    print(json.dumps({k: audit(ledger, source) for k, ledger, source in cohorts()}, indent=2))
