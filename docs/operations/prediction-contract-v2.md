# 量化预测契约 v2 与恢复运行

本批源码候选：天璇v2.0.57；生产仍天璇v2.0.56、天玑v1.0.14。下述v2.0.57校准行为已在隔离镜像验证，尚未切换生产。部署结果、真实校准状态见仓库根 STATUS.md；本文件描述操作与语义。

正式量化主张使用预测起点的现实 global_composite 作为基准，取全部100次 MC 的第3个月样本，分别存上涨、下跌、中性三事件。上涨严格大于基准+5，下跌严格小于基准-5，中性包含两个端点；概率=对应计数/N。两年末值与聚类路径概率用于情景展示。

截止日期为生成时刻转换到 UTC+8 后加三自然月的目标日期（月末按目标月最后一天裁剪），当天23:59:59存为UTC时间。验证取该业务日期最后有效、有限观测；缺当日值等待数据，不拿旧值代替。Brier=(p-y)^2，观测数值保留在 outcome_value，二元 y、原值文本与证据来源/hash在 evaluation_metadata。

同一批三事件共用 run_id，不能把三条记录当作三个独立试验。CLI报告按方向、Agent参数/引擎、GRV权重分池；量化调权暂未启用。既存传播路径反哺仍由 verify_hypothesis 管理。legacy量化原声明、概率、日期及旧评分保留，不按新规则补写评分。

Agent三参数与实际派系覆盖快照/hash、引擎/config/souls/模型路由/seed签名在agent_calibration；派系覆盖同时用于预测。calibration_version_id 仍是GRV权重版本，grv_weight_identity_role 明确它只是存档时活跃版本，不能据此证明历史观测的生成权重来源。

v2.0.57源码要求完整完成全部请求步数且至少50步、无中止，随后A/B/C守卫通过且训练一致性≥60分，冻结门槛不变。缓存v19在 /app/output/calibration_cache.json，要求精确版本、同签名、质量完整、0≤年龄<7天。通过才原子晋升；失败文件单独保存，不覆盖合格缓存。连续3次LLM无有效响应停止校准，同签名失败冷却24小时；校准使用流式、读取时限90秒、应用尝试1次、总预算180秒、SDK自动重试关闭；总预算在数据块之间检查，读取阻塞可使墙钟再延长最多90秒。其他LLM调用保留原默认设置。缓存命中复用原时日证据，不刷新校准时间。

人工诊断后可执行 docker exec macro-sim python3 run.py --run --retry-calibration 重新校准一次。自动失败会写 output/prediction_status.json 为 blocked_calibration；这代表保护生效，不能宣称预测质量恢复。分数是训练拟合诊断，不是准确率。

快速预测、强制全激活与政权情景参数走沙盘，只写 /app/output/sandbox。嵌套LLM调用、数据库记账、正式存档和通知均被阻断。直接调用存档钩子也有相同守卫。

两个镜像在仓库根构建：docker build -f macro-sim/Dockerfile -t macro-sim:latest .；天玑对应 -f macro-ji/Dockerfile。组件目录 docker compose build 的 context 为 ..。根 .dockerignore 明确允许构建输入，运行数据、Git历史与凭据不入上下文；requirements.lock 固定本批前生产依赖。

受控发布先备份 tianji schema+数据并在隔离PG真实恢复，再用天玑候选执行 python3 tianji_db.py 加三个 nullable JSON/版本列。旧行不回填。先更新验证镜像，再启用预测镜像。回滚恢复 pre-codex-20261129 镜像标签；增量列和新数据保留，不DROP/整库覆盖。若回退旧写端，应保持预测暂停，避免继续产生旧口径量化主张。

11-29已发布批次证据：S:/_codex-audits/world-sim/20261129-core-implementation/。11-30源码候选证据：S:/_codex-audits/world-sim/20261129-overnight-calibration/；完整校准/五seed验收和后续工作见../calib/calib-2026-11-30-overnight.md。

完整训练守卫通过后，使用同一最终参数、同一50月窗口与冻结基线执行五seed独立R4验收；缺失或失败证据阻断正式预测。缓存签名绑定验收脚本和基线。
