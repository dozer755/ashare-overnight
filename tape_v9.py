"""Gather only the post-selection stock sessions required for the order simulator."""
from archive_v6 import STORE
from execution_v9 import Bar, Session
from minute_archive_v6 import PRICE_CHECK, VOLUME_CHECK

FETCH = f"""
WITH blocks AS (
    SELECT n.code,n.date,hour(p.datetime)*60 + minute(p.datetime) AS tm,
           p.open,p.high,p.low,p.close,p.volume
    FROM read_parquet(?) p JOIN needed n ON p.stock_code=n.stock_code AND p.date=n.date
    WHERE p.date=p.datetime::DATE AND p.datetime=date_trunc('minute',p.datetime)
      AND minute(p.datetime)%5=0 AND (p.datetime::TIME BETWEEN TIME '09:35' AND TIME '11:30'
         OR p.datetime::TIME BETWEEN TIME '13:05' AND TIME '15:00')
)
SELECT code,date,tm,round(open,2),round(high,2),round(low,2),round(close,2),round(volume)
FROM blocks
QUALIFY count(*) OVER (PARTITION BY code,date,tm)=1 AND ({PRICE_CHECK}) AND ({VOLUME_CHECK})
"""


class Tape:
    def __init__(self, db, days, all_picks):
        self.db = db
        self.days = days
        self.cache = {}
        self.loaded = set()
        indexes = {d:i for i,d in enumerate(days)}
        keys = {(pick.code,t)
                for picks in all_picks.values() for d,pick in picks.items()
                for t in days[indexes[d]:indexes[d]+4]}
        self.load(keys)

    def load(self, keys):
        if not keys:
            return
        db = self.db
        codes, dates = zip(*sorted(keys))
        db.execute("""CREATE OR REPLACE TEMP TABLE needed AS
                      SELECT code,substr(code,4) AS stock_code,date FROM
                      (SELECT unnest(?::VARCHAR[]) AS code,unnest(?::DATE[]) AS date)""",
                   [list(codes),list(dates)])
        sql = """SELECT p.code,p.date,p.down_limit,p.up_limit,p.prev_close,p.prev_raw_close,
                        p.daily_low,p.daily_high,p.daily_close
                 FROM panel p JOIN needed n ON n.code=p.code AND n.date=p.date"""
        for c,d,*v in db.execute(sql).fetchall():
            self.cache[c,d] = Session(*v, {})
        for year in sorted({d.year for d in dates}):
            path = STORE / f'5min_clean_year_{year}_part-0.parquet'
            rows = db.execute(FETCH,[str(path)])
            while block := rows.fetchmany(8192):
                for c,d,tm,*v in block:
                    s = self.cache.get((c,d))
                    if s:
                        s.bars[tm] = Bar(*v)
        self.loaded.update(keys)

    def get(self, key):
        if key not in self.loaded:
            # A blocked sale keeps the capital slot until an actual exit or the segment end.
            code, day = key
            self.load({(code,d) for d in self.days if d>=day} - self.loaded)
        return self.cache.get(key)
