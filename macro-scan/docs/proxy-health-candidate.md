# 代理断流健康候选（仅隔离分支）

## 2026-12-31正规发布适配

新源码候选3.8.99/1.11.55，不部署。FixedHTTPProbe仅允许loopback或可信optim_config.PROXY_URL显式配置的无凭据/有效协议/原端口主机，不读待检policy作允许名单；无配置fail-closed，双live/hold/路由证明和端点约束不变。原52项＋T53/T54后端54项已过。

原R3.1功能已发布，源码推送曾被固定机器地址门禁阻断；本修复不关扫描、不加放行，正规预推送范围见根PUSH-DISCIPLINE，最终树秘密/文件名全量、未持有提交逐个检查、真实远端基线不可验证就阻断。新代码/门禁须TRAE独审后推独立分支。生产3.8.98、原候选/blocked现场保留，前端1.11.55源与原399/build复用，不模型/机场/补采/预测操作。

## 2026-12-30 R3.1：成功发布原因码

当前新树opencode/publish-reasons-20261230，候选3.8.98/1.11.55。原R3在TRAE 11:13独审PASS附1非阻塞Minor：Yahoo每轮collect先读旧值算change_pct，成功发布后仍残留previous_good_preserved原因。

本修正只在同generation成功发布的原子update清previous_good_preserved/preserved_provenance_unverified，保留fetch/quality等其他原因，失败保留旧值与时间证据不变。原T01–T50保留，增T51实际Yahoo成功main/HTTP fake及T52发布顺序/选择性清理/失败/旧generation；反向新52×原R3原50过、新2红，正向最终结果见implementation/publish-reasons-r31/REPORT.md。前端全部字节与R3相同，复用399/build而不声称新复跑。

旧R3源码/完整30文件/manifest/tar/PASS审稿不改，新R3.1需独审；非冻结R4修改，生产/机场/模型/通知/补采/预测均不动。

## 2026-12-30 R3 Minor收口

当前树opencode/minor-closeout-20261230，候选3.8.97/1.11.55，从R2归档重建；旧树/旧审稿/失败结果保留。最终50项后端、399项前端及build结果/manifest见审计implementation/minor-r3，不以拟定计数冒充已通过。

1. enabled时必须写实际启用时点activated_at（带时区，禁止未来）。无效配置不启用新Recorder/Monitor、watchdog WARN；正常初次/重新启用旧汇总有10分钟宽限，过后无本次完整汇总CRIT。read_summary拒绝早于activated_at的旧汇总。
2. 状态转换同次原子写pending_events，发送/汇总前崩溃可恢复；复用notification_state ACK去重，未知/失败最多2次/事件，ACK后清队列崩溃不会重复发送；每周期最多1事件。sender禁用是明确终态并清队列，未来允许出站不补发禁用期历史事件。hold抑制队列且不发通知；没有exactly-once或手机实收保证。
3. 原load_previous_good的谓词/年龄限不改，只在真实接受返回前标preserved/previous_good_preserved；pending失败结束为not_published。缓存不提升本轮fetch/publication/last_good；没有旧产物绑定时source_as_of与provider标志未知。遥测失败不改变业务返回契约。
4. news2–4h保持unknown并补延迟原因/UI，4h仍stale。Recorder固定optim_config.DATA_DIR（用于feed根，crypto等子目录不能直接当根）；当前运行一致，自定义FetcherBase.data_dir不自动移动健康根，部署时须核路径。GDELT no_new可能无新槽，保守unknown，不把默认最近1小时当断流补采。

仅隔离修订与审批清单，无真实HTTP/ntfy/模型，生产/代理/R4/预测不动。R3必须重新TRAE独审，旧P1或R2回执不代替新包PASS。

> 当前R2树opencode/provider-time-20261229仅补上游时间证据；候选3.8.96/1.11.54，旧树/旧报告保留。provider_time_present绑定已发布产物，False/未证不输出source_as_of，缓存不被后续失败标志覆盖。T01–T38保留，新增T39–T42；4项Minor另列待办，未部署。

- 分支：opencode/proxy-health-20261228；基线4c1b892；候选macro-scan 3.8.95，未合并/部署。
- 方案：`S:/_codex-audits/world-sim/20261228-opencode-proxy-degradation/PLAN.md`＋`PLAN-ADDENDUM-v0.2.md`；38项离线计划。
- 测试与结果：同审计目录`implementation/`；各轮结果保留，最新完整结果/manifest为准，不拿第一次38通过覆盖后来失败。

## 运行边界

配置模板enabled=false、operator_hold=true、active_probe=false；allow_live_requests/allow_live_notifications均false。候选I5 job明确--dry-run，无真实探测/通知。未来要出站，CLI必须显式--allow-network且不带--dry-run，策略也必须允许；即便允许，仍受人工hold、PROXY路径证明、请求预算和worker墙钟限制。当前没有批准这些真实出站或部署。

现有58个任务的频率、进程退出码、原业务JSON/缓存语义保持。Telemetry错误只影响新健康状态；原数据不因监控失败被删除/改为0。每源文件只记录枚举、数值和时间，不存URL参数、headers或密钥；汇总独立于observability日快照。

FetcherBase的开始/取数结束/发布钩子处理collect内和main后的发布；generation防旧轮覆盖，实际文件与该轮payload不符标冲突。单文件健康记录缺失/坏schema、新轮已触发但无记录、汇总陈旧均不能补成健康。

除新闻现有2/4h规则，未核内容时效保持unknown并显示原因，不把缓存48h/采集频率/事件保留窗当内容fresh阈值。GDELT0事件可有效、派生updated不证取数成功；Yahoo/OpenSky回退now不代表真实源时间。算法/R4/模型不改。

## 验证限制

- 38项为聚焦离线测试：跨进程锁、崩溃释放、状态/回执/预算、基类接入、源入口反向/正向等；不是实网恢复、完整源业务精度或生产发布验收。
- 已核选定的3个旧test_fetch*/test_sanctions文件在Git工作区和NAS均为空，不能称“旧回归通过”；两个现有依赖镜像没有pytest，本轮不安装替代环境。
- Yahoo Git fixture LF与运行区CRLF归一字节/AST相同；分别记录hash，不改原运行文件来凑对拍。
- API/UI追加字段，控制台进程绿勾不替代数据健康；实际前端测试/build结果另列，不拿静态源码代替浏览器验收。
- 实际代理路径/ntfy实收/流量计费仍未核，P2补采/按源熔断/机场或PC配置不在本候选实施范围。

通过后仍须TRAE代码独审和用户发布Gate。中央question不标resolved，生产预测不恢复；本候选的VERSION不是生产版本。
