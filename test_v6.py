from collections import Counter, defaultdict
from contextlib import ExitStack
from dataclasses import replace
from datetime import date, timedelta
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from audit_v6 import cash, check_trade, recompute, same_orders
from ceiling_v6 import classify
from data_v6 import FIVE_SLOTS, accumulate, by_date, fen, next_session, prefix, replay, schedule
from minute_archive_v6 import SUPPLEMENT
from strategy import SLOTS, pnl
from strategy_v6 import (ARMS, Bar, NextDay, Prior, Snapshot, band, candidate, choose,
                         execute, fill, sale)
from study_v6 import ceiling_sensitivity, compare, contrast, digest, exits, gates, summary


DAY, EXIT = '2024-01-02', '2024-01-03'
CODE = 'sh.600000'
SNAP = Snapshot(DAY, CODE, 1000, 1080, 980, 1040, 1060, 2e8)
PAST = [Prior(2e8, False)]*20
ORDER = candidate(SNAP, PAST)
BAR = Bar(1062, 1075, 1060, 1070, 400_000)
FOLLOW = NextDay(1075, False, 1080, 1090, 1085, 1072)


def raw_bar(slot, day=DAY, price='10.60'):
    return dict(code=CODE, time=day.replace('-', '')+slot+'00000', date=day, open=price,
                close=price, high='10.80', low='9.80', volume='4000000', amount='41000000')


class Signals(TestCase):
    def test_exact_prices_and_rounding(self):
        self.assertEqual(fen('10.3300'), 1033)
        self.assertEqual(band(1005), (905, 1106))
        with self.assertRaises(ValueError):
            fen('10.005')
        self.assertEqual(ORDER.limit, 1070)
        self.assertEqual(ORDER.shares, 9300)
        self.assertEqual(candidate(replace(SNAP, high=1099, at1430=1098), PAST).limit, 1100)

    def test_skip_recent_touches_or_incomplete_history(self):
        self.assertIsNone(candidate(SNAP, PAST[:-1]))
        self.assertIsNone(candidate(SNAP, [None]+PAST[1:]))
        self.assertIsNone(candidate(SNAP, PAST[:-5]+[Prior(2e8, True)]+PAST[-4:]))
        self.assertEqual(candidate(SNAP, PAST[:-6]+[Prior(2e8, True)]+PAST[-5:]), ORDER)
        self.assertIsNone(candidate(replace(SNAP, high=1100), PAST))

    def test_thresholds_and_market_breadth(self):
        for change in (dict(at1430=1049), dict(amount=2e8-1), dict(at1400=1060),
                       dict(high=1081), dict(code='sz.300001'), dict(amount=float('nan'))):
            self.assertIsNone(candidate(replace(SNAP, **change), PAST))
        self.assertIsNone(choose(99, 90, [ORDER]))
        self.assertIsNone(choose(150, 49, [ORDER]))
        self.assertEqual(choose(150, 50, [ORDER]), ORDER)
        other = replace(ORDER, code='sz.000001')
        self.assertEqual(choose(150, 50, [other, ORDER]), ORDER)
        faster = replace(other, at1400=1030)
        self.assertEqual(choose(150, 50, [ORDER, faster]), faster)

    def test_no_future_fields_affect_signal(self):
        start = date.fromisoformat(DAY)
        days = [str(start-timedelta(days=n)) for n in reversed(range(21))]
        raw = [dict(date=d, code=CODE, tradestatus='1', isST='0', amount='200000000',
                    preclose='10.00', high='10.60', close='10.01') for d in days]
        bars = {DAY: {s: raw_bar(s, price='10.40' if s == '1400' else '10.60')
                      for s in SLOTS+('1500',)}}

        def result():
            orders = defaultdict(list)
            accumulate(raw, bars, Counter(), Counter(), orders, DAY)
            return orders[DAY]

        original = result()
        self.assertEqual(len(original), 1)
        raw[-1].update(close='11.00', high='11.00', amount='9000000000')
        bars[DAY]['1500'].update(close='11.00', high='11.00')
        self.assertEqual(result(), original)
        raw[-2].update(high='11.00')
        self.assertEqual(result(), [])
        raw[-2].update(high='10.60')
        raw[-1].update(isST='1')
        self.assertEqual(result(), [])

    def test_time_labels_missing_duplicates_and_end_stamps(self):
        row = raw_bar('1445')
        self.assertEqual(len(FIVE_SLOTS), 48)
        self.assertIs(by_date(CODE, [row], {DAY}, FIVE_SLOTS)[DAY]['1445'], row)
        for rows in ([row, row], [raw_bar('1200')], [dict(row, code='sh.600001')],
                     [dict(row, time='20230102144500000')]):
            with self.assertRaises(ValueError):
                by_date(CODE, rows, {DAY}, FIVE_SLOTS)
        self.assertIsNone(prefix(DAY, CODE, 1000, {k: raw_bar(k) for k in SLOTS[:-1]}))
        bars = {k: raw_bar(k) for k in SLOTS}
        bars['1330']['volume'] = '0'
        self.assertIsNone(prefix(DAY, CODE, 1000, bars))

    def test_no_holiday_or_cross_fold_trade(self):
        parts = {'validation': [('a', ['2024-09-27', '2024-09-30', '2024-10-08']),
                                ('b', ['2024-10-09', '2024-10-10'])]}
        self.assertEqual(exits(parts), {'2024-09-27': '2024-09-30', '2024-10-09': '2024-10-10'})
        self.assertNotEqual(digest(parts), digest(dict(parts, extra=True)))


class Execution(TestCase):
    def test_entry_requires_trade_through_and_accounts_for_adverse_fill(self):
        self.assertEqual(fill(ORDER, BAR, 1075, False), 1062)
        self.assertEqual(fill(ORDER, replace(BAR, op=1073), 1075, False), 1070)
        self.assertEqual(fill(ORDER, replace(BAR, op=1073, low=1070), 1075, False), 0)
        self.assertEqual(fill(ORDER, BAR, 1070, True), 0)
        self.assertEqual(fill(ORDER, BAR, 1069, True), 1069)
        with self.assertRaises(ValueError):
            fill(ORDER, replace(BAR, volume=0), 1075, False)

    def test_primary_cash_and_auction_comparison(self):
        rows = [execute(ORDER, EXIT, BAR, 1075, FOLLOW, a) for a in ARMS]
        early, late, morning = rows
        self.assertEqual(early['net'], pnl(9300, 10.62, 10.80, DAY, EXIT))
        self.assertEqual(early['stress'], pnl(9300, 10.62, 10.80, DAY, EXIT, 2))
        self.assertEqual(early['adverse'], pnl(9300, 10.70, 10.80, DAY, EXIT, 2))
        self.assertEqual(early['overnight'], 465)
        self.assertEqual(early['late'], 1209)
        self.assertEqual(early['net'], morning['net'])
        self.assertEqual(late['status'], 'unfilled')
        m = compare({'validation': [('a', [DAY, EXIT, '2024-01-04'])]}, rows)['validation']
        self.assertEqual(m['primary']['fills']['early_only'], 1)
        self.assertEqual(m['primary']['fills']['early_only_net'], early['net'])
        self.assertEqual(m['primary']['vs_cash']['change'], round(early['net']/2, 2))
        self.assertEqual(m['auction']['n'], 0)
        self.assertIsNone(m['auction']['ceiling'])

    def test_untradeable_exits_remain_losses(self):
        for tomorrow in (None, replace(FOLLOW, op=0), replace(FOLLOW, op=band(FOLLOW.ref)[0])):
            r = execute(ORDER, EXIT, BAR, 1075, tomorrow, 'primary')
            self.assertEqual(r['status'], 'blocked')
            self.assertLess(r['stress'], r['net'])
            self.assertLess(r['net'], 0)
            self.assertFalse(r['cannot_win'])
            self.assertEqual(summary([r], 2)['blocked'], 1)

    def test_reference_change_and_high_are_post_trade_only(self):
        loser = replace(FOLLOW, op=1050, high=1064)
        base = execute(ORDER, EXIT, BAR, 1075, loser, 'primary')
        self.assertTrue(base['cannot_win'])
        for changed in (replace(loser, ref=1074), replace(loser, high=1080)):
            r = execute(ORDER, EXIT, BAR, 1075, changed, 'primary')
            self.assertFalse(r['cannot_win'])
            self.assertEqual(base['buy'], r['buy'])
            self.assertEqual(base['net'], r['net'])
        self.assertTrue(execute(ORDER, EXIT, replace(BAR, volume=100), 1075, FOLLOW, 'primary')['large'])

    def test_morning_target_and_delayed_reference(self):
        self.assertEqual(sale(1062, FOLLOW, True), (1080, 'open_above_target'))
        self.assertEqual(sale(1062, replace(FOLLOW, op=1068, high1000=1069), True),
                         (1068, 'crossed_before_1000'))
        self.assertEqual(sale(1062, replace(FOLLOW, op=1068, high1000=1068), True),
                         (1072, 'after_1030'))
        row = dict(tradestatus='1', preclose='10.75', isST='0', open='10.50', high='11.00')
        following = next_session(row, {'1100': raw_bar('1100', EXIT, '10.51')})
        self.assertEqual(following.after1030, 1051)
        self.assertEqual(sale(1062, following, False), (1050, 'open'))

    def test_pairing_refuses_different_shares_and_cash_mismatch(self):
        a = execute(ORDER, EXIT, BAR, 1065, FOLLOW, 'primary')
        b = execute(ORDER, EXIT, BAR, 1065, FOLLOW, 'auction')
        self.assertEqual(contrast([a], [b])['both_delta'], round(a['net']-b['net'], 2))
        with self.assertRaises(ValueError):
            contrast([a], [dict(b, shares=100)])
        with self.assertRaises(ValueError):
            summary([dict(a, costs=0)], 1)

    def test_missing_entry_has_no_assumed_win_loss_or_fill(self):
        unknown = execute(ORDER, EXIT, None, 1065, FOLLOW, 'primary')
        auction = execute(ORDER, EXIT, None, 1065, FOLLOW, 'auction')
        self.assertEqual(unknown['status'], 'unknown')
        self.assertEqual(auction['status'], 'sold')
        found = summary([unknown], 2)
        self.assertEqual((found['signals'], found['unknown'], found['n']), (1, 1, 0))
        self.assertEqual(contrast([unknown], [auction])['auction_only'], 0)

    def test_optimistic_ceiling_preserves_certain_losses_on_clean_dates(self):
        rows = [dict(day='a', cannot_win=True, status='sold'),
                dict(day='b', cannot_win=True, status='sold'),
                dict(day='c', cannot_win=False, status='unknown'),
                dict(day='d', cannot_win=False, status='unfilled')]
        found = ceiling_sensitivity(rows, ['b', 'd'], 3)
        self.assertEqual((found['favorable_n'], found['clean_impossible']), (7, 1))
        self.assertAlmostEqual(found['ceiling'], 6/7)

    def test_old_ledgers_get_benefit_of_doubt(self):
        row = dict(status='sold', shares=1000, day=DAY, exit_day=EXIT, buy='10', sell='9')
        daily = dict(tradestatus='1', preclose='10', high='10.01')
        self.assertEqual(classify(row, daily), 'cannot_win')
        self.assertEqual(classify(row, dict(daily, high='10.50')), 'possible')
        self.assertEqual(classify(row, dict(daily, preclose='9.5')), 'ambiguous')
        self.assertEqual(classify(dict(row, status='blocked'), daily), 'ambiguous')


class IndependentAudit(TestCase):
    def test_audit_tolerance_applies_only_to_float_roundoff(self):
        order = dict(code=CODE, shares=9300, turnover_ratio=2.4952498034631834)
        self.assertTrue(same_orders([dict(order, turnover_ratio=2.4952498034631843)], [order]))
        self.assertFalse(same_orders([dict(order, turnover_ratio=2.4952)], [order]))
        self.assertFalse(same_orders([dict(order, shares=9200)], [order]))

    @skipUnless(find_spec('duckdb'), 'optional archive converter dependency')
    def test_minute_fallback_preserves_valid_ohlc_and_converts_lots(self):
        import duckdb

        with TemporaryDirectory() as folder, duckdb.connect() as db:
            path = Path(folder)/'alternate.parquet'
            db.execute("""CREATE TABLE _v6_sessions AS
                          SELECT 'sh.600000' AS code, DATE '2021-01-04' AS date""")
            db.execute("""CREATE TABLE example AS
                          SELECT DATE '2021-01-04' AS trade_date, 'SH.600000' AS symbol,
                          minute, 10.00 AS open, 10.10 AS high, 9.90 AS low, 10.01 AS close,
                          10 AS volume_source, 10000 AS amount_source, 'ohlc' AS bar_type,
                          'archive' AS source, 'Asia/Shanghai' AS trade_time_timezone
                          FROM (VALUES ('1441'), ('1445'), ('145')) AS values_list(minute)""")
            db.table('example').write_parquet(str(path))
            db.execute(SUPPLEMENT, [str(path)])
            result = db.execute('SELECT "time",volume,amount FROM _v6_alternate').fetchall()
            self.assertEqual([(str(t), v, a) for t, v, a in result], [('14:45:00', 2000, 20000)])

    def test_decimal_fee_reconstruction_and_wrong_fill(self):
        for d, e in [('2021-01-04', '2021-01-05'), ('2022-04-28', '2022-04-29'),
                     ('2023-08-25', '2023-08-28'), (DAY, EXIT)]:
            for q in (100, 9300):
                for n in (1, 2):
                    self.assertAlmostEqual(float(cash(q, 1062, 1080, d, e, n)),
                                           pnl(q, 10.62, 10.80, d, e, n), delta=.00501)
        row = execute(ORDER, EXIT, BAR, 1075, FOLLOW, 'primary')
        order = dict(shares=9300, code=CODE, day=DAY, limit=1070)
        bar = dict(open='10.62', high='10.75', low='10.60')
        tomorrow = dict(open='10.80', high='10.90', preclose='10.75', tradestatus='1', isST='0')
        check_trade(row, order, bar, 1075, tomorrow)
        for bad in (dict(buy=1061), dict(stress=5000), dict(sell=1090), dict(shares=9200)):
            with self.assertRaises(ValueError):
                check_trade(dict(row, **bad), order, bar, 1075, tomorrow)

    def test_two_implementations_select_same_stock_and_preserve_loss(self):
        # 100 synthetic stocks, identical prices and ties, a 20-day warmup and one sale day.
        cal = [str(date.fromisoformat(DAY)-timedelta(days=i)) for i in reversed(range(21))]+[EXIT]
        codes = ['sh.'+str(600000+i) for i in range(100)]

        def read_panel(key):
            if '/entry/' in key:
                return [raw_bar(slot) for slot in FIVE_SLOTS]
            code, freq = key
            if freq == 'd':
                return [dict(code=code, date=d, preclose='10.60' if d == EXIT else '10.00',
                             tradestatus='1', isST='0', amount='200000000', open='10.50',
                             high='10.80', low='9.80', close='10.60') for d in cal]
            return [dict(raw_bar(slot, d, '10.40' if slot == '1400' else '10.60'), code=code)
                    for d in cal for slot in SLOTS+('1500',)]

        with ExitStack() as ctx:
            for module in ('audit_v6', 'data_v6'):
                ctx.enter_context(patch(module+'.days', return_value=cal))
                ctx.enter_context(patch(module+'.symbols', return_value=codes))
                ctx.enter_context(patch(module+'.read', side_effect=read_panel))
                ctx.enter_context(patch(module+'.path', side_effect=lambda g, c, f: (c, f)))
            ctx.enter_context(patch('data_v6.sha', return_value='synthetic'))
            plan = schedule('hs300', {DAY: EXIT}, DAY)
            self.assertEqual(plan['orders'], recompute('hs300', {DAY}))
            self.assertEqual([r['code'] for r in plan['orders']], [CODE])
            rows, _, audit = replay('hs300', plan['orders'], {DAY: EXIT})
            self.assertEqual(audit['days_checked'], 1)
            self.assertEqual(audit['snapshot_disagreement'], 0)
            self.assertEqual(len(rows), 3)
            self.assertEqual({r['status'] for r in rows}, {'sold'})
            self.assertLess(next(r['net'] for r in rows if r['arm'] == 'primary'), 0)


class Gates(TestCase):
    @staticmethod
    def windows():
        m = dict(n=110, net=1000, stress=100, rate=1, lower=.96, blocked=0, ex_top3=10)

        def period(labels):
            return dict(m, folds=[dict(m, period=label) for label in labels])

        result = {('hs300', 'development'): period(['2021', '2022'])}
        for group in ('hs300', 'zz500'):
            result[group, 'validation'] = period([f'{y}H{h}' for y in (2023, 2024, 2025) for h in (1, 2)])
            result[group, 'latest'] = period(['2026'])
        return result

    def test_fail_closed_and_profit_first(self):
        self.assertEqual(gates(self.windows(), True), (True, True))
        self.assertEqual(gates(self.windows(), False), (False, False))
        for item in (dict(net=0), dict(stress=0), dict(n=99), dict(blocked=1),
                     dict(ex_top3=0), dict(stress=float('nan'))):
            tables = self.windows()
            tables['zz500', 'latest'].update(item)
            self.assertEqual(gates(tables, True), (False, False))
        tables = self.windows()
        tables['zz500', 'latest']['lower'] = .94999
        self.assertEqual(gates(tables, True), (True, False))
        del tables['hs300', 'latest']
        self.assertEqual(gates(tables, True), (False, False))

    def test_folds_must_be_complete_and_profitable(self):
        for k, value in (('stress', -1), ('period', '2023H2'), ('n', 9)):
            tables = self.windows()
            tables['hs300', 'validation']['folds'][0][k] = value
            self.assertEqual(gates(tables, True), (False, False))
        tables = self.windows()
        tables['zz500', 'validation']['folds'][0]['rate'] = .94
        self.assertEqual(gates(tables, True), (True, False))
