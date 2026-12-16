"""Freeze the decision on the first cohort. Only then evaluate the second cohort."""
import argparse
import csv
import json
from math import ceil, sqrt
import random
from statistics import mean, pstdev

from backtest import OUT, sha
from collect import ROOT
from data_v2 import load, manifest
from strategy import metrics, qualifies
from strategy_v2 import RULES, BASE, EARLY, simulate

DEST = OUT/'v2'
SOURCES = ('strategy.py', 'backtest.py', 'collect.py', 'PROTOCOL.md', 'strategy_v2.py',
           'data_v2.py', 'study_v2.py', 'collect_v2.py', 'PROTOCOL_V2.md')
KEYS = ('baseline', 'early_exit', 'selected')


def write_json(name, obj):
    path = DEST/name
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False, allow_nan=False), encoding='utf8')
    tmp.replace(path)


def csv_out(name, rows):
    with (DEST/name).open('w', encoding='utf-8-sig', newline='') as f:
        if rows:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)


def summarize(rows, days):
    m = metrics(rows)
    net = sorted(r['net'] for r in rows if r['status'] != 'unfilled')
    losers = [x for x in net if x < 0]
    gains = [x for x in net if x > 0]
    stress = [r['stress'] for r in rows if r['status'] != 'unfilled']
    if days < max(1, len(rows)) or len({x['day'] for x in rows}) != len(rows):
        raise ValueError('duplicate day or invalid session count')
    return dict(**m, days=days, no_fill=len(rows)-len(net), daily=round(m['net']/days, 2),
                tail=round(mean(net[:ceil(.05*len(net))]), 2) if net else None,
                average_win=round(mean(gains), 2) if gains else None,
                average_loss=round(mean(losers), 2) if losers else None,
                profit_factor=round(sum(gains)/-sum(losers), 4) if losers else None,
                stress_lcb=mean(stress)-pstdev(stress)/sqrt(len(stress)) if stress else None)


def candidate(data, days, rule):
    rows = simulate(days, data, rule)
    stats = summarize(rows, len(days)-1)
    years = [[r['stress'] for r in rows if r['day'].startswith(y) and r['status'] != 'unfilled']
             for y in ('2021', '2022')]
    stats.update(min_year_n=min(map(len, years)),
                 worst_year_avg=min(map(mean, years)) if all(years) else None)
    return stats


def priority(item):
    rule, m = item
    floor = m['worst_year_avg']
    enough = m['n'] >= 100 and m['min_year_n'] >= 40 and m['blocked'] == 0
    return (qualifies(m), enough, floor is not None and floor > 0,
            -float('inf') if floor is None else floor,
            -float('inf') if m['stress_lcb'] is None else m['stress_lcb'], m['lower'], rule)


def passes_periods(folds, total, last):
    return (len(folds) == 6 and qualifies(total) and qualifies(last)
            and all(m['n'] >= 10 and m['blocked'] == 0 and m['rate'] >= .95
                    and m['net'] > 0 and m['stress'] > 0 for m in folds))


def paired(blocks, first, second):
    """Paired moving-block bootstrap. All methods see the same eligible dates."""
    rng = random.Random(20261216)
    base = {r['day']: r['net'] for r in first}
    test = {r['day']: r['net'] for r in second}
    dates = [d for block in blocks for d in block[:-1]]
    n = len(dates)
    if not n or len(set(dates)) != n or (set(base) | set(test)) - set(dates):
        raise ValueError('invalid date alignment')
    estimates = [0.0]*2000
    for block in blocks:
        delta = [test.get(d, 0)-base.get(d, 0) for d in block[:-1]]
        if not delta:
            raise ValueError('empty resampling block')
        # Circular windows stay within each evaluation period.
        width = min(10, len(delta))
        doubled = delta+delta
        whole, tail = divmod(len(delta), width)
        sums = [sum(doubled[i:i+width]) for i in range(len(delta))]
        rem = [sum(doubled[i:i+tail]) for i in range(len(delta))]
        for i in range(len(estimates)):
            estimates[i] += sum(rng.choices(sums, k=whole)) + rng.choice(rem)
    estimates.sort()
    diff = sum(test.get(d, 0)-base.get(d, 0) for d in dates)
    return dict(days=n, change=round(diff/n, 2), lo=round(estimates[49]/n, 2),
                hi=round(estimates[1949]/n, 2))


def windows(days):
    blocks = []
    for year in ('2023', '2024', '2025'):
        for half in (1, 2):
            subsample = [d for d in days if d[:4] == year and (int(d[5:7]) > 6) == (half == 2)]
            blocks.append((year+'H'+str(half), subsample))
    return blocks, [d for d in days if d[:4] == '2026']


def evaluate(data, rule, cohort):
    blocks, last = windows(data.days)
    traces = {}
    output = {}
    for key, choice in zip(KEYS, (BASE, EARLY, rule), strict=True):
        rows, folds = [], []
        for tag, dates in blocks:
            trades = simulate(dates, data, choice)
            rows.extend(trades)
            folds.append(dict(period=tag, **summarize(trades, len(dates)-1)))
        final = simulate(last, data, choice)
        traces[key] = rows, final
        full = summarize(rows, sum(len(d)-1 for _, d in blocks))
        recent = summarize(final, len(last)-1)
        output[key] = dict(rule=choice, folds=folds, validation=full, last=recent,
                           passed=passes_periods(folds, full, recent))
        csv_out(f'{cohort}_{key}.csv', rows + final)
        for i, col in enumerate(('validation', 'last')):
            reference = traces['baseline'][i]
            if key != 'baseline':
                output[key][col]['vs_v1'] = paired([x for _, x in blocks] if not i else [last],
                                                   reference, traces[key][i])
        if key == 'early_exit':
            # Sole change in this arm must be the exit.
            for i in range(2):
                def entry_fields(records):
                    return [(r['day'], r['symbol'], r['limit'], r['buy'], r['shares']) for r in records]
                if entry_fields(traces[key][i]) != entry_fields(traces['baseline'][i]):
                    raise ValueError('exit comparison changed the entries')
    return output


def fingerprint():
    return {f: sha(ROOT/f) for f in SOURCES}


def train():
    DEST.mkdir(parents=True, exist_ok=True)
    data = load(False)
    dev = [d for d in data.days if d < '2023']
    candidates = {r: candidate(data, dev, r) for r in RULES}
    rule, stats = max(candidates.items(), key=priority)
    frozen = dict(rule=rule, development=stats, candidates=candidates,
                  source=fingerprint(), inputs=manifest(False))
    write_json('frozen.json', frozen)
    csv_out('selection.csv', [dict(rule=r, **stats) for r, stats in candidates.items()])
    csv_out('development.csv', simulate(dev, data, rule))
    old = evaluate(data, rule, 'original')
    result = dict(frozen=sha(DEST/'frozen.json'), audit=data.audit, original=old)
    write_json('replay.json', result)
    print('Selected for diagnosis:', rule, 'development qualifies:', qualifies(stats))


def read_frozen():
    freeze = json.loads((DEST/'frozen.json').read_text(encoding='utf8'))
    replay = json.loads((DEST/'replay.json').read_text(encoding='utf8'))
    if (freeze['source'] != fingerprint() or freeze['inputs'] != manifest(False)
            or replay['frozen'] != sha(DEST/'frozen.json')
            or set(freeze['candidates']) != set(RULES)
            or max(freeze['candidates'].items(), key=priority) != (freeze['rule'], freeze['development'])):
        raise ValueError('frozen study mismatch')
    return freeze, replay


def evaluate_external():
    freeze, replay = read_frozen()
    data = load(True)
    old = replay['original']
    test = evaluate(data, freeze['rule'], 'external')
    ok = qualifies(freeze['development']) and old['selected']['passed'] and test['selected']['passed']
    report = dict(rule=freeze['rule'], passed=ok, development=freeze['development'],
                  frozen=sha(DEST/'frozen.json'), original=old, external=test)
    write_json('external_quality.json', dict(inputs=manifest(True), audit=data.audit))
    write_json('report.json', report)
    comparison = []
    for cohort, results in [('original', old), ('external', test)]:
        for arm in KEYS:
            item = results[arm]
            for k in ('validation', 'last'):
                m = item[k]
                comparison.append(dict(cohort=cohort, arm=arm, rule=item['rule'], period=k,
                                       **{f: v for f, v in m.items() if f != 'vs_v1'},
                                       **{x: m.get('vs_v1', {}).get(x, '') for x in ('change', 'lo', 'hi')}))
    csv_out('comparison.csv', comparison)
    print('External evaluation:', freeze['rule'], 'passes all gates:', ok)


if __name__ == '__main__':
    cli = argparse.ArgumentParser()
    cli.add_argument('stage', choices=('train', 'external'))
    args = cli.parse_args()
    (train if args.stage == 'train' else evaluate_external)()
