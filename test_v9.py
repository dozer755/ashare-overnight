"""Small, network-free counterexamples for quality screening and finance-first settlement."""
from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from unittest import TestCase

import duckdb

from execution_v9 import (Bar, SLOTS, Session, exit_attempt, invested, replay,
                          sell_target, summarize)
from quality_v9 import FINANCE, TIMELINE
from audit_v7 import parsed
from audit_v9 import minimum, verify_orders
from strategy import pnl
from study_v9 import choose, gates
from test_v7 import CODE, DATES, SIGNAL

FLAT = Bar(10,10.01,9.99,10,500000)
LIFT = Bar(10.1,10.30,10.09,10.26,500000)
QUOTE = Session(9,11,10,10,9.90,10.4,10,dict.fromkeys(SLOTS, FLAT))


def tape():
    return {(CODE,d):QUOTE for d in DATES}


def change(quotes, i, t, bar):
    s = quotes[CODE,DATES[i]]
    quotes[CODE,DATES[i]] = replace(s,bars={**s.bars,t:bar})


class NetLimits(TestCase):
    def test_minimum_net_target_at_tax_boundaries(self):
        for entry,exit_ in [('2022-04-28','2022-04-29'),('2023-08-25','2023-08-28'),
                            ('2023-07-12','2023-07-13'),('2026-12-08','2026-12-09')]:
            d,t = map(date.fromisoformat,(entry,exit_))
            for n,p in [(9900,10),(100,5.01),(1700,55.12),(100,821.19)]:
                price = sell_target(n,p,d,t)
                goal = invested(n,p,d)/50
                self.assertEqual(minimum(n,D(str(p)),d,t),D(str(price)))
                self.assertGreater(D(str(pnl(n,p,price,entry,exit_))),goal)
                self.assertLessEqual(D(str(pnl(n,p,round(price-.01,2),entry,exit_))),goal)
        self.assertEqual(sell_target(9900,10,d,t),10.24)
        with self.assertRaises(ValueError):
            sell_target(9900,10,d,d)

    def test_touch_volume_and_cage(self):
        q = replace(QUOTE,bars={**QUOTE.bars,575:replace(LIFT,high=10.30,close=10.28)})
        self.assertIsNone(exit_attempt(q,1,9900,10.30,False)[0])
        self.assertIsNone(exit_attempt(q,1,25001,10.24,False)[0])
        self.assertIsNone(exit_attempt(q,1,9900,11.01,False)[0])
        self.assertEqual(exit_attempt(q,1,25000,10.24,False)[0],(575,10.24,'target'))
        self.assertIsNone(exit_attempt(q,1,9900,10.24,True)[0])

    def test_first_verified_cross_not_high_or_same_day(self):
        quotes = tape()
        change(quotes,0,890,LIFT)
        change(quotes,1,610,replace(LIFT,high=10.24,close=10.23))
        change(quotes,1,615,replace(LIFT,qty=100))
        change(quotes,1,620,replace(LIFT,close=10.17))
        change(quotes,2,600,LIFT)
        orders,realised,nav,_ = replay(DATES,{DATES[0]:SIGNAL},quotes)
        row, = orders
        self.assertEqual((row['reason'],row['offset'],row['sell'],row['minute']),
                         ('target',1,10.24,620))
        self.assertEqual(row['net'],realised[DATES[1]])
        self.assertEqual(row['net'],nav[DATES[-1]])
        self.assertEqual(row['net']-row['stress'],198)
        strict = replay(DATES,{DATES[0]:SIGNAL},quotes,strict=True)
        self.assertEqual(strict[0][0]['offset'],2)
        self.assertEqual(summarize([strict])['target_days'],[0,1,0])

    def test_reject_fabricated_price_delay_or_cost(self):
        quotes = tape()
        change(quotes,1,600,LIFT)
        picks = {DATES[0]:SIGNAL}
        original = replay(DATES,picks,quotes)[0][0]
        row = parsed({k:str(v) for k,v in original.items()})
        row.update(target=D(str(original['target'])),minute=600,offset=1,incomplete=False)
        verify_orders([row],DATES,picks,quotes,False)
        for field, wrong in [('net',row['net']+1),('minute',605),
                             ('sell',row['sell']+D('.01')),('blocked',True)]:
            with self.assertRaises(ValueError):
                verify_orders([{**row,field:wrong}],DATES,picks,quotes,False)

    def test_third_day_expiry_and_reuse_cutoff(self):
        for t,next_buy in [(870,1),(875,2)]:
            quotes = tape()
            change(quotes,1,t,LIFT)
            rows,_,_,_ = replay(DATES,dict.fromkeys(DATES,SIGNAL),quotes)
            self.assertEqual(rows[1]['day'],str(DATES[next_buy]))
        rows,_,_,_ = replay(DATES,dict.fromkeys(DATES,SIGNAL),tape())
        self.assertEqual([r['day'] for r in rows],[str(DATES[0]),str(DATES[4])])
        self.assertEqual((rows[0]['reason'],rows[0]['minute']),('expiry',885))
        self.assertLess(rows[0]['net'],0)

    def test_missing_bars_and_blocked_sales_still_count(self):
        quotes = tape()
        quotes[CODE,DATES[1]] = replace(QUOTE,bars={})
        quotes[CODE,DATES[3]] = replace(QUOTE,bars={})
        trace = replay(DATES,{DATES[0]:SIGNAL},quotes)
        self.assertEqual(trace[0][0]['offset'],4)
        self.assertEqual(trace[0][0]['reason'],'delayed')
        self.assertEqual(summarize([trace])['incomplete'],1)
        self.assertEqual(summarize([trace])['blocked'],1)
        end = replay(DATES,{DATES[0]:SIGNAL},{})
        self.assertEqual(end[0][0]['reason'],'end_mark')
        self.assertLess(end[0][0]['net'],0)

    def test_blocked_limit_down_and_third_day_fallback(self):
        quotes = tape()
        down = Bar(9,9,9,9,400000)
        quotes[CODE,DATES[3]] = replace(QUOTE,low=9,bars={**QUOTE.bars,885:down})
        result = replay(DATES,{DATES[0]:SIGNAL},quotes)
        self.assertEqual(result[0][0]['minute'],890)
        self.assertEqual(result[0][0]['reason'],'expiry')

    def test_choice_cannot_switch_to_an_unfiltered_control(self):
        m = dict(n=120,net=500,stress=100,unknown=0,blocked=0,incomplete=0,events=0,
                 daily=3,rate=.58,lower=.49,ex_top3=10,drawdown=80)
        def pack(x):
            return dict(totals=dict(development=x),parts={'2022':x,'2023':x})
        data = dict(earnings=pack(m), strength=pack(dict(m,stress=-1,daily=100,rate=1)),
                    pullback=pack(dict(m,net=1200,daily=20,events=1)),v7=pack(dict(m,daily=50)))
        self.assertEqual(choose(data),('earnings',True))
        frozen = dict(choice='earnings',dev_pass=True,summaries={'base':data,'strict':data})
        test = dict(totals={'validation':m,'latest':m},parts={'2026':m})
        modes = {'base':{'earnings':test},'strict':{'earnings':test}}
        self.assertEqual(gates(frozen,modes),dict(profit=True,historical_mobile=False,delivery='silent'))
        modes['strict']['earnings'] = dict(test,totals={'validation':m,'latest':dict(m,stress=-1)})
        self.assertFalse(gates(frozen,modes)['profit'])


class AsOfReports(TestCase):
    def test_lagged_reports_and_missing_prior_filings(self):
        with duckdb.connect() as db:
            db.execute("""CREATE TABLE filings(stock_code VARCHAR,pub DATE,period DATE,roe DOUBLE,
                       ocf DOUBLE,core DOUBLE,revenue DOUBLE,equity_growth DOUBLE,asset_growth DOUBLE)""")
            db.executemany("INSERT INTO filings VALUES ('000001',?,?,.14,1,?,150,.08,.09)",[
                ('2022-03-10','2021-12-31',76),('2023-03-10','2022-12-31',80),
                ('2024-04-25','2023-03-31',21),('2024-03-11','2023-12-31',108),
                ('2024-04-21','2024-03-31',25),('2024-08-18','2024-06-30',-4)])
            for name,clause in [('reports',''),('annuals','WHERE month(period)=12')]:
                db.execute(TIMELINE.format(table=name,clause=clause))
            db.execute("CREATE TABLE universe(stock_code VARCHAR,date DATE)")
            db.executemany("INSERT INTO universe VALUES ('000001',?)",[
                (d,) for d in ('2024-03-11','2024-03-12','2024-04-22','2024-04-26','2024-08-19')])
            db.execute(FINANCE)
            data = db.execute("SELECT period,prior_core,quality FROM screened ORDER BY date").fetchall()
            self.assertEqual(data[0][0],date(2022,12,31))
            self.assertEqual(data[1],(date(2023,12,31),80,True))
            self.assertEqual(data[2],(date(2024,3,31),None,False))
            self.assertEqual(data[3],(date(2024,3,31),21,True))
            self.assertFalse(data[4][2])
