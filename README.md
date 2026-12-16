# A 股尾盘隔夜机器人

[![离线测试](https://github.com/dozer755/ashare-overnight/actions/workflows/check.yml/badge.svg)](https://github.com/dozer755/ashare-overnight/actions/workflows/check.yml)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)

这个项目研究一个具体问题。下午 14:30 选出一只 A 股，在收盘集合竞价买入，下一交易日卖出，扣除成本后能否稳定盈利？

**当前结论为未通过，买入提醒关闭。** 从 2021 年初沪深 300 成分股等距抽取 60 只。2021 至 2022 年的 12 组规则扣费后全部亏损。固定其中一组后，六轮验证与 2026 年留出评估均未达到 95% 的胜率要求。程序保留失败结果供复核。它没有下单功能。

| 时段 | 盈利笔数 / 模拟成交 | 胜率 | 每笔平均净额 |
| --- | ---: | ---: | ---: |
| 开发期 2021–2022 | 237 / 303 | 78.22% | −446.65 元 |
| 六轮验证 2023–2025 | 277 / 398 | 69.60% | −501.42 元 |
| 留出期 2026 年至 12 月 15 日 | 103 / 153 | 67.32% | −596.81 元 |

每笔按独立 10 万元名义本金估算。留出期有一笔卖出受阻，保守估值计损。盈利交易平均赚 300.44 元，亏损交易平均亏 2,445.16 元。高胜率可能伴随很大的尾部损失。详见 [研究方案](PROTOCOL.md) 和 [分期结果](RESULTS.md)。

## 本地运行

需要 Python 3.11 至 3.13。建议使用独立虚拟环境。先安装依赖并运行离线测试。

~~~sh
python -m venv .venv
# Windows PowerShell
.\.venv\Scripts\Activate.ps1
# Linux / macOS 可改用 source .venv/bin/activate
python -m pip install -r requirements.txt
python -B -m unittest -v
~~~

接着准备数据，运行回测并检查结果。

~~~sh
python -B collect.py
python -B backtest.py
python -B robot.py --check
python -B report.py
~~~

- 采集使用 [BaoStock](https://www.baostock.com/) 的交易日历、历史指数成分、未复权日线及 30 分钟线。网络中断可重跑采集，已有缓存会跳过。若供应商还没有发布本版截止日数据，需等到历史数据完整后再复算。使用者须遵守供应商的授权和访问限制。
- 数据在 `data/`。结果在 `results/`，包含 `quality.json` 数据质量和文件摘要、`frozen.json` 规则与代码摘要、`comparison.csv` 组合对照、`folds.csv` 分轮表现、三段逐笔模拟流水、`report.json` 及 `report.html`。重复运行会重写本地结果。请先另存需要保留的旧版本。
- 代码修改、数据修订或依赖版本可能影响复算。已有结果只适用于该版本及其数据。样本外阶段已经看过，不能边改参数边把同一时段称为新盲测。

## 每日扫描

~~~sh
python -B robot.py --probe
python -B robot.py
~~~

`--probe` 仅检查新浪与腾讯公开行情接口。无参数运行只做本地模拟。用你自己的调度器在交易日北京时间 14:35 运行一次即可，程序本身执行一轮后退出。周末、日历中的休市日和 14:30 至 14:54 之外跳过。超出缓存日历后，仍须有当日两路新鲜行情。运行设备需联网且处于唤醒状态。实时池使用历史样本中留到截止日的 59 只股票。公开接口可能延迟、限流或变更，日内分段可能和历史源不同。

只有通过研究门槛、资料齐全、两路报价一致且有合格信号时，才允许 `python -B robot.py --send` 发送 Bark 加密提醒。默认静默，只在本地 `runtime/` 保存扫描记录。模拟标的以 `paper_` 开头，不能作为买入提示。若存在过期报价、缺失数据或来源冲突，整轮禁止推送。发送前保留当天去重记录，回执超时也不会补发。接受回执不保证手机收到。

需要推送时，使用自己的 [Bark](https://github.com/Finb/Bark) 设备，在本机安全地注入以下环境变量。CI、研究和普通扫描均不需要这些信息。

| 环境变量 | 值 |
| --- | --- |
| `BARK_DEVICE_KEY` | 配对设备码 |
| `BARK_AES_KEY` | 手机设置的 32 个可打印 ASCII 字符的 AES-256-GCM 密钥 |

消息以随机 12 字节 IV 加密，发送至 Bark 公共中继。中继能看到设备码、密文和请求时间。请勿提交设备码、密钥、日志、账户信息、原始行情或本机配置。运行前自行审阅代码。仓库与本机调度没有自动同步。

## 参与维护

欢迎提交可复现的问题或改进。先看 [贡献指南](CONTRIBUTING.md)，敏感问题请按 [安全说明](SECURITY.md) 处理。项目代码采用 [MIT 许可证](LICENSE)，行情数据及第三方软件遵循各自的条款。

研究和历史模拟无法消除市场风险，尤其是隔夜跳空、停牌、跌停与流动性风险。任何一次模拟都不构成未来盈利承诺。
