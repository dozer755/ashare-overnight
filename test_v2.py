"""Synthetic fixtures only. No live data or phone access."""
from dataclasses import replace
from datetime import date, timedelta
from unittest import TestCase
from unittest.mock import patch

from audit_v2 import correct_auction, sensitivity
from backtest import Session
from collect_v2 import external
from data_v2 import Panel, add_stock
from strategy import Signal, SLOTS
from strategy_v2 import (BASE, EARLY, RULES, Morning, Point, Prior, exit_price,
                         pick, prior, simulate, simulate_one)
from study_v2 import paired, passes_periods, summarize, windows

D, E = '2025-01-06', '2025-01-07'
S = Signal('sh.600000', 10, .015, -.004, .8, .02, 2e8)
T = Session(9.85, 9.88, 10, False, 10.1, True)
U = Session(10, 9.99, 9.9, False, 10.06, True)
M = Morning(10.06, 9.97)
H = Prior(.1, .02, .002, .001, 2e8)


class Timing(TestCase):
    def test_open_gap_and_touch(self):
        self.assertEqual(exit_price(10, replace(U, op=10.25), M, 'tp50'), (10.25, 'auction'))
        self.assertEqual(exit_price(10, U, M, 'tp50'), (10.05, 'morning_target'))
        touch = replace(M, first_high=10.05)
        self.assertEqual(exit_price(10, U, touch, 'tp50'), (9.97, 'scheduled'))
        self.assertEqual(exit_price(10, U, M, 'time'), (9.97, 'scheduled'))

    def test_ignore_late_spike(self):
        for peak in (10.07, 10.8):
            u = replace(U, high1430=peak, close=peak)
            self.assertEqual(exit_price(10, u, M, 'tp100'), (9.97, 'scheduled'))

    def test_missing_or_locked_sell(self):
        for session, m in ((None, M), (U, Morning(0, 9.9)), (U, Morning(10, 0)),
                           (U, Morning(10, 9))):
            row = simulate_one(S, D, E, T, session, m, 'tp50')
            self.assertEqual(row['status'], 'blocked')
            self.assertLess(row['net'], 0)
        sold = simulate_one(S, D, E, T, replace(U, op=9), Morning(9.2, 9.2), 'tp50')
        self.assertEqual(sold['status'], 'sold')

    def test_matched_entries(self):
        data = Panel([D, E])
        data.points[D] = [Point(S, H)]
        data.sessions[E, S.symbol] = U
        data.mornings[E, S.symbol] = M
        for close in (10, S.limit):
            data.sessions[D, S.symbol] = replace(T, close=close)
            first, second = [simulate(data.days, data, rule)[0] for rule in (BASE, EARLY)]
            for k in ('day', 'symbol', 'limit', 'buy', 'shares'):
                self.assertEqual(first[k], second[k])
            if close == S.limit:
                self.assertEqual(second['status'], 'unfilled')

    def test_features_ignore_close_and_final_bar(self):
        dates = [(date(2025, 1, 1)+timedelta(days=j)).isoformat() for j in range(21)]
        def build(final):
            panel, daily, minutes = Panel(dates), [], []
            for d in dates:
                last = final if d == dates[-1] else 10
                daily.append(dict(date=d, code=S.symbol, preclose='10', open='10', high='11',
                                  low='9', close=str(last), tradestatus='1', isST='0', amount='200000000'))
                for slot in SLOTS + ('1500',):
                    price = str(last) if slot == '1500' else '10.10'
                    minutes.append(dict(date=d, code=S.symbol, time=d.replace('-', '')+slot+'00000',
                                        open='10', high='11', low='9', close=price, volume='3000000'))
            add_stock(panel, S.symbol, daily, minutes)
            return panel
        a, b = build(9.8), build(10.8)
        self.assertEqual(a.points, b.points)
        self.assertIsNone(a.points[dates[-2]][0].history)
        self.assertEqual(a.points[dates[-1]][0].history.momentum, 0)
        self.assertNotEqual(a.sessions, b.sessions)


class Selection(TestCase):
    def test_universe(self):
        members = [{'code': f'sz.{i:06d}'} for i in range(300)]
        with patch('collect_v2.read', return_value=members), patch('collect.read', return_value=members):
            self.assertEqual(external(), [a['code'] for a in members[2::10]])
        self.assertEqual(len(set(RULES)), 24)

    def test_history_rejects_gaps(self):
        h = [(.001, .002, 1e8)]*20
        self.assertIsNone(prior(h[:-1]))
        self.assertIsNone(prior(h[:-1]+[None]))
        self.assertAlmostEqual(prior(h).momentum, 1.001**20-1)

    def test_breadth(self):
        positive = [Point(replace(S, symbol=str(j)), H) for j in range(10)]
        negative = [Point(replace(p.signal, change=-.02), H) for p in positive]
        self.assertIsNone(pick(positive[:9], 'trend', 'broad'))
        self.assertIsNotNone(pick(positive[:5]+negative[5:], 'trend', 'broad'))
        self.assertIsNone(pick(positive[:4]+negative[4:], 'gap', 'broad'))
        self.assertIsNotNone(pick(positive[:4]+negative[4:], 'gap', 'all'))
        self.assertIsNone(pick([Point(S, None)], 'gap', 'all'))

    def test_window_purge_and_block_resampling(self):
        days = ['2023-06-29', '2023-06-30', '2023-07-03', '2023-07-04']
        blocks = [x[1] for x in windows(days)[0][:2]]
        rows = [dict(day=b[0], net=10) for b in blocks]
        self.assertEqual(paired(blocks, [], rows), dict(days=2, change=10, lo=10, hi=10))
        with self.assertRaises(ValueError):
            paired(blocks, [], [dict(day='2023-06-30', net=1)])

    def test_rejection(self):
        rows = [dict(day=str(i), net=1, stress=.5, status='sold') for i in range(150)]
        good = summarize(rows, 160)
        self.assertTrue(passes_periods([good]*6, good, good))
        for key, value in (('n', 99), ('lower', .94), ('rate', .94), ('stress', -1), ('blocked', 1)):
            self.assertFalse(passes_periods([good]*6, good, dict(good, **{key: value})))
        self.assertFalse(passes_periods([good]*5+[dict(good, n=9)], good, good))
        self.assertEqual(summarize([], 10)['daily'], 0)


class Sensitivity(TestCase):
    def test_price_change_retains_the_same_fill(self):
        row = dict(day=D, exit_day=E, buy=10, sell=10.05, reason='target',
                   status='sold', shares=1000)
        self.assertIs(correct_auction(row, 10.05), row)
        high = correct_auction(row, 10.25)
        self.assertEqual(high['sell'], 10.25)
        self.assertEqual(high['reason'], 'auction')
        self.assertAlmostEqual(high['net'] - high['stress'], 20)
        self.assertEqual(row['sell'], 10.05)
        blocked = dict(row, status='blocked')
        self.assertIs(correct_auction(blocked, 10.25), blocked)

    def test_concentration_keeps_losses(self):
        rows = [dict(status='sold', net=x) for x in (-5, 1, 4, 6, 8)]
        rows += [dict(status='unfilled', net=0)]
        self.assertEqual(sensitivity(rows), dict(top3=18, ex_top3=-4, median=4))
