"""Combine pinned five-minute and one-minute data with explicit time and quality checks."""

from archive_v6 import STORE
from collect_v6 import END


PRICE_CHECK = """
    isfinite(open) AND isfinite(high) AND isfinite(low) AND isfinite(close)
    AND low > 0 AND low <= least(open, close) AND high >= greatest(open, close)
    AND abs(open - round(open, 2)) <= 0.0001
    AND abs(high - round(high, 2)) <= 0.0001
    AND abs(low - round(low, 2)) <= 0.0001
    AND abs(close - round(close, 2)) <= 0.0001
"""
VOLUME_CHECK = """
    isfinite(volume) AND volume > 0 AND abs(volume - round(volume)) <= 0.001
"""
# The vendor's row-level turnover and price may be rounded independently.
# A tolerant OHLC check primarily detects an incorrect unit or invalid field.
AMOUNT_CHECK = """
    isfinite(amount) AND amount > 0
    AND amount / nullif(volume, 0) BETWEEN low * 0.995 - 0.02 AND high * 1.005 + 0.02
"""
OHLCV = """
    round(open, 2) AS open, round(high, 2) AS high,
    round(low, 2) AS low, round(close, 2) AS close,
    CAST(round(volume) AS BIGINT) AS volume
"""
BAR_COLUMNS = 'code, date, "time", open, high, low, close, volume, amount'

PRIMARY = f"""
CREATE OR REPLACE TEMP TABLE _v6_primary AS
WITH source AS (
    SELECT d.code, p.date, p.datetime::TIME AS "time",
           p.open, p.high, p.low, p.close, p.volume, p.amount
    FROM read_parquet(?) p
    JOIN _v6_sessions d ON d.stock_code = p.stock_code AND d.date = p.date
    WHERE p.date = p.datetime::DATE
      AND p.datetime = date_trunc('minute', p.datetime) AND minute(p.datetime) % 5 = 0
      AND (p.datetime::TIME BETWEEN TIME '09:35' AND TIME '11:30'
        OR p.datetime::TIME BETWEEN TIME '13:05' AND TIME '15:00')
), unique_slots AS (
    SELECT *, count(*) OVER (PARTITION BY code, date, "time") AS copies
    FROM source
)
SELECT code, date, "time", {OHLCV},
       CASE WHEN {AMOUNT_CHECK} THEN amount END AS amount
FROM unique_slots
WHERE copies = 1 AND ({PRICE_CHECK}) AND ({VOLUME_CHECK})
"""

SUPPLEMENT = f"""
CREATE OR REPLACE TEMP TABLE _v6_alternate AS
WITH source AS (
    SELECT d.code, p.trade_date AS date, p.minute,
           try_cast(substr(p.minute, 1, 2) AS INTEGER) * 60
               + try_cast(substr(p.minute, 3, 2) AS INTEGER) AS minute_of_day,
           p.open::DOUBLE AS open, p.high::DOUBLE AS high,
           p.low::DOUBLE AS low, p.close::DOUBLE AS close,
           p.volume_source::DOUBLE * CASE WHEN year(p.trade_date) >= 2026 THEN 1 ELSE 100 END AS volume,
           p.amount_source::DOUBLE AS amount
    FROM read_parquet(?) p
    JOIN _v6_sessions d ON d.code = lower(p.symbol) AND d.date = p.trade_date
    WHERE p.bar_type = 'ohlc' AND p.source = 'archive'
      AND p.trade_time_timezone = 'Asia/Shanghai' AND regexp_full_match(p.minute, '[0-9][0-9][0-9][0-9]')
      AND try_cast(substr(p.minute, 3, 2) AS INTEGER) BETWEEN 0 AND 59
), normalized AS (
    SELECT *, CASE WHEN minute_of_day = 570 THEN 575 ELSE (minute_of_day + 4) // 5 * 5 END AS slot,
           ({PRICE_CHECK}) AND ({VOLUME_CHECK}) AS price_valid,
           ({AMOUNT_CHECK}) AS amount_valid
    FROM source
    WHERE (minute_of_day BETWEEN 570 AND 690 OR minute_of_day BETWEEN 781 AND 900)
      AND NOT coalesce(volume = 0 AND amount = 0, false)
)
SELECT code, date, make_time(slot // 60, slot % 60, 0) AS "time",
       round(arg_min(open, minute_of_day), 2) AS open,
       round(max(high), 2) AS high, round(min(low), 2) AS low,
       round(arg_max(close, minute_of_day), 2) AS close,
       CAST(round(sum(volume)) AS BIGINT) AS volume,
       CASE WHEN bool_and(coalesce(amount_valid, false)) THEN sum(amount) END AS amount
FROM normalized
GROUP BY code, date, slot
HAVING count(*) = count(DISTINCT minute_of_day) AND bool_and(coalesce(price_valid, false))
"""

# Keep one complete version of each slot. A verified replacement for missing
# turnover carries its own OHLC and quantity. Never combine prices with another
# provider's amount, and never fill missing prices from surrounding bars.
CHOOSE = """
CREATE OR REPLACE TEMP TABLE _v6_selected AS
SELECT a.code, a.date, a."time",
       a.open, a.high, a.low, a.close, a.volume, a.amount, 'original' AS provider
FROM _v6_primary a
WHERE a.amount IS NOT NULL OR NOT EXISTS (
    SELECT 1 FROM _v6_alternate b
    WHERE a.code = b.code AND a.date = b.date AND a."time" = b."time" AND b.amount IS NOT NULL
)
UNION ALL
SELECT b.code, b.date, b."time",
       b.open, b.high, b.low, b.close, b.volume, b.amount, 'alternate' AS provider
FROM _v6_alternate b
WHERE NOT EXISTS (
    SELECT 1 FROM _v6_primary a
    WHERE a.code = b.code AND a.date = b.date AND a."time" = b."time"
      AND (a.amount IS NOT NULL OR b.amount IS NULL)
)
"""

HALF = """
INSERT INTO half
WITH binned AS (
    SELECT *, ((hour("time") * 60 + minute("time") + 29) // 30 * 30) AS slot
    FROM _v6_selected
)
SELECT code, date, make_time(slot // 60, slot % 60, 0),
       arg_min(open, "time"), max(high), min(low), arg_max(close, "time"),
       CAST(sum(volume) AS BIGINT), CASE WHEN count(amount) = 6 THEN sum(amount) END
FROM binned
GROUP BY code, date, slot
HAVING count(*) = 6
"""

COLUMN_TYPES = """
    code VARCHAR, date DATE, "time" TIME,
    open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, volume BIGINT, amount DOUBLE
"""


def build_intraday(database):
    """Create five and half from local archives for trading stock dates in daily."""
    database.execute(f'CREATE OR REPLACE TABLE five ({COLUMN_TYPES})')
    database.execute(f'CREATE OR REPLACE TABLE half ({COLUMN_TYPES})')
    years = database.execute(
        "SELECT DISTINCT year(date) FROM daily WHERE tradestatus = '1' ORDER BY 1"
    ).fetchall()
    annual = {}
    for (year,) in years:
        original = sorted(str(path) for path in STORE.glob(f'5min_clean_year_{year}_*.parquet'))
        alternates = sorted(str(path) for path in (STORE/'minutes').glob(f'year_{year}_*.parquet'))
        if not original or not alternates:
            raise ValueError(f'v6 archive files missing for {year}')
        database.execute("""
            CREATE OR REPLACE TEMP TABLE _v6_sessions AS
            SELECT DISTINCT code, substr(code, 4) AS stock_code, date
            FROM daily WHERE tradestatus = '1' AND year(date) = ? AND date <= ?
        """, [year, END])
        database.execute(PRIMARY, [original])
        database.execute(SUPPLEMENT, [alternates])
        database.execute(CHOOSE)
        overlap = database.execute("""
            SELECT count(*), count(*) FILTER (a.close = b.close),
                   count(*) FILTER (a.open = b.open AND a.high = b.high AND a.low = b.low AND a.close = b.close),
                   count(*) FILTER (a.volume = b.volume),
                   count(*) FILTER (a.amount IS NULL AND b.amount IS NOT NULL)
            FROM _v6_primary a JOIN _v6_alternate b USING (code, date, "time")
        """).fetchone()
        counts = database.execute("""
            SELECT count(*), count(*) FILTER (provider = 'alternate'),
                   count(*) FILTER (amount IS NULL)
            FROM _v6_selected
        """).fetchone()
        database.execute(f'INSERT INTO five SELECT {BAR_COLUMNS} FROM _v6_selected')
        half_count = database.execute(HALF).fetchone()[0]
        annual[year] = dict(zip(
            ('overlap', 'same_close', 'same_ohlc', 'same_volume', 'restored_amount',
             'five_bars', 'chosen_alternate', 'no_amount', 'half_bars'),
            (*overlap, *counts, half_count), strict=True,
        ))
        for table in ('_v6_primary', '_v6_alternate', '_v6_selected', '_v6_sessions'):
            database.execute(f'DROP TABLE {table}')
    return annual
