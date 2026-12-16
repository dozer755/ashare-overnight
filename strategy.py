"""Pure rules shared by the simulation and the 14:30 snapshot scanner."""
from dataclasses import dataclass
from math import ceil, floor, isfinite
from statistics import mean, pstdev
from itertools import product

SLOTS = ('1000','1030','1100','1130','1330','1400','1430')
ENTRIES = ('rebound','strength','quiet','pullback')
EXITS = ('open','tp50','tp100')
RULES = ['-'.join(pair) for pair in product(ENTRIES, EXITS)]
CAPITAL = 100_000


@dataclass(frozen=True)
class Bar:
    slot: str
    op: float
    high: float
    low: float
    close: float
    volume: float

    def valid(self):
        return (all(isfinite(v) and v > 0 for v in
                    (self.op,self.high,self.low,self.close,self.volume)) and
                self.low <= min(self.op,self.close) <= max(self.op,self.close) <= self.high)


@dataclass(frozen=True)
class Signal:
    symbol: str
    price: float
    change: float
    last: float
    position: float
    spread: float
    turnover: float

    @property
    def limit(self):
        return floor(self.price * 100.5 + 1e-7) / 100

    @property
    def shares(self):
        return int((CAPITAL - 100) / self.limit / 100) * 100


def snapshot(symbol, prev, bars):
    if (not isfinite(prev) or prev <= 0 or tuple(b.slot for b in bars) != SLOTS
            or not all(b.valid() for b in bars)):
        return None
    p = bars[-1].close
    lo, hi = min(b.low for b in bars), max(b.high for b in bars)
    value = sum(b.volume * b.close for b in bars)
    if hi <= lo or p < 5 or value < 100_000_000 or abs(p/prev - 1) >= .08:
        return None
    s = Signal(symbol,p,p/prev-1,p/bars[-2].close-1,(p-lo)/(hi-lo),(hi-lo)/prev,value)
    return s if s.shares >= (200 if symbol.startswith('sh.688') else 100) else None


def rank(s, entry):
    if entry == 'rebound' and s.change <= -.015 and s.last >= .002 and s.position >= .2:
        return -s.change + s.last
    if entry == 'strength' and .01 <= s.change <= .05 and s.last > 0 and s.position >= .85:
        return s.change + s.last
    if entry == 'quiet' and s.spread <= .025 and 0 <= s.change <= .015 and s.position >= .6:
        return -s.spread
    if entry == 'pullback' and s.change > .005 and -.015 <= s.last <= -.002 and s.position >= .5:
        return s.change - s.last
    return None


def pick(signals, entry):
    if entry not in ENTRIES:
        raise ValueError(entry)
    ranked = [(r,s.symbol,s) for s in signals if (r:=rank(s, entry)) is not None]
    return max(ranked, key=lambda item:item[:2])[2] if ranked else None


def band(symbol, prev, st=False):
    pct = 20 if symbol.startswith(('sz.30','sh.688')) else (5 if st else 10)
    return tuple(floor(prev*(100+k)+.5000001)/100 for k in (-pct,pct))


def target(buy, exit_rule):
    if exit_rule not in ('tp50','tp100'):
        raise ValueError(exit_rule)
    return ceil(buy*(100+int(exit_rule[2:])/100)-1e-7)/100


def pnl(shares, buy, sell, day, next_day, ticks=1):
    # Raw auction references plus a separate implementation shortfall on both legs.
    a,b = shares*buy,shares*sell
    transfer = lambda d: .00002 if d < '2022-04-29' else .00001
    tax = .001 if next_day < '2023-08-28' else .0005
    cost = (max(5,a*.00025) + max(5,b*.00025) + transfer(day)*a +
            (transfer(next_day)+tax)*b + .02*ticks*shares)
    return round(b-a-cost,2)


def metrics(rows):
    fills = [r for r in rows if r['status'] != 'unfilled']
    n = len(fills)
    gains = [r['net'] for r in fills]
    wins = sum(x>0 for x in gains)
    p = wins/max(n,1)
    z = 1.95996398454
    lower = ((p+z*z/(2*n)-z*((p*(1-p)+z*z/(4*n))/n)**.5)/(1+z*z/n)) if n else 0
    peak = equity = dd = 0
    for amount in gains:
        equity += amount
        peak = max(peak,equity)
        dd = max(dd,peak-equity)
    return dict(signals=len(rows),n=n,wins=wins,rate=p,lower=max(0,lower),
                blocked=sum(r['status']=='blocked' for r in fills),
                net=round(sum(gains),2),stress=round(sum(r['stress'] for r in fills),2),
                avg=round(mean(gains),2) if n else 0,worst=min(gains,default=0),
                drawdown=round(dd,2),se=pstdev(gains)/n**.5 if n else 0)


def qualifies(m):
    return (m['n'] >= 100 and m['rate'] >= .95 and m['lower'] >= .95 and
            m['net'] > 0 and m['stress'] > 0 and m['blocked'] == 0)


def passed(report):
    folds = report['folds']
    return (report['rule'] in RULES and len(folds)==6 and
            all(f['n']>=10 and f['rate']>=.95 and f['net']>0 and f['stress']>0
                and f['blocked']==0 for f in folds) and
            all(qualifies(report[k]) for k in ('development','validation','holdout')))
