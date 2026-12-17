from collections import deque
from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

from model_v5 import N_FEATURES, fit, past, predict
from strategy import Signal
from study_v5 import acceptance, choose, fit_inputs, rankings, sessions


class ForecastTests(TestCase):
    def test_both_models_learn_same_sign(self):
        rows = [(x,)+(0,)*(N_FEATURES-1) for x in (-2,-1,1,2)]
        for kind in ('linear','quadratic'):
            model = fit(rows,[-20,-10,10,20],[1]*4,kind)
            estimates = predict(model,rows)
            self.assertLess(estimates[0],0)
            self.assertGreater(estimates[-1],0)
            self.assertAlmostEqual(estimates[0],-estimates[-1],places=9)

    def test_history_requires_previous_normal_sessions(self):
        days = deque([(0.01,0.002,1e8)]*20,maxlen=20)
        prior = past(days)
        self.assertAlmostEqual(prior.returns5,1.01**5-1)
        days.append(None)
        self.assertIsNone(past(days))

    def test_holiday_omits_trade(self):
        self.assertEqual(sessions(['2024-09-30','2024-10-08','2024-10-09']),
                         [('2024-10-08','2024-10-09')])

    def test_training_retains_unfilled_and_normalizes_each_day(self):
        from model_v5 import Point
        signal = Signal('sh.600000', 20, 0.01, 0.01, 0.7, 0.02, 3e8)
        p = Point(signal,(0,)*N_FEATURES)
        q = Point(replace(signal,symbol='sh.600001'), (1,)*N_FEATURES)
        a,b,c = '2021-01-04','2021-01-05','2021-01-06'
        data = None,{a:(p,q),b:(q,),c:(p,)},{},{}
        def execution(panel, quotes, day, tomorrow, sig, sell):
            return {'stress': 0 if sig==signal else -200}
        with patch('study_v5.execute', side_effect=execution):
            rows, weights, targets = fit_inputs(data,[a,b,c])
        self.assertEqual(len(rows),3)
        self.assertEqual(weights,[.5,.5,1])
        self.assertEqual(targets['open'],[0,-20,-20])

    def test_rank_includes_at_most_one_stock_per_date(self):
        from model_v5 import Point
        signal = Signal('sh.600000',20,.01,.01,.7,.02,3e8)
        day = '2022-01-04'
        points = {day:[Point(signal,(0,)*N_FEATURES),
                       Point(replace(signal,symbol='sh.600001'),(0,)*N_FEATURES)]}
        with patch('study_v5.predict',return_value=[10,10]):
            found = rankings(points,[day],{})
        self.assertEqual(found[day][1],'sh.600001')

    def test_profit_first_and_all_windows_required(self):
        good = dict(n=140,days=240,net=2500,stress=2000,drawdown=100,blocked=0,rate=.65,
                    lower=.60,ex_top3=500)
        sparse = dict(good,n=3,net=4000,rate=1)
        selected = dict(good,folds=[good]*6)
        standard = dict(periods=dict(validation=dict(selected=selected),
                                    last=dict(selected=dict(good,folds=[good]))))
        early = dict(periods=dict(early2020=dict(selected=dict(good,folds=[good]))))
        opts = {'stable':good,'sparse':sparse}
        self.assertEqual(choose(opts),('stable','development_pass'))
        self.assertEqual(choose({'sparse':sparse}),('sparse','diagnostic_only'))
        self.assertEqual(choose({'cash':dict(good,n=0,net=0,stress=0)}),(None,'no_trades'))
        model = dict(rule='stable',mode='development_pass',candidates=opts)
        self.assertEqual(acceptance(model,{'original':standard}),(False,False))
        self.assertEqual(acceptance(model,dict(original=standard,new=standard,early=early)),(True,False))
