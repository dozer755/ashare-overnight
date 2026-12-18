"""Replay a pre-registered reversal with one capital slot and one-to-three-day exits."""
import argparse
from collections import Counter
import csv
from dataclasses import dataclass
from datetime import date
import hashlib
import json
from math import isfinite
from pathlib import Path

import numpy as np

from backtest import OUT
from collect import ROOT
from panel_v7 import DB, connect, reference_calendar
from strategy import CAPITAL, metrics, pnl, qualifies


DEST = OUT/'v7'
DURATIONS = (1, 2, 3)
DEV = ('2022', '2023')
EVAL = ('2024H1', '2024H2', '2025H1', '2025H2', '2026')
SOURCES = ('PROTOCOL_V7.md', 'panel_v7.py', 'study_v7.py', 'strategy.py',
           'collect_v6.py', 'daily_archive_v6.py', 'archive_v6.py')
SQL = """
WITH usable AS (
    SELECT *, p1430/prev_close-1 AS change
    FROM panel
    WHERE date BETWEEN ? AND ?
      AND board IN ('main','chinext','star') AND is_st IS FALSE
      AND limit_pct IN (10,20) AND prev_close>0 AND down_limit>0 AND up_limit>down_limit
      AND p_count=42 AND p_distinct=42 AND p1430>0 AND p1400>0 AND p_low>0
      AND p1430 BETWEEN down_limit AND up_limit
), market AS (
    SELECT date, count(*) AS names, median(change) AS median_change
    FROM usable GROUP BY date
), signals AS (
    SELECT m.date, p.code, p.board, p.p1430, p.up_limit, p.change, m.median_change,
           rank() OVER (PARTITION BY m.date ORDER BY p.change, p.prior_amount_20 DESC, p.code) AS rank
    FROM market m JOIN usable p ON p.date=m.date
    WHERE m.names>=500 AND m.median_change>=-0.01 AND p.p1430>=8
      AND p.prev_gap_sessions=1 AND p.prior_ret_5 IS NOT NULL AND p.prior_ret_20>0
      AND p.prior_amount_20>=200000000 AND p.p_amount>=100000000 AND p.prior_vol_20 IS NOT NULL
      AND p.change>=-0.05-1e-12 AND p.change<=-0.025+1e-12
      AND p.change<=m.median_change-0.02+1e-12
      AND p.p1430>p.p1400 AND p.p1430>=p.p_low*1.005-1e-10
), picks AS (
    SELECT * EXCLUDE(rank) FROM signals WHERE rank=1
)
SELECT s.date, s.code, s.board, s.p1430, s.up_limit, s.change, s.median_change,
       p.entry_open, p.entry_high, p.entry_low, p.entry_close, p.entry_volume,
       p.daily_low, p.daily_high
FROM picks s JOIN panel p USING(date,code)
ORDER BY s.date
"""


def period_days(name):
    days = tuple(d for d in reference_calendar() if str(d.year) == name[:4]
                 and (len(name) == 4 or (d.month <= 6) == (name[5] == '1')))
    if len(days) < 4:
        raise ValueError('missing calendar block')
    return days


def hash_file(path: Path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def fingerprint(database):
    return dict(data=hash_file(database), sources={name: hash_file(ROOT/name) for name in SOURCES})


def query_dates(db, days):
    picks = {}
    for row in db.execute(SQL, [days[0], days[-1]]).fetchall():
        d, *fields = row
        if d in picks:
            raise ValueError('duplicate date in ranked picks')
        picks[d] = Entry(*fields)
    codes = sorted({p.code for p in picks.values()})
    prices, openings = {}, {}
    if codes:
        rows = db.execute("""
            SELECT code,date,daily_close,daily_low,exit_date,exit_open,exit_down_limit,
                   exit_up_limit,exit_prev_close,exit_volume
            FROM panel WHERE date BETWEEN ? AND ? AND code IN (SELECT unnest(?))
        """, [days[0], days[-1], codes]).fetchall()
        for c,d,close,low,t,op,down,up,ref,volume in rows:
            prices[c,d] = (close,low)
            if t is not None:
                openings[c,t] = Opening(op,down,up,ref,volume,close)
    return picks, prices, openings


def cents(value):
    return round(value*100)


def positive(*prices):
    return all(p is not None and isfinite(p) and p > 0 for p in prices)


@dataclass(frozen=True)
class Entry:
    code: str
    board: str
    signal: float
    upper: float
    change: float
    market: float
    bar_open: float | None
    bar_high: float | None
    bar_low: float | None
    bar_close: float | None
    bar_volume: float | None
    daily_low: float
    daily_high: float

    def order(self):
        limit_fen = min(cents(self.signal)*1005//1000, cents(self.upper))
        shares = (CAPITAL-100)//limit_fen*100
        limit = limit_fen/100
        if shares < (200 if self.board == 'star' else 100):
            return 'unfilled', shares, limit, 0, 0
        values = (self.bar_open,self.bar_high,self.bar_low,self.bar_close,self.bar_volume)
        valid_range = (positive(*values,self.daily_low,self.daily_high)
                       and self.daily_low-.0001 <= self.bar_low <= min(self.bar_open,self.bar_close)
                       <= max(self.bar_open,self.bar_close) <= self.bar_high <= self.daily_high+.0001)
        if not valid_range:
            return 'unknown', shares, limit, limit, limit
        if cents(self.bar_low) >= limit_fen or shares*20 > self.bar_volume:
            return 'unfilled', shares, limit, 0, 0
        return 'filled', shares, limit, min(self.bar_open,limit), min(self.bar_high,limit)


@dataclass(frozen=True)
class Opening:
    price: float | None
    lower: float | None
    upper: float | None
    reference: float | None
    volume: float | None
    previous_close: float

    def executable(self):
        return (positive(self.price,self.lower,self.upper,self.reference,self.volume)
                and cents(self.lower) < cents(self.price) <= cents(self.upper))

    def event(self):
        return (positive(self.reference,self.previous_close) and
                cents(self.reference) != cents(self.previous_close))


@dataclass
class Holding:
    rule: int
    code: str
    day: date
    expected: date
    shares: int
    limit: float
    buy: float
    adverse: float
    unknown: bool
    mark: float
    event: bool = False
    blocked: bool = False

    def cash(self, sell, when):
        return (pnl(self.shares,self.buy,sell,self.day.isoformat(),when.isoformat()),
                pnl(self.shares,self.buy,sell,self.day.isoformat(),when.isoformat(),2),
                pnl(self.shares,self.adverse,sell,self.day.isoformat(),when.isoformat(),2))

    def record(self, sell, when, reason):
        net, stress, adverse = self.cash(sell, when)
        status = 'unknown' if self.unknown else ('blocked' if self.blocked else 'sold')
        return dict(day=str(self.day), exit_day=str(when), planned_exit=str(self.expected),
                    holding=self.rule,code=self.code,shares=self.shares,limit=self.limit,buy=self.buy,
                    sell=sell,status=status,reason=reason,net=net,stress=stress,
                    adverse=adverse,event=self.event,blocked=self.blocked)


def permitted(days, idx):
    return idx+3 < len(days) and all(
        (days[i+1]-days[i]).days < 5 for i in range(idx,idx+3))


def replay(days, picks, prices, openings, hold):
    """Open attempts precede signals. A blocked holding consumes the single capital slot."""
    if hold not in DURATIONS or list(days) != sorted(set(days)):
        raise ValueError('bad holding period or calendar')
    active, orders, nav, realised = None, [], {}, {}
    cash = 0
    skips = Counter()
    for i, day in enumerate(days):
        realised[day] = 0.0
        if active:
            quote = openings.get((active.code,day))
            active.event |= bool(quote and quote.event())
            if day >= active.expected:
                if quote and quote.executable():
                    record = active.record(quote.price,day,'open' if not active.blocked else 'delayed_open')
                    realised[day] += record['net']
                    cash += record['net']
                    orders.append(record)
                    active = None
                else:
                    active.blocked = True
                    if quote and positive(quote.lower):
                        active.mark = min(active.mark,quote.lower)
                    elif day == active.expected:
                        active.mark *= .8 if active.code.startswith(('sz.30','sh.68')) else .9
        if day in picks:
            if not permitted(days,i):
                skips['calendar'] += 1
            elif active:
                skips['capital'] += 1
            else:
                pick = picks[day]
                state, shares, limit, buy, adverse = pick.order()
                active = Holding(hold,pick.code,day,days[i+hold],shares,limit,buy,adverse,
                                 state=='unknown',buy)
                if state == 'unfilled':
                    row = dict(day=str(day),exit_day='',planned_exit=str(days[i+hold]),holding=hold,
                               code=pick.code,shares=shares,limit=limit,buy=0,sell=0,
                               status='unfilled',reason='limit_or_volume',net=0,stress=0,
                               adverse=0,event=False,blocked=False)
                    orders.append(row)
                    active = None
        if active:
            close, low = prices.get((active.code,day),(None,None))
            if positive(close,low):
                active.mark = min(active.mark,low) if active.blocked else close
            if i == len(days)-1:
                if not active.blocked:
                    raise ValueError('unmatured at end of block')
                mark = max(.01, round(active.mark,2))
                row = active.record(mark,day,'end_mark')
                realised[day] += row['net']
                cash += row['net']
                orders.append(row)
                active = None
        nav[day] = round(cash+(active.cash(max(.01,active.mark),day)[0] if active else 0),2)
    return sorted(orders,key=lambda r:r['day']), realised, nav, dict(skips)


def bootstrap(runs):
    rng = np.random.default_rng(20261218)
    all_sums = np.zeros(3000)
    total = 0
    for run in runs:
        data = np.array(tuple(run.values()))
        width = min(10,len(data))
        total += len(data)
        indexes = rng.integers(len(data),size=(len(all_sums),(len(data)+width-1)//width))
        chunks = (indexes[:,:,None]+np.arange(width)) % len(data)
        all_sums += data[chunks.reshape(len(all_sums),-1)[:,:len(data)]].sum(axis=1)
    return [round(float(value),2) for value in np.quantile(all_sums/total,[.025,.975])]


def stats(runs):
    rows = [row for run, *_ in runs for row in run]
    fills = [row for row in rows if row['status'] != 'unfilled']
    result = metrics(rows)
    days = sum(len(run[1]) for run in runs)
    gain = [r['net'] for r in fills if r['net']>0]
    loss = [r['net'] for r in fills if r['net']<0]
    peak = drawdown = base = 0
    for _, _, nav, _ in runs:
        for level in nav.values():
            peak = max(peak,base+level)
            drawdown = max(drawdown,peak-base-level)
        base += list(nav.values())[-1]
    skips = Counter()
    for _, _, _, omitted in runs:
        skips.update(omitted)
    result.update(days=days,daily=round(result['net']/days,2),unknown=sum(r['status']=='unknown' for r in rows),
                  blocked=sum(r['blocked'] for r in rows),unfilled=len(rows)-len(fills),
                  delayed=sum(r['reason']=='delayed_open' for r in rows),
                  marked=sum(r['reason']=='end_mark' for r in rows),
                  adverse=round(sum(r['adverse'] for r in rows),2),
                  events=sum(r['event'] for r in fills),
                  ex_events=round(sum(r['net'] for r in fills if not r['event']),2),
                  ex_top3=round(result['net']-sum(sorted(gain,reverse=True)[:3]),2),
                  drawdown=round(drawdown,2),average_win=round(sum(gain)/len(gain),2) if gain else None,
                  average_loss=round(sum(loss)/len(loss),2) if loss else None,
                  profit_factor=round(-sum(gain)/sum(loss),4) if loss else None,
                  skipped=skips,interval=bootstrap([run[1] for run in runs]))
    return result


def periods(db, names):
    runs = {hold:{} for hold in DURATIONS}
    for name in names:
        days = period_days(name)
        picks, prices, openings = query_dates(db,days)
        for hold in DURATIONS:
            runs[hold][name] = replay(days,picks,prices,openings,hold)
        print(name, len(picks),'signal dates',flush=True)
    return runs


def qualify(m, minimum):
    return (m['n']>=minimum and not m['unknown'] and not m['blocked']
            and m['net']>0 and m['stress']>0)


def study(runs, groups):
    return {str(length): {
        'parts':{name:stats([run]) for name,run in data.items()},
        'totals':{window:stats([data[name] for name in names]) for window,names in groups.items()}}
            for length,data in runs.items()}


def choose(development):
    eligible = []
    for length, result in development.items():
        combined = result['totals']['development']
        if (qualify(combined,100) and combined['ex_top3']>0
                and all(qualify(part,35) for part in result['parts'].values())):
            eligible.append((combined['daily'],combined['stress'],-combined['drawdown'],
                             combined['rate'],-int(length),length))
    if eligible:
        return max(eligible)[-1], True
    return max(development,key=lambda k: (development[k]['totals']['development']['stress'],-int(k))), False


def write(name, value):
    DEST.mkdir(parents=True,exist_ok=True)
    target = DEST/name
    tmp = target.with_suffix('.tmp')
    tmp.write_text(json.dumps(value,indent=2,ensure_ascii=False,allow_nan=False),encoding='utf8')
    tmp.replace(target)


def export(runs, name):
    rows = [dict(period=period,**row) for groups in runs.values()
            for period, run in groups.items() for row in run[0]]
    if rows:
        with (DEST/name).open('w',encoding='utf8',newline='') as f:
            w = csv.DictWriter(f,fieldnames=rows[0].keys())
            w.writeheader()
            w.writerows(rows)


def develop(database):
    key = fingerprint(database)
    with connect(database,read_only=True) as db:
        traces = periods(db,DEV)
    summaries = study(traces,{'development':DEV})
    hold,qualified = choose(summaries)
    document = dict(fingerprint=key,hold=hold,dev_pass=qualified,summaries=summaries)
    write('frozen.json', document)
    export(traces,'development.csv')
    print('Frozen',hold,'development passed',qualified,flush=True)


def evaluate(database):
    frozen = json.loads((DEST/'frozen.json').read_text(encoding='utf8'))
    if frozen['fingerprint'] != fingerprint(database) or choose(frozen['summaries']) != (
            frozen['hold'],frozen['dev_pass']):
        raise ValueError('study inputs changed after freeze')
    with connect(database,read_only=True) as db:
        traces = periods(db,EVAL)
    summaries = study(traces,{'validation':EVAL[:4],'latest':EVAL[4:]})
    active = summaries[frozen['hold']]
    net_ok = (frozen['dev_pass'] and all(qualify(m,100) and m['ex_top3']>0
                                        for m in active['totals'].values())
              and all(qualify(m,10) for m in active['parts'].values()))
    historical_mobile = (net_ok and qualifies(frozen['summaries'][frozen['hold']]['totals']['development'])
                         and all(qualifies(v) for v in active['totals'].values())
                         and all(v['rate']>=.95 for v in active['parts'].values()))
    output = dict(frozen=hash_file(DEST/'frozen.json'),hold=frozen['hold'],dev_pass=frozen['dev_pass'],
                  profit=net_ok,historical_mobile=historical_mobile,summaries=summaries)
    write('report.json',output)
    export(traces,'evaluation.csv')
    print('Profit:',net_ok,'Historical phone gate:',historical_mobile,flush=True)


if __name__=='__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action',choices=('develop','evaluate'))
    parser.add_argument('--database',type=Path,default=DB)
    args = parser.parse_args()
    (develop if args.action=='develop' else evaluate)(args.database)
