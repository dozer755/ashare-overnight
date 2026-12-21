"""Post-v9 exploratory exit comparison on already inspected historical dates.

Reuses the frozen entry choice and every v9 period with no tuning. Both variants
retain the v9 net >2% target until risk exit is requested, and T+3 expiry.

loss15: after an executable target check fails on a valid five-minute bar,
request liquidation if full net at that bar's observed close is <= -1.5%
of invested cash. The check does not require size to be executable at close.

t1_midday_underwater: request liquidation when the T+1 11:30 bar closes and
full net at its observed close is negative.

Cancel target on request. Starting with the next eligible five-minute interval
sell at its actual opening observation, not the trigger/target or best price.
Skip first and final bars of the session for early exits, require actual
opening price > limit-down and the original 5% share participation check.
Order remains pending until a sale or the v9 T+3 expiry recovery path.
"""
from collections import Counter
from decimal import Decimal as D, ROUND_HALF_EVEN
import json
from unittest.mock import patch

from audit_v7 import CENT, ROUNDING_TOLERANCE, cash, require
import execution_v9 as execution
from panel_v7 import DB, connect
from quality_v9 import select, setup
from strategy import pnl
from study_v7 import hash_file, period_days
from study_v9 import DEV_GROUPS, DEST, MODES, TEST_GROUPS, export, write_json
from tape_v9 import Tape

SPECS = ('baseline','loss15','t1_midday_underwater')
GROUPS = dict(DEV_GROUPS, **TEST_GROUPS)
ORIGINAL_TRADE = execution.trade


def stop_at(spec, offset, tm, shares, buy, close, purchase, sale):
    net = D(str(pnl(shares, buy, close, str(purchase), str(sale))))
    if spec == 'loss15':
        return net <= -execution.invested(shares, buy, purchase)*D('.015')
    if spec == 't1_midday_underwater':
        return offset==1 and tm==690 and net<0
    raise ValueError(spec)


def stop_trade(days, i, entry, tape, spec, strict):
    trigger = None
    buy = entry.order()[3]

    def attempt(quote, offset, shares, target, strict):
        nonlocal trigger
        if not quote or not execution.positive(quote.down,quote.up,quote.ref,quote.prev) or quote.up<=quote.down:
            return None, True
        incomplete = False
        price = max(target, quote.down)
        for tm in execution.SLOTS:
            if offset == 3 and tm > 895:
                break
            bar = quote.bars.get(tm)
            if not bar or not bar.valid(quote):
                incomplete = True
                continue
            enough = bar.qty >= shares*20
            expiry = offset>3 or (offset==3 and tm>execution.EXPIRY)
            if expiry:
                if enough and bar.op>quote.down:
                    return (tm,bar.op,'delayed' if offset>3 else 'expiry'), incomplete
                continue
            if trigger is not None:
                if enough and bar.op>quote.down and tm not in (575,900):
                    return (tm,bar.op,'early_loss'), incomplete
                continue
            if (enough and price<=quote.up and bar.high>price
                    and (not strict or (tm not in (575,900) and bar.close>price))):
                return (tm,price,'target'), incomplete
            if stop_at(spec,offset,tm,shares,buy,bar.close,days[i],days[i+offset]):
                trigger = (i+offset,tm,bar.close)
        return None, incomplete

    with patch.object(execution,'exit_attempt',attempt):
        row, marks = ORIGINAL_TRADE(days,i,entry,tape,strict)
    row.update(trigger_day='',trigger_minute=0,trigger_close=0)
    if trigger:
        j, tm, price = trigger
        row.update(trigger_day=str(days[j]),trigger_minute=tm,trigger_close=price)
    return row, marks


def run_variant(days,picks,tape,spec,strict):
    def apply(days, i, entry, quotes, strict=False):
        return stop_trade(days,i,entry,quotes,spec,strict)

    if spec=='baseline':
        return execution.replay(days,picks,tape,strict)
    with patch.object(execution,'trade',apply):
        return execution.replay(days,picks,tape,strict)


def verify(trace,days,picks,tape,spec):
    """Verify funded dates, actual opening quotes after stop, and independent Decimal cash."""
    rows,realised,nav,_ = trace
    index = {str(day):i for i,day in enumerate(days)}
    unlocked = 0
    fund = Counter()
    expected_dates = iter(rows)
    for i,d in enumerate(days):
        if i<unlocked or d not in picks or not execution.permitted(days,i):
            continue
        r=next(expected_dates)
        order = picks[d]
        state, shares, limit, buy, adverse = order.order()
        require(r['code']==order.code and r['day']==str(d) and
                (r['shares'],r['limit'],r['buy'])==(shares,limit,buy),('funds',spec,d))
        if state=='unfilled':
            require(r['net']==r['stress']==0 and r['sell']==0 and not r['exit_day'],
                    ('unfilled',spec,d))
            continue
        j = index[r['exit_day']]
        require(j>i and j-i==r['offset'] and r['planned_exit']==str(days[i+3]),('T+1',spec,d))
        require(r['blocked']==(r['reason'] in ('delayed','end_mark')),('blocked',spec,d))
        if r['reason']=='target':
            basis=execution.invested(shares,buy,d)
            require(D(str(r['net'])) > basis/50,('profit target',spec,d))
        if r['reason']=='early_loss':
            start = (index[r['trigger_day']],r['trigger_minute'])
            finish = (j,r['minute'])
            require(start<finish and start[0]>i,('same-bar exit',spec,d))
            source=tape.get((order.code,days[start[0]]))
            q=source.bars[start[1]]
            require(q.close==r['trigger_close'] and q.valid(source),('close observation',spec,d))
            computed=cash(shares,D(str(buy)),D(str(q.close)),d,days[start[0]],1)
            rounded=computed.quantize(CENT,rounding=ROUND_HALF_EVEN)
            if spec=='loss15':
                cutoff=-execution.invested(shares,buy,d)*D('.015')
                require(rounded<=cutoff,('wrong cash stop',spec,d))
            else:
                require(start==(i+1,690) and rounded<0,('wrong noon stop',spec,d))
            early_open = None
            for k in range(start[0],j+1):
                session = tape.get((order.code,days[k]))
                if not session or not execution.positive(session.down,session.up,session.ref,session.prev) or session.up<=session.down:
                    continue
                for tm in execution.SLOTS:
                    if ((k,tm)<=start or tm in (575,900)
                            or (k==i+3 and tm>execution.EXPIRY)):
                        continue
                    bar=session.bars.get(tm)
                    if bar and bar.valid(session) and bar.qty>=shares*20 and bar.op>session.down:
                        early_open=(k,tm,bar.op)
                        break
                if early_open:
                    break
            require(early_open==(j,r['minute'],r['sell']),('not first executable stop',spec,d,early_open))
        require(r['reason'] in ('target','early_loss') and j<=i+3
                or r['reason'] in ('expiry','delayed','end_mark') and j>=i+3,
                ('invalid expiry',spec,d))
        for key, buy_price, ticks in (('net',buy,1),('stress',buy,2),('adverse',adverse,2)):
            net=cash(shares,D(str(buy_price)),D(str(r['sell'])),d,days[j],ticks)
            require(abs(net-D(str(r[key])))<=ROUNDING_TOLERANCE,('cash math',spec,d,key))
        fund[days[j]] += r['net']
        unlocked=j+int(r['minute']>execution.SIGNAL)
    require(next(expected_dates,None) is None,('extra entries',spec))
    require(all(abs(realised[d]-fund[d])<1e-8 for d in days) and
            abs(nav[days[-1]]-sum(fund.values()))<1e-8,('cash ledger',spec))


def bench(rule,mode,block):
    name=(DEST/'frozen.json') if block=='development' else (DEST/'report.json')
    doc=json.loads(name.read_text(encoding='utf8'))
    return doc['summaries'][mode][rule]['totals'][block]


def view(m):
    return {k:m[k] for k in ('n','wins','rate','lower','targets','target_rate','net','stress',
                             'ex_top3','drawdown','unknown','blocked','incomplete','events',
                             'early_requests','early_stops','early_stop_net','mean_days')}


def add_summary(traces):
    m=execution.summarize(traces)
    rows=[r for ledger,*_ in traces for r in ledger]
    early=[r for r in rows if r['reason']=='early_loss']
    m.update(early_requests=sum(bool(r.get('trigger_day')) for r in rows),early_stops=len(early),
             early_stop_net=round(sum(r['net'] for r in early),2))
    return m


def main():
    freeze=json.loads((DEST/'frozen.json').read_text(encoding='utf8'))
    rule=freeze['choice']
    assert freeze['fingerprint']['data']==hash_file(DB)
    traces={mode:{spec:{} for spec in SPECS} for mode in MODES}
    with connect(DB,read_only=True) as db:
        setup(db)
        for name in (period for group in GROUPS.values() for period in group):
            days=period_days(name)
            chosen,_=select(db,days)
            picks=chosen[rule]
            tape=Tape(db,days,{rule:picks})
            for mode in MODES:
                for spec in SPECS:
                    trace=run_variant(days,picks,tape,spec,strict=mode=='strict')
                    verify(trace,days,picks,tape,spec)
                    # Uniform export fields for the baseline and both variants.
                    for row in trace[0]:
                        row.setdefault('trigger_day','')
                        row.setdefault('trigger_minute',0)
                        row.setdefault('trigger_close',0)
                    traces[mode][spec][name]=trace
            print('Verified',name,len(picks),'signals',flush=True)
    totals={}
    for mode,scenarios in traces.items():
        totals[mode]={}
        for spec,parts in scenarios.items():
            totals[mode][spec]={}
            for block,periods in GROUPS.items():
                m=add_summary([parts[n] for n in periods])
                if spec=='baseline':
                    prior=bench(rule,mode,block)
                    require(all(m[k]==prior[k] for k in ('n','wins','net','stress','drawdown','blocked','incomplete','events')),
                            ('official baseline mismatch',mode,block))
                totals[mode][spec][block]=m
                print(mode,spec,block,view(m),flush=True)
    ledger=export(DEST/'early_loss_orders.csv',traces)
    write_json(DEST/'early_loss_report.json',dict(
        rule=rule, reused_history=True, official_baseline_reproduced=True,
        verified_all_cash_and_early_fills=True, ledger=ledger, totals=totals,
        periods={mode:{spec:{p:add_summary([trace]) for p,trace in parts.items()}
                       for spec,parts in runs.items()} for mode,runs in traces.items()}))


if __name__=='__main__':
    main()
