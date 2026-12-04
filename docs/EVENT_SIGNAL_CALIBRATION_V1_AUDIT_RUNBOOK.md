# Calibration V1 审核修订操作指南

所有入口只用于离线或有限只读操作，不注册API、Celery、调度器或生产服务。不要运行原study来重新训练或覆盖冻结模型。本轮统计方法说明与实测结果见 `EVENT_SIGNAL_CALIBRATION_V1_AUDIT_REVISION.md`。

## 只重算统计

从仓库根目录执行，输出目录必须不存在：

```bash
PYTHONPATH=apps/api/src python -m alpha_radar.event_signal_calibration.review \
  --archive docs/research/event-signal-calibration-v1 \
  --core docs/research/event-precision-core/opportunities.ndjson.gz \
  --output /research/new-statistical-revision
```

入口先校验原归档清单、固定模型哈希和Core输入哈希，然后从已存逐笔预测及选择结果恢复原总体。238组统计、7组Brier和112项Holm全量重算；若任何非统计数量或结果变化，立即报错。`threshold-audit.json` 的建议阈值仅为审计说明，不写回模型，不接入验证入口。

## 数据库只读导出

在已有合法生产访问通道内，使用 `scripts/event-signal-calibration-export.sql`。SQL自己声明只读REPEATABLE READ，statement_timeout为20秒、lock_timeout为2秒。明确传入UTC的`start`和`end`，结束点不含；整个窗口须已结束。不要包含密码到命令行或日志。数据库连接参数沿用已有安全操作通道。

```bash
psql -X -qAt -v ON_ERROR_STOP=1 \
  -v start='2026-12-06T00:00:00Z' \
  -v end='2027-04-06T00:00:00Z' \
  -f scripts/event-signal-calibration-export.sql > /private-research/source.json
shasum -a 256 /private-research/source.json
```

以上完整注册窗口命令只能在2027-04-06 00:00 UTC之后使用。期间人工保存已结束子窗口或重叠全量快照时，使用对应已结束的边界；不能在未来结果被查看后修改模型。不要改成订单／已结算／命中信号查询，不要只导出强信号。SQL按生成时间筛选，确认时间、到期时间和生成时间各自保留；窗口选择口径必须记录。

本地转换、校验并保留源文件字节：

```bash
PYTHONPATH=apps/api/src python -m alpha_radar.event_signal_calibration.export \
  --source /private-research/source.json \
  --source-sha ACTUAL_SOURCE_SHA256 \
  --output /private-research/new-verified-export
```

可加 `--previous /private-research/previous-export/source.json` 检查重叠范围的丢失ID与冻结内容变化。每次先核对数据库同快照数量、唯一ID、逐日／标的／期限／原身份／版本分组计数，再核对字段完整性、时间覆盖及异常记录。原始`assessment`和未通过转换的行也留在`source.json`；标准化拒绝不会静默从源总体删除。保存源文件、SQL、执行时间、清单和导出程序哈希。

`source.json`的SHA保持与输入完全相同。`signals.json`、`manifest.json`和`SHA256SUMS`只是传输和格式核验，不是全市场机会完整性证明。当前生产的实际available为未知，标准化输出保持null。不得手工将它改成generated、confirmed或观察时钟。`validate`保留这些拒绝，汇总时序缺失并标记全部信号候选池不完整。需要真实时序证据的后续最小采集方案应独立审核，本轮不增加定时任务。

## 有限公开价格观测

继续使用原观测入口及固定合并公开流，先60秒。只有两标的都收到有效行情且资源正常才能申请或执行已获准的延长；本轮实际0条消息，故未执行延长。已收到双标的消息的状态也只表示公开行情接收，不代表价格精度验证。

```bash
PYTHONPATH=apps/api/src python -m alpha_radar.event_signal_calibration.observe \
  --output /research/new-finite-observation \
  --seconds 60 --budget-mib 16 \
  --signals /private-research/new-verified-export/signals.json \
  --signals-sha ACTUAL_SIGNALS_SHA256
```

生产主机实验应使用现有镜像ID及只读研究源码挂载，独立网络空间、不注入生产.env、不接数据库、不开生产Worker任务。限制CPU、内存、进程数与小容量tmpfs，设置明确运行秒数并确认退出。数据预算是原始与关键记录合计16MiB，另预留1MiB摘要／元数据；部署包单独计量。自然信号输入限制1MiB，启动后静态不刷新。记录原始摘要与执行源码／包hash，不在失败后修改原始实测文件。

时钟探针成功、WebSocket握手成功和市场消息成功是三个不同结果。没有消息就不能计算真实频率、缺口或重复率。未知或失败必须原样报告；没有平台订单时保持研究代理标签。此命令不用于长期运行或自动交易。
