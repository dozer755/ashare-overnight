"""Freeze a profit-first decision before reading either evaluation pool."""
import argparse
import csv
import json

from backtest import OUT, sha
from collect import ROOT
from data_v4 import load, manifest
from profit_review import profit_failure, rank_profitable
from strategy import qualifies
from strategy_v4 import RULES, experiments, simulate
from study_v2 import paired, windows
from study_v3 import stats

DEST = OUT/'v4'
SOURCES = ('collect.py','collect_v2.py','collect_v3.py','collect_v4.py',
           'backtest.py','data_v2.py','data_v4.py','strategy.py','strategy_v4.py',
           'study_v2.py','study_v3.py','profit_review.py','study_v4.py','PROTOCOL_V4.md')


def fingerprint():
    return {name:sha(ROOT/name) for name in SOURCES}


def save(key, result):
    dest = DEST/(key+'.json')
    tmp = dest.with_suffix('.tmp')
    tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf8')
    tmp.replace(dest)


def read(key):
    return json.loads((DEST/(key+'.json')).read_text(encoding='utf8'))


def export(name, rows):
    with (DEST/(name+'.csv')).open('w', encoding='utf-8-sig', newline='') as f:
        if rows:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)


def development_ok(summary):
    return (profit_failure(summary) is None and summary['n'] >= 100 and summary['blocked']==0
            and len(summary['years'])==2
            and all(y['n']>=40 and y['stress']>0 for y in summary['years']))


def choose(candidates):
    qualified = rank_profitable({name:m for name,m in candidates.items() if development_ok(m)})
    if qualified:
        return qualified[0][0], 'development_pass'
    active = [(name,m) for name,m in candidates.items() if m['n']>0]
    if not active:
        raise ValueError('no fills in any development run')
    def key(item):
        name,m = item
        enough = m['n']>=100 and m['blocked']==0 and min(y['n'] for y in m['years'])>=40
        return enough, m['stress'], m['net'], -m['drawdown'], name
    return max(active, key=key)[0], 'diagnostic_only'


def dev_stats(panel, selections, quotes, rule):
    years, trades, days = [], [], 0
    for y in ('2021','2022'):
        dates = [d for d in panel.days if d.startswith(y)]
        rows = simulate(dates, panel, selections, quotes, rule)
        days += len(dates)-1
        years.append(dict(year=y, **stats(rows,len(dates)-1)))
        trades.extend(rows)
    return dict(stats(trades, days), years=years), trades


def periods(days, cohort):
    if cohort=='early':
        return {'early2020':[('2020', days[60:])]}
    halves, last = windows(days)
    return {'validation':halves, 'last':[('2026', last)]}


def evaluate(cohort, inputs, rule):
    panel, selections, quotes, quality = inputs
    arms = experiments(rule)
    summary, ledgers = {}, []
    for key, blocks in periods(panel.days, cohort).items():
        dates = [d for _,d in blocks]
        n_days = sum(len(ds)-1 for ds in dates)
        records = {}
        for name,strategy in arms.items():
            rows, folds = [], []
            for label, sequence in blocks:
                found = simulate(sequence, panel, selections, quotes, strategy)
                rows.extend(found)
                folds.append(dict(period=label, **stats(found,len(sequence)-1)))
                ledgers.extend(dict(window=key, fold=label, arm=name, rule=strategy, **x) for x in found)
            records[name] = (rows, folds)

        main = {}
        for name,(rows,folds) in records.items():
            m = stats(rows,n_days)
            m.update(folds=folds, vs_cash=paired(dates, [], rows),
                     vs_baseline=paired(dates, records['baseline'][0], rows))
            main[name] = m
        primary, alternate = records['selected'][0], records['other_limit'][0]
        tight, wide = (primary, alternate) if rule.split('-')[1]=='50' else (alternate, primary)
        by_day = {r['day']:r for r in wide}
        if [r['day'] for r in tight] != list(by_day) or any(
                (r['symbol'],r['shares'])!=(by_day[r['day']]['symbol'],by_day[r['day']]['shares'])
                for r in tight):
            raise ValueError('limit comparison used different signals')
        extra = [by_day[r['day']] for r in tight if r['status']=='unfilled'
                 and by_day[r['day']]['status']!='unfilled']
        main['wide_only'] = dict(n=len(extra), wins=sum(r['net']>0 for r in extra),
                                 net=round(sum(r['net'] for r in extra),2),
                                 stress=round(sum(r['stress'] for r in extra),2))
        summary[key] = main
    export(cohort+'_trades', ledgers)
    return dict(quality=quality, periods=summary)


def train():
    DEST.mkdir(parents=True,exist_ok=True)
    inputs = load('original')
    candidates, ledgers = {}, {}
    for rule in RULES:
        candidates[rule], ledgers[rule] = dev_stats(*inputs[:3], rule)
    rule, mode = choose(candidates)
    frozen = dict(rule=rule, mode=mode, candidates=candidates,
                  fingerprints=fingerprint(), manifest=manifest('original'))
    save('frozen',frozen)
    export('development', ledgers[rule])
    export('candidates', [dict(rule=name, **{k:v for k,v in m.items() if k!='years'})
                          for name,m in candidates.items()])
    print(rule, mode, 'dev', candidates[rule]['n'], candidates[rule]['net'],
          candidates[rule]['stress'], flush=True)
    result = evaluate('original', inputs, rule)
    save('original', dict(frozen=sha(DEST/'frozen.json'), **result))


def period_ok(summary, total):
    return (profit_failure(summary) is None and summary['blocked']==0
            and summary['n'] >= (100 if total else 10) and (not total or summary['ex_top3']>0))


def verdict(freeze, completed):
    expected = {'original':{'validation':6,'last':1}, 'new':{'validation':6,'last':1},
                'early':{'early2020':1}}
    if set(completed)!=set(expected):
        return False, False
    for name, group in completed.items():
        if {p:len(arms['selected']['folds']) for p,arms in group['periods'].items()}!=expected[name]:
            return False, False
    required = freeze['mode']=='development_pass' and development_ok(freeze['candidates'][freeze['rule']])
    for group in completed.values():
        for period in group['periods'].values():
            overall = period['selected']
            required = required and period_ok(overall,True) and all(period_ok(m,False) for m in overall['folds'])
    mobile = required and qualifies(freeze['candidates'][freeze['rule']])
    for group in completed.values():
        for period in group['periods'].values():
            overall=period['selected']
            mobile = mobile and qualifies(overall) and all(f['rate']>=.95 for f in overall['folds'])
    return required, mobile


def test():
    frozen_path = DEST/'frozen.json'
    frozen, original = read('frozen'),read('original')
    if (frozen['fingerprints']!=fingerprint() or frozen['manifest']!=manifest('original')
            or original['frozen']!=sha(frozen_path) or set(frozen['candidates'])!=set(RULES)
            or choose(frozen['candidates'])!=(frozen['rule'],frozen['mode'])):
        raise ValueError('unverified freeze')
    groups = dict(original=original)
    files = dict(original=frozen['manifest'])
    # Retain profitable-but-sparse development variants as descriptive evidence.
    # Never use their out-of-sample outcomes to replace the frozen rule.
    exploratory = [r for r,m in frozen['candidates'].items() if profit_failure(m) is None
                   and r!=frozen['rule']]
    diagnostic = []
    for cohort in ('original','new','early'):
        if cohort=='original' and not exploratory:
            continue
        print('Evaluating',cohort,flush=True)
        inputs = load(cohort)
        if cohort!='original':
            groups[cohort] = evaluate(cohort, inputs, frozen['rule'])
            files[cohort] = manifest(cohort)
        for period, blocks in periods(inputs[0].days,cohort).items():
            dates = [ds for _,ds in blocks]
            for rule in exploratory:
                trades = [row for ds in dates for row in simulate(ds,*inputs[:3],rule)]
                m = stats(trades,sum(len(ds)-1 for ds in dates))
                diagnostic.append(dict(cohort=cohort,period=period,rule=rule,**m))
    profitable, mobile = verdict(frozen,groups)
    output = dict(rule=frozen['rule'], mode=frozen['mode'], arms=experiments(frozen['rule']),
                  frozen=sha(frozen_path), profitable=profitable, mobile=mobile, groups=groups,
                  exploratory=diagnostic)
    save('manifest',files)
    save('report',output)
    comparison = []
    for cohort,group in groups.items():
        for period,arms in group['periods'].items():
            for label,m in arms.items():
                if label!='wide_only':
                    comparison.append(dict(cohort=cohort,period=period,arm=label,
                                           **{k:v for k,v in m.items() if k not in ('folds','vs_cash','vs_baseline')}))
    export('comparison',comparison)
    export('exploratory',diagnostic)
    print('Research profit gate:',profitable,'Phone gate:',mobile)


if __name__=='__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('stage',choices=('train','test'))
    (train if parser.parse_args().stage=='train' else test)()
