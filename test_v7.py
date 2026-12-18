from datetime import date, timedelta
from dataclasses import replace
from unittest import TestCase

from study_v7 import Entry, Opening, choose, replay, stats


DAY = date(2024,1,2)
DATES = tuple(DAY+timedelta(days=i) for i in range(10))
CODE = 'sh.600000'
SIGNAL = Entry(CODE,'main',10,11,-.03,0,10,10.04,9.98,10.03,400000,9.96,10.2)
OPENING = Opening(10.2,9,11,10,4000000,10)


def run(holding, picks=None, quotes=None):
    prices = {(CODE,d):(10.1,10.05) for d in DATES}
    if picks is None:
        picks = {d:SIGNAL for d in DATES}
    if quotes is None:
        quotes = {(CODE,d):OPENING for d in DATES}
    return replay(DATES,picks,prices,quotes,holding)


class ThreeDayExecution(TestCase):
    def test_late_signal_has_no_order_and_capital_does_not_overlap(self):
        one, cash, nav, skips = run(1)
        self.assertEqual([r['day'] for r in one],[str(d) for d in DATES[:7]])
        three, cash, nav, skips = run(3)
        self.assertEqual([r['day'] for r in three],[str(d) for d in DATES[:7:3]])
        self.assertEqual(skips,{'calendar':3,'capital':4})
        self.assertEqual([r['net'] for r in three],[cash[d] for d in DATES[3::3]])
        self.assertAlmostEqual(nav[DATES[-1]],sum(r['net'] for r in three),places=2)

    def test_blocked_exit_occupies_capital_and_remains_blocked_after_sale(self):
        quotes = {(CODE,d):OPENING for d in DATES}
        quotes[CODE,DATES[3]] = replace(OPENING,price=9)
        quotes[CODE,DATES[4]] = replace(OPENING,price=None)
        trades, _, _, _ = run(3, quotes=quotes)
        self.assertEqual(trades[0]['exit_day'],str(DATES[5]))
        self.assertEqual(trades[0]['status'],'blocked')
        self.assertEqual(trades[0]['reason'],'delayed_open')
        self.assertEqual(trades[1]['day'],str(DATES[5]))

    def test_missing_buy_reference_is_uncertain_and_missing_exit_is_marked(self):
        data = run(3,picks={DATES[0]:replace(SIGNAL,bar_open=None)},quotes={})
        row, = data[0]
        self.assertEqual((row['status'],row['reason'],row['blocked']),('unknown','end_mark',True))
        self.assertLess(row['net'],0)
        outcome = stats([data])
        self.assertEqual(outcome['unknown'],1)
        self.assertEqual(outcome['blocked'],1)

    def test_prices_and_liquidity_gates(self):
        self.assertEqual(SIGNAL.order(),('filled',9900,10.05,10,10.04))
        self.assertEqual(replace(SIGNAL,bar_low=10.05,bar_open=10.05,bar_high=10.05,
                                 bar_close=10.05).order()[0],'unfilled')
        self.assertEqual(replace(SIGNAL,bar_volume=1000).order()[0],'unfilled')
        self.assertEqual(replace(SIGNAL,bar_high=10.50).order()[0],'unknown')

    def test_dev_selection_checks_profit_under_stress_before_win_rate(self):
        wins = dict(n=100,unknown=0,blocked=0,net=200,stress=100,ex_top3=20,
                    daily=2,drawdown=100,rate=.4)
        losers = dict(wins,net=900,stress=-20,rate=.95)
        raw = lambda m: dict(totals=dict(development=m),parts=dict(a=m,b=m))
        self.assertEqual(choose({'1':raw(wins),'3':raw(losers)}),('1',True))
        self.assertEqual(choose({'1':raw(losers),'3':raw(dict(losers,stress=-10))}),('3',False))
