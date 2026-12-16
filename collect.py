"""Cache public, unadjusted bars and point-in-time membership. No phone access."""
import csv, gzip, os, socket, sys, time, re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CACHE = ROOT/'data'
START, END = '2021-01-04','2026-12-15'
DAY = 'date,code,open,high,low,close,preclose,volume,amount,tradestatus,isST'
HALF = 'date,time,code,open,high,low,close,volume,amount'

def read(file):
    with gzip.open(CACHE/file,'rt',encoding='utf-8') as f:
        return list(csv.DictReader(f))

def cache(file, query, valid):
    dest = CACHE/file
    if dest.exists(): return read(file)
    q = query()
    rows = []
    while q.error_code=='0' and q.next():
        rows.append(q.get_row_data())
    if q.error_code!='0': raise RuntimeError(q.error_msg)
    data = [dict(zip(q.fields,r,strict=True)) for r in rows]
    if not valid(data): raise ValueError((file,len(data),'incomplete or unexpected data'))
    tmp = dest.with_suffix(f'.{os.getpid()}.part')
    with gzip.open(tmp,'wt',encoding='utf-8',newline='',compresslevel=3) as f:
        w = csv.writer(f)
        w.writerow(q.fields)
        w.writerows(rows)
    tmp.replace(dest)
    return data

def pool():
    # Systematic sample of the original 300 sorted exchange codes.
    return sorted(r['code'] for r in read('members.csv.gz'))[::5]

def main():
    import baostock as bs
    import baostock.common.context as ctx
    socket.setdefaulttimeout(40)
    CACHE.mkdir(exist_ok=True)
    def connect():
        if hasattr(ctx,'default_socket'): ctx.default_socket.close()
        result=bs.login()
        if result.error_code!='0': raise RuntimeError(result.error_msg)
    connect()
    cache('members.csv.gz',lambda:bs.query_hs300_stocks(START),
          lambda a: len({r['code'] for r in a})==len(a)==300 and
          all(r['updateDate']<=START and re.fullmatch(r'(sh|sz)\.\d{6}',r['code']) for r in a))
    cal=cache('calendar.csv.gz',lambda:bs.query_trade_dates(start_date=START,end_date='2026-12-31'),
          lambda a:a[0]['calendar_date']==START and a[-1]['calendar_date']>=END)
    print('calendar',len(cal),'pool',pool(),flush=True)
    codes = pool()
    if '--reverse' in sys.argv:
        codes.reverse()
    for i,code in enumerate(codes):
        t=time.monotonic()
        try:
            for freq,fields in [('d',DAY),('30',HALF)]:
                def fetch():
                    return bs.query_history_k_data_plus(code,fields,start_date=START,
                               end_date=END,frequency=freq,adjustflag='3')
                def valid(a):
                    return (len(a)>0 and len(a)%2000!=0 and
                            all(r['code']==code and START<=r['date']<=END for r in a))
                rows=cache(f'{code}_{freq}.csv.gz',fetch,valid)
                print(i+1,code,freq,len(rows),rows[0]['date'],rows[-1]['date'],round(time.monotonic()-t,1),flush=True)
        except Exception as exc:
            print('failed',code,str(exc)[:120],flush=True)
            time.sleep(1)
            connect()
    bs.logout()

if __name__=='__main__':
    main()
