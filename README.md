# Codex-Lab Research Agent

Codex-Lab 是本地科研流程 Agent。它支持 benchmark、optimization 和 research
三类任务，使用不可变代码版本、持久实验登记、证据驱动的完成合同和白名单产物导出。

完整设计、审计边界和迁移细节见：

- [AGENT_ARCHITECTURE.md](AGENT_ARCHITECTURE.md)
- [AGENT_AUDIT.md](AGENT_AUDIT.md)
- [TEST_REPORT.md](TEST_REPORT.md)
- [CHANGELOG.md](CHANGELOG.md)

## 本机布局

所有 Agent 内容均位于 `/home/ubuntu/zy`：

```text
/home/ubuntu/zy/
└── codex-agent/                # 源码、入口、私有配置和运行状态
    ├── bin/codex-agent         # CLI 入口
    ├── private-config/         # 私有本机配置（不提交）
    └── runtime-state/          # Agent 状态及历史运行（不提交）
```

当前 shell 的 `~/.local/bin/codex-agent` 链接指向统一目录内的入口。也可以将入口目录加入 PATH：

```bash
export PATH=/home/ubuntu/zy/codex-agent/bin:$PATH
```

入口固定使用 `/home/ubuntu/anaconda3/bin/python3 -E` 运行
`/home/ubuntu/zy/codex-agent/agent.py`。默认配置为
`/home/ubuntu/zy/codex-agent/private-config/config.yaml`，运行状态根目录为
`/home/ubuntu/zy/codex-agent/runtime-state`。

## 快速开始

在可信科研项目根目录操作：

```bash
codex-agent init
# 编辑 task.md 和 codex-agent.yaml
codex-agent start
codex-agent status
codex-agent logs
codex-agent stop
codex-agent resume
codex-agent list
```

`start` 会冻结 task.md 和项目规则，并在派发实验时生成内容寻址的只读源码版本。
同一源码版本的多个实验共享一个物化目录。源码、运行输出、共享权重/缓存和 Agent
状态彼此分离。

可从 [config.research.example.json](config.research.example.json) 开始配置。核心字段：

```json
{
  "task_type": "research",
  "metric": "score",
  "mode": "max",
  "max_rounds": 3,
  "max_searches": 6,
  "experiment_matrix": ["K0_A_seed42", "K1_AB_seed42"]
}
```

Research 模式不使用任意 target 判断科研任务完成。Optimization 模式允许 target
停止搜索，但仍须满足科研交付合同。Benchmark 模式只运行预定义矩阵。

项目级 `codex-agent.yaml` 只能覆盖调度器允许的字段，例如：

```yaml
task_type: research
model: gpt-6-sol
reasoning_effort: medium
gpus: [0, 1]
max_rounds: 3
max_searches: 6
metric: score
mode: max
min_free_gib: 10
stages: [train, evaluate]
require_checkpoint: true
snapshot_exclude: [generated, local_secrets]
```

## 实验规范

每个 job 是编码后的 JSON 对象，必须明确科研身份：

```json
{
  "method": "K3",
  "variant": "R5_ABC",
  "seed": 42,
  "hypothesis_id": "H3",
  "params": {"learning_rate": 0.001, "training_budget": 100},
  "dataset_split_hash": "sha256-of-split",
  "initialization_hash": "sha256-of-checkpoint",
  "cache_dependencies": []
}
```

科研目录名为 `K3_R5_ABC_seed42`。相同 identity 失败后重试写入新的
`attempt-N`；方法、参数、代码或来源变化必须使用新 variant。

训练/评估入口运行于只读代码版本。环境变量：

- `LAB_DIR`：当前 `runs/<experiment_id>/attempt-N` 输出目录。
- `LAB_STATE_DIR`：仅供 Agent 内部恢复定位。
- `LAB_CODE_REVISION`：内容寻址代码版本。
- `LAB_METRIC`、`LAB_MODE`：任务定义的指标与方向。

入口必须将指标写入 `validation.json`，并提供 `analysis.json`。统一接口包括实际配置、
完整曲线、验证指标、最佳/最终 checkpoint 的路径与 hash、逐样本指标、实际预算和任务
诊断信息。详细 schema 和示例见架构文档。

## 完成合同

任务只有在以下内容都有可验证证据时才进入 done：实验矩阵、必要评估、消融、失败分析、
假设检验、最终报告和科研产物导出。训练退出码 0、达到 target 或模型返回空 jobs 都不能
绕过合同。负结果与全部实验失败是合法结论，但必须保留失败 attempt 和完整负结果报告。

持久研究记忆包括：

```text
hypotheses.json
experiment_registry.json
findings.md
failed_approaches.md
unresolved_questions.md
next_decisions.md
```

这些文件在 session rollover 和模型切换后重新加载。

## 产物与安全边界

`runs/` 保存每次 attempt 的配置、日志、恢复权重及分析输入；`artifacts/` 是独立发布
边界。exporter 只允许配置、聚合指标、曲线、诊断、消融、报告、批准的聚合图和代码版本
信息。权重只导出位置及 hash。数据、模型权重、特征缓存、PID、锁、session、prompt 和
scheduler state 不进入科研发布目录。

源码版本默认保留。只有无引用、明确可重建且独立归档 hash 验证通过的版本才允许回收。
共享缓存按 checkpoint、数据划分、方法配置和文件内容 hash 绑定；释放引用不会删除缓存。

训练和评估使用离线环境变量并清除代理变量。严格网络隔离仍需外部容器或系统策略。
只读文件权限和启动 hash 用于防误写，不构成针对恶意同 UID 进程的安全沙箱。

## 补充诊断

Research 模式允许在原授权和预算内安排少量补充诊断，默认最多 6 个实验、3 轮。每项必须
记录问题、观察证据、假设、修改变量、对照、判定标准、正数计算预算和对完成合同的影响，
且只能用 validation 做自适应选择。Benchmark 不允许扩展预定义矩阵。

## 验证与提交

本次只运行模拟任务：

```bash
python3 -m unittest discover -v
python3 -m py_compile *.py
ruff check research.py measure_snapshots.py staged_guard.py test_research.py lab.py paths.py
python3 staged_guard.py
```

`staged_guard.py` 检查暂存文件列表、blob 大小、权重/数组/压缩文件后缀以及禁止的运行目录。
它不自动暂存或提交文件。

## 推送到 GitHub

仓库 remote 已配置为 `https://github.com/zhaoyue111-zz/codex-agent.git`，本地分支为
`main`。本机目前登录的 GitHub 账号是 `INBOARDBOT`，它对目标仓库没有写权限，直接推送会
收到 HTTP 403。不要把密码或 token 粘贴到聊天、命令行参数或仓库文件中。

使用有仓库写权限的 GitHub 账号在本机完成浏览器登录，然后推送：

```bash
cd /home/ubuntu/zy/codex-agent
gh auth login --hostname github.com --git-protocol https --web
gh auth setup-git --hostname github.com
git status --short
git push -u origin main
```

登录后先看 `gh auth status`，确认当前账号有 `zhaoyue111-zz/codex-agent` 的写权限。
如果要继续使用 `INBOARDBOT`，仓库所有者需要先在 GitHub 仓库设置中把它加入并授予写权限。
不要用 `--force` 覆盖远端分支。若远端已经有提交，先 fetch 并检查两边历史，再决定如何合并。

## 历史兼容

历史运行状态根目录是 `runtime-state`。CUE-SFDA 工程的 9 GB `codex-lab` 运行目录已
移动到 `runtime-state/legacy-runs/CUE-SFDA-Stage1-codex-lab`，原工程路径保留兼容链接。
另一个 45 GB `history-data` 迁移副本目前未找到；回收站只剩 `.trashinfo` 来源记录。
恢复该历史任务前需核实有效副本、建立路径迁移映射并补齐 registry 和合同证据。

旧匿名 `{}` jobs、可变项目 cwd、固定四项医学指标和 target 即完成不再兼容。医学指标可由
任务或领域适配器配置，Agent 核心不写死科研领域。
