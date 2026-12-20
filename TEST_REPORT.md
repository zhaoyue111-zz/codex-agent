# Test report

## 2026-12-20 Mihomo controller direct opener

`MihomoController` now uses its own `build_opener(ProxyHandler({}))` for every controller request. This leaves global urllib configuration and the process proxy environment untouched, while preserving loopback validation, bearer authentication, request timeout, and sanitized errors. A real ephemeral loopback HTTP server regression sets invalid uppercase/lowercase `HTTP_PROXY` and `ALL_PROXY`, clears `NO_PROXY` and `no_proxy`, and verifies `/proxies` GET plus node-selection PUT succeed directly. It also checks the global opener is unchanged and the test's proxy environment is restored. Focused `test_mihomo_control.py`: **12 passed**. Full regression: **168 passed, 6 subtests passed in 43.91s**. No live FlClash controller, real proxy switch, model call, SMTP send, or research training was used.

## 2026-12-20 `48d95d9` Mihomo delivery and unattended mail retry

从提交 `48d95d9` 独立本地 clone 到 `/tmp/codex-agent-clean-48d95d9`，确认 checkout 工作树干净，`git ls-files` 包含 `mihomo_control.py`、`test_mihomo_control.py` 和 `test_model_recovery.py`。在新建 Python 3.14 虚拟环境中按 `requirements-test.txt` 安装 PyYAML 6.0.3、pytest 9.0.3 及其声明的传递依赖。完整回归：**167 passed, 6 subtests passed in 43.56s**。第一次受限环境运行中 14 个既有代理生命周期测试因系统禁止创建 loopback socket 失败；在允许本机测试 socket 的执行环境从同一干净 checkout 重跑后全数通过。测试 socket 都由本地 stub 使用。

新增 Mihomo controller stub 覆盖日/新加坡别名、组和 DIRECT/REJECT/套餐过滤、嵌套 selector、OpenAI/ChatGPT 规则与活跃连接链、主动延迟请求及编码、无效/超时延迟排除、按延迟尝试、目标 HTTPS/TLS 检查失败后切到次优节点、全部候选失效、controller 不可用和活跃 Agent lease 时推迟切换。网络恢复测试覆盖 stderr/结构化 WebSocket/TLS 故障、原 session resume、安静长任务完成、调用 deadline、用户 STOP、quota、auth、schema、外部 SIGKILL 和有 OOM 证据的终止。

邮件回归覆盖旧 `private-config/mail-to` 回退和当前配置优先级、`python -I` 独立入口、临时配置隔离的子进程状态检查、doctor 临时 mail 状态、terminal 事件去重、SMTP 失败后的持久退避补发、单例锁和独立重试上限。通知发送均用 SMTP mock；没有真实发信。调度启动/恢复和最终通知、暂停时由脱离任务进程的单例派发器继续有限重试；地址缺失进入 `notification_not_configured`，密钥环不可用进入有退避的 `retry_wait`，SMTP 失败为 `send_failed`，服务器接受后记录 `smtp_accepted`。

2026-12-20 最近一次 `model_killed` 的历史日志显示调用在运行 3600 秒后以 `-9` 结束，此前有 TLS EOF 与 WebSocket 连接错误；当时没有足够分类证据，所以不能直接归因为网络。未收到邮件的可核原因是当时当前配置目录的 `mail-to` 不存在，收件地址只在旧 `private-config/mail-to`；旧解析路径只查当前配置目录，因此既未建立对应持久队列事件，也没有 SMTP 尝试。此次保留并测试了旧路径回退，状态记录会列出实际检查路径。

README 的控制接口状态已统一为：本机配置中保存 loopback controller `127.0.0.1:59903`，但 FlClash 当时停止，故未验证 API 可用性、节点延迟、目标连通或实际切换。此次 controller、网络恢复及 mail 行为验收全为 stub/mock；没有真实 Codex 请求、真实训练/评估、真实 SMTP 或对用户当前代理进行切换。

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

## 2026-12-19 外部运行目录、监督和日志回归

开始改造时先保存了现有回归状态：在排除冻结研究快照前，裸 `pytest` 会递归收集 `runtime-state` 中的历史测试副本并产生约 167 个收集错误；加入 `pytest.ini` 的收集边界后，改造前起始套件记录为 10 个失败。历史目录本身未更改。测试路径改为临时目录，避免把模拟任务写进 Agent 源码树。

最终 `python -m pytest -q`：**115 passed in 36.37s**。附加定向回归：`test_log_reader.py` 10 项、`test_maintenance.py` 8 项、`test_migration.py` 9 项均通过。`python -m py_compile *.py`、JSON 解析检查及 `git diff --check` 均通过。

新增模拟回归包括：超过 16 KB 的单条 Codex 消息、JSONL 半行和跨块中文、日志轮转/截断/同 inode 更长改写、Codex 结构化最终回复显示 analysis、命令与 stdout/stderr 关联、默认来源分辨；外部数据根与快照库全链路、同项目跨任务快照共享、源码改变产生新 revision；旧任务 dry-run 无写入、锁阻止迁移、stage 与发布后的中断恢复、逐路径校验、owner 合并和不覆盖新 current 指针；结构化 job 纠错不派发、research_updates 原子更新、上下文预算与证据路径、混合/旧式 session rollover；监督 STOP/锁/故障指纹/网络与额度等待、隔离维护补丁失败暂停，以及维护补丁不改科研评价模块、不删除旧测试断言的检查；还有已有并发、GPU 门控、代理 stub、stop/resume、不可变快照、完成合同与发布白名单回归。

实际执行 `bin/codex-agent doctor`，只读检查通过，发现本机 `codex-cli 0.177.3` 并成功读取 `--version`、`exec --help`、`exec resume --help`。未执行 doctor 的 `--smoke`，没有真实 Codex 模型调用、GPU 训练或评估、科研数据运行、历史迁移或真实代理生命周期切换。模拟测试不能替代这些真实运行验收。

## 2026-12-19 a69c03a 兼容性定向修复

先新增并确认两项回归按旧实现失败：旧 Registry attempt 缺少输出路径时在恢复中触发 `KeyError`；迁移后的默认日志视图漏掉仍位于任务根目录的 `round-*/job-*/train.log`。修复后 `python3 -m pytest -q`：**137 passed, 6 subtests passed in 42.78s**。`python3 -m py_compile agent.py lab.py research.py test_migration.py test_focused_regressions.py` 与 `git diff --check` 通过。

功能失败：无。环境依赖失败：无。

兼容回归覆盖旧 dispatch journal 重放、从实际 job 路径补齐旧 Registry 并持久化、重复恢复不增加 attempt 且保留已有输出；迁移后根目录与 `.internal` 的 scheduler、worker、train、evaluate、Codex 日志可由默认视图、来源筛选、raw 和 follow 读取，物理文件别名只显示一次。现有 focused 回归还覆盖同名/slug/长名称实验路径隔离、改显示名后的 attempt 路径、新布局完整模拟结题、递归 strict schema、prompt 最终预算、不可恢复故障首次暂停、raw 长输出和 reader 清理。

真实科研训练/评估、真实 Codex 调用、真实历史任务迁移以及真实代理生命周期均未执行；本轮迁移和任务恢复验证只使用临时模拟目录与模拟输出。

## 2026-12-19 JSON Schema 请求错误修复

新增回归先复现 `supplemental.selection_split` 因缺少显式 `type` 而不兼容 strict JSON Schema，以及 `invalid_json_schema` 被误送入回复纠错循环的问题。修复后 `python3 -m pytest -q`：**139 passed, 6 subtests passed in 40.93s**；`python3 -m py_compile lab.py protocol.py doctor.py test_lab.py test_research.py test_doctor.py` 和 `git diff --check` 通过。功能失败：无；环境依赖失败：无。

schema 回归递归访问真实 schema 的 `properties` 值、`items`、可空对象及组合分支，并检查每个 `const`/`enum` 节点都声明兼容类型。错误处理集成回归使用模拟 Codex CLI 的服务错误事件，确认保存原始 `param`/`path` 到暂停详情，立即以 `agent_configuration_error` 暂停，不增加重试或回复修复计数，也不进入额度等待。doctor 的模拟 smoke 回归确认调用构造器传入生产 `schema.json`。真实 `codex-agent doctor --smoke` 未执行，真实 Codex 请求和服务端接受情况仍未验证。
