from dataclasses import replace
from datetime import date, timedelta
from unittest import TestCase

from backtest import Session
from data_v4 import annotate
from strategy import Signal
from strategy_v4 import Point, Quote, experiments, limits, opening_trade, scores, simulate
from study_v4 import choose, verdict

D, E = '2024-01-04', '2024-01-05'
S = Signal('sh.600000',20,.025,.008,.8,.045,3e8)
T = Session(20,20,20.20,False,21,True)
U = Session(20.20,20.40,20.50,False,21,True)
Q = Quote(20.48,20.55)


class Execution(TestCase):
    def test_wider_limit_only_changes_fill(self):
        tight = opening_trade(S,D,E,T,U,Q,'50','open')
        wide = opening_trade(S,D,E,T,U,Q,'150','open')
        self.assertEqual((tight['status'], wide['status']), ('unfilled','sold'))
        self.assertEqual((tight['symbol'],tight['shares']),(wide['symbol'],wide['shares']))
        self.assertEqual(wide['sell'], U.op)
        self.assertEqual(opening_trade(S,D,E,replace(T,close=20.30),U,Q,'150','open')['status'],'unfilled')

    def test_three_distinct_exit_prices(self):
        actual = [opening_trade(S,D,E,T,U,Q,'150',mode)['sell'] for mode in ('open','1000','1030')]
        self.assertEqual(actual,[U.op,Q.open1000,Q.open1030])
        self.assertEqual(opening_trade(S,D,E,T,replace(U,close=19),Q,'150','1000')['sell'], Q.open1000)

    def test_unconfirmed_trade_counted_as_loss(self):
        for current,follow,prices in ((replace(T,terminal=False),U,Q), (T,None,Q),
                                      (T,U,Quote(0,20.5)), (T,U,Quote(18.18,20.5))):
            outcome = opening_trade(S,D,E,current,follow,prices,'150','1000')
            self.assertEqual(outcome['status'],'blocked')
            self.assertLess(outcome['net'],0)

    def test_chinext_limit_reform(self):
        self.assertEqual(limits('sz.300123', 10, False, '2020-08-21'), (9,11))
        self.assertEqual(limits('sz.300123', 10, False, '2020-08-24'), (8,12))

    def test_calendar_blocks_long_break_before_looking_at_fill(self):
        self.assertEqual(simulate(['2024-02-08','2024-02-19'],None,{}, {}, 'gap-50-open'),[])


class Selection(TestCase):
    def test_history_excludes_today_and_resets_on_suspension(self):
        days = [(date(2024,1,1)+timedelta(days=i)).isoformat() for i in range(62)]
        raw = [dict(date=d,code=S.symbol,open='21',close='20',preclose='20',amount='1e8',
                    tradestatus='1',isST='0') for d in days]
        raw[-2]['open'] = '30'
        first, _ = annotate(days,raw,[])
        self.assertIsNone(first[days[59]])
        self.assertAlmostEqual(first[days[60]], .05)
        self.assertGreater(first[days[61]],first[days[60]])
        raw[1]['tradestatus']='0'
        revised, _ = annotate(days,raw,[])
        self.assertIsNone(revised[days[60]])

    def test_universe_strength_and_gap_cost(self):
        others = [Point(replace(S,symbol=str(i),change=.01,last=.001),None) for i in range(9)]
        self.assertEqual(scores([Point(S,.004)]+others)['strength'],S)
        self.assertEqual(scores([Point(S,.004)]+others)['gap'],S)
        self.assertIsNone(scores([Point(S,.003)]+others)['gap'])
        self.assertIsNone(scores([Point(S,.004)])['strength'])
        self.assertEqual(len(experiments('gap-50-1000')),5)

    def test_profit_gate_has_precedence_and_no_fallback_admission(self):
        basic = dict(n=150, days=240, net=3000, stress=2500, blocked=0, rate=.6, drawdown=100,
                     years=[dict(n=75, stress=1000)]*2, ex_top3=2000)
        higher_win = dict(basic, net=600, stress=-50, rate=.98)
        self.assertEqual(choose({'earns':basic, 'high_win':higher_win}), ('earns','development_pass'))
        rule, mode = choose({'high_win':higher_win})
        self.assertEqual((rule,mode), ('high_win','diagnostic_only'))
        standard = {'periods': {'validation': {'selected':dict(basic,folds=[basic]*6)},
                                'last': {'selected':dict(basic,folds=[basic])}}}
        early = {'periods': {'early2020': {'selected':dict(basic,folds=[basic])}}}
        sample = dict(original=standard,new=standard,early=early)
        self.assertEqual(verdict(dict(rule='earns',mode='development_pass',candidates={'earns':basic}),
                                 {'new':standard}),(False,False))
        self.assertEqual(verdict(dict(rule='earns',mode='development_pass',candidates={'earns':basic}),
                                 sample),(True,False))
        self.assertEqual(verdict(dict(rule=rule,mode=mode,candidates={rule:higher_win}),
                                 sample),(False,False))
