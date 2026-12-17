"""Recheck primary ledgers. Show all positive development rules only as diagnostics."""
from backtest import sha
from data_v3 import manifest, read_panel
from study_v3 import DEST, approved, export, load, partition, save, simulate, stats, verify


def checked():
    f, old = verify()
    report, quality = load('report.json'), load('quality.json')
    if (report['rule'] != f['rule'] or report['development'] != f['development']
            or report['frozen'] != old['frozen'] or report['cohorts']['original'] != old['original']
            or any(sha(DEST/k) != v for k, v in report['artifacts'].items())
            or any(manifest(group) != digests for group, digests in quality['inputs'].items())
            or approved(f['development'], f['rule'], report['cohorts']) != report['passed']):
        raise ValueError('results differ from frozen files')
    return f, report, quality['quality']


def diagnostic_rules(candidates):
    return sorted(k for k, v in candidates.items() if v['net'] > 0)


def audit():
    f, result, _ = checked()
    extra = diagnostic_rules(f['candidates'])
    summary, ledger = [], []
    for group, periods in result['cohorts'].items():
        data, views, _ = read_panel(group)
        for key, parts in partition(data.days, group).items():
            primary = periods[key]
            for rule in list(primary)+[name for name in extra if name not in primary]:
                rows = [x for tag, block in parts for x in simulate(block, data, views, rule)]
                m = stats(rows, sum(len(ds)-1 for _, ds in parts))
                if rule in primary and any(primary[rule][k] != v for k, v in m.items()):
                    raise ValueError((group, key, rule, 'replay mismatch'))
                if rule in extra:
                    summary.append(dict(group=group, period=key, rule=rule, **m))
                    ledger.extend(dict(group=group, period=key, rule=rule, **r) for r in rows)
    export('diagnostic_trades.csv', ledger)
    export('diagnostic.csv', summary)
    save('diagnostic.json', dict(frozen=result['frozen'], rows=summary))
    print('Verified development choices, primary results and data manifests.')
    print('Exploratory rules:', extra)


if __name__ == '__main__':
    audit()
