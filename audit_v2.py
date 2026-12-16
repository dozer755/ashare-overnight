"""Post-evaluation sensitivity analysis, separate from rule selection and alerting."""
from collections import defaultdict
import csv
import json
from statistics import median

from backtest import sha
from collect import END, START, read
from collect_v2 import filename
from data_v2 import manifest
from strategy import pnl, target
from study_v2 import DEST, KEYS, csv_out, paired, read_frozen, summarize, windows, write_json


def correct_auction(row, op):
    # Only vary the execution price on an existing target fill. No new trades.
    if (row['status'] != 'sold' or row['reason'] != 'target' or
            op <= target(row['buy'], 'tp50')+.0001):
        return row
    args = row['shares'], row['buy'], op, row['day'], row['exit_day']
    return dict(row, sell=op, reason='auction', net=pnl(*args), stress=pnl(*args, 2))


def read_rows(file):
    with file.open(encoding='utf-8-sig', newline='') as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        for k in ('at1430', 'buy', 'sell', 'limit', 'net', 'stress'):
            if r[k] != '':
                r[k] = float(r[k])
        r['shares'] = int(r['shares'])
        if r['status'] != 'unfilled':
            args = r['shares'], r['buy'], r['sell'], r['day'], r['exit_day']
            if pnl(*args) != r['net'] or pnl(*args, 2) != r['stress']:
                raise ValueError('inconsistent cost or ledger')
    return rows


def sensitivity(rows):
    net = sorted(r['net'] for r in rows if r['status'] != 'unfilled')
    return dict(top3=round(sum(net[-3:]), 2), ex_top3=round(sum(net[:-3]), 2),
                median=median(net) if net else None)


def audit():
    freeze, _ = read_frozen()
    report = json.loads((DEST/'report.json').read_text(encoding='utf8'))
    audit = json.loads((DEST/'external_quality.json').read_text(encoding='utf8'))
    if (report['frozen'] != sha(DEST/'frozen.json') or report['rule'] != freeze['rule']
            or audit['inputs'] != manifest(True)):
        raise ValueError('study version mismatch')
    calendar = [r['calendar_date'] for r in read('calendar.csv.gz')
                if r['is_trading_day'] == '1' and START <= r['calendar_date'] <= END]
    folds, last = windows(calendar)
    periods = {'validation': [d for _, d in folds], 'last': [last]}
    results = []
    for cohort in ('original', 'external'):
        arms = {k: read_rows(DEST/f'{cohort}_{k}.csv') for k in KEYS}
        required = defaultdict(set)
        for row in arms['baseline']:
            if row['reason'] == 'target':
                required[row['symbol']].add(row['exit_day'])
        opens = {}
        for symbol, dates in required.items():
            path = filename(symbol, 'd') if cohort == 'external' else symbol+'_d.csv.gz'
            for item in read(path):
                if item['date'] in dates and item['tradestatus'] == '1':
                    opens[symbol, item['date']] = float(item['open'])
        arms['same_open'] = [correct_auction(r, opens[r['symbol'], r['exit_day']])
                             if r['reason'] == 'target' else r for r in arms['baseline']]
        for period, blocks in periods.items():
            day_pairs = {d: e for block in blocks for d, e in zip(block, block[1:])}
            ledgers = {k: [row for row in records if row['day'] in day_pairs]
                       for k, records in arms.items()}
            for k, rows in ledgers.items():
                if any(day_pairs[r['day']] != r['exit_day'] for r in rows):
                    raise ValueError('not the next session')
                m = summarize(rows, len(day_pairs))
                if k in KEYS and any(report[cohort][k][period][f] != v for f, v in m.items()):
                    raise ValueError('summary mismatch')
                paired_stats = paired(blocks, ledgers['same_open'], rows)
                results.append(dict(cohort=cohort, period=period, arm=k, **m, **sensitivity(rows),
                                    auctions=sum(r['reason']=='auction' for r in rows),
                                    vs_corrected=paired_stats['change'],
                                    lo=paired_stats['lo'], hi=paired_stats['hi']))
    csv_out('sensitivity.csv', results)
    write_json('sensitivity.json', results)
    return results


if __name__ == '__main__':
    for item in audit():
        print(*(item[k] for k in ('cohort', 'period', 'arm', 'wins', 'n', 'avg',
                                  'net', 'stress', 'ex_top3', 'auctions', 'vs_corrected', 'lo', 'hi')))
