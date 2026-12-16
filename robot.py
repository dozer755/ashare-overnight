"""Once per session. Make a local paper record even when alerts are locked."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import re
import sys

import requests

from backtest import OUT, fingerprint, sha
from collect import ROOT, END, read, pool
from notify import CN, credentials, now, send_once
from strategy import SLOTS, Bar, passed, pick, snapshot

STATE = ROOT/'runtime'
HEADERS = {'User-Agent':'Mozilla/5.0','Referer':'https://finance.sina.com.cn/'}
BARS_URL = 'https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData'


def verified():
    def load(name):
        return json.loads((OUT/name).read_text(encoding='utf-8'))
    r,f,q = load('report.json'),load('frozen.json'),load('quality.json')
    if (r['frozen']!=sha(OUT/'frozen.json') or f['manifest']!=sha(OUT/'quality.json')
            or f['source']!=fingerprint() or r['rule']!=f['rule']
            or r['development']!=f['development'] or passed(r)!=r['passed']
            or set(q['stocks'])!=set(pool()) or r['last']!=END or len(q['stocks'])!=60):
        raise ValueError('research metadata changed')
    return r, sorted(s for s,v in q['stocks'].items() if v['last']==END)


def trading_window(dt,calendar):
    d = dt.date().isoformat()
    return (dt.weekday()<5 and calendar.get(d,True) and dt.hour==14 and
            30<=dt.minute<55 and d>END)


def json_bars(code):
    r = requests.get(BARS_URL,params=dict(symbol=code.replace('.',''),scale=30,ma='no',datalen=24),
                     headers=HEADERS,timeout=(4,7),allow_redirects=False)
    r.raise_for_status()
    return r.json()


def prefix(rows,day,asof):
    if asof < datetime.fromisoformat(day+'T14:30:00+08:00'):
        raise ValueError('14:30 not complete')
    out = []
    for r in rows:
        t = datetime.strptime(r['day'],'%Y-%m-%d %H:%M:%S').replace(tzinfo=CN)
        slot = t.strftime('%H%M')
        if t.date().isoformat()!=day or slot>'1430':
            continue
        if t.second!=0:
            raise ValueError('unexpected seconds')
        out.append(Bar(slot,*(float(r[k]) for k in ('open','high','low','close','volume'))))
    if tuple(b.slot for b in out)!=SLOTS or not all(b.valid() for b in out):
        raise ValueError('missing or invalid bar')
    return out


def get_bars(code,day):
    try:
        return code,prefix(json_bars(code),day,now())
    except (requests.RequestException,KeyError,TypeError,ValueError):
        return code,None


def prices(codes,tx):
    url = 'https://qt.gtimg.cn/q=' if tx else 'https://hq.sinajs.cn/list='
    head = 'v_' if tx else 'hq_str_'
    raw = requests.get(url+','.join(s.replace('.','') for s in codes),headers=HEADERS,
                       timeout=(4,8),allow_redirects=False)
    raw.raise_for_status()
    quotes = {}
    for key,fields in re.findall(head+r'((?:sz|sh)\d{6})="([^"]*)"',raw.content.decode('gb18030')):
        vals = fields.split('~' if tx else ',')
        if len(vals)<32 or (tx and vals[2]!=key[2:]):
            continue
        d = datetime.strptime(vals[30],'%Y%m%d%H%M%S') if tx else datetime.strptime(
            vals[30]+' '+vals[31],'%Y-%m-%d %H:%M:%S')
        code = key[:2]+'.'+key[2:]
        if code in quotes:
            raise ValueError('duplicate quote')
        quotes[code] = (d.replace(tzinfo=CN),vals[1 if tx else 0],float(vals[3]),float(vals[4 if tx else 2]))
    return quotes


def cross(a,b,at):
    for stamp,name,price,ref in (a,b):
        if not (0<price<100000 and 0<ref<100000 and name.strip()
                and 0<=(at-stamp).total_seconds()<=60):
            raise ValueError('stale or invalid quote')
    if abs(a[2]/b[2]-1)>.003 or abs(a[3]-b[3])>.001:
        raise ValueError('quote mismatch')
    return not any('ST' in q[1].upper() or '退' in q[1] for q in (a,b))


def inspect_market(codes,day):
    with ThreadPoolExecutor(max_workers=3) as workers:
        bars = dict(workers.map(lambda s:get_bars(s,day),codes))
        retry = [s for s in codes if bars[s] is None]
        bars.update(workers.map(lambda s:get_bars(s,day),retry))
        a,b = workers.map(lambda tx:prices(codes,tx),(False,True))
    at = now()
    ranked,missing = [],[]
    for code in codes:
        try:
            if not cross(a[code],b[code],at):
                continue
            if not bars[code]:
                raise ValueError('bars')
            s = snapshot(code,a[code][3],bars[code])
            if s:
                ranked.append(s)
        except (ValueError,KeyError):
            missing.append(code)
    return ranked,missing,a,b


def decide(r,ranked,missing,day,ready,send,pair):
    record = dict(day=day,checked=now().isoformat(),rule=r['rule'],passed=r['passed'],
                  eligible=len(ranked),missing=missing,delivery='silent')
    if missing or not ready:
        record['state'] = 'incomplete' if missing else 'expired'
        return record
    entry,exit_rule = r['rule'].split('-')
    s = pick(ranked,entry)
    if s:
        record.update(paper_symbol=s.symbol,paper_limit=s.limit)
    if not r['passed'] or not passed(r):
        record['state'] = 'locked'
    elif not s:
        record['state'] = 'no_match'
    else:
        record['state'] = 'qualified'
        if send:
            exit_plan = {'open':'次交易日开盘竞价卖出','tp50':'次交易日目标 +0.5%',
                         'tp100':'次交易日目标 +1.0%'}[exit_rule]
            if exit_rule!='open':
                exit_plan += '，14:30 未成交则撤单，收盘竞价卖出'
            title = '尾盘买入提醒 · '+s.symbol[3:]
            body = (f'{day} 14:30 信号，参考价 {s.price:.2f} 元。仅限今日收盘集合竞价，'
                    f'买入限价 {s.limit:.2f} 元。{exit_plan}。请核对现价与交易状态。'
                    '可能亏损，历史胜率不代表未来。')
            record['delivery'] = send_once(STATE,day,title,body,pair)
    return record


def scan(send=False,pair=credentials):
    dt = now()
    day = dt.date().isoformat()
    calendar = {r['calendar_date']:r['is_trading_day']=='1' for r in read('calendar.csv.gz')}
    if not trading_window(dt,calendar):
        return {'state':'outside_window','delivery':'silent'}
    r,codes = verified()
    ranked,missing,a,b = inspect_market(codes,day)
    current = now()
    # Repeat the freshness check immediately before a potential delivery.
    timely = current.date()==dt.date() and trading_window(current,calendar)
    if timely and not missing:
        for c in codes:
            cross(a[c],b[c],current)
    record = decide(r,ranked,missing,day,timely,send,pair)
    record['universe'] = len(codes)
    STATE.mkdir(exist_ok=True)
    path = STATE/(dt.strftime('%Y-%m-%d-%H%M%S')+'.json')
    path.write_text(json.dumps(record,ensure_ascii=False,indent=2),encoding='utf-8')
    return {k:v for k,v in record.items() if not k.startswith('paper_')}


def main(pair=credentials):
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--check',action='store_true',help='Verify research files offline')
    group.add_argument('--probe',action='store_true',help='Read two data feeds, no signals or delivery')
    group.add_argument('--send',action='store_true',help='Allow only validated, current alerts')
    args = parser.parse_args()
    try:
        if args.check:
            r,codes = verified()
            result = dict(rule=r['rule'],passed=r['passed'],symbols=len(codes),delivery='silent')
        elif args.probe:
            codes = ['sh.600000','sz.000002']
            a,b = prices(codes,False),prices(codes,True)
            rows = json_bars(codes[0])
            day = max(r['day'][:10] for r in rows if r['day'][:10]<now().date().isoformat())
            result = dict(quote_pairs=len(set(a)&set(b)),complete_slots=len(prefix(rows,day,now())),
                          date=day,delivery='silent')
        else:
            result = scan(args.send,pair)
        print(json.dumps(result,ensure_ascii=False))
        return int(result.get('delivery') in ('rejected','unconfirmed') or result.get('state')=='incomplete')
    except Exception as exc:
        print('Scan stopped safely:',type(exc).__name__,file=sys.stderr)
        return 2


if __name__=='__main__':
    sys.exit(main())
