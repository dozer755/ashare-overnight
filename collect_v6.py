"""Point-in-time membership and calendar. Routine use only reads local metadata."""
import argparse
from datetime import date
import re
import socket
from collect import CACHE, START, cache, read

GROUPS = ('hs300', 'zz500')
SINCE = {'hs300': START, 'zz500': '2022-07-01'}
CALENDAR = 'calendar.csv.gz'
MEMBERS = {'hs300': 'members.csv.gz', 'zz500': 'v6/zz500.csv.gz'}
END = '2026-12-10'  # Last date of the pinned five-minute archive, see DATA_V6.md


def members(group, rows):
    total = {'hs300': 300, 'zz500': 500}[group]
    codes = [r['code'] for r in rows]
    if (len(codes) != total or len(set(codes)) != total or
            any(not re.fullmatch(r'(sh|sz)\.\d{6}', c) for c in codes) or
            any(not r['updateDate'] or r['updateDate'] > START for r in rows)):
        raise ValueError('incorrect index or future members')
    return sorted(c for c in codes if c.startswith(('sh.60', 'sz.00')))


def symbols(group):
    codes = members(group, read(MEMBERS[group]))
    if group == 'zz500' and set(codes) & set(symbols('hs300')):
        raise ValueError('overlap between the two stock universes')
    return codes


def days(group):
    rows = read(CALENDAR)
    since = SINCE[group]
    dates = [r['calendar_date'] for r in rows if since <= r['calendar_date'] <= END]
    if (not dates or dates[0] != since or dates[-1] != END or dates != sorted(set(dates))
            or len(dates) != (date.fromisoformat(END)-date.fromisoformat(since)).days+1):
        raise ValueError('incomplete calendar')
    trading = [r['calendar_date'] for r in rows
               if r['is_trading_day'] == '1' and since <= r['calendar_date'] <= END]
    if trading[0] != since or trading[-1] != END:
        raise ValueError('invalid trading period')
    return trading


def path(group, code, freq):
    return f'v6/derived/{group}/{code}_{freq}.csv.gz'


def detail(group, code, day):
    return f'v6/derived/{group}/entry/{code}_{day}.csv.gz'


def references():
    """Optional, explicit one-time retrieval of three metadata tables, never any bars."""
    if all((CACHE/x).exists() for x in [CALENDAR, *MEMBERS.values()]):
        return
    import baostock as bs
    socket.setdefaulttimeout(30)
    login = bs.login()
    if login.error_code != '0':
        raise ConnectionError(login.error_msg)
    try:
        (CACHE/'v6').mkdir(parents=True, exist_ok=True)
        cache(CALENDAR, lambda: bs.query_trade_dates(start_date=START, end_date='2026-12-31'),
              lambda a: bool(a) and a[0]['calendar_date'] == START and a[-1]['calendar_date'] >= END)
        cache(MEMBERS['hs300'], lambda: bs.query_hs300_stocks(START),
              lambda a: len(members('hs300', a)) > 100)
        cache(MEMBERS['zz500'], lambda: bs.query_zz500_stocks(START),
              lambda a: len(members('zz500', a)) > 100)
    finally:
        bs.logout()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--references', action='store_true', help='fetch missing metadata if authorized')
    if parser.parse_args().references:
        references()
    for cohort in GROUPS:
        print(cohort, len(symbols(cohort)), len(days(cohort)))
