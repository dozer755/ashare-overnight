"""Download v4's two evaluation pools with no changes to earlier caches."""
import argparse
import socket
import time

from collect import CACHE, DAY, END, HALF, START, cache, pool, read
from collect_v2 import external
from collect_v3 import path as previous_path, stocks as previous_stocks

SPANS = {'original': (START, END), 'new': ('2022-07-01', END),
         'early': ('2020-01-02', '2020-12-31')}


def path(group, symbol, frequency):
    stem = f'{symbol}_{frequency}.csv.gz'
    return stem if group == 'original' else f'v4/{group}/{stem}'


def references(group):
    return tuple(previous_path('early', label) if group == 'early' else label+'.csv.gz'
                 for label in ('calendar', 'members'))


def stocks(group):
    if group == 'original':
        return pool()
    if group not in SPANS:
        raise ValueError(group)
    members = sorted(r['code'] for r in read(references(group)[1]))
    if len(members) != 300 or len(set(members)) != 300:
        raise ValueError('invalid historical membership')
    if group == 'early':
        chosen = members[7::10]
        used = previous_stocks('early')
    else:
        chosen = members[4::10]
        used = pool()+external()+previous_stocks('new')
    if set(chosen) & set(used):
        raise ValueError('evaluation cohort overlaps earlier same-period samples')
    return chosen


def main():
    import baostock as bs
    import baostock.common.context as ctx

    args = argparse.ArgumentParser()
    args.add_argument('group', choices=('new', 'early'))
    args.add_argument('--reverse', action='store_true')
    options = args.parse_args()
    group = options.group
    start, end = SPANS[group]
    (CACHE/'v4'/group).mkdir(parents=True, exist_ok=True)
    socket.setdefaulttimeout(32)

    connected = False
    failed = []
    codes = stocks(group)
    if options.reverse:
        codes.reverse()
    for code in codes:
        for frequency, fields in (('d', DAY), ('30', HALF)):
            filename = path(group, code, frequency)

            def valid(rows):
                return (len(rows) > 0 and len(rows) % 2000 != 0
                        and all(r['code'] == code and start <= r['date'] <= end for r in rows))

            for attempt in range(3):
                try:
                    if not (CACHE/filename).exists() and not connected:
                        if hasattr(ctx, 'default_socket'):
                            ctx.default_socket.close()
                        if bs.login().error_code != '0':
                            raise ConnectionError('BaoStock login')
                        connected = True
                    def query():
                        return bs.query_history_k_data_plus(code, fields, start_date=start,
                            end_date=end, frequency=frequency, adjustflag='3')
                    rows = cache(filename, query, valid)
                    if not valid(rows):
                        raise ValueError('bad cache')
                    print(group, code, frequency, len(rows), flush=True)
                    break
                except Exception as exc:
                    connected = False
                    print('retry', code, frequency, type(exc).__name__, flush=True)
                    time.sleep(2**attempt)
            else:
                failed.append(filename)
    if connected:
        bs.logout()
    if failed:
        raise RuntimeError(f'Incomplete downloads: {failed}')


if __name__ == '__main__':
    main()
