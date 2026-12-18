# Test report

2026-12-17，所有训练/评估均为模拟 Python fixture，无真实 CUE-SFDA、GPU 模型或数据运行。

`python3 -m unittest discover -v`：51 tests passed。包括原 CLI、代理 stub、SMTP mock、并发门锁、stop/resume、quota、配置热更新，以及 20 项研究架构测试。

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

额外检查：`python3 -m py_compile *.py`、`git diff --check`。PyCharm build API 尝试失败，因为 IDE 只打开 CUE-SFDA 工程，没有打开迁移后的 Agent 工程；没有为此操作无关工程。Python 编译和模拟测试已独立完成。

快照测量：`python3 measure_snapshots.py`，输出 snapshot_benchmark.json；仅在合成 fixture 上比较旧 copytree 算法与新版本库。历史复制耗时不可得。新实现减少副本数量和字节数，小文件样本的总耗时并未减少。

旧回归初次发现并已修复：offline 配置路径失效、日志流变量覆盖输出目录、初始化低磁盘处理和进程消失时代理检测异常。旧测试的项目 cwd、匿名 jobs、target 即完成假设已更新为新契约，未跳过测试。

局限：测试验证机械合同和恢复行为，不证明科研结论正确；没有执行真实模型训练、恶意同 UID 写入攻击或领域特定统计检验。通知测试使用 SMTP mock，代理测试使用 localhost stub。
