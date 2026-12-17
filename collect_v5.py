"""Collect a disjoint set of stocks from the existing historical membership."""
import argparse
import socket
import time

from collect import CACHE, DAY, END, HALF, cache, read
from collect_v2 import external
from collect_v3 import stocks as v3_stocks
from collect_v4 import stocks as v4_stocks

START = '2022-07-01'


def evaluation_symbols():
    members = sorted(r['code'] for r in read('members.csv.gz'))
    if len(members) != 300 or len(set(members)) != 300:
        raise ValueError('invalid historical membership')
    codes = members[1::10]
    previous = v4_stocks('original')+external()+v3_stocks('new')+v4_stocks('new')
    if set(codes) & set(previous):
        raise ValueError('overlap with earlier same-period cohorts')
    return codes


def path(symbol, frequency):
    return f'v5/{symbol}_{frequency}.csv.gz'


def main():
    import baostock as bs
    import baostock.common.context as ctx

    cli = argparse.ArgumentParser()
    cli.add_argument('--half', choices=['first','second'])
    options = cli.parse_args()
    codes = evaluation_symbols()
    if options.half:
        middle = len(codes)//2
        codes = codes[:middle] if options.half=='first' else codes[middle:]
    (CACHE/'v5').mkdir(parents=True, exist_ok=True)
    socket.setdefaulttimeout(32)
    online, failed = False, []
    for code in codes:
        for frequency, fields in (('d', DAY), ('30', HALF)):
            target = path(code, frequency)

            def valid(rows):
                return (bool(rows) and len(rows)%2000!=0 and
                        all(r['code']==code and START<=r['date']<=END for r in rows))

            def query():
                return bs.query_history_k_data_plus(code, fields, start_date=START,
                    end_date=END, frequency=frequency, adjustflag='3')

            for attempt in range(3):
                try:
                    if not (CACHE/target).exists() and not online:
                        if hasattr(ctx,'default_socket'):
                            ctx.default_socket.close()
                        if bs.login().error_code!='0':
                            raise ConnectionError('BaoStock login')
                        online = True
                    rows = cache(target,query,valid)
                    if not valid(rows):
                        raise ValueError('invalid cache')
                    print(code,frequency,len(rows),flush=True)
                    break
                except Exception as exc:
                    online = False
                    print('retry',code,frequency,type(exc).__name__,flush=True)
                    time.sleep(2**attempt)
            else:
                failed.append(target)
    if online:
        bs.logout()
    if failed:
        raise RuntimeError(f'incomplete downloads: {failed}')


if __name__=='__main__':
    main()
