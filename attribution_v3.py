"""Ex-post cash decomposition. Does not select signals, change exits or omit losses."""
from collections import defaultdict
import csv
from datetime import date
from decimal import Decimal

from audit_v3 import checked
from collect import read
from collect_v3 import path
from strategy import pnl
from study_v3 import DEST, export, save


def attribute(row, next_row):
    # Amounts in cents ensure that all components reconcile exactly.
    shares = int(row['shares'])
    def cents(price):
        return int(round(Decimal(price)*100))
    net = cents(row['net'])
    expected = pnl(shares, float(row['buy']), float(row['sell']), row['day'], row['exit_day'])
    if cents(str(expected)) != net:
        raise ValueError('fee or price mismatch')
    gap_days = (date.fromisoformat(row['exit_day'])-date.fromisoformat(row['day'])).days
    if gap_days <= 0:
        raise ValueError('same-day or reversed exit')
    if row['status'] == 'blocked':
        return dict(overnight=0, morning=0, costs=0, blocked_net=net, net=net,
                    changed_ref=0, long_break=gap_days >= 5)
    if row['status'] != 'sold' or not next_row or next_row['tradestatus'] != '1':
        raise ValueError('unverified sale')
    if row['exit_day'] != next_row['date'] or row['symbol'] != next_row['code']:
        raise ValueError('unexpected opening record')
    buy, op, sell = cents(row['buy']), cents(next_row['open']), cents(row['sell'])
    costs = (sell-buy)*shares-net
    if costs <= 0:
        raise ValueError('invalid costs')
    return dict(overnight=(op-buy)*shares, morning=(sell-op)*shares, costs=costs, blocked_net=0,
                net=net, changed_ref=int(cents(next_row['preclose']) != buy), long_break=gap_days >= 5)


def aggregate(cash):
    def money(key):
        return sum(x[key] for x in cash) / 100
    result = {k: money(k) for k in ('overnight', 'morning', 'costs', 'blocked_net', 'net')}
    result.update(n=len(cash), changed_ref=sum(x['changed_ref'] for x in cash),
                  long_break_n=sum(x['long_break'] for x in cash),
                  ex_long_break=sum(x['net'] for x in cash if not x['long_break'])/100,
                  ex_worst=(sum(x['net'] for x in cash)-min((x['net'] for x in cash), default=0))/100)
    if round(result['overnight']+result['morning']-result['costs']+result['blocked_net'], 2) != result['net']:
        raise ValueError('ledger does not reconcile')
    return result


def main():
    _, result, _ = checked()
    selected = result['rule']
    summary = []
    for group, periods in result['cohorts'].items():
        wanted = defaultdict(set)
        with (DEST/(group+'_trades.csv')).open(encoding='utf-8-sig', newline='') as f:
            trades = [r for r in csv.DictReader(f) if r['rule']==selected and r['status']!='unfilled']
        for row in trades:
            wanted[row['symbol']].add(row['exit_day'])
        daily = {}
        for code, days in wanted.items():
            source = code+'_d.csv.gz' if group == 'original' else path(group, code+'_d')
            daily[code] = {r['date']:r for r in read(source) if r['date'] in days}
        for period, rules in periods.items():
            pieces = [attribute(r, daily[r['symbol']].get(r['exit_day']))
                      for r in trades if r['period'] == period]
            total = aggregate(pieces)
            if any(total[k] != rules[selected][k] for k in ('net','n')):
                raise ValueError('incorrect total')
            summary.append(dict(group=group, period=period, **total))
    export('attribution.csv', summary)
    save('attribution.json', dict(frozen=result['frozen'], rows=summary))


if __name__ == '__main__':
    main()
