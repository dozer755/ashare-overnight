"""Offline simulation. The development period alone selects the final rule."""
import csv
import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import dataclass

from collect import CACHE, ROOT, START, END, pool, read
from strategy import (RULES, SLOTS, Bar, band, metrics, passed, pick, pnl,
                      qualifies, snapshot, target)

OUT = ROOT/'results'


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fingerprint():
    return {name:sha(ROOT/name) for name in
            ('strategy.py','collect.py','backtest.py','PROTOCOL.md','robot.py','notify.py')}


def save(name, data):
    dest = OUT/name
    tmp = dest.with_suffix('.tmp')
    tmp.write_text(json.dumps(data,ensure_ascii=False,allow_nan=False,indent=2),encoding='utf-8')
    tmp.replace(dest)


def export(name, rows):
    with (OUT/name).open('w',newline='',encoding='utf-8-sig') as f:
        if rows:
            w = csv.DictWriter(f,fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)


@dataclass(frozen=True)
class Session:
    prev: float
    op: float
    close: float
    st: bool
    high1430: float
    terminal: bool


def load(days):
    signals = defaultdict(list)
    sessions, quality = {}, {}
    for code in pool():
        raw = read(code+'_d.csv.gz')
        daily = {r['date']:r for r in raw}
        if len(daily)!=len(raw) or any(r['code']!=code for r in raw):
            raise ValueError(code+' invalid daily')
        if sorted(daily)!=days[:len(daily)]:
            raise ValueError(code+' calendar gap')
        intraday = defaultdict(dict)
        for r in read(code+'_30.csv.gz'):
            date,slot = r['date'],r['time'][8:12]
            if (r['code']!=code or not r['time'].startswith(date.replace('-',''))
                    or slot in intraday[date] or slot not in SLOTS+('1500',) or date not in daily):
                raise ValueError(code+' invalid intraday')
            intraday[date][slot] = Bar(slot,*(float(r[f] or 0) for f in
                                    ('open','high','low','close','volume')))
        counts = Counter()
        for day,row in daily.items():
            if row['tradestatus']!='1':
                counts['suspended'] += 1
                continue
            prev,op,close = (float(row[x] or 0) for x in ('preclose','open','close'))
            if min(prev,op,close)<=0 or row['isST'] not in ('0','1'):
                raise ValueError((code,day,'invalid reference'))
            st = row['isST']=='1'
            data = intraday.get(day,{})
            bars = [data[k] for k in SLOTS if k in data]
            ok = len(bars)==7 and all(b.valid() for b in bars)
            if not ok:
                counts['invalid_prefix'] += 1
            elif st:
                counts['st'] += 1
            else:
                sig = snapshot(code,prev,bars)
                if sig:
                    signals[day].append(sig)
                    counts['eligible'] += 1
            # Closing data are only used to assess the previously selected order.
            terminal = ('1500' in data and data['1500'].valid()
                        and float(row['low']) <= close <= float(row['high']))
            if terminal and abs(data['1500'].close-close)>.001:
                counts['close_difference'] += 1
            if not terminal:
                counts['invalid_final'] += 1
            if bars and abs(bars[0].op-op)>.001:
                counts['open_difference'] += 1
            sessions[day,code] = Session(prev,op,close,st,max(b.high for b in bars) if ok else 0,terminal)
        quality[code] = dict(first=min(daily),last=max(daily),days=len(daily),
                            bars=sum(len(x) for x in intraday.values()),**counts)
    return signals,sessions,quality


def trade(s,day,tomorrow,t,u,exit_rule):
    _,high = band(s.symbol,t.prev,t.st)
    row = dict(day=day,exit_day=tomorrow,symbol=s.symbol,at1430=s.price,limit=s.limit,
               shares=s.shares,buy='',sell='',status='unfilled',reason='limit',
               net=0,stress=0)
    if t.close >= s.limit-.0001 or t.close >= high-.0001:
        return row
    buy = t.close
    sell = 0
    status = 'sold'
    if not t.terminal or u is None:
        reason = 'unverified_close' if not t.terminal else 'suspension_or_missing'
    else:
        down,_ = band(s.symbol,u.prev,u.st)
        if exit_rule=='open':
            reason,sell = 'open',u.op
        elif u.high1430 > target(buy,exit_rule)+.0001:
            reason,sell = 'target',target(buy,exit_rule)
        elif u.high1430 and u.terminal:
            reason,sell = 'close',u.close
        else:
            reason = 'unverified_exit'
        if sell and sell<=down+.0001:
            sell,reason = 0,'limit_down'
    if not sell:
        # Non-executable exits are never counted as wins or silently removed.
        down,_ = band(s.symbol,u.prev if u else buy,u.st if u else False)
        sell,status = min(buy,down),'blocked'
    row.update(buy=buy,sell=sell,status=status,reason=reason,
               net=pnl(s.shares,buy,sell,day,tomorrow),
               stress=pnl(s.shares,buy,sell,day,tomorrow,2))
    return row


def simulate(days,signals,sessions,rule):
    entry,exit_rule = rule.split('-')
    rows = []
    for day,tomorrow in zip(days,days[1:]):
        s = pick(signals.get(day,()),entry)
        if s:
            rows.append(trade(s,day,tomorrow,sessions[day,s.symbol],
                              sessions.get((tomorrow,s.symbol)),exit_rule))
    return rows


def priority(item):
    name,m = item
    return (qualifies(m),m['n']>=100 and m['stress']>0,m['lower'],m['avg']-m['se'],name)


def main():
    OUT.mkdir(exist_ok=True)
    days = [r['calendar_date'] for r in read('calendar.csv.gz')
            if r['is_trading_day']=='1' and START<=r['calendar_date']<=END]
    if days!=sorted(set(days)) or days[0]!=START or days[-1]!=END or len(pool())!=60:
        raise ValueError('unexpected calendar or pool')
    signals,sessions,quality = load(days)
    manifest = {p.name:sha(p) for p in sorted(CACHE.glob('*.csv.gz'))}
    save('quality.json',dict(files=manifest,stocks=quality))
    dev = [d for d in days if d<'2023']
    candidates = {r:metrics(simulate(dev,signals,sessions,r)) for r in RULES}
    rule,development = max(candidates.items(),key=priority)
    frozen = dict(rule=rule,development=development,source=fingerprint(),
                  manifest=sha(OUT/'quality.json'),candidates=candidates)
    save('frozen.json',frozen)
    export('comparison.csv',[dict(rule=r,**m) for r,m in candidates.items()])
    export('development.csv',simulate(dev,signals,sessions,rule))
    folds,validation = [],[]
    for year in ('2023','2024','2025'):
        for h in (1,2):
            block = [d for d in days if d[:4]==year and (int(d[5:7])>6)==(h==2)]
            rows = simulate(block,signals,sessions,rule)
            folds.append(dict(period=year+'H'+str(h),**metrics(rows)))
            validation.extend(rows)
    export('validation.csv',validation)
    export('folds.csv',folds)
    holdout = simulate([d for d in days if d>='2026'],signals,sessions,rule)
    export('holdout.csv',holdout)
    report = dict(rule=rule,development=development,folds=folds,validation=metrics(validation),
                  holdout=metrics(holdout),symbols=len(quality),sessions=len(days),
                  bars=sum(x['bars'] for x in quality.values()),first=days[0],last=days[-1],
                  frozen=sha(OUT/'frozen.json'))
    report['passed'] = passed(report)
    save('report.json',report)
    print(json.dumps(report,indent=2))


if __name__=='__main__':
    main()
