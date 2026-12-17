from unittest import TestCase

from profit_review import profit_failure, rank_profitable


class ProfitReviewTest(TestCase):
    def test_high_win_rate_does_not_save_losing_candidate(self):
        losers = {
            'high_win_loss': dict(n=200, net=-1, stress=-50, rate=.99),
            'cost_sensitive': dict(n=200, net=100, stress=0, rate=.95),
        }
        self.assertEqual(rank_profitable(losers), [])
        self.assertEqual(profit_failure(losers['high_win_loss']), 'nonpositive_net')
        self.assertEqual(profit_failure(losers['cost_sensitive']), 'nonpositive_stress')

    def test_net_profit_ranks_before_win_rate(self):
        more_profit = dict(n=150, days=240, net=3050, stress=2400, drawdown=600, rate=.6)
        fewer_losses = dict(more_profit, net=3000, stress=2450, drawdown=150, rate=.98)
        ranked = rank_profitable({'fewer_losses': fewer_losses, 'more_profit': more_profit})
        self.assertEqual([name for name, _ in ranked], ['more_profit', 'fewer_losses'])

    def test_no_trades_or_nonfinite_profit_fails(self):
        self.assertEqual(profit_failure(dict(n=0, net=1, stress=1)), 'missing_or_invalid')
        self.assertEqual(profit_failure(dict(n=10, net=1, stress=float('inf'))), 'missing_or_invalid')

    def test_compare_same_period_only(self):
        one = dict(n=150, days=240, net=3050, stress=2400, drawdown=600, rate=.6)
        with self.assertRaises(ValueError):
            rank_profitable({'one': one, 'two': dict(one, days=300)})
