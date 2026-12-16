"""Self-contained research report. Uses aggregate numbers only."""
import json
from html import escape
from audit_v2 import audit
from study_v2 import DEST

ARMS = {'baseline': '原版', 'same_open': '原版 · 高开按开盘价', 'early_exit': '上午止盈',
        'selected': '第二版 · 定时退出'}
GROUPS = [('external', 'last', '新增 30 只 · 2026'),
          ('external', 'validation', '新增 30 只 · 2023–25'),
          ('original', 'last', '原 60 只 · 2026'),
          ('original', 'validation', '原 60 只 · 2023–25')]


def cash(value):
    return f'{value:+,.2f}' if value is not None else '—'


def row(label, item):
    return (f'<tr><th>{escape(label)}</th><td>{item["wins"]} / {item["n"]}</td>'
            f'<td>{item["rate"]:.2%}</td><td>{cash(item["avg"])}</td>'
            f'<td>{cash(item["net"])}</td><td>{cash(item["stress"])}</td>'
            f'<td>{cash(item["ex_top3"])}</td><td>{item["blocked"]}</td></tr>')


def panel(cohort, period, rows, report):
    data = {r['arm']:r for r in rows if r['period']==period and r['cohort']==cohort}
    base, fixed, selected = (data[k] for k in ('baseline', 'same_open', 'selected'))
    lines = ''.join(row(label, data[key]) for key, label in ARMS.items())
    stats = [('第二版净胜率', f'{selected["rate"]:.2%}'),
             ('95% 区间下限', f'{selected["lower"]:.2%}'),
             ('平均每笔净额', cash(selected['avg'])),
             ('最差 5% 平均净额', cash(selected['tail']))]
    cards = ''.join(f'<div>{label}<strong>{num}</strong></div>' for label,num in stats)
    detail = ''
    if period == 'validation':
        cols = report[cohort]['selected']['folds']
        cells = ''.join(f'<tr><th>{v["period"]}</th><td>{v["wins"]} / {v["n"]}</td>'
                        f'<td>{v["rate"]:.2%}</td><td>{cash(v["net"])}</td>'
                        f'<td>{cash(v["stress"])}</td></tr>' for v in cols)
        detail = ('<h3>第二版 · 半年结果</h3><div class="wrap"><table><thead><tr><th>时期</th>'
                  '<th>盈利 / 买入</th><th>胜率</th><th>净额</th><th>双倍滑点净额</th></tr>'
                  '</thead><tbody>'+cells+'</tbody></table></div>')
    verdict = '区间跨过零，无法确认优势。' if selected['lo'] <= 0 <= selected['hi'] else '此区间仅供历史比较。'
    return f"""
<div class="stats">{cards}</div>
<h2>相同交易日下的四种模拟</h2>
<div class="wrap"><table><thead><tr><th>方案</th><th>盈利 / 买入</th><th>净胜率</th><th>每笔净额</th>
<th>净额合计</th><th>双倍滑点</th><th>去掉最赚三笔</th><th>受阻</th></tr></thead>
<tbody>{lines}</tbody></table></div>
<p class="note">第二版出现 {selected['signals']} 次信号，其中 {selected['no_fill']} 次未成交。
模拟名义本金每笔 10 万元，金额单位均为元。去掉最赚三笔仅用于检查盈利集中度。</p>
<h2>高开时的成交价有多重要</h2>
<p>原版有 {fixed['auctions']} 笔开盘价高于目标。假定开盘前已挂卖单，改按开盘价估算后，
原版净额变动 <b>{cash(fixed['net']-base['net'])}</b> 元。
第二版与采用该假设的原版相差 <b>{cash(selected['net']-fixed['net'])}</b> 元。</p>
<aside>计入空仓日，两版日均净额差为 <b>{cash(selected['vs_corrected'])}</b> 元。
按连续交易日分块重抽得到的 95% 区间为 {cash(selected['lo'])} 至 {cash(selected['hi'])} 元。{verdict}</aside>
{detail}"""


def main():
    rows = audit()
    report = json.loads((DEST/'report.json').read_text(encoding='utf8'))
    if report['rule'] != 'pullback-all-time':
        raise ValueError('review exit descriptions for changed rule')
    status = '研究门槛通过，仍需独立复核' if report['passed'] else '未达到 95% 验收条件'
    tabs, panels, css = [], [], []
    for i, (cohort,period,label) in enumerate(GROUPS):
        checked = ' checked' if not i else ''
        tabs.append(f'<input type="radio" name="period" id="p{i}"{checked}>'
                    f'<label for="p{i}">{label}</label>')
        panels.append(f'<section id="s{i}"><h3 class="print">{label}</h3>'
                      f'{panel(cohort,period,rows,report)}</section>')
        css.append(f'#p{i}:checked ~ #s{i}'+'{display:block}')
    html = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>尾盘隔夜研究 · 第二版</title><style>
*{box-sizing:border-box}body{font:16px/1.7 system-ui,"Microsoft YaHei",sans-serif;background:#f3f5f7;
color:#1b303e;max-width:1180px;margin:auto;padding:3vw}header{border-top:5px solid #0a675f;padding-top:18px}
header small{color:#0a675f;font-weight:700}h1{font-size:clamp(24px,4vw,38px);line-height:1.3}
h2{font-size:20px;margin:24px 0 10px}input{opacity:0;position:absolute;width:1px;height:1px}
label{font-size:15px;display:inline-block;background:#dfe7ea;padding:8px 16px;border-radius:5px;
margin:4px;cursor:pointer}input:focus-visible+label{outline:3px solid #a66a20}
input:checked+label{background:#195465;color:white}section,.print{display:none}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:8px;margin-top:16px}
.stats div{background:#fff;padding:16px;font-size:14px;color:#346476}
strong{display:block;font-size:25px;font-weight:650;color:#112f3b}.wrap{overflow:auto}
table{width:100%;background:#fff;border-collapse:collapse;white-space:nowrap;
font-size:14px;font-variant-numeric:tabular-nums}td,th{padding:11px;text-align:right;border-bottom:1px solid #dee7e7}
th:first-child{text-align:left}thead{background:#183e50;color:white}
tbody tr:last-child{background:#e3f2ee}aside{background:#fff4d9;border-left:4px solid #a3701f;padding:12px}
.note,footer{font-size:14px;color:#415c69}footer{border-top:1px solid #a9bcc3;margin-top:30px}
""" + ''.join(css) + """
@media print{input,label{display:none}section,.print{display:block}section{break-before:page}
table{font-size:10px}td,th{padding:4px}.wrap{overflow:visible}}</style><body>
<header><small>A 股研究　/　14:30 选股　/　截至 2026-12-15</small>
<h1>""" + status + """</h1>
<p>第二版保留上涨回踩的买入条件，在次日 10:30 后按首笔价模拟卖出。
原样本与新增股票的交易日期重叠。可切换查看各组的成本、胜率和损失。</p></header>
""" + ''.join(tabs+panels) + """
<footer><p>原版在目标上方成交仍按目标价估算。对照只改变高开时的成交价。上午止盈在 10:00 撤销未成交委托，随后按 10:30 后首笔价模拟退出。定时退出不设止盈。均计入佣金、税费与每边 0.01 元滑点，压力情景各 0.02 元。</p>
<p>现金净额逐笔相加，未模拟资金共享和分红送转。历史结果不能保证未来表现，本报告不会触发手机通知。</p></footer></body></html>"""
    (DEST/'report.html').write_text(html, encoding='utf8')


if __name__ == '__main__':
    main()
