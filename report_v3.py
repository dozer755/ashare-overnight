"""Build a local, aggregate-only report with switchable panels and no network calls."""
from html import escape
from audit_v3 import checked
from study_v3 import DEST, load

GROUPS = [('new','2026','换股组 · 2026'), ('new','validation','换股组 · 2023–25'),
          ('early','2020','早期组 · 2020'), ('original','2026','原组 · 2026'),
          ('original','validation','原组 · 2023–25')]
LABELS = {'baseline':'第二版', 'selected':'第三版', 'industry':'切换同行条件',
          'volume':'切换成交量条件', 'market':'切换市场条件', 'all_on':'三项全开'}


def money(value):
    return f'{value:+,.2f}' if value else '0.00'


def label(rule):
    if rule == 'v2':
        return '第二版定时退出'
    style, flags = rule.split('-')
    factors = [name for name, flag in zip(('同行','成交量','市场'), flags) if flag == '1']
    return ('回踩' if style=='pullback' else '走强')+' · '+('、'.join(factors) or '基础条件')


def row(title, m):
    return (f'<tr><th>{escape(title)}</th><td>{m["wins"]} / {m["n"]}</td>'
            f'<td>{m["rate"]:.2%}</td><td>{money(m["avg"])}</td><td>{money(m["net"])}</td>'
            f'<td>{money(m["stress"])}</td><td>{money(m["ex_top3"])}</td><td>{m["blocked"]}</td></tr>')


def table(rows):
    return ('<div class="wrap"><table><thead><tr><th>规则或分期</th><th>盈利 / 买入</th>'
            '<th>胜率</th><th>每笔净额</th><th>合计净额</th><th>双倍滑点</th>'
            '<th>去掉最赚三笔</th><th>受阻</th></tr></thead><tbody>'+
            ''.join(rows)+'</tbody></table></div>')


def cash_bars(detail):
    pieces = [('收盘至次日开盘',detail['overnight']), ('开盘至 10:30 后',detail['morning']),
              ('税费与滑点',-detail['costs']), ('受阻交易估值',detail['blocked_net'])]
    width = max(1,*(abs(v) for _,v in pieces))
    lines = []
    for name, value in pieces:
        w = abs(value)/width*50
        x = 50-w if value < 0 else 50
        color = '#b34d35' if value < 0 else '#107064'
        lines.append(f'<div class="piece"><span>{name}</span><div class="axis">'
                     f'<i style="left:{x:.2f}%;width:{w:.2f}%;background:{color}"></i></div>'
                     f'<strong>{money(value)}</strong></div>')
    return ''.join(lines)


def section(g, p, result, quality, attribution, extras):
    results = result['cohorts'][g][p]
    chosen = results[result['rule']]
    detail = next(x for x in attribution if (x['group'],x['period'])==(g,p))
    if detail['net'] != chosen['net'] or detail['n'] != chosen['n']:
        raise ValueError('attribution mismatch')
    items = [('第三版胜率',f'{chosen["rate"]:.2%}'),('95% 区间下限',f'{chosen["lower"]:.2%}'),
             ('净额合计',money(chosen['net'])),('最差 5% 平均净额',money(chosen['tail']))]
    cards = ''.join(f'<div>{k}<b>{v}</b></div>' for k,v in items)
    arms = table(row(LABELS[k]+' · '+v, results[v]) for k,v in result['arms'].items())
    delta = chosen['vs_v2']
    extra = ''.join(row(label(x['rule']),x) for x in extras if (x['group'],x['period'])==(g,p))
    folds = ''
    if len(chosen['folds'])>1:
        folds = '<h3>六轮半年验证</h3>'+table(row(m['period'],m) for m in chosen['folds'])
    return f"""
<div class="cards">{cards}</div>
<p>本期共 {chosen['days']} 个可发信号日。第三版发出 {chosen['signals']} 个模拟信号，
{chosen['no_fill']} 次未按限价买入，实际模拟买入 {chosen['n']} 次。按空仓日为零计算，
日均净额为 {money(chosen['daily'])} 元。</p>
<h2>盈亏分解 <small>元 · 仅第三版</small></h2>
{cash_bars(detail)}
<p class="note">受阻交易单独列出，含费用。共 {detail['changed_ref']} 笔正常卖出的交易出现次日参考价变化。
买卖相隔至少 5 个自然日的有 {detail['long_break_n']} 笔，去掉它们后净额为 {money(detail['ex_long_break'])} 元。
单独剔除最差一笔后净额为 {money(detail['ex_worst'])} 元。正式结果保留全部损益。</p>
<h2>筛选条件对照 <small>金额均为元</small></h2>{arms}
<aside>相对第二版，第三版每个可发信号日的净额变化为 {money(delta['change'])} 元。
连续交易日分块重抽的 95% 区间为 {money(delta['lo'])} 至 {money(delta['hi'])} 元。</aside>
{folds}
<details><summary>补充检查 · 开发期净额为正的两组候选</summary>
<p>两组均未通过开发期门槛。下表仅供事后诊断，不作重新选参。</p>{table([extra])}</details>
<p class="note">数据范围包括预热期。组内 {len(quality['stocks'])} 只股票，覆盖 {quality['groups']} 个行业，
共 {quality['bars']:,} 根半小时线。可找到同行的候选记录占 {quality['with_peers']/max(1,quality['eligible']):.1%}。</p>"""


def main():
    frozen, result, quality = checked()
    attribution, extra = load('attribution.json'), load('diagnostic.json')
    if any(x['frozen'] != result['frozen'] for x in (attribution, extra)):
        raise ValueError('recompute diagnostics')
    status = '仍需复核，未接入推送' if result['passed'] else '未达 95% 门槛，买入提醒关闭'
    controls, panels, rules = [], [], []
    for i,(g,p,name) in enumerate(GROUPS):
        checked_attr = ' checked' if i==0 else ''
        controls.append(f'<input type="radio" name="period" id="tab{i}"{checked_attr}>'
                        f'<label for="tab{i}">{name}</label>')
        rules.append(f'#tab{i}:checked ~ #page{i}'+'{display:block}')
        body = section(g, p, result, quality[g], attribution['rows'], extra['rows'])
        panels.append(f'<section id="page{i}"><h2 class="print">{name}</h2>{body}</section>')
    dev = table(row(label(rule), m) for rule,m in frozen['candidates'].items())
    html = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>A 股尾盘隔夜研究 · 第三版</title><style>
*{box-sizing:border-box}body{margin:auto;padding:3vw;max-width:1200px;background:#f6f6f1;color:#162f36;
font:16px/1.65 system-ui,"Microsoft YaHei",sans-serif;font-variant-numeric:tabular-nums}
header{border-top:5px solid #0e6961;padding-top:18px}header small{font-weight:750;color:#056158;letter-spacing:1px}
h1{font-size:clamp(25px,4vw,36px);line-height:1.3;margin:8px 0}h2{font-size:20px;margin:24px 0 10px}
h2 small,.note,footer{font-size:14px;color:#49656d;font-weight:400}
input{opacity:0;position:absolute;width:1px;height:1px}label{cursor:pointer;display:inline-block;
padding:8px 12px;background:#e3e9e6;margin:4px;border-radius:4px;font-size:15px}
input:focus-visible+label{outline:3px solid #ac6920}input:checked+label{background:#14595c;color:white}
section,.print{display:none}.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(155px,1fr));gap:8px;margin-top:16px}
.cards div{background:#fff;font-size:14px;padding:16px;color:#446267}.cards b{display:block;color:#162f36;font-size:24px}
.piece{background:#fff;display:grid;grid-template-columns:155px 1fr 125px;gap:12px;padding:9px 16px;
align-items:center;font-size:14px}.piece strong{text-align:right}.axis{height:18px;position:relative;
background:linear-gradient(to right,#f3f4f1 49.8%,#849a9a 49.8% 50.2%,#f3f4f1 50.2%)}
i{display:block;position:absolute;height:100%}.wrap{overflow:auto}table{width:100%;border-collapse:collapse;
background:white;white-space:nowrap;font-size:14px}th,td{padding:10px;text-align:right;border-bottom:1px solid #dde4e4}
th:first-child{text-align:left}thead{color:white;background:#173d47}section>.wrap:first-of-type tr:nth-child(2){background:#deefed}
aside{padding:12px 15px;background:#e7efee;border-left:4px solid #146758;margin-top:14px}
details{margin:16px 0}summary{font-weight:650;color:#12585a;cursor:pointer}
@media(max-width:540px){.piece{grid-template-columns:110px 1fr 90px;padding:8px;gap:6px;font-size:12px}}
""" + ''.join(rules) + """
@media print{label,input{display:none}section,.print{display:block}section{break-before:page}
.wrap{overflow:visible}th,td{font-size:10px;padding:3px}}</style><body>
<header><small>尾盘隔夜研究　/　第三版　/　截至 2026-12-15</small>
<h1>""" + status + """</h1>
<p>冻结规则为""" + label(result['rule']) + """。14:30 选股，收盘竞价买入，次日 10:30 后按首笔价模拟卖出。
逐笔独立使用 10 万元名义本金。选择下方样本和时间段查看结果。</p></header>""" + ''.join(controls+panels) + """
<details><summary>开发期 · 2021 至 2022 年全部 16 组候选</summary>""" + dev + """</details>
<footer>规则末尾三位依次表示同行、成交量与市场条件，1 为开启，0 为关闭。行业与市场宽度均限样本内。
原组、换股组的日期重叠。早期组仅有 2020 年的半小时线。净额合计不代表真实账户回报，未计分红送转。
历史模拟无法确保成交，也无法保证未来表现。</footer></body></html>"""
    (DEST/'report.html').write_text(html, encoding='utf-8')


if __name__ == '__main__':
    main()
