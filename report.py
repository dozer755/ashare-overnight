"""Create an offline, single-file summary of the frozen evaluation."""
import csv
from html import escape
import json
from statistics import mean

from backtest import OUT
from robot import verified

ENTRY = dict(rebound='超跌反弹',strength='强势延续',quiet='窄幅偏强',pullback='上涨回踩')
EXIT = dict(open='次日开盘',tp50='目标 0.5%',tp100='目标 1%')


def name(rule):
    a,b = rule.split('-')
    return ENTRY[a]+' · '+EXIT[b]


def line(label,m):
    return (f'<tr><th>{escape(label)}</th><td>{m["wins"]} / {m["n"]}</td>'
            f'<td class="bar" style="--p:{m["rate"]:.2%}">{m["rate"]:.2%}</td>'
            f'<td>{m["lower"]:.2%}</td><td>{m["avg"]:+,.2f}</td>'
            f'<td>{m["stress"]:+,.2f}</td><td>{m["blocked"]}</td></tr>')


def table(items):
    header = ('<tr><th>样本或规则</th><th>盈利 / 买入</th><th>胜率</th>'
              '<th>区间下限</th><th>单笔净额</th><th>双倍滑点合计</th><th>受阻</th></tr>')
    return ('<div class="scroll"><table><thead>'+header+'</thead><tbody>'+
            ''.join(line(k,v) for k,v in items)+'</tbody></table></div>')


def main():
    r,active = verified()
    m = r['holdout']
    with (OUT/'holdout.csv').open(encoding='utf-8-sig') as f:
        values = [float(row['net']) for row in csv.DictReader(f) if row['status']!='unfilled']
    frozen = json.loads((OUT/'frozen.json').read_text(encoding='utf8'))
    periods = [('开发期 · 2021–22',r['development']),('六轮验证 · 2023–25',r['validation']),
               ('留出期 · 2026',m)]
    rows = sorted(frozen['candidates'].items(),key=lambda kv:kv[1]['rate'],reverse=True)
    title = '历史验证通过' if r['passed'] else '未通过验证，买入提醒关闭'
    stats = [('留出期胜率',f'{m["rate"]:.2%}'),('盈利笔数 / 模拟买入',f'{m["wins"]} / {m["n"]}'),
             ('平均盈利',f'{mean([v for v in values if v>0] or [0]):+,.2f}'),
             ('平均亏损',f'{mean([v for v in values if v<0] or [0]):+,.2f}')]
    boxes = ''.join(f'<div><small>{k}</small><strong>{v}</strong></div>' for k,v in stats)
    html = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>A 股尾盘隔夜研究 · 分期回测</title>
<style>
body{background:#f5f6f3;color:#132f36;font:16px/1.7 system-ui,"Microsoft YaHei",sans-serif;margin:auto;max-width:1080px;padding:4vw}
header{border-top:5px solid #15565b;padding-top:20px}
b,small,summary{color:#15565b}h1{font-size:clamp(24px,4vw,38px);margin:12px 0}
small{font-size:14px}h2,summary{font-size:20px;margin:28px 0 12px;font-weight:650}
section{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:2px;margin:22px 0}
section div,.scroll{background:white}section div{padding:18px}
strong{font-size:28px;display:block}.scroll{overflow:auto}
table{width:100%;white-space:nowrap;text-align:right;border-collapse:collapse;font-size:14px}
th,td{padding:12px 14px;border-bottom:1px solid #e5ecea;font-variant-numeric:tabular-nums}
th:first-child{text-align:left}thead{background:#193f45;color:white}
.bar{background:linear-gradient(to right,#d7eeea var(--p),transparent var(--p));border-right:2px solid #fff}
aside{border-left:4px solid #b3721b;background:#fff4db;padding:12px 18px}summary{cursor:pointer}
footer{border-top:1px solid #bdcdca;margin-top:32px;padding-block:16px;color:#43575a;font-size:14px}
@media print{body{padding:0}table{font-size:11px}th,td{padding:6px}}
</style><body>"""
    html += f"""
<header><b>A 股尾盘隔夜研究　 /　 {r['first']} 至 {r['last']}</b>
<h1>{title}</h1>
{r['symbols']} 只历史样本　·　{r['sessions']:,} 个交易日　·　{r['bars']:,} 根半小时线　·　{len(active)} 只留至期末</header>
<section>{boxes}</section>
<aside>验收要求胜率和 95% Wilson 区间下限均达到 95%，且正常与加倍滑点下都盈利。
留出期有 {m['signals']-m['n']} 次未成交，{m['blocked']} 次卖出受阻。受阻按保守估值计入。</aside>
<h2>固定规则　/　{name(r['rule'])}</h2>
<p>14:30 选股，每天最多一只。收盘集合竞价以信号价上浮 0.5% 向下取分为上限。按 10 万元名义本金独立测算每笔交易，金额单位为元。</p>
{table(periods)}
<h2>六轮分期验证</h2>
{table((f['period'].replace('H1',' 上半年').replace('H2',' 下半年'),f) for f in r['folds'])}
<details><summary>展开开发期 12 组规则对照</summary>
{table((name(k),v) for k,v in rows)}</details>
<footer>按日线开收盘价模拟竞价，未计分红送转。双边滑点各 0.01 元，压力情景各 0.02 元。
净额合计不代表实际账户收益。历史胜率不保证未来表现。此页仅含历史模拟。</footer></body></html>"""
    (OUT/'report.html').write_text(html,encoding='utf-8')


if __name__=='__main__':
    main()
