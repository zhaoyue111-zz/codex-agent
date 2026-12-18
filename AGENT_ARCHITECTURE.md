# Research Agent architecture

工作目录：`/home/ubuntu/zy/codex-agent`。Agent 源码与命令、专属配置和状态统一放在该目录下。
本次未运行 CUE-SFDA 或其他真实模型。旧实验仅迁移、保留，不自动转换或恢复训练。

## 控制与数据分层

- `lab.py`：scheduler、worker、派发日志、进程锁、恢复、预算和完成合同调用。
- `research.py`：内容寻址版本库、实验 registry、依赖引用、统一分析审查、独立白名单 exporter、证据合同、研究记忆。
- `paths.py`：统一位置。默认 Agent 配置为 `private-config`，状态为 `runtime-state`。隔离测试可通过 `CODEX_AGENT_HOME`（兼容 `CODEX_LAB_HOME`）指向测试目录。
- 用户项目保留其原位置；不对其 Git index、HEAD、暂存区或未提交修改进行操作。
- `runtime-state/history-data/projects` 是新历史运行存储目标；`runtime-state/legacy-runs/CUE-SFDA-Stage1-codex-lab` 保存迁移来的 9 GB CUE-SFDA Agent 运行目录。原工程路径保留兼容符号链接。`private-config` 保存本机私有设置。均被 Git 忽略。另一个原 45 GB history-data 迁移副本在本机复核时缺失，Trash 中只剩 `.trashinfo` 来源记录。
- 每个任务 root 下：`code_versions/<sha256>` 保存代码；`runs/<project_slug>/<task_slug>/<experiment_id>/attempt-N` 保存运行输出及权重；`artifacts/<project_slug>/<task_slug>/<experiment_id>/attempt-N` 保存科研白名单产物。
- `round-*/job-*`、锁、PID、claimed、session、prompt、配置历史、scheduler state 仅存在于内部状态层。`runs` 也不是发布目录，只有 `artifacts` 可用于交付。

## 代码版本

采用等价于不可变代码快照的内容寻址实现，没有每实验整项目复制。版本 hash 覆盖允许的源码文件路径、内容 hash 和可执行位。脏文件和未跟踪源码一并记录；不 stash、不 reset，不丢用户修改。一次物化后，多个实验通过 `src` 符号链接共享只读版本。worker 启动前校验 manifest 和每个文件 hash，所有入口使用快照 cwd，旧 `project_cwd=true` 不再允许绕开隔离。

目录遍历会剪枝数据、权重、结果、引用库、缓存、隐藏目录；文件类型白名单和单文件默认 2 MiB 上限提供第二层保护。项目自定义排除项仍有效。需要超出白名单的构建资源时须明确修改快照策略；源码文件符号链接拒绝，目录符号链接不遍历。数据和权重必须用显式外部绝对路径。

项目配置可通过 `snapshot_include` 指定小型文本/配置资源。路径解析后必须位于项目内；数据、权重、checkpoint 路径及符号链接被拒绝。默认资源大小上限沿用单文件限制；更大文件必须提供 `allow_large: true` 和明确 `max_bytes`，超过该批准值仍会拒绝。dispatch 前读取资源并纳入内容 hash，缺失时任务不会进入训练。

文件权限为 0444/0555。这是可信同用户工作流下的防误写隔离，不是抵抗恶意同 UID 进程 chmod 的 OS 安全边界。检查不能阻止拥有同 UID 权限的恶意程序。若训练代码不可信，应额外采用只读容器挂载。

`index.json` 记录 owner 集合；活跃实验不能回收。默认所有代码版本保留，因为未提交代码无法从未来工作树重建。只有显式提供不可变归档路径和匹配 SHA256，并标记 rebuildable 且 owners 为空时才允许 GC。GC 不删除数据、缓存、权重、历史实验或用户源码。共享缓存按文件 hash、checkpoint hash、split hash、参数 hash 验证；释放引用不删除缓存。

## 实验与恢复

模型返回的每个 jobs 元素仍是 JSON 字符串，内容升级为：

```json
{"method":"K3","variant":"R5_ABC","seed":42,"hypothesis_id":"H3","params":{"learning_rate":0.001,"training_budget":100},"dataset_split_hash":"sha256-of-split","initialization_hash":"sha256-of-checkpoint","cache_dependencies":[]}
```

科研 ID 为 `K3_R5_ABC_seed42`。内部随机 round/job ID 不作科研结果目录名。registry 保存题目要求的全部字段以及 identity；相同 identity 的失败重试增加 attempt，参数、代码或来源变更必须使用新 variant，避免把不同实验伪装成重试。

Project 和 Task slug 从项目目录名/任务名规范化，也可配置为 `project_slug`、`task_slug`；内部 project ID 是项目绝对路径 hash。实验 identity 同时校验完整参数和代码 revision。CLI 支持 `experiments`、`experiments show ID`、`experiments compare ID ID`；重复 ID 可用 `project/task/experiment` 限定。

`dispatch.json` 在建立任务前落盘，派发崩溃后用同一内部 owner 重入，不重复增加 attempt。worker 锁和 claimed 防止启动重复进程；被中断实验记录失败，重新调度增加 attempt。不会假定退出码 0 就完成研究。恢复训练断点的读取由任务入口实现，Agent 保留每次输出目录；不会自动加载未知格式权重。

## 三种任务与合同

- benchmark：预定义矩阵；配置矩阵外的补充任务被拒绝。
- optimization：验证指标目标可触发停止搜索，但仍需完成研究交付合同。
- research（默认）：忽略任意 target 作为完成依据；预算到期或空 jobs 只能申请完成，不能绕过合同。

合同核对实验矩阵终态、评估、消融、失败分析、假设判定、最终分析报告、每个 attempt 的导出。要求 `analysis_report.md`、`ablation_report.md`、`failure_report.md`、`hypothesis_report.md`。全部失败也能提交完整负结果报告，解释哪些评估无法完成及原因；不将失败隐去。

`completion_evidence.json` 中每个键 evaluation/ablation/failure_analysis/hypothesis_testing/final_report/export 是任务 root 内证据路径数组。`hypotheses.json` 将 H1 等映射到 status（supported/not_supported/inconclusive）、evidence 路径和解释。证据必须存在，成功实验的分析接口完整且没有未解决配置不一致。机械校验只证明文件和声明一致，无法替代科学结论的人工质量评审。

每轮报告展示全部 attempt、事实、未决问题、post-initialization peak、共同异常以及共同观测 step 上的曲线。不比较不同最终 iteration 的名次。相同 best checkpoint hash 被明确提示。因果结论默认空，假设默认未验证；领域机制判定必须由任务证据支持。

## 统一分析接口

入口默认 `train.py`、`evaluate.py`，可配置 `stages`。环境 `LAB_DIR` 是独立 attempt 输出，`LAB_CODE_REVISION` 是版本。需要 checkpoint 的任务设置 `require_checkpoint=true`；核心不强制所有科研任务产生训练权重。

`validation.json`：任意任务定义的有限数值指标字典。
`analysis.json` 必须包含：

```json
{
  "actual_config":{"method":"K0","seed":42,"dataset_split_hash":"split","initialization_hash":"init","learning_rate":0.001,"training_budget":2},
  "curve":[{"step":0,"score":0.7},{"step":1,"score":0.6},{"step":2,"score":0.65}],
  "validation":{"score":0.7},
  "checkpoints":{"best":{"path":"/absolute/best.ckpt","sha256":"hash"},"final":{"path":"/absolute/latest.ckpt","sha256":"hash"}},
  "sample_metrics":[],
  "actual_budget":{"optimizer_steps":2},
  "diagnostics":{"loss":0.2,"gradient_norm":0.001}
}
```

curve 必须覆盖完整评价轨迹（step 0 为初始化）。核心自动生成 curve.json、analysis_review.json，核对实际方法和来源、学习率、预算、有效步数。领域任务负责提供逐样本/区域指标与诊断；核心不硬编码 Dice。诊断可提供 supervision_not_increased、unexpected_gradient_reweighting、foreground_expansion、wrong_split 等任务检测标志。复杂统计、模块梯度归因和诊断真实性由领域适配器提供，核心不会从 best 值推断机制。

`analysis_engine.py` 提供训练前后、post-initialization peak、最终值、峰值 step、稳定性、预算和共同 step 对齐分析；实验 compare 检查 split、初始化、seed、版本、指标定义和训练配置。共享异常汇总为观察事实、证据、候选原因、缺失证据与最小诊断。`analyzers/segmentation.py` 是可选领域插件，只使用 train/validation 样本指导分析，显式统计 test 记录数量但不将其用于决策。它汇总 Dice/mIoU/HD95/ASD、Precision/Recall、FP/FN、前景量、空预测、质量/病灶/区域分组和成对初始到最佳变化。插件只报告输入数据，不能从不完整统计推断因果。

缺失产物进入未完成合同和下一轮上下文，自动执行已有日志的轻量审查；无法从现有数据恢复的证据需明确补充计划，不猜造数据。

## 补充实验与长期记忆

补充 job 必须含 supplemental：question、observations、hypothesis、variables、control、criterion、budget（正数）、completion_impact、round、selection_split=validation。最多 6 项、3 轮。矩阵之外的实验必须附计划，benchmark 禁止扩展。预算仍受原 max_searches/max_rounds 约束。独立测试集不进入自适应决策；此规则依赖任务正确声明 split，Agent 无法识别虚假重命名的数据集。

每次模型调用读取 hypotheses.json、experiment_registry.json、findings.md、failed_approaches.md、unresolved_questions.md、next_decisions.md，包含 session rollover 和模型切换。模型通过 `research_updates` 返回文本更新，JSON 文件用 JSON 编码字符串传递，scheduler 验证字段后写入。Markdown 采用追加以保留历史。`public_artifacts.json` 只能在确认相应报告为聚合内容且不含敏感信息后声明；未声明的自定义报告不会导出，合同也不会完成。

## 导出与提交

exporter 只导出指定配置、数值指标、曲线、诊断、消融、分析报告、图和代码版本信息。权重只导出路径/hash；不复制权重、数据、特征缓存、PID/锁/调度状态。符号链接和大文件拒绝。逐样本原始数据不直接导出，analysis_review 去除 raw data。图须有 public_artifacts.json 声明 aggregate_only=true、contains_sensitive_data=false。任务适配器仍负责对自由文本、CSV 和图像内容进行去标识化，白名单不能证明内容不含隐私。

提交前运行 `python3 staged_guard.py` 检查暂存 blob 大小与禁止类型；该工具不自动 git add 或提交历史目录。

结构化导出会拒绝符号链接、越界文件、超过 10 MiB 的普通产物、疑似病例标识和机器本地/数据路径；配置中的绝对路径转为 hash。图表和自由文本仍需逐文件在 `public_artifacts.json` 声明聚合且不含敏感信息。权重仅保留位置与 SHA256。`codex-agent storage status|inspect` 显示代码版本、引用、runs、checkpoint、缓存和内部状态空间；`storage gc` 默认只列清单，只有显式 `--execute` 才执行已验证且无引用的可重建快照回收。历史结果和权重不在 GC 清理范围。

## Codex 与 FlClash 生命周期

Python scheduler 常驻；模型阶段通过 `ProxyManager.acquire()` 获取共享锁与活跃租约，启动或接管 FlClash 后验证 loopback 联网，再运行一次 `codex exec`/`resume`。Codex 及进程组退出后释放租约；最后一个租约释放时才按模式正常退出代理。训练和评估不调用 Codex，也不持有代理租约。

`proxy.mode` 支持 `managed`、`shared`、`dedicated`，默认 `managed`。managed 明确授权接管手动 FlClash；shared 不接管/关闭人工实例；dedicated 拒绝未知占用端口，只接受 Agent 可确认的实例。空命令使用 bundled `flclash_control.py`，`stop` 表示暂停代理，`quit` 表示退出应用。owner 记录 PID、启动时间、exe、boot ID 和监听 socket inode；释放前重读身份。控制器退出还检查 GUI、FlClashCore、7890 监听端口和 Agent systemd user service。活动 TCP 连接可被观察为忙，但无法可靠归属所有外部客户端；managed 日志记录此限制和授权接管策略。`restart_for_next_codex: true` 在下一次模型阶段自动启动；`keep-on` 可人工要求保持开启。

```yaml
proxy:
  enabled: true
  mode: managed
  url: http://127.0.0.1:7890
  close_after_codex: true
  restart_for_next_codex: true
  builtin_control: true
```

旧 `exclusive_shutdown: true/false` 继续解析为 managed/shared；移除旧字段并选定新模式后，实例的授权与生命周期语义更清楚。managed/shared/dedicated 切换不会靠端口号接管旧实例，managed 明确设置后才会登记人工启动实例。

## 兼容与迁移

见 `config.research.example.json`。复制示例后配置真实项目、矩阵、指标、split/checkpoint hash。旧 `{}` 参数组会安全暂停，需要转换为显式 spec。旧项目直接 cwd 写文件需改为 LAB_DIR；输出不可写代码版本。旧配置的 domain metric 可继续使用，但 research 不再以 target 完成。

历史目录目标是 `runtime-state/history-data`，但原 45 GB 迁移副本当前不可见；不得假设它已成功归档。CUE-SFDA 的 9 GB 历史运行位于 `runtime-state/legacy-runs/`，原路径为兼容符号链接。恢复前需核验有效副本、建立迁移映射，补齐 registry、分析和合同。本次没有启动历史任务。命令入口位于 `/home/ubuntu/zy/codex-agent/bin/codex-agent`。
