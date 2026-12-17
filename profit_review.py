"""Profit-first screening and an audit of the published research candidates."""
import json
from math import isfinite

from audit_v3 import checked
from backtest import OUT, fingerprint, sha
from collect import read
from study_v2 import read_frozen


def profit_failure(summary):
    """Return the first reason a period fails the profit screen."""
    if summary['n'] <= 0 or not all(isfinite(summary[k]) for k in ('net', 'stress')):
        return 'missing_or_invalid'
    if summary['net'] <= 0:
        return 'nonpositive_net'
    if summary['stress'] <= 0:
        return 'nonpositive_stress'
    return None


def rank_profitable(candidates):
    """Rank eligible candidates on the same evaluation window, including idle days."""
    eligible = [(name, m) for name, m in candidates.items() if profit_failure(m) is None]
    if not eligible:
        return []
    days = {m['days'] for _, m in eligible}
    if len(days) != 1 or min(days) <= 0:
        raise ValueError('use the same evaluation window for every candidate')
    return sorted(eligible, key=lambda item: (
        -item[1]['net'], -item[1]['stress'], item[1]['drawdown'], -item[1]['rate'], item[0]))


def first_version():
    freeze = json.loads((OUT/'frozen.json').read_text(encoding='utf8'))
    report = json.loads((OUT/'report.json').read_text(encoding='utf8'))
    if (freeze['source'] != fingerprint() or freeze['manifest'] != sha(OUT/'quality.json')
            or report['frozen'] != sha(OUT/'frozen.json')):
        raise ValueError('v1 audit hashes differ')
    days = sum(r['is_trading_day'] == '1' and '2021' <= r['calendar_date'] < '2023'
               for r in read('calendar.csv.gz')) - 1
    return {name: dict(m, days=days) for name, m in freeze['candidates'].items()}


def review():
    second, _ = read_frozen()
    third, _, _ = checked()
    versions = {'v1': first_version(), 'v2': second['candidates'], 'v3': third['candidates']}
    results = {}
    for version, candidates in versions.items():
        ranked = rank_profitable(candidates)
        results[version] = dict(
            total=len(candidates),
            nonpositive_net=[name for name, m in candidates.items() if profit_failure(m) == 'nonpositive_net'],
            nonpositive_stress={name: {'net': m['net'], 'stress': m['stress']}
                                for name, m in candidates.items() if profit_failure(m) == 'nonpositive_stress'},
            invalid=[name for name, m in candidates.items() if profit_failure(m) == 'missing_or_invalid'],
            profitable=[name for name, _ in ranked])
    return results


if __name__ == '__main__':
    print(json.dumps(review(), indent=2, allow_nan=False))
