# 离线冷却机制对照

cooldown_mechanism.py复用现有run_probe和run_probe_acceptance，不是正式预测入口。
只在无网络的隔离生产测试镜像中运行；输入只读、output独立、NTFY_URL为空。
需把生产容器自身的冻结baseline_v2030b.json复制到独立output，保留真实config/souls目录。

参数：state为default/production/high-score；variant为baseline/hold-only/monthly-ease/combined；window为latest/previous-month/holdout。
非default从只读/params/<state>.json取agents；参数来源和hash必须另记录，production这个标签不保证参数是当前自然运行的结果。

一次脚本运行包括五seed完整50月主探针和既有EASE子探针，再跑冻结read-only验收。
进程退出0只表示实验执行成功；模型资格必须读取experiment_summary.json中的r4_verdict/acceptance_exit。
脚本使用实验cache20且production_eligible=false，不读取/晋升正式缓存，不允许LLM调用。

本轮复现命令及固定工件在S:/_codex-audits/world-sim/20261201-cooldown-mechanism/；完整结果/后续方案见docs/calib/calib-2026-12-01-cooldown-window.md（仓库根）。
run_matrix.py含本轮07:45启动截止，不是可无限续跑的调度器；下一轮需明确新的窗口和快照，不能覆盖本次目录。
