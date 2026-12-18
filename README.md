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
codex-agent experiments
codex-agent experiments show K3_R5_ABC_seed42
codex-agent experiments compare K0_A_seed42 K3_R5_ABC_seed42
codex-agent storage status
codex-agent storage inspect
codex-agent storage gc --dry-run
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
  "project_slug": "cue-sfda",
  "task_slug": "cross-instance-reference",
  "experiment_matrix": ["K0_A_seed42", "K1_AB_seed42"],
  "snapshot_include": [
    {"path": "configs/template.conf", "max_bytes": 65536}
  ],
  "proxy": {
    "enabled": true,
    "mode": "managed",
    "url": "http://127.0.0.1:7890",
    "close_after_codex": true,
    "restart_for_next_codex": true
  }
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
snapshot_include:
  - path: configs/template.conf
    max_bytes: 65536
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

科研目录名为 `project_slug/task_slug/K3_R5_ABC_seed42/attempt-N`。相同 identity
失败后重试写入新的 attempt；方法、参数、代码或来源变化不得静默覆盖成功记录。

训练/评估入口运行于只读代码版本。环境变量：

- `LAB_DIR`：当前 `runs/<project_slug>/<task_slug>/<experiment_id>/attempt-N` 输出目录。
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

storage 命令只统计和列清单。即使调用 `storage gc` 也默认不删除；只有逐项检查后显式加
`--execute` 才回收可重建且无活跃引用的源码版本。实验结果、权重、缓存和用户项目历史内容
不属于该回收范围。

代理默认使用 `managed`：已启动的 FlClash 会被登记为本次授权管理实例，Codex 完全退出且
最后一个 Agent 租约释放后执行正常退出；下一个 Codex 阶段自动启动。`shared` 保留手动实例，
`dedicated` 拒绝接管不属于 Agent 的端口监听。FlClash `stop` 暂停代理，`quit` 退出程序。
本机真实退出验证需先确认当前代理没有用户用途；模拟生命周期测试不等同于真实 FlClash 验证。

训练和评估使用离线环境变量并清除代理变量。严格网络隔离仍需外部容器或系统策略。
只读文件权限和启动 hash 用于防误写，不构成针对恶意同 UID 进程的安全沙箱。

## 补充诊断

Research 模式允许在原授权和预算内安排少量补充诊断，默认最多 6 个实验、3 轮。每项必须
记录问题、观察证据、假设、修改变量、对照、判定标准、正数计算预算和对完成合同的影响，
且只能用 validation 做自适应选择。Benchmark 不允许扩展预定义矩阵。

## 验证与提交

本次只运行模拟任务：

```bash
python3 -m pytest -q
python3 -m py_compile *.py
ruff check agent.py lab.py research.py proxy_manager.py flclash_control.py offline.py storage.py analysis_engine.py analyzers test_*.py
python3 staged_guard.py
```

`staged_guard.py` 检查暂存文件列表、blob 大小、权重/数组/压缩文件后缀以及禁止的运行目录。
它不自动暂存或提交文件。
