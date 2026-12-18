"""Independently verify v7 ledger chronology, costs, statistics and research hashes."""
import argparse
from collections import defaultdict
import csv
from datetime import date
from decimal import Decimal
import gzip
import hashlib
import json
from math import isclose, sqrt
from pathlib import Path


ROOT = Path(__file__).resolve().parent
RESULTS = ROOT/'results'/'v7'
DATABASE = ROOT/'data'/'v7'/'panel.duckdb'
DEV = ('2022', '2023')
REVIEW = ('2024H1', '2024H2', '2025H1', '2025H2')
LATEST = ('2026',)
HOLDS = ('1', '2', '3')
SOURCES = ('PROTOCOL_V7.md', 'panel_v7.py', 'study_v7.py', 'strategy.py',
           'collect_v6.py', 'daily_archive_v6.py', 'archive_v6.py')
D = Decimal
CENT = D('.01')
ROUNDING_TOLERANCE = D('.00500001')


def require(ok, subject):
    if not ok:
        raise ValueError(str(subject))


def sha(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def read_json(path):
    return json.loads(path.read_text(encoding='utf8'))


def calendar():
    with gzip.open(ROOT/'data'/'calendar.csv.gz', 'rt', encoding='utf-8-sig', newline='') as f:
        trading = [date.fromisoformat(r['calendar_date']) for r in csv.DictReader(f)
                   if r['is_trading_day'] == '1' and '2022-01-01' <= r['calendar_date'] <= '2026-12-10']
    require(trading == sorted(set(trading)) and trading[-1].isoformat() == '2026-12-10',
            'inconsistent trading calendar')
    groups = {name: [day for day in trading if str(day.year) == name[:4]
                     and (len(name) == 4 or (day.month <= 6) == name.endswith('1'))]
              for name in DEV+REVIEW+LATEST}
    require(sum(map(len, groups.values())) == len(trading) and all(groups.values()),
            'incomplete period labels')
    return groups


def amount(value):
    number = D(value)
    require(number.is_finite() and number == number.quantize(CENT), f'invalid cent amount {value}')
    return number


def flag(text):
    require(text in ('False', 'True'), f'invalid boolean: {text}')
    return text == 'True'


def cash(shares, buy, sell, entry, exit_, ticks):
    """Calculate independently of the simulator and keep full precision through fees."""
    cost, proceeds = shares*buy, shares*sell
    stamp_duty = D('.001') if exit_ < date(2023, 8, 28) else D('.0005')
    buy_transfer = D('.00002') if entry < date(2022, 4, 29) else D('.00001')
    sell_transfer = D('.00002') if exit_ < date(2022, 4, 29) else D('.00001')
    commission = max(D(5), cost/4000) + max(D(5), proceeds/4000)
    return proceeds-cost-commission-cost*buy_transfer-proceeds*(stamp_duty+sell_transfer)-2*ticks*CENT*shares


def parsed(row):
    result = dict(row)
    for key in ('buy', 'sell', 'limit', 'net', 'stress', 'adverse'):
        result[key] = amount(row[key])
    for key in ('day', 'planned_exit', 'exit_day'):
        result[key] = date.fromisoformat(row[key]) if row[key] else None
    result['shares'] = int(row['shares'])
    for key in ('event', 'blocked'):
        result[key] = flag(row[key])
    return result


def audit_block(rows, days, hold, shared_orders):
    indexes = {day: i for i, day in enumerate(days)}
    free_day = days[0]
    last_day = None
    for r in rows:
        day, planned, exit_ = (r[k] for k in ('day', 'planned_exit', 'exit_day'))
        limit, buy, sell = (r[k] for k in ('limit', 'buy', 'sell'))
        shares, code, status, reason = (r[k] for k in ('shares', 'code', 'status', 'reason'))
        subject = (r['period'], hold, day, code)
        require(day in indexes and (last_day is None or last_day < day) and day >= free_day,
                (subject, 'duplicate, unordered or overlapping position'))
        i = indexes[day]
        require(i+3 < len(days) and days[i+int(hold)] == planned and
                all((days[k+1]-days[k]).days < 5 for k in range(i, i+3)),
                (subject, 'incorrect holding date or holiday exclusion'))
        require(len(code) == 9 and code.startswith(('sh.60', 'sh.68', 'sz.00', 'sz.30'))
                and code[3:].isdigit() and limit > 0 and shares >= 0 and shares%100 == 0,
                (subject, 'invalid order fields'))
        require(shares == 100*(D(99900)//(100*limit)), (subject, 'incorrect order quantity'))
        signature = (code, shares, limit, buy)
        require(shared_orders.setdefault(day, signature) == signature,
                (subject, 'different orders under different holding lengths'))
        last_day = day
        if status == 'unfilled':
            require(exit_ is None and reason == 'limit_or_volume' and not r['blocked'] and not r['event']
                    and not any(r[k] for k in ('buy','sell','net','stress','adverse')),
                    (subject, 'unfilled trade was charged or completed'))
            continue
        require(status in ('sold', 'blocked', 'unknown') and 0 < buy <= limit and sell > 0
                and shares >= (200 if code.startswith('sh.68') else 100),
                (subject, 'invalid position'))
        require(exit_ in indexes and exit_ >= planned and exit_ > day,
                (subject, 'exit outside approved chronology'))
        require((reason == 'open' and not r['blocked'] and exit_ == planned) or
                (reason == 'delayed_open' and r['blocked'] and exit_ > planned) or
                (reason == 'end_mark' and r['blocked'] and exit_ == days[-1]),
                (subject, 'exit reason conflicts with blocked flag or calendar'))
        if status == 'unknown':
            require(buy == limit, (subject, 'unknown entry valued below buy limit'))
        else:
            require((status == 'blocked') == r['blocked'], (subject, 'incorrect exit status'))
        for ticks, field in ((1,'net'), (2,'stress')):
            calc = cash(shares, buy, sell, day, exit_, ticks)
            require(abs(r[field]-calc) <= ROUNDING_TOLERANCE,
                    (subject, field, str(r[field]), str(calc)))
        worst = cash(shares, limit, sell, day, exit_, 2)
        require(worst-ROUNDING_TOLERANCE <= r['adverse'] <= r['stress'],
                (subject, 'adverse price outside the base-to-limit interval'))
        free_day = exit_


def summary(rows, trading_days):
    fills = [r for r in rows if r['status'] != 'unfilled']
    wins = sorted((r['net'] for r in fills if r['net'] > 0), reverse=True)
    losses = [r['net'] for r in fills if r['net'] < 0]
    n = len(fills)
    rate = len(wins)/n if n else 0
    z = 1.95996398454
    lower = ((rate+z*z/(2*n)-z*sqrt(rate*(1-rate)/n+z*z/(4*n*n))) /
             (1+z*z/n)) if n else 0
    net = sum(r['net'] for r in fills)
    return dict(signals=len(rows), n=n, wins=len(wins), rate=rate, lower=max(0, lower),
                days=trading_days, net=net, daily=net/trading_days,
                stress=sum(r['stress'] for r in fills), adverse=sum(r['adverse'] for r in fills),
                unfilled=len(rows)-n, unknown=sum(r['status'] == 'unknown' for r in rows),
                blocked=sum(r['blocked'] for r in rows),
                delayed=sum(r['reason'] == 'delayed_open' for r in rows),
                marked=sum(r['reason'] == 'end_mark' for r in rows),
                events=sum(r['event'] for r in fills),
                ex_events=sum(r['net'] for r in fills if not r['event']),
                ex_top3=net-sum(wins[:3]), avg=net/n if n else 0,
                worst=min((r['net'] for r in fills), default=0),
                average_win=sum(wins)/len(wins) if wins else None,
                average_loss=sum(losses)/len(losses) if losses else None,
                profit_factor=-sum(wins)/sum(losses) if losses else None)


def compare(actual, expected, label):
    for key, value in actual.items():
        target = expected[key]
        if value is None:
            match = target is None
        elif key in ('rate','lower'):
            match = isclose(value, target, rel_tol=1e-12, abs_tol=1e-12)
        elif key == 'profit_factor':
            match = abs(D(str(target))-value) <= D('.0000500001')
        else:
            match = abs(D(str(target))-value) <= ROUNDING_TOLERANCE
        require(match, (label, key, str(value), target))


def audit_ledger(path, document, groups, trading):
    ledger = defaultdict(list)
    with path.open(encoding='utf-8-sig', newline='') as handle:
        for row in csv.DictReader(handle):
            ledger[row['holding'], row['period']].append(parsed(row))
    parts = {name for names in groups.values() for name in names}
    require(set(ledger) == {(h, name) for h in HOLDS for name in parts},
            f'missing or unexpected holding / period in {path.name}')
    require(set(document) == set(HOLDS), 'incorrect holding variants')
    same_picks = defaultdict(dict)
    for hold in HOLDS:
        require(set(document[hold]['parts']) == parts and set(document[hold]['totals']) == set(groups),
                (hold, 'incorrect report periods'))
        for name in sorted(parts):
            orders = ledger[hold,name]
            audit_block(orders, trading[name], hold, same_picks[name])
            compare(summary(orders, len(trading[name])), document[hold]['parts'][name], (hold, name))
        for label, names in groups.items():
            rows = [row for name in names for row in ledger[hold,name]]
            compare(summary(rows, sum(len(trading[name]) for name in names)),
                    document[hold]['totals'][label], (hold, label))
    return {h: sum(len(ledger[h,name]) for name in parts) for h in HOLDS}


def passes(m, minimum):
    return (m['n'] >= minimum and m['unknown'] == m['blocked'] == 0
            and m['net'] > 0 and m['stress'] > 0)


def audit_gates(frozen, report):
    options, ordered = frozen['summaries'], []
    for hold, result in options.items():
        m = result['totals']['development']
        if passes(m,100) and m['ex_top3'] > 0 and all(passes(r,35) for r in result['parts'].values()):
            ordered.append((m['daily'],m['stress'],-m['drawdown'],m['rate'],-int(hold),hold))
    target = (max(ordered)[-1] if ordered else
              max(HOLDS, key=lambda h: (options[h]['totals']['development']['stress'], -int(h))))
    require(report['hold'] == frozen['hold'] == target and report['dev_pass'] is bool(ordered)
            and frozen['dev_pass'] is bool(ordered), 'freeze decision differs')
    checks = report['summaries'][target]
    profit = bool(ordered) and all(passes(m,100) and m['ex_top3'] > 0 for m in checks['totals'].values())
    profit = profit and all(passes(m,10) for m in checks['parts'].values())
    rollups = [options[target]['totals']['development'], *checks['totals'].values()]
    phone = (profit and all(m['n'] >= 100 and m['lower'] >= .95 and m['rate'] >= .95 for m in rollups)
             and all(m['rate'] >= .95 for m in checks['parts'].values()))
    require(report['profit'] is profit and report['historical_mobile'] is phone, 'incorrect release gates')


def main(database):
    frozen_path = RESULTS/'frozen.json'
    frozen, report = read_json(frozen_path), read_json(RESULTS/'report.json')
    fingerprint = frozen['fingerprint']
    require(fingerprint['sources'] == {name: sha(ROOT/name) for name in SOURCES},
            'code or protocol fingerprint changed')
    require(fingerprint['data'] == sha(database) and report['frozen'] == sha(frozen_path),
            'market archive or frozen record fingerprint changed')
    trading = calendar()
    dev = audit_ledger(RESULTS/'development.csv', frozen['summaries'], {'development': DEV}, trading)
    test = audit_ledger(RESULTS/'evaluation.csv', report['summaries'],
                        {'validation': REVIEW, 'latest': LATEST}, trading)
    audit_gates(frozen, report)
    print(json.dumps(dict(development_orders=dev, evaluation_orders=test, profit=report['profit'],
                          historical_mobile=report['historical_mobile'], report=sha(RESULTS/'report.json'))))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--database', type=Path, default=DATABASE)
    main(parser.parse_args().database)
