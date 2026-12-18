# Agent source audit

日期：2026-12-17。审计对象为真实 Agent 源码；lab.py 1008 行、agent.py 430 行。它与 CUE-SFDA 历史运行中的嵌套 lab.py 比较一致。嵌套副本属于历史实验，不覆盖、不删。Git baseline 保留改造前源码。当前仓库和全部 Codex-Lab 专属内容位于 `/home/ubuntu/zy/codex-agent`。

## 已确认问题与改动

| 模块 | 原行为 | 本次改动 |
|---|---|---|
| snapshot/workspace | lab.snapshot 无条件 copytree；initialize 一份 baseline；batch 每 job 一份 src | 内容寻址、代码白名单、同版本共享、只读、启动完整性校验；取消初始化 baseline 复制 |
| worker | project_cwd 可使用正在被修改的源码；配置依赖输出目录父路径 | 固定版本 cwd；LAB_DIR 与 LAB_STATE_DIR 分开；修复 offline 路径 |
| scheduler | metric target、空 jobs、预算耗尽直接 done | 独立完成合同；缺报告暂停；三种任务模式；派发 journal |
| ID/重试 | round/job 即结果名，缺研究 identity | registry 与 method_variant_seed ID；attempt 累积；冲突拒绝 |
| 状态 | 主要依赖 scheduler state、最近两轮 notes | 六种研究记忆每次重新加载，结构化写入 |
| 分析 | 固定四个医学指标，best 与退出码摘要 | 通用曲线接口、实际配置/预算检查、共同 step、共同异常、初始化后峰值 |
| exporter | 没有独立科研发布边界 | 固定白名单、逐样本 raw data 去除、权重位置/hash、图审批声明 |
| report | 固定医学表格，缺假设合同 | 全部失败 attempt 保留；事实/未决/证据；假设结论加载；不自动声称因果 |
| recovery | 锁/claimed 已防重复；派发中途无事务 | 保留门锁；新增 durable dispatch journal、owner 幂等登记、错误记录 |
| 磁盘/缓存 | scheduler 边界检查；快照和共享依赖缺保护 | 物化前空间预检；内容/语义 hash 绑定；owner 引用；保守 GC |

## 所有复制和删除调用

生产 `lab.py` 仅复制 task.md、AGENTS.md 两个小文本；snapshot 委托版本库。`research.py` 仅逐个复制允许源码文件到新版本、白名单文件到 artifact、明确报告到 reports。唯一 rmtree 在版本库 GC/未完成临时版本清理函数；目标只由版本库内部创建，不指向项目。GC 需无引用、明确可重建及归档校验。没有训练权重或历史结果清理入口。

`test_lab.py` 的 copytree 只复制小型模拟 fixture；`measure_snapshots.py` 的 copytree 专用于测量旧算法，输入为测试生成的 100 个源码文件。这两处不是生产调度。

## 实测与迁移

本机配置和运行状态同在本仓库目录下的私有忽略目录。最初 45 GB history-data 迁移副本后来在位置复核中缺失；`Trash/info/history-data.trashinfo` 尚存，但配套数据目录不存在。CUE-SFDA 工程内约 9 GB 的历史 `codex-lab` 运行目录已移至 `runtime-state/legacy-runs/`，原项目路径保留指向新位置的符号链接。原系统没有记录复制耗时，不能补造历史耗时。

模拟 6 实验/同版本，见 snapshot_benchmark.json：6 → 1 份；5,400,000 → 912,808 bytes；本机一次测量总耗时约 0.0161 → 0.0448 秒。小文件 hash 扫描成本高于复制时间，不能声称速度全面提升；重复复制字节下降，新存储按版本增长。

原主目录源码、zip、专属配置、代理状态、门锁、邮件队列及 launcher 均迁入统一的 `zy/codex-agent`。私有配置和 runtime-state 被 Git 忽略。CUE-SFDA 父仓库原有 staged additions 保持未提交；运行目录移动后原路径改为兼容符号链接，因此父仓库可能显示对应工作树变化。本次没有暂存或提交父仓库，也没有重新训练。

## 边界与后续审核重点

- 文件权限及启动 hash 是防误写隔离，不是恶意同用户程序的安全沙箱。
- 完成合同验证证据存在、来源和接口一致性，不自动证明科学论证正确。
- 领域模块须真实报告 per-sample 指标、梯度、监督数量、prediction hashes；缺这些数据时保持未验证，不能自动推断机制。
- 模型权重恢复格式由训练入口负责；Agent 不自动尝试加载未知权重。
- 导出自由文本/图像的隐私审核需要适配器与人工复核；没有声称通用内容隐私识别已解决。
- 历史 JSON 中绝对路径保留作为历史证据，恢复旧运行前需迁移映射；本次未批量改写历史记录。

## 2026-12-18 生命周期与科研流程复审

本轮重新沿 `agent.background → lab.run/schedule → worker → model/experiment → ProxyManager.acquire/recover` 调用链检查。代理租约释放顺序存在一个真实竞争：旧实现先在 shared flock 仍持有时尝试升级为 exclusive，最后一个租约可能无法关闭代理。现已先关闭租约 fd，再争取最后使用者锁；另以 PID/start-time/exe 与监听 socket inode 建立 owner 身份，并在恢复时清除进程已退出的租约记录。

FlClash 控制器现区分 `stop`（暂停）和 `quit`（退出）。managed 可以登记并接管手动实例；shared 保留人工实例；dedicated 拒绝未知端口占用。退出前确认 GUI PID 身份未变化，退出后检查 GUI、FlClashCore、代理端口和 Agent systemd user service。默认配置使用 Agent 专用控制器。由于本机 FlClash 与当前代理可能由用户使用，本次不执行真实 quit；真实退出行为尚未被本机验证，stub 生命周期通过测试覆盖。

Codex 的 worker 收到 SIGTERM/SIGINT 会走异常释放路径；模型调用与训练子进程放入独立进程组，异常时先 TERM 后 KILL 并等待。scheduler 启动时调用恢复对账；正常训练/评估路径未获得代理租约。测试用代理日志顺序核验模型阶段开启、模型阶段退出、训练/评估期间无模型调用、后续模型阶段重新启动。

本轮增加 `storage.py` 清单和保守 GC，默认 `storage gc` 只输出；显式 `--execute` 才回收。GC 只接受安全路径下、owners 为空、archive hash 正确且标记可重建的代码快照。checkpoint、runs、artifacts、缓存及 Agent 记录只统计、不删除。明确资源通过 `snapshot_include` 校验路径、符号链接、拒绝目录和文件类型及最大字节数。

实验目录现为 project/task/experiment/attempt 四段可读路径；注册表保留内部 project path hash、代码 revision、identity hash相关的完整配置比较、attempt 时间和运行时长。compare 对齐共同 step，不使用不同最终 iteration 判胜负。分析层发现共同初始化峰值、共享事实异常，分割插件只将 train/validation 统计用于分析，test split 不进入决策。

剩余限制：active TCP 状态只能提示代理忙，无法对所有客户端作可靠归属；保守用户策略由显式 managed 授权决定。FlClash GUI 是否部署、菜单语言和 systemd user session 在目标机器仍需要真实运行验证；目前执行只读 inspect。训练入口若未持续更新 progress.json 或 analysis.json，运行中的精确 iteration 不可展示。自由文本/图像的完整隐私识别无法由规则保证，存在敏感字段或本地路径时 exporter 拒绝，图和文本仍要求显式聚合声明。
