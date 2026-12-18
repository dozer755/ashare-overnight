"""Freeze signals before looking up entry bars, report all arms, never send alerts."""
import argparse
import csv
from datetime import date
import hashlib
import json
from math import isfinite

from backtest import OUT, sha
from collect import CACHE, ROOT
from collect_v6 import GROUPS, days, detail
from data_v6 import manifest, replay, schedule
from strategy import qualifies
from strategy_v6 import ARMS
from study_v2 import paired, windows
from study_v3 import stats

DEST = OUT/'v6'
SOURCES = ('PROTOCOL.md', 'PROTOCOL_V6.md', 'DATA_V6.md', 'PROFIT_CRITERIA.md', 'collect.py', 'collect_v6.py',
           'backtest.py', 'strategy.py', 'strategy_v6.py', 'data_v6.py', 'study_v6.py',
           'study_v2.py', 'study_v3.py')
RUNS = (('hs300', 'development'), ('hs300', 'evaluation'), ('zz500', 'evaluation'))


def fingerprint():
    return {k: sha(ROOT/k) for k in SOURCES}


def save(name, obj):
    DEST.mkdir(parents=True, exist_ok=True)
    path = DEST/(name+'.json')
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(obj, ensure_ascii=False, allow_nan=False, indent=2), encoding='utf8')
    temp.replace(path)


def load(name):
    return json.loads((DEST/(name+'.json')).read_text(encoding='utf8'))


def export(name, rows):
    path = DEST/(name+'.csv')
    temp = path.with_suffix('.tmp')
    with temp.open('w', encoding='utf-8-sig', newline='') as f:
        if rows:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
    temp.replace(path)


def digest(obj):
    body = json.dumps(obj, sort_keys=True, allow_nan=False, separators=(',', ':'))
    return hashlib.sha256(body.encode('utf8')).hexdigest()


def periods(group, stage):
    if (group, stage) not in RUNS:
        raise ValueError('unexpected evaluation')
    calendar = days(group)
    if stage == 'development':
        return {stage: [(y, [d for d in calendar if d.startswith(y)]) for y in ('2021', '2022')]}
    halves, latest = windows(calendar)
    return {'validation': halves, 'latest': [('2026', latest)]}


def exits(parts):
    matches = {}
    for folds in parts.values():
        for _, series in folds:
            if len(series) < 2 or sorted(set(series)) != series:
                raise ValueError('incomplete block')
            for d, e in zip(series, series[1:]):
                if d in matches:
                    raise ValueError('overlapping periods')
                if (date.fromisoformat(e)-date.fromisoformat(d)).days < 5:
                    matches[d] = e
    return matches


def build_plan(group, stage):
    parts = periods(group, stage)
    inputs = manifest(group)
    sales = exits(parts)
    plan = schedule(group, sales, max(sales))
    if inputs != manifest(group):
        raise ValueError('archives changed during signal generation')
    plan.update(group=group, stage=stage, sales=sales, sources=fingerprint(), archives=inputs)
    return plan


def freeze(group, stage):
    plan = build_plan(group, stage)
    save(f'{group}_{stage}_plan', {'plan': plan, 'digest': digest(plan)})
    print(group, stage, 'frozen orders', len(plan['orders']), plan['quality'], digest(plan))


def checked_plan(group, stage):
    item = load(f'{group}_{stage}_plan')
    plan = item['plan']
    dates = [r['day'] for r in plan['orders']]
    if (digest(plan) != item['digest'] or plan['sources'] != fingerprint()
            or plan['archives'] != manifest(group) or (plan['group'], plan['stage']) != (group, stage)
            or dates != sorted(set(dates)) or plan['sales'] != exits(periods(group, stage))
            or set(dates)-set(plan['sales'])):
        raise ValueError('signal freeze mismatch')
    return plan


def summary(rows, count):
    confirmed = [row for row in rows if row['status'] != 'unknown']
    m = stats(confirmed, count)
    m['signals'] = len(rows)
    m['unknown'] = len(rows)-len(confirmed)
    sums = {k: round(sum(x[k] for x in rows), 2) for k in
            ('adverse', 'large', 'ref_change', 'cannot_win', 'late', 'overnight', 'after_open', 'costs')}
    gross = sums['late']+sums['overnight']+sums['after_open']
    if abs(gross-sums['costs']-m['net']) > .005:
        raise ValueError('cash breakdown does not reconcile')
    m.update(**sums, gross=gross,
             ceiling=(m['n']-sums['cannot_win'])/m['n'] if m['n'] else None,
             ex_events=round(sum(x['net'] for x in rows if not x['ref_change']), 2),
             ex_large=round(sum(x['net'] for x in rows if not x['large']), 2),
             stress_ex_top3=round(m['stress']-sum(sorted((x['stress'] for x in rows
                                        if x['stress'] > 0), reverse=True)[:3]), 2))
    return m


def contrast(rows, auction):
    unknown = {r['day'] for r in rows if r['status'] == 'unknown'}
    early = {r['day']: r for r in rows if r['status'] in ('sold', 'blocked')}
    late = {r['day']: r for r in auction if r['status'] in ('sold', 'blocked') and r['day'] not in unknown}
    common = sorted(early.keys() & late.keys())
    extra = sorted(early.keys()-late.keys())
    absent = sorted(late.keys()-early.keys())
    if any(early[d]['code'] != late[d]['code'] or early[d]['shares'] != late[d]['shares']
           for d in common):
        raise ValueError('unpaired picks')
    return dict(both=len(common), early_only=len(extra), auction_only=len(absent),
                both_delta=round(sum(early[d]['net']-late[d]['net'] for d in common), 2),
                early_only_net=round(sum(early[d]['net'] for d in extra), 2),
                auction_only_net=round(sum(late[d]['net'] for d in absent), 2))


def ceiling_sensitivity(rows, uncertain_dates, missing_extension=0):
    # Let every date with an uncertain signal produce a win. On other dates keep
    # known entries, and let every unknown fill produce a win. Missing dates are disjoint.
    uncertain = set(uncertain_dates)
    clean = [r for r in rows if r['day'] not in uncertain and r['status'] != 'unfilled']
    impossible = sum(r['cannot_win'] for r in clean)
    total = len(clean)+len(uncertain)+missing_extension
    return dict(uncertain_days=len(uncertain), extra_days=missing_extension,
                clean_impossible=impossible, favorable_n=total,
                ceiling=(total-impossible)/total if total else None)


def compare(parts, ledger, uncertain_dates=()):
    results = {}
    for name, blocks in parts.items():
        labels = {d: label for label, dates in blocks for d in dates[:-1]}
        arms = {a: [r for r in ledger if r['day'] in labels and r['arm'] == a] for a in ARMS}
        dates = [r['day'] for r in arms['primary']]
        if any([r['day'] for r in trades] != dates for trades in arms.values()):
            raise ValueError('unmatched signal dates')
        groups = [ds for _, ds in blocks]
        totals = {a: summary(trades, len(labels)) for a, trades in arms.items()}
        for arm, trades in arms.items():
            totals[arm]['folds'] = [dict(period=tag, **summary(
                [r for r in trades if labels[r['day']] == tag], len(ds)-1)) for tag, ds in blocks]
        uncertain_entries = {r['day'] for r in arms['primary'] if r['status'] == 'unknown'}
        same_dates = [r for r in arms['auction'] if r['day'] not in uncertain_entries]
        totals['primary'].update(vs_cash=paired(groups, [], arms['primary']),
                                 vs_cash_stress=paired(groups, [], [
                                     dict(row, net=row['stress']) for row in arms['primary']]),
                                 vs_auction=paired(groups, same_dates, arms['primary']),
                                 fills=contrast(arms['primary'], arms['auction']),
                                 ceiling_sensitivity=ceiling_sensitivity(
                                     arms['primary'], set(labels) & set(uncertain_dates),
                                     3 if name == 'latest' else 0))
        results[name] = totals
    return results


def profitable(m, minimum):
    return (m['n'] >= minimum and m['blocked'] == 0 and m.get('unknown', 0) == 0 and
            all(isfinite(m[k]) and m[k] > 0 for k in ('net', 'stress')))


def gates(windows_by_group, complete):
    expected = {('hs300', 'development'): (['2021', '2022'], 40)}
    for group in GROUPS:
        expected[group, 'validation'] = ([f'{y}H{h}' for y in (2023, 2024, 2025) for h in (1, 2)], 10)
        expected[group, 'latest'] = (['2026'], 100)
    if not complete or set(expected) != set(windows_by_group):
        return False, False
    mobile = True
    for key, (labels, minimum) in expected.items():
        m = windows_by_group[key]
        folds = m['folds']
        if ([f['period'] for f in folds] != labels or not profitable(m, 100)
                or not m['ex_top3'] > 0 or not all(profitable(f, minimum) for f in folds)):
            return False, False
        mobile = mobile and qualifies(m)
        if key[1] == 'validation':
            mobile = mobile and all(f['rate'] >= .95 for f in folds)
    return True, mobile


def assess(group, stage):
    plan = checked_plan(group, stage)
    records, inputs, audit = replay(group, plan['orders'], plan['sales'])
    if len(records) != len(ARMS)*len(plan['orders']):
        raise ValueError('missing order')
    name = f'{group}_{stage}'
    export(name+'_trades', records)
    results = compare(periods(group, stage), records, plan['uncertain_dates'])
    output = dict(plan=digest(plan), entries=inputs, checks=audit, periods=results,
                  ledger=sha(DEST/(name+'_trades.csv')))
    save(name, output)
    for period, methods in results.items():
        m = methods['primary']
        print(group, period, m['n'], m['net'], m['stress'], m['rate'], m['ceiling'], flush=True)


def report():
    tables, windows_by_group, comparisons, folds = {}, {}, [], []
    archive_complete = True
    for group, stage in RUNS:
        name = f'{group}_{stage}'
        plan, result = checked_plan(group, stage), load(name)
        expected = {detail(group, x['code'], x['day']) for x in plan['orders']}
        if (result['plan'] != digest(plan) or sha(DEST/(name+'_trades.csv')) != result['ledger']
                or result['entries'] != {p: sha(CACHE/p) for p in expected}):
            raise ValueError('report inputs changed')
        checks = result['checks']
        archive_complete = (archive_complete and checks.get('days_checked', 0) == len(expected)
                            and not checks.get('snapshot_disagreement') and not checks.get('entry_unverified')
                            and not plan['quality'].get('short_panel') and not plan['uncertain_dates'])
        tables[name] = dict(quality=plan['quality'], checks=checks, periods=result['periods'])
        for period, methods in result['periods'].items():
            windows_by_group[group, period] = methods['primary']
            for arm, m in methods.items():
                description = dict(group=group, window=period, arm=arm)
                comparisons.append(dict(**description, **{k: v for k, v in m.items()
                                                         if not isinstance(v, (list, dict))}))
                folds.extend(dict(**description, **f) for f in m['folds'])
    complete = False  # The pinned research archives stop before the registered end date.
    screen, _ = gates(windows_by_group, True)
    profit, phone = gates(windows_by_group, complete)
    export('comparison', comparisons)
    export('folds', folds)
    save('report', dict(complete=complete, archive_complete=archive_complete, profit=profit,
                        historical_mobile=phone, observed_profit_screen=screen, results=tables))
    print('Data complete:', complete, 'Observed profit screen:', screen, 'Historical phone gate:', phone)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['freeze', 'assess', 'report'])
    parser.add_argument('group', nargs='?', choices=GROUPS)
    parser.add_argument('stage', nargs='?', choices=['development', 'evaluation'])
    args = parser.parse_args()
    if args.action == 'report':
        report()
    elif (args.group, args.stage) not in RUNS:
        parser.error('select group and stage')
    else:
        (freeze if args.action == 'freeze' else assess)(args.group, args.stage)
