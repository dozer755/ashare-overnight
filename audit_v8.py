"""Regenerate v8 ledgers and check the published summary with decimal cash arithmetic."""
import argparse
from collections import defaultdict
from pathlib import Path

from audit_v7 import (audit_block, calendar, compare, parsed, passes, read_json,
                      require, summary)
from panel_v7 import DB, connect
from study_v8 import DEST, DEV, EVAL, load_windows, source_identity


def verify(runs, reported, groups, trading):
    result = {}
    shared = defaultdict(dict)
    for length, run in runs.items():
        m = reported[str(length)]
        rows = {}
        for period, trace in run.items():
            rows[period] = [parsed(dict(period=period, **{k:str(v) for k,v in row.items()}))
                            for row in trace[0]]
            audit_block(rows[period], trading[period], str(length), shared[period])
            compare(summary(rows[period],len(trading[period])),m['parts'][period],(length,period))
        for label, blocks in groups.items():
            combined = [row for block in blocks for row in rows[block]]
            compare(summary(combined,sum(len(trading[b]) for b in blocks)),
                    m['totals'][label],(length,label))
        result[length] = sum(map(len,rows.values()))
    return result


def check_gates(report):
    active = report['development']['3']
    review = report['evaluation']['3']
    dev = active['totals']['development']
    totals = list(review['totals'].values())
    dev_ok = (passes(dev,100) and dev['ex_top3']>0 and
              all(passes(x,35) for x in active['parts'].values()))
    profit = (dev_ok and all(passes(x,100) and x['ex_top3']>0 for x in totals) and
              all(passes(x,10) for x in review['parts'].values()))
    phone = (profit and all(x['rate']>=.95 and x['lower']>=.95 for x in [dev,*totals]) and
             all(x['rate']>=.95 for x in review['parts'].values()))
    require(report['primary']=='3' and report['dev_pass']==dev_ok and report['profit']==profit
            and report['historical_mobile']==phone,'incorrect gate')


def main(database):
    report = read_json(DEST/'report.json')
    require(source_identity(database)==report['fingerprint'],'strategy or archive inputs changed')
    trading = calendar()
    with connect(database,read_only=True) as db:
        development = verify(load_windows(db,DEV),report['development'],{'development':DEV},trading)
        evaluation = verify(load_windows(db,EVAL),report['evaluation'],
                            {'validation':EVAL[:4],'latest':EVAL[4:]},trading)
    check_gates(report)
    print('Verified orders by holding:',development,evaluation)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--database',type=Path,default=DB)
    main(parser.parse_args().database)
