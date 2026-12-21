"""Print only aggregate diagnostics. No symbols, raw bars or per-order records."""
from collections import Counter
import json

from archive_v9 import DIRECTORY
from audit_v7 import read_json
from panel_v7 import connect
from quality_v9 import RULES
from study_v9 import DEST, MODES


def data_review(db):
    db.execute("CREATE TEMP TABLE full_archive AS SELECT * FROM read_parquet(?)",
               [str(DIRECTORY/'fundamentals.parquet')])
    db.execute("CREATE TEMP TABLE early_archive AS SELECT * FROM read_parquet(?)",
               [str(DIRECTORY/'early.parquet')])
    overlap = db.execute("""
        SELECT count(*),count(*) FILTER (a.pub_date IS DISTINCT FROM b.pub_date),
            count(*) FILTER(abs(a.roe-b.roe)>0.0001),
            count(*) FILTER(abs(a.net_profit-b.net_profit)>10000)
        FROM full_archive a INNER JOIN early_archive b USING(stock_code,stat_date)
    """).fetchone()
    archives = db.execute("SELECT count(*),count(DISTINCT stock_code) FROM full_archive").fetchone()
    matches = db.execute("""
        WITH stocks AS (SELECT DISTINCT stock_code,out_date FROM panel),
             covered AS (SELECT DISTINCT stock_code FROM full_archive)
        SELECT count(*),count(c.stock_code),count(*) FILTER (out_date IS NOT NULL),
            count(c.stock_code) FILTER (out_date IS NOT NULL)
        FROM stocks s LEFT JOIN covered c USING(stock_code)
    """).fetchone()
    missing = db.execute("""
        SELECT count(*),count(*) FILTER (p_count<>42 OR p_distinct<>42 OR p_amount IS NULL)
        FROM panel WHERE out_date IS NOT NULL AND prior_amount_20>=200000000
        AND prev_close>=8 AND is_st IS FALSE AND prev_gap_sessions=1 AND prior_ret_20 IS NOT NULL
    """).fetchone()
    return dict(records=archives[0],filing_symbols=archives[1],panel_symbols=matches[0],
                paired=matches[1],later_delisted=matches[2],delisted_paired=matches[3],
                overlap=overlap[0],date_differences=overlap[1],roe_differences=overlap[2],
                profit_differences=overlap[3],delisted_daily_check=missing[0],
                incomplete_prefix_in_check=missing[1])


def main():
    with connect(read_only=True) as db:
        print(json.dumps(data_review(db)))
    docs = [read_json(DEST/f) for f in ('frozen.json','report.json')]
    count = Counter()
    for doc in docs:
        for period in doc['coverage'].values():
            count.update({k:period[k] for k in ('rows','known','quality')})
            count.update({k:v['unknown_ahead'] for k,v in period['ranking'].items()})
    print(json.dumps(count))
    for mode in MODES:
        for rule in RULES:
            for doc in docs:
                for group,m in doc['summaries'][mode][rule]['totals'].items():
                    cols = (mode,rule,group,m['n'],m['targets'],f"{m['rate']:.2%}",
                            m['net'],m['stress'],m['drawdown'],m['profit_factor'],m['worst'])
                    print('|',' | '.join(map(str,cols)),'|')


if __name__=='__main__':
    main()
