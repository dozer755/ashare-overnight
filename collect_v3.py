"""Point-in-time industry and index snapshots plus two v3 evaluation panels."""
import argparse
from datetime import date
from pathlib import Path
import re
import socket
import time

from collect import CACHE, DAY, END, HALF, START, cache, pool, read
from collect_v2 import external

PERIODS = {'new': ('2022-11-01', END), 'early': ('2018-01-02', '2020-12-31')}


def path(group, item):
    return f'v3/{group}/{item}.csv.gz'


def stocks(group):
    if group == 'original':
        return pool()
    source = path('early', 'members') if group == 'early' else 'members.csv.gz'
    members = sorted(r['code'] for r in read(source))
    if len(members) != 300 or len(set(members)) != 300:
        raise ValueError('invalid members')
    chosen = members[3::10]
    if group == 'new' and set(chosen).intersection(pool()+external()):
        raise ValueError('overlap')
    return chosen


def main():
    import baostock as bs
    import baostock.common.context as ctx

    cli = argparse.ArgumentParser()
    cli.add_argument('group', choices=PERIODS)
    group = cli.parse_args().group
    start, end = PERIODS[group]
    asof = start if group == 'early' else START
    (CACHE/'v3'/group).mkdir(exist_ok=True, parents=True)
    socket.setdefaulttimeout(40)
    connected = False

    def save(item, query, valid):
        nonlocal connected
        for attempt in range(4):
            try:
                output = path(group, item)
                if not connected and not (CACHE/output).exists():
                    if hasattr(ctx, 'default_socket'):
                        ctx.default_socket.close()
                    if bs.login().error_code != '0':
                        raise ConnectionError('login')
                    connected = True
                rows = cache(output, query, valid)
                if not valid(rows):
                    raise ValueError('bad cache')
                print(group, item, len(rows), flush=True)
                return
            except Exception as exc:
                connected = False
                print('retry', item, type(exc).__name__, flush=True)
                if attempt == 3:
                    raise
                time.sleep(2**attempt)

    if group == 'early':
        save('members', lambda: bs.query_hs300_stocks(asof),
             lambda a: len(a) == len({x['code'] for x in a}) == 300 and
             all(x['updateDate'] <= asof and re.fullmatch(r'(sh|sz)\.\d{6}', x['code']) for x in a))
        save('calendar', lambda: bs.query_trade_dates(start_date=start, end_date=end),
             lambda a: len(a) == (date.fromisoformat(end)-date.fromisoformat(start)).days+1
             and a[0]['calendar_date'] == start and a[-1]['calendar_date'] == end)
    codes = stocks(group)
    required = set(codes if group == 'early' else codes+pool())
    save('industry', lambda: bs.query_stock_industry(date=asof),
         lambda a: len(a) % 2000 != 0 and required.issubset({x['code'] for x in a})
         and all(x['updateDate'] <= asof for x in a))
    failed = []
    for code in codes:
        try:
            for interval, fields in [('d', DAY), ('30', HALF)]:
                def query():
                    return bs.query_history_k_data_plus(code, fields, start_date=start, end_date=end,
                                                        frequency=interval, adjustflag='3')

                def valid(rows):
                    return (len(rows) > 0 and len(rows) % 2000 != 0 and
                            all(r['code'] == code and start <= r['date'] <= end for r in rows))

                save(code+'_'+interval, query, valid)
        except Exception:
            failed.append(code)
    if connected:
        bs.logout()
    if failed:
        raise RuntimeError(f'Incomplete: {failed}')


if __name__ == '__main__':
    main()
