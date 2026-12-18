"""T+1 through T+3 sell limits. Price and amount conditions are explicit proxies for fills."""
from collections import Counter
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from functools import lru_cache

from strategy import pnl
from study_v7 import cents, permitted, positive, stats

SLOTS = (*range(575, 691, 5), *range(785, 901, 5))
SIGNAL = 14*60 + 30
EXPIRY = 14*60 + 40
D = Decimal


def invested(shares, price, day):
    value = D(shares) * D(str(price))
    transfer = D('0.00002') if day < date(2022, 4, 29) else D('0.00001')
    return value + max(D(5), value / 4000) + value * transfer + D(shares)/100


@lru_cache(maxsize=65536)
def sell_target(shares, buy, day, sale):
    """Lowest full cent that clears a strict 2% net profit on deployed cash."""
    if sale <= day or not positive(shares, buy):
        raise ValueError('T+1 or cost basis violated')
    required = invested(shares, buy, day) / 50
    a, b = day.isoformat(), sale.isoformat()

    def clears(fen):
        return D(str(pnl(shares, buy, fen/100, a, b))) > required

    lo = cents(buy)
    hi = max(lo+1, (lo*103+99)//100 + 4)
    while not clears(hi):
        hi *= 2
    while lo+1 < hi:
        mid = (lo+hi)//2
        if clears(mid):
            hi = mid
        else:
            lo = mid
    return hi/100


@dataclass(frozen=True, slots=True)
class Bar:
    op: float
    high: float
    low: float
    close: float
    qty: float

    def valid(self, s):
        return (positive(self.op, self.high, self.low, self.close, self.qty, s.low, s.high,
                         s.down, s.up) and s.down <= self.low <= min(self.op, self.close)
                and max(self.op, self.close) <= self.high <= s.up
                and s.low <= self.low and self.high <= s.high)


@dataclass(frozen=True, slots=True)
class Session:
    down: float
    up: float
    ref: float
    prev: float
    low: float
    high: float
    close: float
    bars: dict

    def event(self):
        return positive(self.ref, self.prev) and cents(self.ref) != cents(self.prev)


def exit_attempt(quote, offset, shares, target, strict):
    """First usable price in time order. Holes before an exit can invalidate the result."""
    if quote is None or not positive(quote.down, quote.up, quote.ref, quote.prev) or quote.up<=quote.down:
        return None, True
    incomplete = False
    price = max(target, quote.down)
    for tm in SLOTS:
        if offset == 3 and tm > 895:
            break
        bar = quote.bars.get(tm)
        if not bar or not bar.valid(quote):
            incomplete = True
            continue
        if bar.qty < shares*20:
            continue
        if offset > 3 or (offset == 3 and tm > EXPIRY):
            if bar.op > quote.down:
                reason = 'delayed' if offset>3 else 'expiry'
                return (tm, bar.op, reason), incomplete
        elif (price <= quote.up and bar.high > price
              and (not strict or (tm not in (575, 900) and bar.close > price))):
            return (tm, price, 'target'), incomplete
    return None, incomplete


def trade(days, i, pick, quotes, strict=False):
    """Walk forward on one funded order. Never inspect a same-day high for a sell."""
    day = days[i]
    state, shares, limit, buy, adverse = pick.order()
    row = dict(day=str(day), code=pick.code, shares=shares, limit=limit, buy=buy,
               planned_exit=str(days[i+3]), exit_day='', minute=0, offset=0, target=0,
               sell=0, status=state, reason='limit_or_volume', net=0, stress=0,
               adverse=0, event=False, blocked=False, incomplete=False)
    marks = {}
    if state == 'unfilled':
        return row, marks
    a = str(day)
    mark = worst = buy
    for j in range(i, len(days)):
        current = days[j]
        quote = quotes.get((pick.code, current))
        offset = j-i
        sold = None
        if offset:
            target = sell_target(shares, buy, day, current)
            sold, missing = exit_attempt(quote, offset, shares, target, strict)
            row['incomplete'] |= missing
            row['event'] |= bool(quote and quote.event())
            if not sold and offset >= 3:
                row['blocked'] = True
                if quote and positive(quote.down):
                    worst = min(worst, quote.down)
                elif offset == 3:
                    worst *= 0.8 if pick.board in ('star','chinext') else 0.9
        if quote and positive(quote.low, quote.close):
            mark = quote.close
            worst = min(worst, quote.low)
        elif not sold:
            row['incomplete'] = True
        if not sold and j == len(days)-1:
            if not row['blocked']:
                raise ValueError('trade left open before expiry')
            sold = (900, max(.01,round(worst,2)), 'end_mark')
        b = str(current)
        if sold:
            tm, price, reason = sold
            status = 'unknown' if state=='unknown' else ('blocked' if row['blocked'] else 'sold')
            row.update(exit_day=b, minute=tm, offset=offset, target=target, sell=price,
                       status=status, reason=reason,
                       net=pnl(shares,buy,price,a,b), stress=pnl(shares,buy,price,a,b,2),
                       adverse=pnl(shares,adverse,price,a,b,2))
            return row, marks
        marks[current] = pnl(shares, buy, worst if row['blocked'] else mark, a, b)
    raise ValueError('unterminated trade')


def replay(days, picks, quotes, strict=False):
    if len(days)<4 or list(days)!=sorted(set(days)):
        raise ValueError('invalid period')
    available, ledger, skips = 0, [], Counter()
    realised = dict.fromkeys(days, 0.0)
    unrealised = dict.fromkeys(days, 0.0)
    for i, day in enumerate(days):
        if day not in picks:
            continue
        if not permitted(days, i):
            skips['calendar'] += 1
            continue
        if i < available:
            skips['capital'] += 1
            continue
        row, marks = trade(days, i, picks[day], quotes, strict)
        ledger.append(row)
        if row['status'] == 'unfilled':
            continue
        exit_index = i+row['offset']
        available = exit_index + int(row['minute']>SIGNAL)
        realised[days[exit_index]] += row['net']
        unrealised.update(marks)
    cash, nav = 0, {}
    for day in days:
        cash += realised[day]
        nav[day] = round(cash + unrealised[day], 2)
    return ledger, realised, nav, dict(skips)


def summarize(runs):
    out = stats(runs)
    filled = [r for run in runs for r in run[0] if r['status']!='unfilled']
    hits = [r for r in filled if r['reason']=='target']
    others = [r for r in filled if r['reason']!='target']
    out.update(targets=len(hits), target_net=round(sum(r['net'] for r in hits),2),
               other_net=round(sum(r['net'] for r in others),2),
               target_days=[sum(r['offset']==k for r in hits) for k in (1,2,3)],
               target_rate=len(hits)/max(1,len(filled)),
               incomplete=sum(r['incomplete'] for r in filled),
               delayed=sum(r['reason']=='delayed' for r in filled),
               mean_days=round(sum(r['offset'] for r in filled)/max(1,len(filled)),3),
               loss_streak=loss_streak(filled))
    return out


def loss_streak(filled):
    worst = streak = 0
    for r in filled:
        streak = streak+1 if r['net']<0 else 0
        worst = max(streak,worst)
    return worst
