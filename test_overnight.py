import base64
from datetime import datetime, timedelta
from dataclasses import replace
import json
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import robot
from notify import CN, encrypt, send_once
from strategy import (SLOTS, Bar, Signal, band, metrics, passed, pick,
                      pnl, qualifies, snapshot, target)
from backtest import Session, simulate, trade

D = '2026-12-16'
NEXT = '2026-12-17'
AT = datetime.fromisoformat(D+'T14:35:00+08:00')
CODE = 'sh.600000'
S = Signal(CODE,10,.015,-.004,.8,.02,2e8)
T = Session(9.85,9.88,10,False,10.1,True)
U = Session(10,9.99,9.9,False,10.06,True)


def stats(n,wins):
    return metrics([dict(status='sold',net=(1 if i<wins else -1),stress=.5) for i in range(n)])


def report():
    return dict(rule='pullback-tp50',passed=True,development=stats(150,150),
                validation=stats(150,150),holdout=stats(150,150),
                folds=[stats(25,25) for _ in range(6)])


def fake_pair():
    return 'sample-device', 'k'*32


def candles():
    return [dict(day=D+' '+slot[:2]+':'+slot[2:]+':00',open='10',high='10.20',
                 low='9.90',close='10.08',volume=3_000_000) for slot in SLOTS]


class ExecutionTests(unittest.TestCase):
    def test_no_future_line(self):
        rows = candles()
        expected = robot.prefix(rows,D,AT)
        rows.append(dict(day=D+' 15:00:00',close=900))
        self.assertEqual(robot.prefix(rows,D,AT),expected)
        self.assertIsNotNone(snapshot(CODE,10,expected))
        with self.assertRaises(ValueError):
            robot.prefix(rows,D,AT-timedelta(minutes=6))

    def test_invalid_bars(self):
        for rows in (candles()[1:],candles()+candles()[-1:],candles()[::-1]):
            with self.assertRaises(ValueError):
                robot.prefix(rows,D,AT)
        self.assertFalse(Bar('1000',10,9,8,9,1).valid())
        self.assertFalse(Bar('1000',10,10,8,9,float('nan')).valid())

    def test_pick_not_changed_by_fill(self):
        other = replace(S,symbol='sz.000001',change=.012)
        rows = simulate([D,NEXT],{D:[S,other]}, {(D,CODE):replace(T,close=S.limit)},'pullback-open')
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]['symbol'],CODE)
        self.assertEqual(rows[0]['status'],'unfilled')
        self.assertEqual(metrics(rows)['n'],0)
        self.assertEqual(pick([other,S],'pullback'),S)

    def test_rounding(self):
        self.assertEqual(S.limit,10.05)
        self.assertEqual(target(10,'tp50'),10.05)
        self.assertEqual(target(10.01,'tp50'),10.07)
        self.assertEqual(band(CODE,10),(9,11))
        self.assertEqual(band('sz.300001',10),(8,12))
        self.assertLess(S.shares*S.limit,100000)

    def test_target_must_trade_through(self):
        for h,expected in ((10.06,'target'),(10.05,'close'),(10.04,'close')):
            row = trade(S,D,NEXT,T,replace(U,high1430=h),'tp50')
            self.assertEqual(row['reason'],expected)
        self.assertEqual(trade(S,D,NEXT,T,U,'open')['sell'],U.op)

    def test_exit_failure_is_a_loss(self):
        for u in (None,replace(U,op=9),replace(U,op=8.99)):
            row = trade(S,D,NEXT,T,u,'open')
            m = metrics([row])
            self.assertEqual((m['n'],m['blocked'],m['wins']),(1,1,0))
            self.assertLess(row['net'],0)

    def test_costs_and_stamp_tax(self):
        self.assertAlmostEqual(pnl(100,10,10,D,NEXT),-12.52)
        self.assertLess(pnl(100,10,10,'2021-01-04','2021-01-05'),-12.52)
        self.assertAlmostEqual(pnl(100,10,10,D,NEXT,2),-14.52)


class GateTests(unittest.TestCase):
    def test_rate_alone_cannot_unlock(self):
        self.assertFalse(qualifies(stats(10,10)))
        self.assertFalse(qualifies(stats(100,95)))
        self.assertTrue(passed(report()))
        for k in ('stress','net','blocked'):
            r = report()
            r['folds'][2][k] = 1 if k=='blocked' else -1
            self.assertFalse(passed(r))

    def test_silent_for_unqualified_or_empty(self):
        r = report()
        r['holdout'] = stats(100,90)
        with patch.object(robot,'send_once') as send:
            for data,ranked,missing,ready in ((r,[S],[],True),(report(),[],[],True),
                                               (report(),[S],[CODE],True),(report(),[S],[],False)):
                record = robot.decide(data,ranked,missing,D,ready,True,fake_pair)
                self.assertEqual(record['delivery'],'silent')
            send.assert_not_called()

    def test_positive_path_is_mocked(self):
        with patch.object(robot,'send_once',return_value='accepted') as send:
            record = robot.decide(report(),[S],[],D,True,True,fake_pair)
            self.assertEqual(record['delivery'],'accepted')
            send.assert_called_once()
            self.assertIn('10.05',send.call_args.args[3])

    def test_time_checks(self):
        self.assertTrue(robot.trading_window(AT,{D:True}))
        self.assertFalse(robot.trading_window(AT,{D:False}))
        self.assertFalse(robot.trading_window(AT.replace(minute=55),{}))
        self.assertFalse(robot.trading_window(AT+timedelta(days=3),{}))
        with patch.object(robot,'now',return_value=AT.replace(hour=13)),patch.object(robot,'read',return_value=[]),patch.object(robot,'inspect_market') as fetch:
            self.assertEqual(robot.scan(True)['delivery'],'silent')
            fetch.assert_not_called()

    def test_cross_source(self):
        q = AT,'样本',10,9.8
        self.assertTrue(robot.cross(q,q,AT))
        self.assertFalse(robot.cross((AT,'*ST样本',10,9.8),q,AT))
        for bad in ((AT,'样本',11,9.8),(AT,'样本',10,9.7),(AT-timedelta(seconds=61),'样本',10,9.8)):
            with self.assertRaises(ValueError):
                robot.cross(bad,q,AT)


class NotificationTests(unittest.TestCase):
    def test_encryption_round_trip(self):
        device,key = fake_pair()
        p = encrypt(device,key,'提醒','正文')
        self.assertNotIn('正文',str(p))
        raw = AESGCM(key.encode()).decrypt(p['iv'].encode(),base64.b64decode(p['ciphertext']),None)
        self.assertEqual(json.loads(raw)['group'],'尾盘隔夜')
        self.assertNotEqual(p['iv'],encrypt(device,key,'提醒','正文')['iv'])

    def test_send_once_with_expiry(self):
        post = Mock()
        post.return_value.status_code = 200
        post.return_value.json.return_value = {'code':200}
        with TemporaryDirectory() as tmp:
            def run(t):
                return send_once(tmp,D,'title','body',fake_pair,clock=lambda:t,post=post)
            self.assertEqual(run(AT.replace(minute=59)),'expired')
            self.assertEqual(run(AT),'accepted')
            self.assertEqual(run(AT),'duplicate')
            post.assert_called_once()


if __name__=='__main__':
    unittest.main()
