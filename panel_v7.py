"""Build the broad historical panel from pinned local research archives.

The panel retains missing execution observations. Only the 09:35–14:30
portion of each session and prior daily observations belong in model inputs.
"""

import argparse
from collections import defaultdict
from datetime import date
from functools import lru_cache
import json
from pathlib import Path
from uuid import uuid4
from zipfile import ZipFile

from archive_v6 import DAILY, PINS, STORE
from collect import CACHE
from collect_v6 import END, days
from daily_archive_v6 import QLIB_FIELDS, binary_columns, st_intervals


DB = CACHE/'v7'/'panel.duckdb'
FIRST_YEAR = 2022
LAST_YEAR = int(END[:4])


def connect(db=DB, *, read_only=False):
    import duckdb

    connection = duckdb.connect(str(db), read_only=read_only)
    connection.execute("SET threads=4; SET memory_limit='2600MB'; SET enable_progress_bar=false")
    return connection


def normal_limit_sql(exchange, board, st, day):
    # Main-board ST bands changed in July 2026. Beijing is exposed in board
    # metadata, but the current archive/risk rules do not support deploying it.
    return f"""CASE
      WHEN {st} IS NULL THEN NULL
      WHEN {exchange} NOT IN ('sh','sz') THEN NULL
      WHEN {board} IN ('chinext','star') THEN 20
      WHEN {board} = 'main' AND {st} AND {day} < DATE '2026-07-06' THEN 5
      WHEN {board} = 'main' THEN 10
      ELSE NULL END"""


def board_sql(exchange, code):
    return f"""CASE
      WHEN {exchange}='bj' THEN 'beijing'
      WHEN {exchange}='sh' AND left({code},3) IN ('688','689') THEN 'star'
      WHEN {exchange}='sz' AND left({code},3) IN ('300','301','302') THEN 'chinext'
      WHEN {exchange}='sh' AND left({code},3) IN ('600','601','603','605') THEN 'main'
      WHEN {exchange}='sz' AND left({code},3) IN ('000','001','002','003') THEN 'main'
      ELSE 'unknown' END"""


def checked_inputs(years):
    files = ['cn_data.zip', 'daily.parquet', 'valuation.parquet',
             'adj_factor.parquet', 'stock_basic.parquet']
    files.extend(f'5min_clean_year_{y}_part-0.parquet' for y in years)
    missing = [name for name in files if not (STORE/name).is_file()]
    if missing:
        raise FileNotFoundError(f'Missing local trading archives: {", ".join(missing)}')
    return {name: (STORE/name).stat().st_size for name in files}


@lru_cache(maxsize=1)
def reference_calendar():
    return tuple(date.fromisoformat(value) for value in days('hs300'))


def append_qlib(db, calendar):
    """Decompress per-symbol arrays in small batches into one DuckDB table."""
    import numpy as np
    import pandas as pd

    db.execute("""CREATE TEMP TABLE _qlib(
      stock_code VARCHAR, exchange VARCHAR, date DATE, open DOUBLE, high DOUBLE,
      low DOUBLE, close DOUBLE, volume DOUBLE, amount DOUBLE, is_st BOOLEAN,
      raw_down DOUBLE, raw_up DOUBLE)""")

    with ZipFile(STORE/'cn_data.zip') as source:
        qcalendar = source.read('cn_data/calendars/day.txt').decode('utf-8-sig').splitlines()
        iso_calendar = [d.isoformat() for d in calendar]
        start = qcalendar.index(iso_calendar[0])
        cutoff = qcalendar[-1]
        if qcalendar[start:] != [d for d in iso_calendar if d <= cutoff]:
            raise ValueError('Qlib and project trading calendars differ')
        numpy_dates = np.asarray(qcalendar[start:], dtype='datetime64[D]')
        states = st_intervals(source)
        instruments = sorted(
            filename.split('/')[2] for filename in source.namelist()
            if filename.startswith('cn_data/features/') and filename.endswith('/open.day.bin')
        )
        batches = defaultdict(list)

        def flush():
            if not batches:
                return
            frame = pd.DataFrame({key: np.concatenate(col) for key, col in batches.items()})
            db.register('_daily_batch', frame)
            try:
                db.execute('INSERT INTO _qlib BY NAME SELECT * FROM _daily_batch')
            finally:
                db.unregister('_daily_batch')
            batches.clear()

        def aligned(arrays, field):
            offset, values = arrays[field]
            begin = max(offset, start)
            finish = offset+len(values)
            result = np.full(len(numpy_dates), np.nan)
            if finish > begin:
                result[begin-start:finish-start] = values[begin-offset:finish-offset]
            return result

        for index, instrument in enumerate(instruments, 1):
            symbol, exchange = instrument.rsplit('.', 1)
            if len(symbol) != 6 or not symbol.isdigit() or exchange not in ('SH', 'SZ', 'BJ'):
                continue
            arrays = binary_columns(source, instrument, len(qcalendar))
            columns = {k: aligned(arrays, k) for k in QLIB_FIELDS}
            low, high = columns['low'], columns['high']
            op, close = columns['open'], columns['close']
            volume = np.rint(columns['volume']*100)
            ok = (np.isfinite(high) & np.isfinite(volume) & (volume > 0) & (low > 0)
                  & (low <= np.minimum(op, close)) & (np.maximum(op, close) <= high))
            if not ok.any():
                continue
            st = np.zeros(len(numpy_dates), dtype=bool)
            for first, last in states.get(instrument, ()):
                st |= (numpy_dates >= np.datetime64(first)) & (numpy_dates <= np.datetime64(last))
            qty = int(np.count_nonzero(ok))
            amount = columns['vwap']*columns['volume']*100
            amount[(~np.isfinite(amount)) | (amount <= 0)] = np.nan
            row = dict(
                stock_code=np.repeat(symbol, qty), exchange=np.repeat(exchange.lower(), qty),
                date=numpy_dates[ok], open=np.round(op[ok], 2),
                high=np.round(high[ok], 2), low=np.round(low[ok], 2),
                close=np.round(close[ok], 2), volume=volume[ok], amount=amount[ok],
                is_st=st[ok], raw_down=np.round(columns['down_limit'][ok], 2),
                raw_up=np.round(columns['up_limit'][ok], 2),
            )
            for col, values in row.items():
                batches[col].append(values)
            if index % 192 == 0:
                flush()
        flush()
    db.execute("ANALYZE _qlib")
    return cutoff


def prepare_daily(db, calendar):
    db.execute('CREATE TEMP TABLE _cal(date DATE, session_index INTEGER, exit_date DATE)')
    next_days = [*calendar[1:], None]
    db.executemany('INSERT INTO _cal VALUES (?,?,?)',
                   [(d, ix, after) for ix, (d, after) in enumerate(zip(calendar, next_days))])
    db.execute("""CREATE TEMP TABLE _basic AS
      SELECT stock_code, lower(exchange) AS exchange, try_cast(ipo_date AS DATE) AS ipo_date,
             try_cast(out_date AS DATE) AS out_date
      FROM read_parquet(?) WHERE regexp_full_match(stock_code,'[0-9]{6}')""",
               [str(STORE/'stock_basic.parquet')])
    duplicates = db.execute('''SELECT 1 FROM _basic GROUP BY stock_code
                               HAVING count(*) > 1 LIMIT 1''').fetchone()
    if duplicates:
        raise ValueError('Ambiguous cross-exchange security code in the stock metadata')

    cutoff = append_qlib(db, calendar)
    factor_file = str(STORE/'adj_factor.parquet')
    volume_file = str(STORE/'daily.parquet')
    status_file = str(STORE/'valuation.parquet')
    for name in (volume_file, status_file):
        if db.execute("""SELECT 1 FROM read_parquet(?) WHERE date >= ?
                         GROUP BY stock_code, date::DATE HAVING count(*) > 1 LIMIT 1""",
                      [name, calendar[0]]).fetchone():
            raise ValueError(f'Duplicate daily key in {Path(name).name}')
    if db.execute("""SELECT 1 FROM read_parquet(?) GROUP BY stock_code, ex_date::DATE
                     HAVING count(DISTINCT back_factor) > 1 LIMIT 1""",
                  [factor_file]).fetchone():
        raise ValueError('Conflicting adjustment factors')

    db.execute(f"""CREATE TEMP TABLE _daily_raw AS
      WITH st AS (
        SELECT stock_code, date::DATE AS date, is_st FROM read_parquet(?)
        WHERE date >= CAST(? AS DATE)
      ), fallback AS (
        SELECT d.stock_code, b.exchange, d.date::DATE AS date,
               round(d.open,2) AS open, round(d.high,2) AS high,
               round(d.low,2) AS low, round(d.close,2) AS close,
               d.volume, CASE WHEN isfinite(d.amount) AND d.amount>0 THEN d.amount END AS amount,
               st.is_st, NULL::DOUBLE AS raw_down, NULL::DOUBLE AS raw_up, 'cry' AS daily_source
        FROM read_parquet(?) d
        JOIN _cal c ON d.date::DATE=c.date
        JOIN _basic b ON d.stock_code=b.stock_code
        LEFT JOIN st ON st.stock_code=d.stock_code AND st.date=c.date
        ANTI JOIN _qlib q ON q.stock_code=d.stock_code AND q.exchange=b.exchange AND q.date=c.date
        WHERE d.date >= CAST(? AS DATE) AND isfinite(d.high) AND isfinite(d.volume)
          AND d.volume>0 AND d.low>0 AND d.low<=least(d.open,d.close)
          AND d.high>=greatest(d.open,d.close)
      ), observations AS (
        SELECT *, 'qlib' AS daily_source FROM _qlib
        UNION ALL BY NAME SELECT * FROM fallback
      ), joined AS (
        SELECT y.*, c.session_index, c.exit_date, b.ipo_date, b.out_date,
               {board_sql('y.exchange','y.stock_code')} AS board
        FROM observations y
        JOIN _cal c ON c.date=y.date
        LEFT JOIN _basic b ON b.stock_code=y.stock_code AND b.exchange=y.exchange
      ), factors AS (
        SELECT stock_code, ex_date::DATE AS date, max(back_factor) AS adj_factor
        FROM read_parquet(?) WHERE isfinite(back_factor) AND back_factor>0 GROUP BY 1,2
      )
      SELECT j.*, j.exchange||'.'||j.stock_code AS code, f.adj_factor AS adj_factor,
             f.adj_factor IS NOT NULL AS factor_known,
             {normal_limit_sql('j.exchange','j.board','j.is_st','j.date')} AS modeled_pct
      FROM joined j ASOF LEFT JOIN factors f ON j.stock_code=f.stock_code AND j.date>=f.date
      """, [status_file, calendar[0], volume_file, calendar[0], factor_file])
    if db.execute('''SELECT 1 FROM _daily_raw GROUP BY stock_code, date
                     HAVING count(*) > 1 LIMIT 1''').fetchone():
        raise ValueError('Daily sources disagree on exchange identity')
    db.execute('DROP TABLE _qlib')

    db.execute("""CREATE TEMP TABLE _daily AS
      WITH history AS (
        SELECT *,
          lag(date) OVER seq AS prev_date,
          lag(session_index) OVER seq AS prev_session_index,
          lag(close) OVER seq AS prev_raw_close,
          lag(adj_factor) OVER seq AS previous_factor,
          min(session_index) OVER (PARTITION BY code) AS first_seen_session,
          CAST(round(raw_down*100) AS BIGINT) AS down_fen,
          CAST(round(raw_up*100) AS BIGINT) AS up_fen
        FROM _daily_raw WINDOW seq AS (PARTITION BY code ORDER BY date)
      ), bounds AS (
        SELECT *, (up_fen+down_fen)//2 AS ref_fen,
          CASE
            WHEN session_index-prev_session_index=1
              THEN round(prev_raw_close*coalesce(previous_factor,1)/coalesce(adj_factor,1),2)
          END AS close_estimate
        FROM history
      ), price_references AS (
        SELECT *, CASE
          WHEN daily_source='qlib' AND up_fen>down_fen AND down_fen>0
            AND (ref_fen*(100-modeled_pct)+50)//100=down_fen
            AND (ref_fen*(100+modeled_pct)+50)//100=up_fen
            THEN ref_fen/100.0
          WHEN daily_source='cry' AND modeled_pct IS NOT NULL THEN close_estimate
          END AS prev_close
        FROM bounds
      ), returns AS (
        SELECT *, CASE WHEN prev_close>0 AND session_index-prev_session_index=1
                         THEN ln(close/prev_close) END AS log_return
        FROM price_references
      ), windows AS (
        SELECT *,
          count(log_return) OVER d5 AS count5, sum(log_return) OVER d5 AS sum5,
          count(log_return) OVER d20 AS count20, sum(log_return) OVER d20 AS sum20,
          stddev_samp(log_return) OVER d20 AS vol20,
          count(amount) OVER d20 AS amount20_count, avg(amount) OVER d20 AS amount20,
          lag(session_index,20) OVER (PARTITION BY code ORDER BY date) AS session20
        FROM returns WINDOW
          d5 AS (PARTITION BY code ORDER BY date ROWS BETWEEN 5 PRECEDING AND 1 PRECEDING),
          d20 AS (PARTITION BY code ORDER BY date ROWS BETWEEN 20 PRECEDING AND 1 PRECEDING)
      )
      SELECT
        stock_code, code, date, exchange, board, ipo_date, out_date, is_st,
        session_index-first_seen_session+1 AS age_sessions, prev_date,
        session_index-prev_session_index AS prev_gap_sessions,
        prev_raw_close, prev_close, adj_factor, factor_known,
        CASE WHEN count5=5 AND session_index-prev_session_index=1 THEN exp(sum5)-1 END AS prior_ret_5,
        CASE WHEN count20=20 AND session_index-session20=20 THEN exp(sum20)-1 END AS prior_ret_20,
        CASE WHEN count20=20 AND session_index-session20=20 THEN vol20 END AS prior_vol_20,
        CASE WHEN amount20_count=20 AND session_index-session20=20 THEN amount20 END AS prior_amount_20,
        open, high, low, close, volume, amount, exit_date, daily_source, modeled_pct AS limit_pct,
        CASE WHEN daily_source='qlib' AND prev_close IS NOT NULL THEN raw_down
             WHEN prev_close IS NOT NULL THEN round(prev_close*(100-modeled_pct)/100,2)
        END AS down_limit,
        CASE WHEN daily_source='qlib' AND prev_close IS NOT NULL THEN raw_up
             WHEN prev_close IS NOT NULL THEN round(prev_close*(100+modeled_pct)/100,2)
        END AS up_limit
      FROM windows
      """)
    db.execute('DROP TABLE _daily_raw')
    db.execute('ANALYZE _daily')
    return cutoff


def minute_summary(db, year):
    """Aggregate one year without loading the full tape in Python memory."""
    source = STORE/f'5min_clean_year_{year}_part-0.parquet'
    db.execute("""CREATE OR REPLACE TEMP TABLE _intraday AS
      WITH source AS (
        SELECT stock_code, date, datetime::TIME AS tm, open, high, low, close, volume,
               CASE WHEN isfinite(amount) AND amount>0 THEN amount END AS verified_amount,
               hour(datetime)*60+minute(datetime) AS minute_of_day
        FROM read_parquet(?)
        WHERE date=datetime::DATE AND date<=CAST(? AS DATE)
          AND datetime=date_trunc('minute',datetime) AND minute(datetime)%5=0
          AND (datetime::TIME BETWEEN TIME '09:35' AND TIME '11:30'
               OR datetime::TIME BETWEEN TIME '13:05' AND TIME '14:30'
               OR datetime::TIME=TIME '14:45')
          AND isfinite(open) AND isfinite(close) AND isfinite(high) AND isfinite(low)
          AND low>0 AND low<=least(open,close) AND high>=greatest(open,close)
          AND isfinite(volume) AND volume>0
      ), verified AS (
        SELECT *,
          CASE WHEN minute_of_day BETWEEN 575 AND 690 THEN (minute_of_day-575)//5
               WHEN minute_of_day BETWEEN 785 AND 870 THEN 24+(minute_of_day-785)//5 END AS pslot
        FROM source
      ), aggregate AS (
        SELECT stock_code,date,
          max(open) FILTER (tm=TIME '09:35') AS p_open,
          max(high) FILTER (pslot IS NOT NULL) AS p_high,
          min(low) FILTER (pslot IS NOT NULL) AS p_low,
          max(close) FILTER (tm=TIME '14:30') AS p1430,
          max(close) FILTER (tm=TIME '14:00') AS p1400,
          sum(verified_amount) FILTER (pslot IS NOT NULL) AS observed_amount,
          sum(volume) FILTER (pslot IS NOT NULL) AS p_volume,
          count(pslot) AS p_count,
          bit_count(bit_or(1::UBIGINT << pslot) FILTER (pslot IS NOT NULL)) AS p_distinct,
          count(verified_amount) FILTER (pslot IS NOT NULL) AS p_amount_count,
          count(*) FILTER (tm=TIME '14:45') AS entry_count,
          max(open) FILTER (tm=TIME '14:45') AS entry_o,
          max(high) FILTER (tm=TIME '14:45') AS entry_h,
          min(low) FILTER (tm=TIME '14:45') AS entry_l,
          max(close) FILTER (tm=TIME '14:45') AS entry_c,
          max(volume) FILTER (tm=TIME '14:45') AS entry_v
        FROM verified GROUP BY stock_code,date
      )
      SELECT stock_code,date,p_open,p_high,p_low,p1430,p1400,
             CASE WHEN p_count=42 AND p_distinct=42 AND p_amount_count=42
                    THEN observed_amount END AS p_amount,
             p_volume,p_count,coalesce(p_distinct,0) AS p_distinct,p_amount_count,entry_count,
             CASE WHEN entry_count=1 THEN entry_o END AS entry_open,
             CASE WHEN entry_count=1 THEN entry_h END AS entry_high,
             CASE WHEN entry_count=1 THEN entry_l END AS entry_low,
             CASE WHEN entry_count=1 THEN entry_c END AS entry_close,
             CASE WHEN entry_count=1 THEN entry_v END AS entry_volume
      FROM aggregate""", [str(source), END])


def write_year(db, year, first):
    minute_summary(db, year)
    command = 'CREATE TABLE panel AS' if first else 'INSERT INTO panel BY NAME'
    db.execute(command+""" SELECT
      d.stock_code,d.code,d.date,d.exchange,d.board,d.ipo_date,d.out_date,d.is_st,
      d.age_sessions,d.prev_date,d.prev_gap_sessions,d.prev_raw_close,d.prev_close,
      d.adj_factor,d.factor_known,d.prior_ret_5,d.prior_ret_20,d.prior_vol_20,d.prior_amount_20,
      i.p_open,i.p_high,i.p_low,i.p1430,i.p1400,i.p_amount,i.p_volume,
      coalesce(i.p_count,0) AS p_count,coalesce(i.p_distinct,0) AS p_distinct,
      coalesce(i.p_amount_count,0) AS p_amount_count,coalesce(i.entry_count,0) AS entry_count,
      i.entry_open,i.entry_high,i.entry_low,i.entry_close,i.entry_volume,
      d.close AS daily_close,d.high AS daily_high,d.low AS daily_low,d.volume AS daily_volume,
      d.daily_source,d.limit_pct,d.down_limit,d.up_limit,
      d.exit_date,n.open AS exit_open,n.high AS exit_high,n.prev_close AS exit_prev_close,
      n.is_st AS exit_is_st,n.adj_factor AS exit_adj_factor,n.factor_known AS exit_factor_known,
      n.low AS exit_low,n.volume AS exit_volume,n.down_limit AS exit_down_limit,
      n.up_limit AS exit_up_limit,n.daily_source AS exit_source
      FROM _daily d
      LEFT JOIN _intraday i ON i.stock_code=d.stock_code AND i.date=d.date
      LEFT JOIN _daily n ON n.code=d.code AND n.date=d.exit_date
      WHERE year(d.date)=?
      ORDER BY d.date, d.code""", [year])
    stats = db.execute("""SELECT count(*),count(DISTINCT code),
                          count(*) FILTER (p_count=42 AND p_distinct=42 AND p_amount_count=42),
                          count(*) FILTER (entry_count=1)
                          FROM panel WHERE year(date)=?""", [year]).fetchone()
    print(f'{year}: {stats[0]:,} daily rows, {stats[1]:,} symbols, '
          f'{stats[2]:,} complete prefixes, {stats[3]:,} verified 14:45 bars', flush=True)


def make_coverage(db):
    """Count gaps and available observations without conditioning on results."""
    db.execute("""CREATE TABLE coverage AS SELECT year(date) AS year, exchange,board,
      count(DISTINCT code) AS symbols,count(DISTINCT date) AS session_count,
      count(*) AS daily_rows,count(*) FILTER (daily_source='qlib') AS qlib_rows,
      count(*) FILTER (out_date IS NOT NULL AND date<out_date) AS pre_delisting_rows,
      count(*) FILTER (is_st IS NULL) AS unknown_st_rows,
      count(*) FILTER (prev_close IS NULL) AS unknown_reference_rows,
      count(*) FILTER (prev_gap_sessions>1) AS prior_session_gaps,
      count(*) FILTER (prior_ret_20 IS NOT NULL AND prior_vol_20 IS NOT NULL
        AND prior_amount_20 IS NOT NULL) AS full_warmup_rows,
      count(*) FILTER (p_distinct=42 AND p_count=42) AS complete_price_prefix_rows,
      count(*) FILTER (p_amount IS NOT NULL) AS complete_amount_prefix_rows,
      count(*) FILTER (entry_count=1) AS one_entry_bar_rows,
      count(*) FILTER (exit_date IS NOT NULL AND exit_open IS NULL) AS missing_next_open_rows
      FROM panel GROUP BY 1,2,3 ORDER BY 1,2,3""")
    cur = db.execute('SELECT * FROM coverage ORDER BY 1,2,3')
    return [dict(zip([col[0] for col in cur.description], row)) for row in cur.fetchall()]


def build(path=DB, *, first_year=FIRST_YEAR, last_year=LAST_YEAR):
    if not FIRST_YEAR <= first_year <= last_year <= LAST_YEAR:
        raise ValueError('Requested years exceed verified archives')
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    years = range(first_year, last_year+1)
    files = checked_inputs(years)
    calendar = reference_calendar()
    draft = path.with_name(f'{path.stem}.{uuid4().hex[:12]}.building.duckdb')
    with connect(draft) as db:
        cutoff = prepare_daily(db, calendar)
        print('Prepared', db.execute('SELECT count(*) FROM _daily').fetchone()[0], 'daily rows', flush=True)
        for year in years:
            write_year(db, year, year==first_year)
        coverage = make_coverage(db)
        db.execute('DROP TABLE _intraday')
        db.execute('DROP TABLE _daily')
        db.execute('CHECKPOINT')

    draft.replace(path)
    metadata = dict(source_files_bytes=files,pinned_qlib=DAILY,pinned_market=PINS['recent'],
                    archive_last_session=END,qlib_last_session=cutoff,first_year=first_year,
                    last_year=last_year,groups=coverage)
    output = path.with_suffix('.coverage.json')
    temporary = output.with_suffix(f'.{uuid4().hex[:12]}.part')
    temporary.write_text(json.dumps(metadata,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    temporary.replace(output)
    print(f'Panel ready: {path}',flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=DB)
    parser.add_argument('--first-year', type=int, default=FIRST_YEAR)
    parser.add_argument('--last-year', type=int, default=LAST_YEAR)
    args = parser.parse_args()
    build(args.output,first_year=args.first_year,last_year=args.last_year)
