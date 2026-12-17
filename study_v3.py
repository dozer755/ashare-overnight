"""Offline v3 experiment. Select once, replay the decision on separate cohorts."""
import argparse
import csv
import json
from statistics import mean

from backtest import OUT, sha
from collect import ROOT
from data_v3 import manifest, read_panel
from strategy import qualifies
from strategy_v3 import RULES, alternatives, simulate
from study_v2 import paired, passes_periods, priority, summarize, windows

DEST = OUT/'v3'
FILES = ('collect.py', 'collect_v2.py', 'collect_v3.py', 'backtest.py',
         'strategy.py', 'strategy_v2.py', 'strategy_v3.py', 'data_v2.py', 'data_v3.py',
         'study_v2.py', 'study_v3.py', 'PROTOCOL.md', 'PROTOCOL_V2.md', 'PROTOCOL_V3.md')


def hashes():
    return {name: sha(ROOT/name) for name in FILES}


def save(name, data):
    dest = DEST/name
    tmp = dest.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False), encoding='utf8')
    tmp.replace(dest)


def load(name):
    return json.loads((DEST/name).read_text(encoding='utf8'))


def export(name, rows):
    with (DEST/name).open('w', encoding='utf-8-sig', newline='') as f:
        if rows:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)


def stats(rows, n_days):
    m = summarize(rows, n_days)
    best = sorted((r['net'] for r in rows if r['net'] > 0), reverse=True)[:3]
    m.update(ex_top3=round(m['net']-sum(best), 2), idle=n_days-m['n'])
    return m


def yearly(data, views, rule):
    years = [[d for d in data.days if d.startswith(y)] for y in ('2021', '2022')]
    runs = [simulate(days, data, views, rule) for days in years]
    combined = [r for run in runs for r in run]
    result = stats(combined, sum(len(d)-1 for d in years))
    stress = [[r['stress'] for r in run if r['status'] != 'unfilled'] for run in runs]
    result['min_year_n'] = min(map(len, stress))
    result['worst_year_avg'] = min(map(mean, stress)) if all(stress) else None
    return result, combined


def partition(days, group):
    if group == 'early':
        return {'2020': [('2020', days)]}
    blocks, last = windows(days)
    return {'validation': blocks, '2026': [('2026', last)]}


def evaluate(group, data, views, selected):
    arms = alternatives(selected)
    result = {}
    ledger = []
    for key, parts in partition(data.days, group).items():
        blocks = [days for _, days in parts]
        if any(len(b) < 2 for b in blocks):
            raise ValueError('no observations')
        results, records = {}, {}
        for rule in dict.fromkeys(arms.values()):
            rows, folds = [], []
            for tag, days in parts:
                trades = simulate(days, data, views, rule)
                folds.append(dict(period=tag, **stats(trades, len(days)-1)))
                rows.extend(trades)
                ledger.extend(dict(period=key, fold=tag, rule=rule, **r) for r in trades)
            records[rule] = rows
            m = stats(rows, sum(len(b)-1 for b in blocks))
            results[rule] = dict(**m, folds=folds)
        for rule, m in results.items():
            m['vs_v2'] = paired(blocks, records['v2'], records[rule])
            m['vs_selected'] = paired(blocks, records[selected], records[rule])
        result[key] = results
    export(group+'_trades.csv', ledger)
    return result


def valid_summary(m):
    return qualifies(m) and m['ex_top3'] > 0


def approved(dev, chosen, groups):
    if chosen not in RULES or not valid_summary(dev):
        return False
    if set(groups) != {'original', 'early', 'new'}:
        return False
    for cohort in ('original', 'new'):
        m = groups[cohort]['validation'][chosen]
        last = groups[cohort]['2026'][chosen]
        if (not passes_periods(m['folds'], m, last)
                or not valid_summary(m) or not valid_summary(last)):
            return False
    return valid_summary(groups['early']['2020'][chosen])


def train():
    DEST.mkdir(parents=True, exist_ok=True)
    data, views, audit = read_panel('original')
    candidates, records = {}, {}
    for rule in RULES:
        candidates[rule], records[rule] = yearly(data, views, rule)
    chosen, dev = max(candidates.items(), key=priority)
    frozen = dict(rule=chosen, development=dev, candidates=candidates,
                  sources=hashes(), inputs=manifest('original'))
    export('selection.csv', [dict(rule=r, **m) for r, m in candidates.items()])
    export('development.csv', records[chosen])
    save('frozen.json', frozen)
    print('Development:', chosen, dev['n'], dev['rate'], dev['net'], flush=True)
    original = evaluate('original', data, views, chosen)
    save('replay.json', dict(frozen=sha(DEST/'frozen.json'), audit=audit, original=original))


def verify():
    f, r = load('frozen.json'), load('replay.json')
    if (f['sources'] != hashes() or f['inputs'] != manifest('original')
            or set(f['candidates']) != set(RULES)
            or r['frozen'] != sha(DEST/'frozen.json')
            or max(f['candidates'].items(), key=priority) != (f['rule'], f['development'])):
        raise ValueError('unverified frozen decision')
    return f, r


def test():
    f, r = verify()
    chosen = f['rule']
    groups, quality = {'original': r['original']}, {'original': r['audit']}
    inputs = {'original': f['inputs']}
    for group in ('new', 'early'):
        data, views, quality[group] = read_panel(group)
        inputs[group] = manifest(group)
        groups[group] = evaluate(group, data, views, chosen)
    result = dict(rule=chosen, frozen=r['frozen'], development=f['development'],
                  arms=alternatives(chosen), cohorts=groups,
                  passed=approved(f['development'], chosen, groups))
    save('quality.json', dict(inputs=inputs, quality=quality))
    comparison, fold_stats = [], []
    for group, periods in groups.items():
        for period, rules in periods.items():
            for rule, m in rules.items():
                main = {k: v for k, v in m.items() if k not in ('folds', 'vs_v2', 'vs_selected')}
                delta = {key+'_'+col: m[key][col] for key in ('vs_v2', 'vs_selected')
                         for col in ('change', 'lo', 'hi')}
                comparison.append(dict(group=group, period=period, rule=rule, **main, **delta))
                fold_stats.extend(dict(group=group, rule=rule, **fold) for fold in m['folds'])
    export('comparison.csv', comparison)
    export('folds.csv', fold_stats)
    result['artifacts'] = {name: sha(DEST/name) for name in
                           ('quality.json', 'folds.csv', 'comparison.csv', 'replay.json',
                            'selection.csv', 'development.csv', 'original_trades.csv',
                            'new_trades.csv', 'early_trades.csv')}
    save('report.json', result)
    print('All criteria passed:', result['passed'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('stage', choices=['train', 'test'])
    (train if parser.parse_args().stage == 'train' else test)()
