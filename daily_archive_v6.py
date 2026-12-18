"""Reconstruct the daily research panel from the two pinned local snapshots."""
from bisect import bisect_right
from collections import Counter, defaultdict
from functools import lru_cache
from math import floor, isfinite
from zipfile import ZipFile

from archive_v6 import STORE
from collect_v6 import END, GROUPS, SINCE, days, symbols

QLIB_FIELDS = ('open', 'high', 'low', 'close', 'volume', 'vwap', 'down_limit', 'up_limit')
DAILY_FIELDS = ('date', 'code', 'open', 'high', 'low', 'close', 'preclose', 'volume',
                'amount', 'tradestatus', 'isST', 'down_limit', 'up_limit')
# The date is also visible in the Qlib daily limit bands on twelve ST names
# from the two frozen pools. Historical ST in the panel remains an entry veto.
ST_10_START = '2026-07-06'


def bounds(ref, pct):
    return tuple((ref*n+50)//100 for n in (100-pct, 100+pct))


def band_reference(down, up, is_st):
    """Reverse independently rounded bounds. Return zero if the band is unusual."""
    if not 0 < down < up:
        return 0, 0
    ref = (down+up)//2
    expected = (5, 10) if is_st else (10,)
    for pct in expected:
        if bounds(ref, pct) == (down, up):
            return ref, pct
    return 0, 0


def price(value):
    """Read an unadjusted price as integer fen, allowing float32 representation error."""
    if value is None or not isfinite(value) or value <= 0:
        return 0
    scaled = value*100
    tick = round(scaled)
    return tick if abs(scaled-tick) <= max(.002, scaled*8e-8) else 0


@lru_cache(maxsize=32768)
def yuan(ticks):
    return f'{ticks//100}.{ticks%100:02d}' if ticks else ''


def daily_row(code, day, ohlc=(0, 0, 0, 0), ref=0, volume=0, amount=0,
              st=False, down=0, up=0):
    numbers = [day, code, *(yuan(p) for p in ohlc), yuan(ref),
               str(volume) if volume else '', f'{amount:.2f}' if amount else '',
               '1' if volume else '0', '1' if st else '0', yuan(down), yuan(up)]
    return dict(zip(DAILY_FIELDS, numbers, strict=True))


def code_qlib(code):
    exchange, symbol = code.split('.')
    return symbol+'.'+exchange.upper()


def st_intervals(source):
    result = defaultdict(list)
    for line in source.read('cn_data/instruments/st.txt').decode('utf-8-sig').splitlines():
        code, first, last = line.split()
        if last < first:
            raise ValueError('reversed ST interval')
        result[code].append((first, last))
    return result


def binary_columns(source, instrument, calendar_size):
    import numpy as np

    result = {}
    for field in QLIB_FIELDS:
        raw = source.read(f'cn_data/features/{instrument}/{field}.day.bin')
        values = np.frombuffer(raw, dtype='<f4')
        start = int(values[0])
        if float(start) != values[0] or not 0 <= start < start+len(values)-1 <= calendar_size:
            raise ValueError((instrument, field, 'invalid calendar offset'))
        result[field] = (start, values[1:])
    return result


def value_at(column, index):
    start, values = column
    idx = index-start
    return float(values[idx]) if 0 <= idx < len(values) else None


def valid_ohlc(ohlc):
    op, high, low, close = ohlc
    return 0 < low <= min(op, close) <= max(op, close) <= high


def stats_for_gap(counters, day, out_date, ipo_date):
    # The archive lacks daily rows on suspensions. Before verified delisting and
    # after listing, a missing row could also be a source gap.
    counters['after_delisting' if out_date and day >= out_date else
             'before_listing' if day < ipo_date else 'no_daily_trade_record'] += 1


def numeric_metadata(value):
    return value is not None and isfinite(value) and value > 0


def recent_inputs(connection, codes, cutoff):
    numbers = [c[3:] for c in codes]

    def read_rows(name, fields, predicate='', args=()):
        return connection.execute(
            f'SELECT {fields} FROM read_parquet(?) WHERE stock_code IN '
            f'(SELECT unnest(?)){predicate}', [str(STORE/name), numbers, *args]
        ).fetchall()

    names = read_rows('stock_basic.parquet', 'stock_code,exchange,ipo_date,out_date')
    meta = {exchange+'.'+code: (ipo, out) for code, exchange, ipo, out in names}
    if len(meta) != len(names) or set(meta) != set(codes):
        raise ValueError('incomplete stock metadata')

    new_daily = defaultdict(dict)
    rows = read_rows('daily.parquet', 'stock_code,date::DATE,open,high,low,close,volume,amount',
                     ' AND date::DATE > CAST(? AS DATE) AND date::DATE <= CAST(? AS DATE)', (cutoff, END))
    for code, when, *bar in rows:
        d = when.isoformat()
        if d in new_daily[code]:
            raise ValueError((code, d, 'duplicate daily record'))
        new_daily[code][d] = tuple(bar)

    states = defaultdict(dict)
    rows = read_rows('valuation.parquet', 'stock_code,date::DATE,is_st',
                     ' AND date::DATE > CAST(? AS DATE) AND date::DATE <= CAST(? AS DATE)', (cutoff, END))
    for code, when, is_st in rows:
        d = when.isoformat()
        if d in states[code]:
            raise ValueError((code, d, 'duplicate ST status'))
        states[code][d] = is_st

    factors = defaultdict(list)
    for code, when, factor in read_rows('adj_factor.parquet', 'stock_code,ex_date::DATE,back_factor',
                                       ' AND ex_date::DATE <= CAST(? AS DATE)', (END,)):
        if not numeric_metadata(factor):
            raise ValueError((code, when, 'invalid adjustment factor'))
        factors[code].append((when.isoformat(), factor))
    for values in factors.values():
        values.sort()
        if len({d for d, _ in values}) != len(values):
            raise ValueError('duplicate effective adjustment date')
    return meta, new_daily, states, factors


def convert_stock(source, code, dates, positions, st, meta, new_daily, states, factors):
    counters = Counter()
    instrument = code_qlib(code)
    data = binary_columns(source, instrument, len(positions))
    ipo, out = meta[code]
    daily_rows = []
    prior_close = 0
    prior_day = ''
    factor_dates = [key for key, _ in factors]

    def factor_on(d):
        idx = bisect_right(factor_dates, d)-1
        return factors[idx][1] if idx >= 0 else 1.0

    for day in dates:
        ix = positions.get(day)
        if ix is not None:
            is_st = any(first <= day <= last for first, last in st)
            values = {k: value_at(column, ix) for k, column in data.items()}
            if not numeric_metadata(values['volume']):
                stats_for_gap(counters, day, out, ipo)
                daily_rows.append(daily_row(code, day, st=is_st))
                continue
            ohlc = tuple(price(values[k]) for k in ('open', 'high', 'low', 'close'))
            volume = round(values['volume']*100)
            amount = values['volume']*100*values['vwap'] if numeric_metadata(values['vwap']) else 0
            down, up = price(values['down_limit']), price(values['up_limit'])
            ref, pct = band_reference(down, up, is_st)
            counters['qlib_st_10pct'] += is_st and pct == 10
            counters['qlib_unknown_band'] += not ref
        else:
            bar = new_daily.get(day)
            is_st = states.get(day)
            if not bar or not numeric_metadata(bar[4]):
                stats_for_gap(counters, day, out, ipo)
                daily_rows.append(daily_row(code, day, st=bool(is_st)))
                continue
            ohlc = tuple(price(value) for value in bar[:4])
            volume, amount = round(bar[4]), bar[5] if numeric_metadata(bar[5]) else 0
            ref = floor(prior_close*factor_on(prior_day)/factor_on(day)+.5) if prior_close else 0
            counters['recent_factor_adjusted'] += bool(ref and ref != prior_close)
            # Without contemporaneous ST status, skip reference-dependent logic.
            if is_st is None:
                counters['recent_unknown_st'] += 1
                ref = 0
            pct = 5 if is_st and day < ST_10_START else 10
            down, up = bounds(ref, pct)
            counters['recent_st_10pct'] += bool(is_st and pct == 10)
            counters['recent_unknown_band'] += not ref
            if ref:
                counters['recent_price_outside_estimated_band'] += bool(
                    ohlc[1] > up or ohlc[2] < down)
        if not valid_ohlc(ohlc):
            counters['invalid_daily_prices'] += 1
            daily_rows.append(daily_row(code, day, st=bool(is_st)))
            continue
        counters['qlib_traded' if ix is not None else 'recent_traded'] += 1
        counters['nonpositive_daily_amount'] += not amount
        counters['traded_on_or_after_delisting'] += bool(out and day >= out)
        daily_rows.append(daily_row(code, day, ohlc, ref, volume, amount, bool(is_st), down, up))
        prior_day, prior_close = day, ohlc[-1]
    return daily_rows, counters, prior_day


def load_daily(groups=GROUPS):
    """Return a full calendar per stock and provenance counts, without looking at returns."""
    import duckdb

    codes = {group: symbols(group) for group in groups}
    calendars = {group: days(group) for group in groups}
    panels = {}
    quality = {'groups': {}}
    with ZipFile(STORE/'cn_data.zip') as source, duckdb.connect() as connection:
        qcalendar = source.read('cn_data/calendars/day.txt').decode('utf-8-sig').splitlines()
        if qcalendar != sorted(set(qcalendar)):
            raise ValueError('invalid Qlib calendar')
        positions = {d: i for i, d in enumerate(qcalendar)}
        cutoff = qcalendar[-1]
        quality['qlib_last_date'] = cutoff
        quality['last_date'] = END
        st = st_intervals(source)
        connection.execute('SET threads=3')
        meta, new_daily, states, factors = recent_inputs(
            connection, [code for group in groups for code in codes[group]], cutoff)
        for group in groups:
            dates = calendars[group]
            if [d for d in dates if d <= cutoff] != [d for d in qcalendar if d >= SINCE[group]]:
                raise ValueError('Qlib and project calendar differ')
            totals, last_trade, panel = Counter(), {}, {}
            for code in codes[group]:
                number = code[3:]
                rows, counts, last = convert_stock(
                    source, code, dates, positions, st.get(code_qlib(code), ()), meta,
                    new_daily[number], states[number], factors[number])
                panel[code] = rows
                totals.update(counts)
                last_trade[code] = last
            panels[group] = panel
            delisted = {code: meta[code][1] for code in codes[group] if meta[code][1] and meta[code][1] <= END}
            quality['groups'][group] = {**dict(totals), 'codes': len(panel), 'days': len(dates),
                                       'delisted': delisted, 'last_trade': last_trade}
    return panels, quality
