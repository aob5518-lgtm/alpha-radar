# Event Evidence Observer V1：实现与运行验收指南

日期：2026-12-04。实现协议 `event-evidence-observer-v1.1`（首个实现版）；状态：独立研究实现待审核，**未部署、未启动常驻进程**。依据已审核的 `EVENT_EVIDENCE_OBSERVER_V1_PROPOSAL.md`；原提案及全部历史研究文件保持不变。本文件具体化执行边界，不构成运行授权。

## 归档与隔离

PR #49 审核 Head `909e7e07e18bd6268003e8b21f7a0c02e80fa4aa` 已 squash merge 为 main `0ba19eaae40b2f4bf8808ec65ff002bc4681feaf`。两者 tree 均为 `fdc60906be85fb1d257d09cea789b46c5d943d0c`；main CI `47272629461` 的 frontend、backend、integration 均成功。

本分支从该 main 创建，模块位于 `apps/api/src/alpha_radar/event_evidence_observer/`。没有生产 API、数据库迁移、Worker/Celery、生产 Compose 服务或交易接口变更；唯一 CI 修改是在一次性环境中测试新工具。没有新增依赖、数据库或队列服务。本地 JSONL 仅是研究文件，不能冒充生产账本。

2026-12-04 实际生产 API/Web/Worker 的镜像 revision 均为 `3194df276a3782aafc00b55bb34cd8974170943e`，current 指向 `/opt/alpha-radar/releases/3194df2`；与 Git main 有意分离。根盘 72%，可用 14,580,523,008 字节；未清理任何生产资产。

冻结值：

| 内容 | SHA-256 |
| --- | --- |
| Event Signal V1 | `f22f0f18a58589b753f66a6583225043045832991c5f17bddffbe48ec34510bd` |
| Paper Simulator | `ef2d697e15424e0ee7247d854cffa59d68508f1bb201d8739a002cb1616a6da6` |
| Calibration 模型 | `95d54f390491087c7847592bbf5453be00ad1176535315d5172181f56c6fd3ed` |

统计版本仍为 `event-signal-calibration-statistics-v1.1`。112 项比较族、模型、训练源码、阈值选择、18 项阈值顺序差异、5 项预算超出问题均不改动。Calibration 注册窗口仍是 `[2026-12-06 00:00 UTC, 2027-04-06 00:00 UTC)`，即 UTC+8 2026年12月6日08:00开始。其他研究的窗口不变，不提前揭盲。

## 数据库前置检查及实际发现

本轮只做管理员连接下的一次 READ ONLY 元数据/执行计划审计，没有用管理员采集信号，没有新增角色或授权。当前仅发现可登录角色 `alpha_radar`，具备 superuser、createrole、bypassrls，能读取结果及写表，**不能作为观察器账号**。源码 `Source.connect()` 拒绝管理员、危险角色继承、表所有者、RLS 截断视图、任意未批准业务列读取及业务表写权限。

审计时表有176条记录、总大小417792字节。10分钟批准列查询实际计划用了 `ix_shadow_signal_alert_scan` 索引，Planning Time 0.488 ms、Execution Time 0.125 ms，返回0行。这修正了提案中“无 generated_at 索引”的假设，但不是受限角色下的 P95 或完整负载验收。未修改或新增索引。

运行前须另行授权并提供专用登录角色：只允许 `protocol.COLUMNS` 列，不能有整表 SELECT，不能读取 result/settled_at/settled_price、其他业务表或写权限。本文不执行账号配置。凭据放在独立0600只读挂载文件；工具不读生产 .env、不注入生产环境变量、不记录DSN或驱动错误正文。

一次连接、每轮独立 REPEATABLE READ / READ ONLY 事务、statement_timeout=500ms、lock_timeout=100ms。按 `(generated_at,id)` 排序，100行一页，服务端序列化字节累计≤2MiB。单条超预算时停止且不推进游标。扫描内固定上界和快照，核对同快照的每日/标的/期限/版本/原强弱身份 census 和唯一ID。生产只读范围包含全部已持久化普通及强信号，不按订单或结果筛选。

每轮从上一已完成上界前10分钟补查到当前上界；扫描内用复合游标跨页。重启和每6小时执行整个注册采集范围（开始前90秒起）的核对，发现任意长延迟提交。文件哈希只证明文件身份；覆盖证据还须核对 census、读取区间、延迟提交、源消失及中断。WAIT/被拒绝/重复episode评估未逐条持久化，无法声明覆盖所有市场评估。

## 真实时间与崩溃边界

完整原字段、assessment、canonical UUID 和规范化哈希写入 discovery，fsync 后再读时钟并写 decision。首次观测记录保留 read_started/read_completed、UTC纳秒、单调纳秒、session ID。`first_observed` 是首次实际读完并持久记录的时点，是可用时间保守上界；source_available/数据库精确提交保持null。

只有证据完整、版本匹配、确认≤生成≤读取完成≤首次观测≤研究请求<确认+90秒，且请求在注册窗口内，才记录实际 `research_request`。旧合约expires_at原样保存，不能当90秒参考期。平台真实request继续null。缺字段、过期、窗口外、UTC跳变均保存拒绝，不追发历史请求。UTC增量与单调增量相差超过100ms或单调倒退，会锁存本session异常，不用未来时间探针修写旧记录。

发现已fsync但请求未持久化的信号，重启记 `request_interrupted`，不补造请求。请求已写、检查点落后时只重读去重。完整行校验失败关闭；仅不完整文件尾可隔离保存到有界tail文件、fsync后截断，并记录恢复审计。完整证据绝不覆盖。源证据变化或ID消失会报警并停止，保留原证据。

首次启动即冻结目录对应的窗口检查点，不能因为尚未完成一次扫描而更换日期。导出时所有源ID都进入lineage，合法格式的拒绝信号也保留在signals.json；未发生研究请求的request为null/unknown，不能改用generated代理。转换不会读取市场结果、运行模型或调整阈值。

## 公开价格协议

仅一条 `wss://fstream.binance.com/market/stream?streams=btcusdt@markPrice@1s/ethusdt@markPrice@1s`。保存原始消息字符串、原始字节SHA、规范化SHA、i/p/E、应用完成recv的UTC与单调时间、连接ID。接收时点不是网卡到达时点。标记价格p仅诊断；E只是消息事件时间，不是已核验的指数定价时点。

研究目标开仓为严格下一整数秒，到期为目标开仓加原合约期限。开仓目标若已经超过90秒参考期额外标记，不能冒充原窗口内精确执行。

目标前后各5秒的接收消息，以及E落在目标±5秒的消息，分别关联。有限证据收集在接收时钟target+5秒结束；更晚收到但E接近旧目标的消息只进入原始行情和异常记录，不重新打开旧目标或改判匹配。候选匹配仅取接收UTC位于 `[target,target+1秒)` 的首条同标的消息，按应用单调接收顺序和序号记录。无消息记缺价；不取邻近价、不插值、不用mark代替index。关键消息一次落盘、多个目标引用。

E重复、同E价格冲突、乱序、估计缺秒及断线分别审计。事件去重/乱序检查保留每标的最近512个E；超过该有界窗口的历史重复不能保证识别，应结合保留的原始证据离线审计。最近1024个接收间隔用于运行摘要，不冒充全程分位数。断线横跨目标、时钟异常及崩溃恢复中的目标均保留不可完整核验标记；不从历史消息追补已丢失的实际接收匹配。

启动/正常退出各3次serverTime探针，中间10分钟一次，4秒超时；记录RTT、中点时差、至少RTT/2不确定性。重连采用1/2/4/8/16/30秒等待，10分钟最多6次，超额停止。HTTP 403/451/418/429立即停止，不换出口或绕过访问限制。只保留安全错误类/状态码，不记录凭据。

新增观测不改变C级分钟代理的结算定义。工具不输出平台真实开仓/结算价或胜负，不宣称A级/B级；缺少真实脱敏订单时精确定价仍未验证。

## 有界资源、容量及保留

正式 observe 入口检查Linux cgroup v2：CPU≤0.25核、memory.max≤256MiB、pids.max≤64；不满足拒绝运行。稳态RSS<128MiB、单核CPU<5%属于后续实测目标，不是仅配置即证明。

| 对象 | 上限与行为 |
| --- | --- |
| 原始行情 | 128MiB，4MiB分片；仅封存且早于10秒安全缓冲的自有分片可滚动删除 |
| 信号/请求/索引 | 64MiB；索引最多20000条，满额停止、不删证据 |
| 关键价格 | 256MiB；满额停止、不删证据 |
| 审计/覆盖 | 16MiB，留8KiB停止记录余量；不轮转重要审计 |
| 诊断日志 | 不另建无限日志；唯一终端错误为安全类别，容器日志由运行命令限制 |
| 临时/检查点 | 32MiB；原子替换检查点，部分尾隔离有上限 |
| 总目录 | 768MiB硬预算，按逻辑字节与实际分配块较大者核算；最多512文件，防止小型崩溃尾规避容量；80%写capacity_review_required；禁止清理未知或生产文件 |
| 内存结构 | 20000个轻量信号索引、40000个目标完成ID、4096个待关联目标、每目标256引用、64条近期消息、256近期关键去重ID、每标的512事件/1024间隔 |

任一上限先到就停止并审计，不能通过只保留强信号或失败样本删减维持运行。每轮扫描审计全部保留，2秒轮询下覆盖日志可能先达到16MiB；**现有预算不能保证数月连续观察**。容量审核必须量测覆盖日志与关键证据实际增长率，独立提出封存迁移/增容方案，不能静默减少审计或自动删除关键数据。达到80%应人工审核，达到上限必须按覆盖缺口记账。

原始行情删除前必须fsync审计意向（确切文件名、SHA、字节、首尾时点、原因、关键证据复制顺序证明），再unlink+目录fsync，再追加完成审计。审计失败不删。重启核对未完成意向：文件仍在则取消本次删除，文件已不在则记录恢复状态。仅删除工具拥有且通过校验的确切raw分片，无通配清理。关键证据复制fsync早于原始消息写入/滚动；未来请求的前置消息由10秒/64条有界缓冲提供。

完整信号、请求、关键价格、覆盖及删除审计至少保留至2028-04-06且独立审核完成；其后删除仍需另行授权。原始滚动删除不是关键证据删除授权。

## 操作入口与运行授权

先完成独立源码审核，再批准一次隔离资源验收。当前 observe CLI 强制单次1–3600秒，不提供常驻模式；这符合本轮最小实现和等待运行授权的边界。长期启动/停止日期、持续模式及任何容量变更须另行审核。未就绪时记录窗口缺口，不移动注册窗口。

以下是**获准后**的一次60秒隔离验收模板；占位路径和镜像须由运维解析，不可直接照抄运行：

```sh
docker run --rm --name evidence-observer-acceptance \
  --cpus=0.25 --memory=256m --memory-swap=256m --pids-limit=64 \
  --read-only --cap-drop=ALL --security-opt=no-new-privileges \
  --tmpfs /tmp:rw,noexec,nosuid,size=8m \
  --log-opt max-size=1m --log-opt max-file=2 \
  --user '<approved-uid>:<approved-gid>' \
  --network '<approved-readonly-db-network>' \
  --mount type=bind,src='<reviewed-source>/apps/api/src',dst=/research-src,readonly \
  --mount type=bind,src='<private-dsn-file>',dst=/run/observer-dsn,readonly \
  --mount type=bind,src='<private-research-dir>',dst=/evidence \
  --env PYTHONPATH=/research-src --env PYTHONDONTWRITEBYTECODE=1 \
  '<approved-existing-api-image>' \
  python -m alpha_radar.event_evidence_observer.cli observe \
  --directory /evidence --dsn-file /run/observer-dsn \
  --start 2026-12-06T00:00:00+00:00 --end 2027-04-06T00:00:00+00:00 \
  --duration-seconds 60
```

不挂生产.env、不用管理员DSN、不修改生产镜像、不启动后台daemon。DB连通和权限失败不会启动公开行情任务。容量目录和DSN需分别0700/0600，拒绝symlink与未知文件；启动锁确保单写进程。运行返回后核对进程已退出，保留退出日志和目录清单。

停止采集后可离线导出（新输出目录必须不存在）：

```sh
PYTHONPATH=apps/api/src python -m alpha_radar.event_evidence_observer.cli export \
  --directory '<research-dir>' --output '<new-export-dir>'
```

产物signals.json兼容原严格FrozenSignal输入，lineage.jsonl保留所有源ID/拒绝/实际事件，manifest.json包含来源与输出校验值。秒级key/raw不会喂给原分钟结算入口。导出不自动运行前瞻统计，也不检验中期收益。

## 测试及资源验收

PR #50 运行边界修订的状态口径、权限核查与回滚、容量实测和分阶段验收见 [运行边界与验收方案](EVENT_EVIDENCE_OBSERVER_V1_ACCEPTANCE.md)。

分段工具、恢复流程与 121 天预算见 [分段封存与运行准备](EVENT_EVIDENCE_OBSERVER_RETENTION.md)。

合成pytest覆盖普通/强信号、缺证据、重复、证据冲突、首次时间、90秒/窗口边界、持久化后过期、崩溃重启、部分尾隔离、完整行篡改、时钟跳变、缺价、E重复/冲突/乱序、断线跨目标、容量、删除审计失败/崩溃恢复、只读权限门禁和有界缓存。

Compose CI在随机命名的一次性数据库中建立临时列级只读角色，检验205条同生成时间记录跨3页、同快照后提交记录不可见、超过重叠区的延迟记录由全范围核对发现、源消失、禁止结果列及无关表访问、禁止写入、授权漂移拒绝。测试结束仅删除自身随机数据库/角色；生产运行入口完全不包含这些初始化操作，CI测试入口需要显式一次性环境开关及Compose主机名。

本机合成资源工具 `python -m alpha_radar.event_evidence_observer.resource_verify --seconds 60 --output <new-file>` 使用5000条合成过期证据及每秒BTC/ETH各1条消息。没有数据库或网络，不生成历史研究收益，不证明真实生产RSS/P95/行情连续性。资源原始报告另存于本次研究目录。

后续受限环境验收须提供：2秒真实轮询间隔、所有query_ns的P50/P95/max（含空结果）、锁等待、cgroup CPU/memory.current/peak、网络收发、各目录字节增长、80%和满额动作、SIGTERM/崩溃重启、自然普通/强信号覆盖、时间探针及原始输入清单。P95目标<100ms；未达标提交证据与最小方案，不自行改生产索引。

未解决：专用只读账号未创建；真实资源/长期稳定性未验收；当前仅有限运行入口；完整窗口容量未保证；源总体不含未持久化评估；精确提交时间和平台请求未知；公开指数与实际平台定价等价性未证实；无真实订单核验。所有既定独立验证继续保持未揭盲。
