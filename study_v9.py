"""Compare three quality entries, matched controls and two legacy entries with net 2% exits."""
import argparse
import csv
import json

from archive_v9 import verify
from collect import ROOT
from execution_v9 import replay, summarize
from panel_v7 import DB, connect
from quality_v9 import CANDIDATES, RULES, select, setup
from strategy import qualifies
from study_v7 import DEV, EVAL, fingerprint, hash_file, period_days
from tape_v9 import Tape

DEST = ROOT/'results'/'v9'
INPUTS = ('PROTOCOL_V9.md','archive_v9.py','quality_v9.py','execution_v9.py',
          'tape_v9.py','study_v9.py','minute_archive_v6.py','study_v8.py','collect.py')
MODES = ('base','strict')
DEV_GROUPS = {'development':DEV}
TEST_GROUPS = {'validation':EVAL[:4],'latest':EVAL[4:]}


def identity():
    key = fingerprint(DB)
    key['files'] = verify()
    key['sources'].update({f:hash_file(ROOT/f) for f in INPUTS})
    return key


def usable(m, minimum):
    return (m['n']>=minimum and m['net']>0 and m['stress']>0
            and not any(m[k] for k in ('unknown','blocked','incomplete','events')))


def develop_ok(result):
    dev = result['totals']['development']
    return (usable(dev,100) and dev['ex_top3']>0 and
            all(usable(result['parts'][p],35) for p in DEV))


def choose(options, rules=CANDIDATES):
    scores = {k:options[k]['totals']['development'] for k in sorted(rules)}
    candidates = [k for k in scores if develop_ok(options[k])]
    if not candidates:
        return max(scores,key=lambda k:scores[k]['stress']), False
    def score(k):
        m = scores[k]
        return (m['daily'],m['stress'],-m['drawdown'],m['rate'])
    return max(candidates,key=score), True


def gates(frozen, tested):
    k = frozen['choice']
    dev = frozen['summaries']['base'][k]
    check = tested['base'][k]
    totals = [dev['totals']['development'],*check['totals'].values()]
    stricter = [frozen['summaries']['strict'][k]['totals']['development'],
                *tested['strict'][k]['totals'].values()]
    profit = (frozen['dev_pass'] and develop_ok(dev)
              and all(usable(x,100) and x['ex_top3']>0 for x in totals[1:])
              and all(usable(x,10) for x in check['parts'].values())
              and all(usable(x,1) for x in stricter))
    mobile = (profit and all(qualifies(x) for x in totals)
              and all(x['rate']>=0.95 for x in check['parts'].values()))
    return dict(profit=profit, historical_mobile=mobile, delivery='silent')


def report(runs, groups):
    return {mode:{rule:{
                'parts':{name:summarize([trace]) for name,trace in parts.items()},
                'totals':{window:summarize([parts[n] for n in names]) for window,names in groups.items()}
            } for rule,parts in family.items()} for mode,family in runs.items()}


def run(groups, rules=RULES, selector=select, init=setup):
    runs = {mode:{k:{} for k in rules} for mode in MODES}
    coverage = {}
    with connect(DB, read_only=True) as db:
        init(db)
        for name in (p for block in groups.values() for p in block):
            days = period_days(name)
            chosen, coverage[name] = selector(db,days)
            print(name,'signal dates',{k:len(v) for k,v in chosen.items()},flush=True)
            quotes = Tape(db, days, chosen)
            for k, picks in chosen.items():
                for mode in MODES:
                    runs[mode][k][name] = replay(days,picks,quotes,strict=mode=='strict')
            del quotes
    return runs, coverage


def write_json(path, obj):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(obj,ensure_ascii=False,allow_nan=False,indent=2)+'\n',encoding='utf8')
    tmp.replace(path)


def export(path, runs):
    tmp = path.with_suffix('.tmp')
    with tmp.open('w',encoding='utf8',newline='') as stream:
        writer = None
        for mode, family in runs.items():
            for rule, trials in family.items():
                for period, trace in trials.items():
                    for trade in trace[0]:
                        row = dict(mode=mode,rule=rule,period=period,**trade)
                        if writer is None:
                            writer = csv.DictWriter(stream,fieldnames=list(row))
                            writer.writeheader()
                        writer.writerow(row)
    tmp.replace(path)
    return hash_file(path)


def display(summaries):
    for mode, family in summaries.items():
        for k,r in family.items():
            for p,m in r['totals'].items():
                print(mode,k,p,{f:m[f] for f in
                    ('n','targets','net','stress','ex_top3','drawdown','rate','incomplete','events','blocked')},
                    flush=True)


def develop():
    DEST.mkdir(parents=True,exist_ok=True)
    key = identity()
    runs, meta = run(DEV_GROUPS)
    summaries = report(runs,DEV_GROUPS)
    choice, ok = choose(summaries['base'])
    ledger = export(DEST/'development.csv',runs)
    write_json(DEST/'frozen.json',dict(fingerprint=key,choice=choice,dev_pass=ok,coverage=meta,
                                      ledger=ledger,summaries=summaries))
    display(summaries)
    print('Frozen:',choice,'development passed:',ok)


def evaluate():
    freeze = DEST/'frozen.json'
    frozen = json.loads(freeze.read_text(encoding='utf8'))
    if (frozen['fingerprint']!=identity() or frozen['ledger']!=hash_file(DEST/'development.csv')
            or choose(frozen['summaries']['base'])!=(frozen['choice'],frozen['dev_pass'])):
        raise ValueError('inputs or development choice changed')
    runs, meta = run(TEST_GROUPS)
    summaries = report(runs,TEST_GROUPS)
    ledger = export(DEST/'evaluation.csv',runs)
    verdict = gates(frozen,summaries)
    write_json(DEST/'report.json',dict(frozen=hash_file(freeze),choice=frozen['choice'],coverage=meta,
                                      ledger=ledger,summaries=summaries,**verdict))
    display(summaries)
    print(verdict)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('develop','evaluate'))
    (develop if parser.parse_args().action=='develop' else evaluate)()
