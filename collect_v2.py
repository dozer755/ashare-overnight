"""Acquire only the disjoint evaluation stocks, without touching the v1 cache."""
import argparse
import socket
import time
from collect import CACHE, DAY, HALF, END, cache, pool, read

SINCE = '2022-11-01'


def external():
    members = sorted(r['code'] for r in read('members.csv.gz'))
    codes = members[2::10]
    if len(set(members)) != 300 or len(codes) != 30 or set(pool()) & set(codes):
        raise ValueError('invalid membership or overlapping samples')
    return codes


def filename(symbol, freq):
    return f'v2/{symbol}_{freq}.csv.gz'


def main():
    import baostock as bs
    import baostock.common.context as ctx
    cli = argparse.ArgumentParser()
    cli.add_argument('--half', choices=['first', 'second'])
    half = cli.parse_args().half
    codes = external()
    if half:
        codes = codes[:15] if half == 'first' else codes[15:]
    (CACHE/'v2').mkdir(parents=True, exist_ok=True)
    socket.setdefaulttimeout(35)
    failures = []
    connected = False
    for code in codes:
        for freq, fields in [('d', DAY), ('30', HALF)]:
            path = filename(code, freq)
            if (CACHE/path).exists():
                continue
            for attempt in range(3):
                try:
                    if not connected:
                        if hasattr(ctx, 'default_socket'):
                            ctx.default_socket.close()
                        if bs.login().error_code != '0':
                            raise ConnectionError('login')
                        connected = True
                    def query():
                        return bs.query_history_k_data_plus(
                            code, fields, start_date=SINCE, end_date=END,
                            frequency=freq, adjustflag='3')
                    def valid(rows):
                        return (0 < len(rows) and len(rows) % 2000 != 0
                                and all(x['code'] == code and SINCE <= x['date'] <= END for x in rows))
                    rows = cache(path, query, valid)
                    print(code, freq, len(rows), flush=True)
                    break
                except Exception as exc:
                    print('retry', code, freq, type(exc).__name__, flush=True)
                    connected = False
                    time.sleep(2**attempt)
            else:
                failures.append(path)
    if connected:
        bs.logout()
    if failures:
        raise RuntimeError(f'Incomplete downloads: {failures}')


if __name__ == '__main__':
    main()
