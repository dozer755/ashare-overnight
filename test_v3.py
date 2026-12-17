"""Offline, synthetic tests for point-in-time and gate invariants."""
from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

from collect_v3 import stocks
from data_v3 import industry_map, volumes
from strategy import Signal
from strategy_v3 import RULES, alternatives, choose, snapshot, volume_ratios
from study_v3 import approved, partition, stats

S = Signal('a', 20, .02, -.003, .8, .04, 1.2e8)


def view(peer=.01, ratio=1.0, signal=S, positive=6):
    signals = [signal, replace(signal, symbol='b', change=peer, last=0)]
    signals += [replace(signal, symbol=str(i), change=.001 if i < positive else -.001,
                        last=.001 if i < positive else -.001) for i in range(8)]
    return snapshot(signals, {'a': ratio}, {'a': 'J66', 'b': 'J66'})


class Features(TestCase):
    def test_peer_excludes_self(self):
        a = view(peer=-.005)
        self.assertEqual(a.candidates[0].industry_move, -.005)
        self.assertEqual(a.candidates[0].peers, 1)
        self.assertIsNone(choose(a, 'pullback-100'))
        self.assertEqual(choose(a, 'pullback-000'), S)
        self.assertEqual(choose(view(), 'pullback-100'), S)
        missing = snapshot(a.universe, {'a': 1}, {'a': 'J66'})
        self.assertIsNone(choose(missing, 'pullback-100'))

    def test_no_market_information_from_future(self):
        days = [str(i) for i in range(23)]
        values = {d: 20 for d in days}
        values['20'] = 40
        values['21'] = 5000
        self.assertEqual(volume_ratios(days, values)['20'], 2)
        values['20'] = 10
        self.assertEqual(volume_ratios(days, values)['20'], .5)
        values['1'] = 0
        self.assertEqual(list(volume_ratios(days, values)), ['22'])

    def test_volume_does_not_mix_other_slots(self):
        days = [str(i) for i in range(21)]
        daily = [dict(date=d, tradestatus='1', isST='0') for d in days]
        bars = [dict(date=d, time='00000000'+t, volume=20 if t=='1430' else 9)
                for d in days for t in ('1400', '1430', '1500')]
        self.assertEqual(volumes(days, daily, bars), {'20': 1})
        daily[5]['isST'] = '1'
        self.assertEqual(volumes(days, daily, bars), {})

    def test_as_of_sector(self):
        item = dict(code='a', industry='J66银行', updateDate='2021-01-01')
        self.assertEqual(industry_map([item], ['a'], '2021-01-04'), {'a':'J66'})
        with self.assertRaises(ValueError):
            industry_map([item], ['a'], '2020-01-01')
        with self.assertRaises(ValueError):
            industry_map([item, item], ['a'], '2021-01-04')

    def test_universe_does_not_overlap(self):
        members = [{'code': f'sz.{i:06d}'} for i in range(300)]
        with patch('collect_v3.read', return_value=members), patch('collect_v3.pool', return_value=[]), \
                patch('collect_v3.external', return_value=[]):
            self.assertEqual(stocks('new'), [r['code'] for r in members[3::10]])
            with patch('collect_v3.pool', return_value=['sz.000003']):
                with self.assertRaises(ValueError):
                    stocks('new')


class Rules(TestCase):
    def test_market_and_volume(self):
        self.assertIsNone(choose(view(positive=2), 'pullback-001'))
        self.assertEqual(choose(view(positive=2), 'pullback-000'), S)
        self.assertIsNone(choose(view(ratio=1.01), 'pullback-010'))
        self.assertEqual(choose(view(ratio=1.0), 'pullback-111'), S)
        higher = replace(S, last=.005)
        self.assertEqual(choose(view(ratio=1.2, signal=higher), 'rise-111'), higher)
        self.assertIsNone(choose(view(ratio=1.19, signal=higher), 'rise-111'))

    def test_too_few_or_invalid_input(self):
        self.assertIsNone(choose(snapshot([S], {'a': 1}, {}), 'pullback-000'))
        self.assertEqual(choose(snapshot([S], {}, {}), 'v2'), S)
        for bad in (float('nan'), 0, -1):
            self.assertIsNone(choose(view(ratio=bad), 'pullback-000'))
        with self.assertRaises(ValueError):
            snapshot([S, S], {}, {})
        with self.assertRaises(ValueError):
            choose(view(), 'pullback-XYZ')

    def test_single_switch_contrasts(self):
        self.assertEqual(len(set(RULES)), 16)
        for r in RULES:
            arms = alternatives(r)
            for key in ('market', 'volume', 'industry'):
                self.assertEqual(sum(a != b for a, b in zip(arms[key], r, strict=True)), 1)

    def test_exposure_and_concentration(self):
        rows = [dict(day=str(i), status='sold', net=v, stress=v-1)
                for i, v in enumerate([100, 70, 60, -10, -10])]
        rows.append(dict(day='6', status='unfilled', net=0, stress=0))
        s = stats(rows, 10)
        self.assertEqual((s['ex_top3'], s['idle'], s['daily'], s['no_fill']), (-20, 5, 21, 1))

    def test_no_cross_period(self):
        days = ['2023-06-29','2023-06-30','2023-07-03','2023-07-04','2026-01-05']
        blocks = partition(days, 'new')['validation']
        self.assertEqual(blocks[0][1], days[:2])
        self.assertEqual(blocks[1][1], days[2:4])
        self.assertEqual(partition(days, 'new')['2026'][0][1], days[4:])

    def test_all_gates_are_required(self):
        good = stats([dict(day=str(i), net=10, stress=5, status='sold') for i in range(140)], 200)
        rule = RULES[0]
        group = {'validation': {rule: dict(good, folds=[good]*6)}, '2026': {rule:good}}
        sets = dict(original=group, new=group, early={'2020': {rule:good}})
        self.assertTrue(approved(good, rule, sets))
        for key, value in [('ex_top3', 0), ('blocked', 1), ('rate', .94), ('lower', .91),
                           ('stress', -1), ('n', 99)]:
            bad = dict(good, **{key: value})
            self.assertFalse(approved(bad, rule, sets))
            self.assertFalse(approved(good, rule, dict(sets, early={'2020': {rule:bad}})))
