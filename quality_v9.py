"""Build a disclosure-dated universe without placing execution fields in the ranking table."""
from archive_v9 import DIRECTORY
from study_v7 import Entry, SQL as V7
from study_v8 import SQL as V8

CANDIDATES = ('earnings', 'pullback', 'strength')
CONTROLS = tuple('raw_' + k for k in CANDIDATES) + ('v7', 'v8')
RULES = CANDIDATES + CONTROLS

REPORTS = """
CREATE TEMP TABLE filings AS
SELECT stock_code, pub_date::DATE AS pub, stat_date::DATE AS period,
       CASE WHEN isfinite(roe) THEN roe END AS roe,
       CASE WHEN isfinite(ocf_ps) THEN ocf_ps END AS ocf,
       CASE WHEN isfinite(deducted_net_profit) THEN deducted_net_profit END AS core,
       CASE WHEN isfinite(revenue) THEN revenue END AS revenue,
       CASE WHEN isfinite(yoy_equity) THEN yoy_equity END AS equity_growth,
       CASE WHEN isfinite(yoy_asset) THEN yoy_asset END AS asset_growth
FROM read_parquet(?)
WHERE pub_date::DATE > stat_date::DATE
"""
# Keep one new report period on each publication date. Reports for a past
# period cannot replace newer accounts just because they arrived later.
TIMELINE = """
CREATE TEMP TABLE {table} AS
WITH arrivals AS (
    SELECT *, max(period) OVER (PARTITION BY stock_code ORDER BY pub
                                RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS latest
    FROM filings {clause}
)
SELECT f.* EXCLUDE(latest), b.pub AS prior_pub, b.roe AS prior_roe,
       b.core AS prior_core, b.ocf AS prior_ocf, b.revenue AS prior_revenue
FROM arrivals f LEFT JOIN filings b ON f.stock_code=b.stock_code
    AND b.period=(f.period - INTERVAL 1 YEAR)::DATE
WHERE f.period=f.latest
"""
# Add current and previous-year fields only after checking the disclosure dates.
FINANCE = """
CREATE OR REPLACE TEMP TABLE screened AS
WITH latest AS (
    SELECT s.*, f.period, f.pub, f.core, f.revenue,
        IF(f.prior_pub < s.date, f.prior_core, NULL) AS prior_core,
        IF(f.prior_pub < s.date, f.prior_revenue, NULL) AS prior_revenue
    FROM universe s ASOF LEFT JOIN reports f
      ON s.stock_code=f.stock_code AND s.date>f.pub
), available AS (
    SELECT l.*, a.period AS annual_period, a.pub AS annual_pub, a.roe, a.ocf,
        a.core AS annual_core, a.equity_growth, a.asset_growth,
        IF(a.prior_pub < l.date, a.prior_roe, NULL) AS prior_roe,
        IF(a.prior_pub < l.date, a.prior_core, NULL) AS prev_annual_core,
        IF(a.prior_pub < l.date, a.prior_ocf, NULL) AS prev_ocf
    FROM latest l ASOF LEFT JOIN annuals a
      ON l.stock_code=a.stock_code AND l.date>a.pub
), checked AS (
    SELECT *, coalesce(date-annual_period<=500 AND date-period<=200 AND
        roe IS NOT NULL AND prior_roe IS NOT NULL AND annual_core IS NOT NULL AND
        prev_annual_core IS NOT NULL AND ocf IS NOT NULL AND prev_ocf IS NOT NULL AND
        equity_growth IS NOT NULL AND asset_growth IS NOT NULL AND
        core IS NOT NULL AND prior_core IS NOT NULL, false) AS known
    FROM available
)
SELECT *, known AND roe>=0.12 AND prior_roe>=0.08 AND annual_core>0 AND
    prev_annual_core>0 AND ocf>0 AND prev_ocf>0 AND equity_growth>=asset_growth-0.05
    AND prior_core>0 AND core>0 AND core>=prior_core*0.8 AS quality
FROM checked
"""
UNIVERSE = """
CREATE OR REPLACE TEMP TABLE universe AS
WITH eligible AS (
    SELECT stock_code,code,date,board,prev_close,p1430,up_limit,p_low,p_high,p1400,
           p_amount,p_volume,p1430/prev_close-1 AS change,
           prior_amount_20,prior_ret_20,prior_ret_5,prior_vol_20,
           prev_gap_sessions,age_sessions
    FROM panel
    WHERE date BETWEEN ? AND ? AND board IN ('main','chinext','star')
      AND is_st IS FALSE AND limit_pct IN (10,20) AND prev_close>0
      AND down_limit>0 AND up_limit>down_limit AND p_count=42 AND p_distinct=42
      AND p1430>0 AND p1400>0 AND p_low>0 AND p1430 BETWEEN down_limit AND up_limit
), market AS (
    SELECT date, count(*) AS names, median(change) AS market_change
    FROM eligible GROUP BY date
)
SELECT e.*,m.market_change
FROM eligible e JOIN market m USING(date) JOIN deadlines k USING(date)
ANTI JOIN dividends x ON x.stock_code=e.stock_code AND x.ann<e.date
                      AND x.ex>e.date AND x.ex<=k.last_day
WHERE m.names>=500 AND m.market_change>=-0.005-1e-12
    AND e.age_sessions>=250 AND e.prev_gap_sessions=1 AND e.prior_ret_20 IS NOT NULL
    AND e.prior_ret_5 IS NOT NULL AND e.prior_vol_20>0 AND e.prior_amount_20>=200000000
    AND e.p1430>=8 AND e.p_amount>=100000000 AND e.p_volume>0
"""
SETUPS = """
CREATE OR REPLACE TEMP TABLE ranked AS
WITH scores AS (
    SELECT 'earnings' AS setup, date,code,prior_amount_20,quality,known,
           least(1.0,core/prior_core-1) AS score
    FROM screened
    WHERE date-pub BETWEEN 1 AND 10 AND core>=prior_core*1.20 AND prior_core>0
      AND revenue>=prior_revenue*1.05 AND prior_revenue>0
      AND change BETWEEN -0.01-1e-12 AND 0.04+1e-12 AND p1430>=p1400
    UNION ALL
    SELECT 'pullback',date,code,prior_amount_20,quality,known,prior_ret_20/prior_vol_20
    FROM screened
    WHERE prior_ret_20>0 AND prior_ret_5 BETWEEN -0.06-1e-12 AND -0.01+1e-12
      AND change BETWEEN -0.015-1e-12 AND 0.015+1e-12 AND p1430>p1400
      AND p1430>=p_amount/p_volume AND p_amount<prior_amount_20
    UNION ALL
    SELECT 'strength',date,code,prior_amount_20,quality,known,change/prior_vol_20
    FROM screened
    WHERE prior_ret_20>0 AND change BETWEEN 0.03-1e-12 AND 0.08+1e-12 AND p1430>=p1400
      AND p_high>p_low AND p1430-p_low>=0.8*(p_high-p_low)-1e-10
      AND p_amount>=1.4*prior_amount_20
)
SELECT *, row_number() OVER (PARTITION BY setup,date
                              ORDER BY score DESC,prior_amount_20 DESC,code) AS place
FROM scores
"""
PICKS = """
WITH chosen AS (
    SELECT setup AS rule,date,code FROM ranked WHERE quality
    QUALIFY row_number() OVER (PARTITION BY setup,date ORDER BY place)=1
    UNION ALL
    SELECT 'raw_'||setup,date,code FROM ranked WHERE place=1
)
SELECT x.rule,x.date,x.code,s.board,s.p1430,s.up_limit,s.change,s.market_change,
       p.entry_open,p.entry_high,p.entry_low,p.entry_close,p.entry_volume,p.daily_low,p.daily_high
FROM chosen x JOIN screened s USING(date,code) JOIN panel p USING(date,code)
ORDER BY x.rule,x.date
"""


def setup(db):
    db.execute(REPORTS, [str(DIRECTORY/'fundamentals.parquet')])
    if db.execute('SELECT 1 FROM filings GROUP BY stock_code,period HAVING count(*)>1 LIMIT 1').fetchone():
        raise ValueError('ambiguous report revisions')
    db.execute(TIMELINE.format(table='reports', clause=''))
    db.execute(TIMELINE.format(table='annuals', clause='WHERE month(period)=12'))
    db.execute("""CREATE TEMP TABLE dividends AS
                  SELECT stock_code,ann_date::DATE AS ann,ex_date::DATE AS ex
                  FROM read_parquet(?) WHERE progress='实施' AND ex_date IS NOT NULL""",
               [str(DIRECTORY/'dividends.parquet')])
    db.execute('CREATE TEMP TABLE deadlines(date DATE, last_day DATE)')


def coverage(db):
    data = db.execute("""
        SELECT count(*), count(DISTINCT stock_code),count(*) FILTER(known),
               count(*) FILTER(quality),count(DISTINCT stock_code) FILTER(quality)
        FROM screened
    """).fetchone()
    result = dict(zip(('rows','symbols','known','quality','quality_symbols'), data, strict=True))
    counts = db.execute("""
        WITH daily AS (
            SELECT setup,date, min(place) FILTER(quality) AS picked,
                   min(place) FILTER(NOT known) AS unverified
            FROM ranked GROUP BY 1,2
        )
        SELECT setup,count(*),count(picked),
               count(*) FILTER(unverified IS NOT NULL AND (picked IS NULL OR unverified<picked))
        FROM daily GROUP BY setup ORDER BY setup
    """).fetchall()
    result['ranking'] = {k: dict(raw=total, filtered=chosen, unknown_ahead=risk)
                         for k,total,chosen,risk in counts}
    return result


def select(db, days):
    bounds = [days[0], days[-1]]
    db.execute('DELETE FROM deadlines')
    db.executemany('INSERT INTO deadlines VALUES (?,?)',
                   [(d, days[min(i+3, len(days)-1)]) for i,d in enumerate(days)])
    db.execute(UNIVERSE, bounds)
    db.execute(FINANCE)
    db.execute(SETUPS)
    chosen = {k:{} for k in RULES}
    for rule, day, *fields in db.execute(PICKS).fetchall():
        if day in chosen[rule]:
            raise ValueError('ambiguous entry ranking')
        chosen[rule][day] = Entry(*fields)
    for rule,sql,args in [('v7',V7,bounds), ('v8',V8,bounds*2)]:
        for day,*fields in db.execute(sql,args).fetchall():
            chosen[rule][day] = Entry(*fields)
    return chosen, coverage(db)
