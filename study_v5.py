"""Fit on 2021, freeze the single 2022 decision, then score the evaluation pools."""
import argparse
import csv
from datetime import date
import json

from backtest import OUT, sha
from collect import ROOT
from data_v5 import load, manifest
from model_v5 import EXITS, MODELS, THRESHOLDS, candidates, fit, predict, rule
from profit_review import profit_failure, rank_profitable
from strategy_v4 import Quote, opening_trade
from study_v2 import paired
from study_v3 import stats
from study_v4 import period_ok, periods
from strategy import qualifies

DEST = OUT/'v5'
SOURCES = ('collect.py','collect_v2.py','collect_v3.py','collect_v4.py','collect_v5.py',
           'backtest.py','data_v2.py','data_v5.py','model_v5.py','strategy.py',
           'strategy_v2.py','strategy_v4.py','study_v2.py','study_v3.py','study_v4.py',
           'profit_review.py','study_v5.py','PROTOCOL_V5.md')


def fingerprint():
    return {name:sha(ROOT/name) for name in SOURCES}


def save(name, obj):
    output = DEST/(name+'.json')
    temp = output.with_suffix('.tmp')
    temp.write_text(json.dumps(obj, ensure_ascii=False, allow_nan=False, indent=2),encoding='utf8')
    temp.replace(output)


def read(name):
    return json.loads((DEST/(name+'.json')).read_text(encoding='utf8'))


def export(name, rows):
    with (DEST/(name+'.csv')).open('w',encoding='utf-8-sig',newline='') as f:
        if rows:
            writer = csv.DictWriter(f,fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)


def sessions(days):
    return [(d,e) for d,e in zip(days,days[1:])
            if (date.fromisoformat(e)-date.fromisoformat(d)).days < 5]


def execute(panel, quotes, day, tomorrow, signal, exit_choice):
    key = (tomorrow,signal.symbol)
    return opening_trade(signal, day, tomorrow, panel.sessions[day,signal.symbol],
                         panel.sessions.get(key), quotes.get(key,Quote(0,0)), '50', exit_choice)


def fit_inputs(data, days):
    panel, points, quotes, _ = data
    rows, weights = [], []
    targets = {sell:[] for sell in EXITS}
    for day,tomorrow in sessions(days):
        items = points[day]
        if not items:
            continue
        for point in items:
            rows.append(point.features)
            weights.append(1/len(items))
            for sell in EXITS:
                trade = execute(panel,quotes,day,tomorrow,point.signal,sell)
                targets[sell].append(trade['stress']/10)
    return rows,weights,targets


def rankings(points, days, model):
    pairs = [(day,p) for day in days for p in points[day]]
    scores = predict(model,[p.features for _,p in pairs])
    best = {}
    for (day,p), score in zip(pairs,scores,strict=True):
        previous = best.get(day)
        if previous is None or (score,p.signal.symbol)>previous[:2]:
            best[day] = (score,p.signal.symbol,p.signal)
    return best


def simulate(data, days, best, sell, threshold):
    panel, _, quotes, _ = data
    trades = []
    for day,tomorrow in sessions(days):
        item = best.get(day)
        if item is not None and item[0]>threshold:
            row = execute(panel,quotes,day,tomorrow,item[2],sell)
            trades.append(dict(row,predicted_stress_bps=item[0]))
    return trades


def baseline(data,days):
    panel,_,quotes,picks = data
    return [execute(panel,quotes,d,e,picks[d],'open') for d,e in sessions(days) if picks[d] is not None]


def selection_ok(m):
    return profit_failure(m) is None and m['n']>=40 and m['blocked']==0 and m['ex_top3']>0


def choose(choices):
    eligible = rank_profitable({k:v for k,v in choices.items() if selection_ok(v)})
    if eligible:
        return eligible[0][0],'development_pass'
    active = [(k,v) for k,v in choices.items() if v['n']>0]
    if not active:
        return None,'no_trades'
    best = max(active,key=lambda item: (item[1]['n']>=40 and item[1]['blocked']==0,
                                       item[1]['stress'],item[1]['net'],item[0]))
    return best[0],'diagnostic_only'


def train():
    DEST.mkdir(parents=True,exist_ok=True)
    data = load('original')
    panel,points,_,_ = data
    learning = [d for d in panel.days if d.startswith('2021')]
    validation = [d for d in panel.days if d.startswith('2022')]
    rows,weights,targets = fit_inputs(data,learning)
    models,choices,ledgers = {},{},{}
    for kind in MODELS:
        for sell in EXITS:
            key = f'{kind}-{sell}'
            model = models[key] = fit(rows,targets[sell],weights,kind)
            best = rankings(points,validation[:-1],model)
            for cutoff in THRESHOLDS:
                name = rule(kind,sell,cutoff)
                trades = ledgers[name] = simulate(data,validation,best,sell,cutoff)
                choices[name] = stats(trades,len(validation)-1)
    selected,mode = choose(choices)
    result = dict(rule=selected,mode=mode,models=models,candidates=choices,
                  training_rows=len(rows),training_days=len(learning)-1,
                  fingerprints=fingerprint(),manifest=manifest('original'))
    save('frozen',result)
    export('selection',[dict(rule=k,**v) for k,v in choices.items()])
    export('selection_trades',ledgers[selected] if selected else [])
    print('Selection:',selected,mode,choices.get(selected),flush=True)


def frozen():
    result = read('frozen')
    if (result['fingerprints']!=fingerprint() or result['manifest']!=manifest('original')
            or set(result['candidates'])!=set(candidates())
            or choose(result['candidates'])!=(result['rule'],result['mode'])):
        raise ValueError('research freeze mismatch')
    return result


def evaluate(cohort, data, freeze):
    panel, points, _, _ = data
    name = freeze['rule']
    best, cutoff, sell = {},0,'open'
    if name is not None:
        kind,sell,threshold = name.split('-')
        cutoff = int(threshold)
        best = rankings(points,panel.days,freeze['models'][f'{kind}-{sell}'])
    output, ledger = {},[]
    for window,blocks in periods(panel.days,cohort).items():
        days, base_rows, trades, folds = [],[],[],[]
        for label,ds in blocks:
            rows = simulate(data,ds,best,sell,cutoff)
            base = baseline(data,ds)
            ledger.extend(dict(window=window,fold=label,**r) for r in rows)
            folds.append(dict(period=label,**stats(rows,len(ds)-1)))
            trades.extend(rows)
            base_rows.extend(base)
            days.append(ds)
        count = sum(len(ds)-1 for ds in days)
        total = stats(trades,count)
        output[window] = dict(selected=dict(total,folds=folds,vs_cash=paired(days,[],trades),
                                             vs_baseline=paired(days,base_rows,trades)),
                              baseline=stats(base_rows,count))
    export(cohort+'_trades',ledger)
    return dict(periods=output,stocks=len(panel.audit),bars=sum(a['bars'] for a in panel.audit.values()))


def acceptance(freeze, groups):
    name = freeze['rule']
    if name is None or freeze['mode']!='development_pass' or not selection_ok(freeze['candidates'][name]):
        return False,False
    expected = {'original':{'validation':6,'last':1},'new':{'validation':6,'last':1},
                'early':{'early2020':1}}
    if set(groups)!=set(expected):
        return False,False
    # Selection has its own 40-fill minimum. The phone threshold still applies.
    mobile = qualifies(freeze['candidates'][name])
    for cohort,group in groups.items():
        m = {period:a['selected'] for period,a in group['periods'].items()}
        if {p:len(s['folds']) for p,s in m.items()}!=expected[cohort]:
            return False,False
        for summary in m.values():
            if not period_ok(summary,True) or not all(period_ok(f,False) for f in summary['folds']):
                return False,False
            mobile = mobile and qualifies(summary) and all(f['rate']>=.95 for f in summary['folds'])
    return True,mobile


def test():
    choice = frozen()
    groups,inputs = {},{}
    for group in ('original','new','early'):
        print('Evaluating',group,flush=True)
        data = load(group)
        groups[group] = evaluate(group,data,choice)
        inputs[group] = manifest(group)
    profit,phone = acceptance(choice,groups)
    output = dict(rule=choice['rule'],mode=choice['mode'],frozen=sha(DEST/'frozen.json'),
                  profitable=profit,mobile=phone,groups=groups,inputs=inputs)
    save('report',output)
    comparison = [dict(group=g,period=p,arm=k,
                       **{n:v for n,v in m.items() if n not in ('folds','vs_cash','vs_baseline')})
                  for g,data in groups.items() for p,arms in data['periods'].items() for k,m in arms.items()]
    export('comparison',comparison)
    print('Profit:',profit,'Phone:',phone,flush=True)


if __name__=='__main__':
    cli = argparse.ArgumentParser()
    cli.add_argument('stage',choices=('train','test'))
    (train if cli.parse_args().stage=='train' else test)()
