"""Build portable v6 archives from pinned research snapshots."""
import argparse
import csv
from datetime import date, time
import gzip
import io
from itertools import groupby
import json
from pathlib import Path

from collect import CACHE, DAY, HALF
from collect_v6 import GROUPS, detail, path
from study_v6 import RUNS, checked_plan

DB = CACHE/'v6'/'derived'/'market.duckdb'
QUALITY = DB.with_name('coverage.json')
DAILY_FIELDS = DAY+',down_limit,up_limit'


def write_csv(name, fields, rows):
    out = CACHE/name
    out.parent.mkdir(parents=True, exist_ok=True)
    temp = out.with_suffix('.part')
    with temp.open('wb') as raw:
        with gzip.GzipFile(fileobj=raw, filename='', mode='wb', mtime=0,
                           compresslevel=3) as gz:
            with io.TextIOWrapper(gz, encoding='utf-8', newline='') as f:
                writer = csv.DictWriter(f, fields.split(','))
                writer.writeheader()
                writer.writerows(rows)
    temp.replace(out)


def price(value):
    return '' if value is None else f'{value:.2f}'


def intraday_rows(rows):
    for code, day, stamp, op, high, low, close, volume, amount in rows:
        clock = stamp.strftime('%H%M') if isinstance(stamp, time) else str(stamp)[:5].replace(':', '')
        session = day.isoformat() if isinstance(day, date) else str(day)[:10]
        yield dict(date=session, time=session.replace('-', '')+clock+'00000', code=code,
                   open=price(op), high=price(high), low=price(low), close=price(close),
                   volume='' if volume is None else str(int(volume)),
                   amount='' if amount is None else f'{amount:.4f}')


def connect(db, read_only=False):
    import duckdb
    session = duckdb.connect(str(db), read_only=read_only)
    session.execute("SET threads=4; SET memory_limit='2GB'; SET enable_progress_bar=false")
    return session


def prepare():
    from daily_archive_v6 import load_daily
    from minute_archive_v6 import build_intraday
    DB.parent.mkdir(parents=True, exist_ok=True)
    draft = DB.with_name('working.duckdb')
    if draft.exists():
        raise FileExistsError(f'Existing working database: {draft}')
    panel, daily_quality = load_daily()
    with connect(draft) as db:
        db.execute("""CREATE TABLE daily AS SELECT * FROM read_csv(
                       ?, header=true, types={'date':'DATE','open':'DOUBLE','high':'DOUBLE',
                       'low':'DOUBLE','close':'DOUBLE','preclose':'DOUBLE','volume':'DOUBLE',
                       'amount':'DOUBLE','down_limit':'DOUBLE','up_limit':'DOUBLE',
                       'tradestatus':'VARCHAR','isST':'VARCHAR'})""", [str(daily_csv(panel))])
        db.execute("CREATE INDEX day_key ON daily (code, date)")
        print('Staged daily rows', db.execute("SELECT count(*) FROM daily").fetchone()[0], flush=True)
        intraday_quality = build_intraday(db)
        for group, stocks in panel.items():
            delisted = daily_quality.get('groups', {}).get(group, {}).get('delisted', {})
            db.execute("CREATE OR REPLACE TEMP TABLE pool(code VARCHAR)")
            db.executemany("INSERT INTO pool VALUES (?)", [(c,) for c in stocks])
            cursor = db.execute("""SELECT code,date,"time",open,high,low,close,volume,amount
                                   FROM half SEMI JOIN pool USING (code)
                                   ORDER BY code,date,"time" """)
            bars = ((row for row in batch) for batch in iter(lambda: cursor.fetchmany(20_000), []))
            chunks = groupby((row for batch in bars for row in batch), key=lambda row: row[0])
            chunk = next(chunks, None)
            for code, series in sorted(stocks.items()):
                write_csv(path(group, code, 'd'), DAILY_FIELDS, series)
                rows = chunk[1] if chunk and chunk[0] == code else ()
                write_csv(path(group, code, '30'), HALF, intraday_rows(rows))
                if chunk and chunk[0] == code:
                    chunk = next(chunks, None)
                if code in delisted:
                    write_csv(path(group, code, 'basic'), 'code,outDate',
                              [dict(code=code, outDate=delisted[code])])
            if chunk:
                raise ValueError('unexpected stock in intraday archive')
            print('Prepared', group, len(stocks), 'stocks', flush=True)
        db.execute("CHECKPOINT")
    quality = dict(daily=daily_quality, intraday=intraday_quality)
    DB.with_name('daily_input.csv').unlink()
    draft.replace(DB)
    partial = QUALITY.with_suffix('.part')
    partial.write_text(json.dumps(quality, indent=2, ensure_ascii=False, allow_nan=False,
                                  default=str), encoding='utf8')
    partial.replace(QUALITY)
    print('Prepared local market archives', flush=True)


def daily_csv(panel) -> Path:
    """Bulk staging is faster than inserting 800,000 single SQL statements."""
    target = DB.with_name('daily_input.csv')
    with target.open('w', encoding='utf8', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=DAILY_FIELDS.split(','))
        writer.writeheader()
        for stocks in panel.values():
            for rows in stocks.values():
                writer.writerows(rows)
    return target


def entries(group, stage):
    orders = checked_plan(group, stage)['orders']
    with connect(DB, read_only=True) as db:
        dates = {x['day'] for x in orders}
        if not dates:
            return
        db.execute("CREATE TEMP TABLE selected(code VARCHAR, date DATE)")
        db.executemany("INSERT INTO selected VALUES (?, ?)", [(x['code'], x['day']) for x in orders])
        rows = db.execute("""SELECT code,date,"time",open,high,low,close,volume,amount
                             FROM five SEMI JOIN selected USING (code,date)
                             ORDER BY code,date,"time" """).fetchall()
    from collections import defaultdict
    by_key = defaultdict(list)
    for r in rows:
        by_key[r[0], r[1].isoformat()].append(r)
    for order in orders:
        code, day = order['code'], order['day']
        write_csv(detail(group, code, day), HALF, intraday_rows(by_key[code, day]))
    print('Five-minute entry records', group, stage, len(rows), 'orders', len(orders), flush=True)


if __name__ == '__main__':
    cli = argparse.ArgumentParser()
    cli.add_argument('action', choices=['panel', 'entries'])
    cli.add_argument('group', nargs='?', choices=GROUPS)
    cli.add_argument('stage', nargs='?', choices=['development', 'evaluation'])
    args = cli.parse_args()
    if args.action == 'panel':
        prepare()
    elif (args.group, args.stage) in RUNS:
        entries(args.group, args.stage)
    else:
        cli.error('select group and stage')
