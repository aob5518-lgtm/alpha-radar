# Calibration V1 离线执行

模块不会注册到 API、Celery 或生产任务。使用仓库已有 Python 3.12 后端环境。所有输出目录必须为新目录，入口不覆盖历史产物。

## 历史探索

```bash
cd apps/api
PYTHONPATH=src python -m alpha_radar.event_signal_calibration.study \
  --baseline /private-research/event-adaptive-v1/bybit-audit-clean.json \
  --archive /path/to/binance-native \
  --core ../../docs/research/event-precision-core/opportunities.ndjson.gz \
  --output /path/to/new-calibration-output
```

`report.json` 含配对转移汇总、所有证据/分数分层、各折模型、全部112候选、月份、概率质量、置信区间和多重比较。归档还包括全体冻结信号、机会、5,378行价格配对、逐折逐模型预测、所有拒绝与资金决策。`models.json` 保存固定模型及112阈值，绝不只保存最优者。`SHA256SUMS` 校验全部产物；运行时间和冻结时间不同会令报告/模型容器哈希变化，模型参数及业务数值应可复现。正式前瞻必须使用本 PR 提交的原冻结文件及其哈希，不得用重跑时间替代冻结记录。

```bash
cd /path/to/new-calibration-output
shasum -a 256 -c SHA256SUMS
```

## 未来窗口

只有窗口结束后执行。信号输入为 JSON 数组，结构参照研究产物 `frozen-signals.json`：identity、symbol、horizon、side、score、原始state、confirmed、available、request、valid_until、evidence、features、regime。UTC时点为整数毫秒，available 必须是可核验的实际可用时点。只提供原允许的15布尔和8连续特征，不提供未来路径；实际结果由官方指数另行标签。普通身份保留，禁止用分数重写成强身份。

```bash
cd apps/api
PYTHONPATH=src python -m alpha_radar.event_signal_calibration.validate \
  --models ../../docs/research/event-signal-calibration-v1/models.json \
  --models-sha 95d54f390491087c7847592bbf5453be00ad1176535315d5172181f56c6fd3ed \
  --signals /research/frozen-natural-signals.json \
  --signals-sha ACTUAL_SHA256_OF_SIGNAL_EXPORT \
  --archive /research/binance-native \
  --start 2026-12-06T00:00:00+00:00 \
  --end 2027-04-06T00:00:00+00:00 \
  --output /research/new-completed-window-report
```

执行时必须将信号校验值替换为真实导出文件值。官方档案路径沿用 `indexPriceKlines/SYMBOL/INTERVAL/SYMBOL-INTERVAL-YYYY-MM.zip`，日档案在 `daily/` 下，旁边必须有官方 `.zip.CHECKSUM`。BTC、ETH 1m 用于标签；BTC 5m 从观察窗前7日开始用于冻结 Core。缺失档案明确报告，不静默合成。

提前执行会在读行情和信号结果前被拒绝。其它合法日期能执行，但标记为需独立预注册的新窗口，不冒充上述注册计划。未满足100样本、缺失输入、置信区间跨零或月度不稳时均保持未定；程序从不自动通过或激活任何策略。冻结副本的生成时间和 Git 提交时间应一并审查。

`input_coverage_incomplete` 汇总官方行情覆盖缺口；`core_coverage_incomplete` 和 `incomplete_cohorts` 单独标识加 Core 组不完整。未来报告包括全量原强基线及原始/校准后概率可靠性。月份和自然日按 UTC+8 分组，观察边界及风控日按 UTC。窗口末端未可知的结果保持截断，不自动延长观察期。

## 本地检查

在后端环境运行 `ruff check . ../worker`、`ruff format --check . ../worker`、`pyright` 和 `pytest`。本轮全部通过，300 个测试；已有 Starlette/AnyIO 弃用警告不影响结果。新 PR 还需当前 Head 的前端、后端及 Compose CI。

从仓库根目录分别核对生产目录，使用已有冻结清单算法：

```bash
git ls-files apps/api/src/alpha_radar/event_contracts | LC_ALL=C sort | xargs shasum -a 256 | shasum -a 256
git ls-files apps/api/src/alpha_radar/event_simulator | LC_ALL=C sort | xargs shasum -a 256 | shasum -a 256
```

## 有界秒级观测

```bash
cd apps/api
PYTHONPATH=src python -m alpha_radar.event_signal_calibration.observe \
  --output /research/new-index-observation --seconds 60 --budget-mib 16
```

可选 `--signals /research/small-natural-signals.json --signals-sha ACTUAL_SHA256`，限1 MiB。这是启动时的冻结自然信号快照，不轮询生产API，不自行生成信号。只记录时点与公开消息的对应观察，未来可由人工提供的新快照另开有限研究运行。

输出 `raw-*.ndjson`、可选 `signal-points.ndjson` 和 `summary.json`。默认允许的最长流观察为3600秒，连接/退出/前后探针另有有限超时；不适合常驻运行。原始滚动空间12 MiB，关键记录4 MiB；删除只限本次新建目录的旧原始分片，摘要记账。关键记录上限触发停止。摘要上限由100个缺口细节、固定探针及至多3次连接控制，额外预留1 MiB文件系统空间。

一条合并公开连接，无密钥，无订单接口。接入失败或访问限制立即结束，不切换网络绕过限制。生产部署、持续采集和服务管理均需另行审核。
