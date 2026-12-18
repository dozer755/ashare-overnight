"""One pre-registered rule. All price comparisons use integer fen."""
from dataclasses import dataclass
from math import isfinite
from typing import Sequence

from strategy import CAPITAL, pnl

ARMS = ('primary', 'auction', 'morning')


def band(ref: int, st: bool = False) -> tuple[int, int]:
    # Main board only. ST names cannot enter, but can be held overnight.
    pct = 5 if st else 10
    return ((ref*(100-pct)+50)//100, (ref*(100+pct)+50)//100)


@dataclass(frozen=True, slots=True)
class Prior:
    amount: float
    touched: bool


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Validated public data through 14:30 only."""
    day: str
    code: str
    ref: int
    high: int
    low: int
    at1400: int
    at1430: int
    amount: float


@dataclass(frozen=True, slots=True)
class Order:
    day: str
    code: str
    ref: int
    at1430: int
    at1400: int
    turnover_ratio: float
    limit: int
    shares: int


def candidate(s: Snapshot, history: Sequence[Prior | None]) -> Order | None:
    p = s.at1430
    if (not s.code.startswith(('sh.60', 'sz.00')) or min(s.ref, s.low) <= 0 or
            not s.low <= s.at1400 < p <= s.high or not isfinite(s.amount)):
        return None
    upper = band(s.ref)[1]
    if (p < 800 or p*100 < s.ref*105 or s.high >= upper or
            5*(p-s.low) < 4*(s.high-s.low) or s.amount < 150_000_000):
        return None
    if (len(history) != 20 or any(x is None or not isfinite(x.amount) or x.amount <= 0
                                 for x in history) or any(x.touched for x in list(history)[-5:])):
        return None
    average = sum(x.amount for x in history)/20
    if s.amount < average:
        return None
    limit = min(p*101//100, upper)
    shares = (CAPITAL-100)//limit*100  # one lot at the limit costs exactly 'limit' yuan
    if not shares:
        return None
    return Order(s.day, s.code, s.ref, p, s.at1400, s.amount/average, limit, shares)


def choose(available: int, rising: int, orders: list[Order]) -> Order | None:
    if not 0 <= rising <= available or len(orders) > rising:
        raise ValueError('invalid market breadth')
    if available < 100 or rising*3 < available or not orders:
        return None
    return min(orders, key=lambda o: (-o.at1430/o.ref, -o.at1430/o.at1400,
                                      -o.turnover_ratio, o.code))


@dataclass(frozen=True, slots=True)
class Bar:
    op: int
    high: int
    low: int
    close: int
    volume: int

    def valid(self):
        return (self.volume > 0 and 0 < self.low <= min(self.op, self.close)
                <= max(self.op, self.close) <= self.high)


@dataclass(frozen=True, slots=True)
class NextDay:
    ref: int
    st: bool
    op: int
    high: int
    high1000: int
    after1030: int
    down_limit: int = 0


def fill(order: Order, bar: Bar | None, close: int, auction: bool) -> int | None:
    if close <= 0:
        raise ValueError('unverified purchase reference')
    if auction:
        return close if close < order.limit else 0
    if bar is None:
        return None
    if not bar.valid():
        raise ValueError('invalid five-minute entry bar')
    # A touch does not establish a fill. A subsequent trade below the limit
    # can fill a resting order, even if the first print was above the limit.
    return min(bar.op, order.limit) if bar.low < order.limit else 0


def sale(buy: int, tomorrow: NextDay | None, morning: bool) -> tuple[int, str]:
    if tomorrow is None:
        return band(buy)[0], 'missing_or_suspended'
    down = tomorrow.down_limit or band(tomorrow.ref, tomorrow.st)[0]
    if morning:
        target = (buy*1005+999)//1000
        if tomorrow.op > target:
            price, reason = tomorrow.op, 'open_above_target'
        elif tomorrow.high1000 <= 0:
            return min(buy, down), 'missing_price'
        elif tomorrow.high1000 > target:
            price, reason = target, 'crossed_before_1000'
        else:
            price, reason = tomorrow.after1030, 'after_1030'
    else:
        price, reason = tomorrow.op, 'open'
    if price <= down:
        return min(buy, down), 'limit_down' if price else 'missing_price'
    return price, reason


def execute(order: Order, exit_day: str, bar: Bar | None, close: int,
            tomorrow: NextDay | None, arm: str) -> dict:
    """Accumulate cash P&L. Ex-post ceiling and stress prices never determine orders."""
    if arm not in ARMS or exit_day <= order.day:
        raise ValueError('arm or chronology')
    auction = arm == 'auction'
    buy = fill(order, bar, close, auction)
    qty = order.shares
    row = dict(day=order.day, exit_day=exit_day, code=order.code, arm=arm, shares=qty,
               at1430=order.at1430, limit=order.limit, close=close, buy=buy, sell=0,
               status='unfilled', reason='limit', net=0, stress=0, adverse=0,
               large=False, ref_change=False, cannot_win=False, late=0, overnight=0,
               after_open=0, costs=0)
    if buy is None:
        return dict(row, status='unknown', reason='unverified_entry')
    if not buy:
        return row

    sell, reason = sale(buy, tomorrow, arm == 'morning')
    blocked = reason in ('missing_or_suspended', 'missing_price', 'limit_down')
    ref_change = bool(tomorrow and tomorrow.ref != close)

    def cash(entry, exit_price, ticks):
        return pnl(qty, entry/100, exit_price/100, order.day, exit_day, ticks)

    net = cash(buy, sell, 1)
    # No fictitious sale at the high. Count a certain failure only if a known,
    # unadjusted high still loses. Ambiguous and blocked trades get the benefit of doubt.
    impossible = bool(not blocked and not ref_change and tomorrow and tomorrow.high > 0
                      and cash(buy, tomorrow.high, 1) <= 0)
    op = tomorrow.op if tomorrow and tomorrow.op > 0 and not blocked else sell
    adverse = buy if auction else min(bar.high, order.limit)
    row.update(sell=sell, status='blocked' if blocked else 'sold', reason=reason,
               net=net, stress=cash(buy, sell, 2), adverse=cash(adverse, sell, 2),
               large=not auction and qty*20 > bar.volume, ref_change=ref_change,
               cannot_win=impossible, late=qty*(close-buy)//100,
               overnight=qty*(op-close)//100, after_open=qty*(sell-op)//100,
               costs=round(qty*(sell-buy)/100-net, 2))
    return row
