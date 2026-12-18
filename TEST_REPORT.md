# Test report

2026-12-18 最终复核：所有训练/评估均为模拟 Python fixture，无真实 CUE-SFDA、GPU 模型或数据运行。`python -m pytest -q`：68 passed。

静态检查：`ruff check` 覆盖 Agent 调度、研究分析、代理、存储、领域适配器及测试文件，全部通过；`python -m py_compile agent.py lab.py research.py proxy_manager.py flclash_control.py offline.py storage.py analysis_engine.py analyzers/*.py` 通过；`git diff --check` 通过。`config.yaml`、私有旧版配置经默认值兼容处理、`config.research.example.json` 均通过解析和 `lab.validate_config()`。

FlClash 本机只读检查：找到用户手动启动的 `/usr/share/FlClash/FlClash`（PID 1655553）及其 `FlClashCore`（PID 1655651），并确认后者拥有 `127.0.0.1:7890` 监听；systemd Agent unit 为 inactive。由于这是当前人工启动且正在监听的代理，未执行真实 quit/start 往返，避免中断用户代理。因此真实 FlClash 退出、Core 完全退出和下一次真实启动尚未验证；以下生命周期结论来自 stub 自动化测试。

本轮新增 17 项代理、快照、存储、身份、分析、schema 及进程组测试。它们覆盖 managed 手动实例接管、shared 保留、dedicated 退出并重启、dedicated 拒绝手动实例及只启动一个 Agent 服务、租约并发、失败/配额释放、scheduler SIGTERM 后 Codex 租约释放、源码版本共享和隔离、未跟踪文件及显式资源、资源越界/超限拒绝、安全 GC 与符号链接保护、attempt 重试和 identity 冲突、K0/K1/K3/K5 共同初始化退化、不同训练长度共同 step 比较、分割 test split 排除、占位报告拒绝、planned/actual 配置导出、strict response schema 及 Codex 子进程组清理。

基线回归由原有 51 项扩展至 68 项。包括 CLI、代理 stub、SMTP mock、并发门锁、stop/resume、quota、配置热更新和研究架构测试。

| 要求 | 覆盖 |
|---|---|
| 同版本共享、代码修改隔离 | test_shared_version / test_dirty_isolation |
| 同名重试、进程中断、派发中断 | test_retry / test_crash_and_repair / test_dispatch_journal_recovery |
| 安全清理、缓存引用、磁盘不足 | test_safe_gc / test_cache_binding / test_disk_pause / test_relocated_store_and_disk_pause |
| 同最佳值不同曲线、公平长度 | test_same_peak_different_trajectory / test_unequal_lengths |
| 缺报告不得结束 | test_contract_requires_report / 原 CLI 的 completion_incomplete 断言 |
| 白名单、内部状态隔离 | test_export_whitelist / test_symlink_export / test_worker_end_to_end |
| 失败可见、全失败负结果 | test_all_failed_report / test_complete_negative_contract |
| 补充上限、research 不按 target 结束 | test_supplement_limits / test_research_target_not_completion |
| managed/shared/dedicated 代理生命周期及重试启动 | test_managed_adopts_manual_and_quits / test_preserve_manual / test_dedicated_starts_quits_and_restarts |
| 当前运行者隔离、并发租约与替换检测 | test_parallel_agents / test_shared_crash_recovery / test_replaced_listener_not_stopped |
| 外部快照资源审批和路径边界 | test_shared_version_dirty_source_and_explicit_resource / test_oversize_and_data_checkpoint_resources_rejected / test_symlink_escape_rejected |
| 安全 GC 与实际负结果分析 | test_gc_only_reclaims_verified_unreferenced_snapshot / test_gc_rejects_symlink_escape / test_simulated_cue_k0_k1_k3_k5_common_initialization_and_decline |
| 分割 test split 不参与训练决策和空报告拒绝 | test_segmentation_adapter_excludes_test_split / test_repetitive_empty_report_does_not_satisfy_contract |
| Codex 进程组退出检查 | test_drain_waits_for_codex_descendants / test_training_repair_and_wake / test_quota_wait |

额外检查：`python3 -m py_compile *.py`、`git diff --check`。PyCharm build API 尝试失败，因为 IDE 只打开 CUE-SFDA 工程，没有打开迁移后的 Agent 工程；没有为此操作无关工程。Python 编译和模拟测试已独立完成。

快照测量：`python3 measure_snapshots.py`，输出 snapshot_benchmark.json；仅在合成 fixture 上比较旧 copytree 算法与新版本库。历史复制耗时不可得。新实现减少副本数量和字节数，小文件样本的总耗时并未减少。

旧回归初次发现并已修复：offline 配置路径失效、日志流变量覆盖输出目录、初始化低磁盘处理、代理共享锁释放顺序、旧配置新增默认值兼容和进程消失时代理检测异常。测试 fixture 的私有配置/状态位置已对齐当前路径；项目 cwd、匿名 jobs、target 即完成断言已更新为新契约，未跳过测试。

局限：测试验证机械合同和恢复行为，不证明科研结论正确；没有执行真实模型训练、恶意同 UID 写入攻击或领域特定统计检验。通知测试使用 SMTP mock，代理生命周期使用 localhost stub。本机人工 FlClash 当前正在监听，因此没有强行执行真实退出测试。
