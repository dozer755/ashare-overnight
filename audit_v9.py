"""Independently recompute cash, first qualifying bars, order sequence and promotion decisions."""
from collections import defaultdict
import csv
from decimal import Decimal as D, ROUND_FLOOR, ROUND_HALF_EVEN
from functools import lru_cache
import json

from audit_v7 import (CENT, ROUNDING_TOLERANCE, amount, calendar, cash, compare, flag,
                      parsed, passes, read_json, require, sha, summary)
from panel_v7 import connect
from quality_v9 import CANDIDATES, RULES, select, setup
from study_v9 import DEST, DEV_GROUPS, MODES, TEST_GROUPS, identity
from tape_v9 import Tape


@lru_cache(maxsize=65536)
def minimum(n, buy, a, b):
    gross = buy*n
    cost = gross + max(D(5),gross/4000) + n*CENT
    cost += gross*(D('.00002') if a.isoformat()<'2022-04-29' else D('.00001'))
    desired = cost/50
    sale = (D('1.02')*buy).quantize(CENT,rounding=ROUND_FLOOR)
    while cash(n,buy,sale,a,b,1).quantize(CENT,rounding=ROUND_HALF_EVEN) <= desired:
        sale += CENT
    return sale


def first_exit(r, quotes, days, i, strict):
    """Independent forward scan on the same validated quotes, with decimal target arithmetic."""
    n, code, buy = r['shares'], r['code'], r['buy']
    gapped = event = False
    mark = buy
    for j in range(i,len(days)):
        q = quotes.get((code,days[j]))
        offset = j-i
        if not q or not q.close or not q.low:
            gapped = True
        elif q.low:
            mark = min(mark,D(str(q.low)))
        if not offset:
            continue
        target = minimum(n,buy,days[i],days[j])
        if not q or not q.ref or not q.prev or not q.down or not q.up or q.up<=q.down:
            gapped = True
        else:
            event |= round(q.ref*100)!=round(q.prev*100)
            for tm in range(575,901,5):
                if 690<tm<785 or (offset==3 and tm==900):
                    continue
                x = q.bars.get(tm)
                if (not x or x.low < max(q.low,q.down) or x.high > min(q.high,q.up)
                        or not x.low <= x.op <= x.high or not x.low <= x.close <= x.high):
                    gapped = True
                    continue
                if x.qty<20*n:
                    continue
                if offset>3 or (offset==3 and tm>=885):
                    if x.op>q.down:
                        return (days[j],tm,D(str(x.op)),'expiry' if offset==3 else 'delayed',
                                target,gapped,event)
                elif (not strict or 575<tm<900) and D(str(x.close if strict else x.high))>max(
                        target,D(str(q.down))):
                    return days[j],tm,max(target,D(str(q.down))),'target',target,gapped,event
        if offset>=3:
            if q and q.down:
                mark = min(mark,D(str(q.down)))
            elif offset==3:
                mark = min(buy,mark)*(D('.8') if code.startswith(('sz.30','sh.68')) else D('.9'))
    return days[-1],900,max(CENT,mark.quantize(CENT)),'end_mark',target,gapped,event


def verify_orders(rows, days, picks, quotes, strict):
    unlocked = 0
    seen = iter(rows)
    for i,day in enumerate(days):
        if i<unlocked or day not in picks or i+3>=len(days):
            continue
        if max((days[j+1]-days[j]).days for j in range(i,i+3))>=5:
            continue
        r = next(seen,None)
        s = picks[day]
        label = (day,s.code,strict)
        require(r and r['day']==day and r['code']==s.code and r['planned_exit']==days[i+3],
                (label,'missing signal or overlapping funds'))
        cap = min((D(str(s.signal))*D('1.005')).quantize(CENT,rounding=ROUND_FLOOR),D(str(s.upper)))
        qty = int(D(99900)//(100*cap))*100
        require((r['limit'],r['shares'])==(cap,qty),(label,'invalid limit or cash allocation'))
        enough = qty >= (200 if s.board=='star' else 100)
        valid = (all(v and v>0 for v in (s.bar_open,s.bar_high,s.bar_low,s.bar_close,s.bar_volume))
                 and s.daily_low-.0001 <= s.bar_low <= min(s.bar_open,s.bar_close)
                 and max(s.bar_open,s.bar_close) <= s.bar_high <= s.daily_high+.0001)
        if not enough or (valid and (D(str(s.bar_low))>=cap or s.bar_volume<20*qty)):
            require(r['status']=='unfilled' and r['reason']=='limit_or_volume' and not r['exit_day']
                    and not any(r[f] for f in ('net','stress','adverse','buy','sell','minute','target','offset')),
                    (label,'unfilled order charged'))
            continue
        buy = min(cap,D(str(s.bar_open))) if valid else cap
        require(r['buy']==buy,(label,'wrong purchase'))
        expected = first_exit(r,quotes,days,i,strict)
        require(expected==tuple(r[f] for f in ('exit_day','minute','sell','reason','target','incomplete','event')),
                (label,'first executable exit differs',expected,r))
        exit_,tm,sale,why,*_ = expected
        offset = days.index(exit_)-i
        blocked = why in ('delayed','end_mark')
        status = 'unknown' if not valid else ('blocked' if blocked else 'sold')
        require(offset>0 and r['offset']==offset and r['blocked']==blocked and r['status']==status,
                (label,'T+1 or blocked exit status'))
        adverse = min(cap,D(str(s.bar_high))) if valid else cap
        for field, price, ticks in [('net',buy,1),('stress',buy,2),('adverse',adverse,2)]:
            expected_cash = cash(qty,price,sale,day,exit_,ticks)
            require(abs(expected_cash-r[field])<=ROUNDING_TOLERANCE,(label,field))
        unlocked = i + offset + int(tm>870)
    require(next(seen,None) is None,'unexpected extra order')


def check_metrics(rows, days, metrics, label):
    comparison = summary(rows,days)
    hits = [r for r in rows if r['reason']=='target']
    comparison.update(delayed=sum(r['reason']=='delayed' for r in rows),
                      incomplete=sum(r['incomplete'] for r in rows), targets=len(hits),
                      target_net=sum(r['net'] for r in hits),
                      other_net=sum(r['net'] for r in rows if r['reason']!='target'))
    compare(comparison,metrics,label)
    require(metrics['target_days']==[sum(r['offset']==i for r in hits) for i in (1,2,3)],
            (label,'wrong target dates'))


def verify_ledger(db, path, doc, groups, trading, rules=RULES, selector=select):
    rows = defaultdict(list)
    require(sha(path)==doc['ledger'],'ledger signature')
    with path.open(encoding='utf8',newline='') as f:
        for raw in csv.DictReader(f):
            r = parsed(raw)
            r.update(target=amount(r['target']), incomplete=flag(r['incomplete']),
                     offset=int(r['offset']), minute=int(r['minute']))
            require(r['mode'] in MODES and r['rule'] in rules and
                    any(r['period'] in names for names in groups.values()),'foreign row')
            rows[r['mode'],r['rule'],r['period']].append(r)
    summaries = doc['summaries']
    for block, periods in groups.items():
        for name in periods:
            days = trading[name]
            picks, meta = selector(db,days)
            require(doc['coverage'][name]==meta,'universe coverage changed')
            quotes = Tape(db,days,picks)
            for mode in MODES:
                for rule in rules:
                    trades = rows[mode,rule,name]
                    verify_orders(trades,days,picks[rule],quotes,mode=='strict')
                    check_metrics(trades,len(days),summaries[mode][rule]['parts'][name],(mode,rule,name))
            del quotes
            print('Verified',name,flush=True)
        for mode in MODES:
            for rule in rules:
                all_rows = [r for p in periods for r in rows[mode,rule,p]]
                count_days = sum(len(trading[p]) for p in periods)
                check_metrics(all_rows,count_days,summaries[mode][rule]['totals'][block],(mode,rule,block))
    return sum(map(len,rows.values()))


def verify_choice(dev, test, candidates=CANDIDATES):
    ok = lambda m,n: passes(m,n) and not m['incomplete'] and not m['events']
    qualified = []
    options = dev['summaries']['base']
    for rule in sorted(candidates):
        x = options[rule]
        m = x['totals']['development']
        if ok(m,100) and m['ex_top3']>0 and all(ok(p,35) for p in x['parts'].values()):
            qualified.append(rule)
    def order(rule):
        m = options[rule]['totals']['development']
        return (-m['daily'],-m['stress'],m['drawdown'],-m['rate'],rule)
    winner = (min(qualified,key=order) if qualified else
              max(sorted(candidates),key=lambda k:options[k]['totals']['development']['stress']))
    require(dev['choice']==winner==test['choice'] and dev['dev_pass']==bool(qualified),'wrong choice')
    review = test['summaries']['base'][winner]
    totals = [options[winner]['totals']['development'],*review['totals'].values()]
    profit = (bool(qualified) and all(ok(m,100) and m['ex_top3']>0 for m in totals)
              and all(ok(m,10) for m in review['parts'].values())
              and all(ok(m,1) for doc in (dev,test)
                      for m in doc['summaries']['strict'][winner]['totals'].values()))
    phone = (profit and all(m['rate']>=.95 and m['lower']>=.95 for m in totals)
             and all(m['rate']>=.95 for m in review['parts'].values()))
    require(test['profit']==profit and test['historical_mobile']==phone and test['delivery']=='silent',
            'wrong gate')


def main():
    dev, test = read_json(DEST/'frozen.json'),read_json(DEST/'report.json')
    require(dev['fingerprint']==identity() and test['frozen']==sha(DEST/'frozen.json'),'input change')
    trading = calendar()
    with connect(read_only=True) as db:
        setup(db)
        n = verify_ledger(db,DEST/'development.csv',dev,DEV_GROUPS,trading)
        m = verify_ledger(db,DEST/'evaluation.csv',test,TEST_GROUPS,trading)
    verify_choice(dev,test)
    print(json.dumps(dict(development=n,evaluation=m,profit=test['profit'],
                          historical_mobile=test['historical_mobile'],report=sha(DEST/'report.json'))))


if __name__ == '__main__':
    main()
