"""Test a fixed three-session contraction and breakout. Uses v7 cash and execution."""
import argparse
import json
from pathlib import Path

from collect import ROOT
from panel_v7 import DB, connect
from study_v7 import (DEV, DURATIONS, EVAL, Entry, Opening, fingerprint, hash_file,
                      period_days, qualify, replay, study)
from strategy import qualifies

DEST = ROOT/'results'/'v8'
PRIMARY = '3'
SQL = """
WITH history AS (
    SELECT *, CASE WHEN prev_close>0 AND daily_high>=daily_low
                   THEN (daily_high-daily_low)/prev_close END AS session_range,
              CASE WHEN prev_close>0 AND prev_gap_sessions=1 AND prev_raw_close>0
                          AND abs(prev_close-prev_raw_close)<0.005 THEN 1 ELSE 0 END AS same_ref
    FROM panel
    WHERE date BETWEEN cast(? AS DATE)-INTERVAL 60 DAY AND cast(? AS DATE)
), windows AS (
    SELECT *, avg(session_range) OVER w5 AS range5, avg(session_range) OVER w15 AS range15,
              max(daily_high) OVER w5 AS resistance,
              sum(same_ref) OVER w5 AS aligned,
              count(session_range) OVER w20 AS range_count,
              avg(daily_volume) OVER w5 AS volume5, avg(daily_volume) OVER w15 AS volume15,
              count(daily_volume) OVER w20 AS volume_count
    FROM history
    WINDOW w5 AS (PARTITION BY code ORDER BY date ROWS BETWEEN 5 PRECEDING AND 1 PRECEDING),
           w15 AS (PARTITION BY code ORDER BY date ROWS BETWEEN 20 PRECEDING AND 6 PRECEDING),
           w20 AS (PARTITION BY code ORDER BY date ROWS BETWEEN 20 PRECEDING AND 1 PRECEDING)
), usable AS (
    SELECT *, p1430/prev_close-1 AS change
    FROM windows WHERE date BETWEEN ? AND ? AND is_st IS FALSE
      AND board IN ('main','chinext','star') AND limit_pct IN (10,20)
      AND prev_close>0 AND down_limit>0 AND up_limit>down_limit
      AND p_count=42 AND p_distinct=42 AND p1430>0 AND p1400>0
      AND p1430 BETWEEN down_limit AND up_limit
), market AS (
    SELECT date, count(*) AS names, median(change) AS median_change FROM usable GROUP BY date
), picks AS (
    SELECT u.date,u.code,u.board,u.p1430,u.up_limit,u.change,m.median_change,
           row_number() OVER (PARTITION BY u.date ORDER BY
               u.range5/u.range15,u.prior_ret_20 DESC,u.code) AS place
    FROM usable u JOIN market m USING(date)
    WHERE m.names>=500 AND m.median_change>=0
      AND u.p1430>=8 AND u.prior_amount_20>=200000000
      AND u.prev_gap_sessions=1 AND u.prior_ret_20>=0.05-1e-12
      AND u.prior_ret_5 BETWEEN -0.02-1e-12 AND 0.03+1e-12
      AND u.range_count=20 AND u.aligned=5 AND u.same_ref=1
      AND u.range15>0 AND u.range5<=u.range15*0.75
      AND u.volume_count=20 AND u.volume15>0 AND u.volume5<=u.volume15*0.85
      AND u.p1430 BETWEEN u.resistance*1.003-1e-10 AND u.resistance*1.015+1e-10
      AND u.change BETWEEN 0.005-1e-12 AND 0.04+1e-12
      AND u.p1400<=u.resistance AND u.p_amount>=100000000 AND u.p_volume>=u.volume5
)
SELECT s.date,s.code,s.board,s.p1430,s.up_limit,s.change,s.median_change,
       p.entry_open,p.entry_high,p.entry_low,p.entry_close,p.entry_volume,p.daily_low,p.daily_high
FROM picks s JOIN panel p USING(date,code) WHERE s.place=1 ORDER BY s.date
"""


def source_identity(database):
    info = fingerprint(database)
    for name in ('PROTOCOL_V8.md','study_v8.py'):
        info['sources'][name] = hash_file(ROOT/name)
    return info


def load_windows(db, names):
    results = {length:{} for length in DURATIONS}
    for name in names:
        days = period_days(name)
        boundaries = [days[0],days[-1]]
        ranked = db.execute(SQL,boundaries*2).fetchall()
        picks = {d:Entry(*fields) for d,*fields in ranked}
        if len(picks) != len(ranked):
            raise ValueError('duplicate daily selection')
        prices, openings = {}, {}
        codes = sorted({p.code for p in picks.values()})
        if codes:
            records = db.execute("""
                SELECT code,date,daily_close,daily_low,exit_date,exit_open,exit_down_limit,
                       exit_up_limit,exit_prev_close,exit_volume
                FROM panel WHERE date BETWEEN ? AND ? AND code IN (SELECT unnest(?))
            """, [*boundaries,codes])
            for c,d,close,low,t,op,down,up,ref,volume in records.fetchall():
                prices[c,d] = (close,low)
                if t is not None:
                    openings[c,t] = Opening(op,down,up,ref,volume,close)
        for length in DURATIONS:
            results[length][name] = replay(days,picks,prices,openings,length)
        print(name,len(picks),'signal dates',flush=True)
    return results


def run(database):
    identity = source_identity(database)
    with connect(database,read_only=True) as db:
        development = study(load_windows(db,DEV),{'development':DEV})
        evaluation = study(load_windows(db,EVAL),{'validation':EVAL[:4],'latest':EVAL[4:]})
    active = development[PRIMARY]
    totals = [active['totals']['development'],*evaluation[PRIMARY]['totals'].values()]
    dev_ok = (qualify(totals[0],100) and totals[0]['ex_top3']>0
              and all(qualify(m,35) for m in active['parts'].values()))
    net_ok = (dev_ok and all(qualify(m,100) and m['ex_top3']>0 for m in totals[1:])
              and all(qualify(m,10) for m in evaluation[PRIMARY]['parts'].values()))
    mobile = (net_ok and all(qualifies(m) for m in totals)
              and all(m['rate']>=.95 for m in evaluation[PRIMARY]['parts'].values()))
    result = dict(fingerprint=identity,primary=PRIMARY,dev_pass=dev_ok,profit=net_ok,
                  historical_mobile=mobile,development=development,evaluation=evaluation)
    DEST.mkdir(parents=True,exist_ok=True)
    working = DEST/'report.tmp'
    working.write_text(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf8')
    working.replace(DEST/'report.json')
    print('Profit:',net_ok,'Historical phone gate:',mobile,flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--database',type=Path,default=DB)
    args = parser.parse_args()
    run(args.database)
