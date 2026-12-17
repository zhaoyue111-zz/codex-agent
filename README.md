# Codex Lab：Ubuntu 本地实验调度器

`lab.py` 是独立工具，依赖 Python 3.10+、PyYAML（读取 YAML 时）和本地 Linux 文件锁。无需安装数据库或 API SDK。把工具、待修改项目、运行输出放在三个不同目录。使用本机已登录的 Codex CLI，未指定模型、provider 或额外 API Key。

## 全局命令（推荐）

已为本机 `ubuntu` 用户安装 `~/.local/bin/codex-agent`，Bash 的 `~/.bashrc` 和 `~/.profile` 已把这个目录加入 PATH。入口固定使用 `/home/ubuntu/anaconda3/bin/python3 -E` 运行 `/home/ubuntu/codex-lab/agent.py`，不要求激活 Conda，也不用把工具拷到科研项目。`agent.py` 调用原有 `lab.py`，不运行第二个调度系统。

在可信项目的根目录操作。**先保存代码修改**，配置好数据、模型、GPU 和环境，不要在用户主目录运行。项目已有 `task.md` 时只需 `codex-agent start`。

```bash
cd /path/to/project
codex-agent init                  # 仅首次需要，已有 task.md 时拒绝覆盖
# 编辑 task.md，填写实验目标和资源约束
codex-agent start                 # 创建快照，后台执行；可以关闭终端
codex-agent status                # 当前任务、轮次、Session、GPU、代理
codex-agent logs                  # 调度器及各阶段日志，每个文件最近 16 KiB
codex-agent logs -f               # 跟随本次运行及新增阶段文件；Ctrl+C 只结束查看
codex-agent stop                  # 请求本项目在安全边界暂停
codex-agent resume                # 调度器已退出后后台恢复
codex-agent list                  # 全局入口登记的所有项目及历史任务
```

以下为替代用法，不要对未结束的项目重复 start：

```bash
codex-agent start --task experiment2.md
codex-agent start --project /path/to/project
codex-agent start --project /path/to/project --task experiment2.md --config ~/study.yaml
codex-agent status --project /path/to/project
```

- 除 `list` 外都接受 `--project`，默认当前目录，不向上搜索 Git 根目录。相对 `--task` 以项目为基准；相对 `--config` 以发出命令的目录为基准。缺少或空白任务文件会在启动代理和 CLI 前报错。启动时将所选任务全文冻结为运行目录的 `task.md`，并保留项目已有 `AGENTS.md`（可选）。每轮都使用冻结的任务，不运行 `/goal`。修改任务请等本次结束后重新 start。
- **配置顺序**：显式 `--config` → `~/.config/codex-lab/config.yaml` → `~/codex-lab/config.yaml`。全局入口只覆盖其中的项目目录，其他字段见下文。不自动信任项目下的代理控制命令。可用 `mkdir -p ~/.config/codex-lab` 和 `cp -n ~/codex-lab/config.yaml ~/.config/codex-lab/config.yaml` 建立用户默认配置。训练环境与命令入口分开；`conda_env` 为空时用调度器解释器，否则设置训练环境名及 `conda` 绝对路径。不同项目可显式选择不同 YAML、GPU 和训练环境，建议分配不重叠的卡号；记录分配不代表独占硬件。
- **状态与日志**：`~/.local/state/codex-lab/projects/<规范项目路径的 SHA256>/<时间-随机ID>/`。`start`、`status` 显示精确目录。`current.json` 指向该项目最新运行；每次新任务有独立会话和目录。`scheduler.log` 记录阶段和进程，`call-*/` 保存 CLI 事件及错误，`round-*/job-*/` 保存 GPU、配置、训练评估日志和指标；`state.json` 为断点，`report.md` 为报告。不要移动运行中的项目或删锁文件。旧版自行指定输出目录的任务仍用 `lab.py` 管理，勿混用两个入口启动同一项目。
- `codex-agent logs` 输出当前已有日志后退出；`codex-agent logs -f` 持续跟踪调度、训练、评估和经过精简的 Codex事件。模型命令只显示命令与退出码，不重复输出可能很大的命令结果。
- **工作目录**：全局入口的 Codex、训练和评估都在实际项目根目录执行，保留基线和每组源码快照用于审计。训练辅助模块从运行目录的 `helpers/` 注入，不写到项目中。并行脚本共享项目目录，所有产物务必写入独立 `LAB_DIR`。不要在运行中手工改源码，避免与快照不一致。检查 `exclude`，防止快照复制大型数据或凭据。

### 本机实验存储

本机 `~/.local/state/codex-lab/projects` 是指向 `/data/hilab/codex-lab/projects` 的目录软链接。新任务和历史任务统一使用数据盘，旧绝对路径继续可用。项目源码、Codex CLI 会话及项目自行写入的缓存不随之迁移。请勿在数据盘未挂载时重建该目录或删除链接。`codex-agent status` 分别显示实际存储路径、当前可用 GiB、保护阈值及暂停时的原因。若 `low_disk`，先释放运行盘空间，再 `codex-agent resume`；无需重新 start。

### 项目级参数

普通 `codex-agent start` 会在用户配置或安装目录默认配置上叠加项目根目录的 `codex-agent.yaml`。无需复制完整配置。例如：

```yaml
model: gpt-6-sol
fallback_model: gpt-6.3-astra
fallback_after_repairs: 1
reasoning_effort: medium
session_rollover_rounds: 3
conda_env: voxtell
gpus: [0, 1]
max_rounds: 5
max_searches: 8
max_repairs: 2
model_seconds: 3600
```

还允许 `patience`、`metric`、`mode`、`target`。不能在自动读取的项目文件中指定代理命令、解释器或 CLI 路径。显式 `start --config` 使用指定的完整配置，跳过项目叠加。`model` 是主模型；最近一批实验失败且已完成 `fallback_after_repairs` 次主模型修复后，下一次修复使用 `fallback_model`。回退模型生成的实验成功后，后续分析自动恢复主模型。推理强度对两者均生效。`session_rollover_rounds` 每隔指定实验轮数归档旧 Session ID并新建 Session，新调用携带固定任务、当前代码、最佳与最近结果、最近两次分析，避免长期上下文持续膨胀。省略模型时继承 CLI。`AGENTS.md` 可选，缺失时保存空白快照，不会自动加载模板；调度器内置指令和任务快照仍然生效。

### 热更新和旧任务迁移

普通 `start` 读到项目 YAML 时自动启用热更新。每次批次结束、额度等待到期后，在准备下一次模型请求前读取一次文件，不在训练中轮询。文件内容没变时不改运行配置。显式 `start --config` 或没有项目 YAML 的旧任务默认不启用。已有任务可以在项目根目录执行：

```bash
codex-agent stop                  # 已请求停止时不要重复执行
codex-agent resume --reload-config
```

如果旧调度器仍在安全停止，第二条命令登记一个独立的等待进程，阻塞等待 `scheduler.lock`，不查询训练日志、GPU 或网络。`status` 显示登记状态；再次 `stop` 可取消。若已停止，则直接重载并恢复。只有 ready、paused 或 waiting 才允许更换参数；异常中断仍处在 batch/model 时用普通 `resume` 接回旧作业。会话、任务快照、冷却截止时间、已消耗的轮次和组数不重置，已结束的任务不能用此方式重开。

项目 YAML 仅覆盖明确写出的参数，删掉字段不会恢复默认值。允许调整模型、推理强度、Conda 环境、GPU、预算以及单次模型超时；运行中禁止改变 metric、mode、target 和 patience。重新加载时保留 `config-before-reload-*.json`，在 `scheduler.log` 记录差异。若配置损坏、删除或改变锁定的字段，则暂停而不调用模型，修正后再次 `resume --reload-config`。普通 `resume` 保留是否启用热更新的设置。只切换环境仍可用 `resume --conda voxtell`，不要与重载选项同时使用。跨环境对比时须记录差异。

可选 `snapshot_exclude` 是额外的源码快照排除模式列表，例如 `['*.npz', '*.nii.gz']`。只影响以后创建的快照，不删除项目中的数据或历史快照。可选 `min_free_gib` 为运行目录所在磁盘的最低可用 GiB 整数，默认 0。安全边界检查时低于下限会暂停；不是磁盘配额，也不会终止已经启动的进程。

### 常见问题

- **找不到命令**：重新打开 Bash，检查 `command -v codex-agent` 和 `ls -l ~/.local/bin/codex-agent`。其他 shell 需要将 `export PATH="$HOME/.local/bin:$PATH"` 加入其启动文件。若安装路径变更，更新入口脚本的绝对路径。
- **提示已有未结束任务**：`stop` 是暂停而不是放弃，等待当前模型或整批训练退出后 `resume`。调度器崩溃时也用 `resume`，已有工作进程通过原锁接回；已结束任务不能恢复，重新 `start` 会保留历史。
- **模型未运行或代理未启动**：先看 `status` 和 `logs`。`model` 也可能在等另一项目训练结束或代理就绪；`waiting` 按 `retry_at` 本地等待。原共享代理的所有权规则不变。`status` 仅按需运行一次本机 `nvidia-smi` 并读取 `/proc`，不发网络请求；显示的是整卡利用率，不是单个进程的占用。没有显卡工具仍可查看任务状态。
- **后台进程消失**：入口创建独立进程会话，不需要 nohup；若服务器策略在注销时清理整个用户 cgroup，重新登录后用 `resume`。`logs -f` 只跟随启动查看时选定的运行，不会自动切到下一次 start。

## 原有 lab.py 入口（仍可使用）

1. 用专用工作副本，保存好未提交修改。**模型会直接修改该项目**；同一项目只开一个运行，不要同时手工编辑。使用普通账户、本地盘和可信代码。先准备训练依赖和数据。不要在用户主目录整体运行快照。
2. 已核对本机 `codex-cli 0.177.3` 的 `codex exec --help`、`codex exec resume --help`。迁移机器时重查 `--json`、`--output-schema`、`-o`、`--skip-git-repo-check` 和 `exec` 的 `--sandbox`，确认登录可用。模板不会替你登录或切换账号。保留原用户、HOME、CODEX_HOME、CLI 历史和项目路径。
3. 把 `templates/AGENTS.md` 和 `templates/task.md` 合并进**项目根目录**同名文件（勿覆盖已有要求），填好训练入口、数据路径、研究目标和允许搜索范围。运行时两文件的初始副本会随每次提示发送，勿放敏感信息。

```bash
cd ~/codex-lab
python3 -m unittest -v                   # 仅临时目录 + 假 CLI + CPU
cp -n config.yaml ~/study.yaml
# 编辑 ~/study.yaml，特别是 project、exclude、gpus、conda_env、proxy 和 offline
mkdir -p ~/lab-runs
python3 lab.py start ~/lab-runs/a --config ~/study.yaml
```

`start` 要求目标目录尚不存在；默认前台运行。以下为两种后台启动替代方案，选择其一，不要重复启动：

```bash
tmux new-session -d -s study 'python3 ~/codex-lab/lab.py start ~/lab-runs/a --config ~/study.yaml'
nohup python3 ~/codex-lab/lab.py start ~/lab-runs/a --config ~/study.yaml > ~/lab-runs/a.out 2>&1 </dev/null &
```

```bash
python3 lab.py status ~/lab-runs/a
python3 lab.py stop ~/lab-runs/a
nohup python3 lab.py resume ~/lab-runs/a >> ~/lab-runs/a.out 2>&1 </dev/null &
```

`status` 只读本地状态，不查询模型或 GPU。`stop` 创建 STOP 标记，**在阶段边界暂停**，不杀正在运行的模型、训练或评估；等待当前批次、模型或互斥锁释放。看到 `scheduler_running: false` 再 resume。`resume` 清除 STOP，使用冻结配置，不重启已领取的作业；对 done 无操作。故障排查先读 `state.json`、对应目录 `worker.log` 和 `done.json`。不支持在同一输出目录重置预算。

## 配置（默认 config.yaml）

读取 YAML 用 `yaml.safe_load`，本机已安装 PyYAML。旧版 JSON 仍可用；未配置 `proxy` 的旧运行保持原行为（不托管代理，CLI 继承外部环境）。输出目录的 `config.json` 是当前生效配置。不要直接更改该文件或锁文件。

|字段|语义|
|---|---|
|project|绝对路径或相对配置文件所在目录；不要写 `~`。运行输出必须在项目外。|
|codex|可执行文件名或绝对路径，不是 shell 命令。|
|conda、conda_env|环境名为空用调度器的 Python，否则 `conda run --no-capture-output -n NAME python -u ...`，后台建议 conda 绝对路径。|
|gpus|不同的非负卡号，如 `[2,3]`。按顺序分配，每组可见一张卡，脚本用 `cuda:0`。不探测显存，不自动预留其他运行的 GPU。|
|metric、mode、target|从 Dice、mIoU、HD95、ASD 选一项，max 表示 ≥，min 表示 ≤。目标尺度和单位与项目一致。并列保留较早结果。|
|patience|连续多少次验证不改善后停止，正整数。|
|max_rounds、max_searches、max_repairs|批次数、总组数（包括失败及修复）、失败批次后允许的修复批次数。任一耗尽只做最后总结。|
|model、fallback_model、fallback_after_repairs|主模型、修复回退模型，以及启用回退前已失败的修复批次数；成功批次后的下一次调用恢复主模型。|
|session_rollover_rounds|每隔多少实验轮次归档旧 Session 并创建新 Session；`0` 表示始终恢复同一 Session。|
|model_seconds|单次 CLI 秒数上限，超时终止该 CLI 进程组并暂停，不影响训练。|
|max_retries、quota_seconds|网络等连续 CLI 临时错误的自动重试上限、未知额度重置时间的基础等待秒数（默认五小时）。人工恢复暂停后重开网络重试预算，仍尊重未到期时间。|
|quota_grace_seconds、quota_retry_seconds、quota_max_delay_seconds|额度预计恢复后先宽限 5 分钟，再每 10 分钟重试；从预计恢复时刻起最多等待 30 分钟。到期仍不可用则发失败邮件并将本次运行置为 done。|
|exclude|每层目录按文件名匹配的 glob；额外固定排除 `.git`、`.venv`、`__pycache__`。务必排除大数据、密钥、旧输出；不要排除必需源码。|

## 代理管理与离线训练

本机 `~/.config/codex-lab/config.yaml` 已配置 `flclash_control.py`，仓库模板仍为通用复用模式。需要当前用户保持 GNOME 图形登录、用户 D-Bus 和 systemd 可用。`/usr/bin/python3 -I ~/codex-lab/flclash_control.py inspect` 只检查桌面身份、7890 端口和退出动作。不要直接 kill 核心进程。

本机配置启用了 `exclusive_shutdown`：模型调用结束且所有 Agent 租约释放后，通过托盘「退出」关闭整个 FlClash，即使交互式 Codex仍连接 7890 也会断开。训练结束后调度器重新启动 FlClash并恢复指定 Session。需要在后台实验期间临时使用代理时，先运行 `codex-agent proxy keep-on`，它会启动代理并建立全局人工保持标记；使用完运行 `codex-agent proxy auto`。`codex-agent proxy status` 显示当前模式。人工保持期间训练仍会清除代理环境变量，但 FlClash及其他本地程序可以产生流量。多个 Agent 继续共享跨进程租约；人工保持优先于自动关闭。程序不会修改节点或订阅。

若已有专供调度器使用的本地代理服务，替换 YAML 中的三个空数组和端口。以下仅为示例，**不是本机已安装服务**：

```yaml
  start: ["/usr/bin/systemctl", "--user", "start", "my-lab-proxy.service"]
  stop: ["/usr/bin/systemctl", "--user", "stop", "my-lab-proxy.service"]
  status: ["/usr/bin/systemctl", "--user", "is-active", "--quiet", "my-lab-proxy.service"]
```

- 使用可信绝对路径 argv，不经过 shell。状态命令要求 0=运行，3=未运行，其他码拒绝控制。启停命令应同步完成并返回 0，限时 `startup_timeout` 秒。只支持独占绑定 `127.0.0.1` 的 HTTP 代理。不要给共享桌面程序配置 kill、pkill 或通用停机命令。所有并行运行应使用一致的控制命令。命令只由用户提供，勿让项目生成，勿放密钥。
- `proxy_manager.py` 只在模型阶段检查端口。用 HTTP CONNECT 建立到 `probe_url` 的 TLS 连接并验证证书，发送无凭据 HEAD，不跟随跳转。选择与实际登录方式匹配的服务地址（默认 `https://chatgpt.com/`）。2xx、3xx、401、405 说明可达，不保证登录、额度或模型请求成功；403 会按网络未就绪处理。探测只为连通性，不查询额度。`probe_timeout`、`attempts`、`backoff` 控制每次网络操作超时、尝试次数与指数退避。失败不调用 CLI，另按 `retry_seconds`、`retry_cap`、`max_retries` 处理。额度错误只按 `retry_at` 等待，不探测。
- 仅 CLI 子进程设置大小写 HTTP/HTTPS 代理变量。先保存会话和 `done.json`，再释放租约。`~/.codex-lab-proxy/<端口>/` 中 `leases` 共享锁随 CLI 继承，`owner.json` 只记录本工具启动的监听实例。最后一个使用者才可关停；必须控制命令指纹、系统启动 ID、监听 socket inode、服务状态均匹配且无其他活跃连接。外部进程若需要长期保证可用，请使用独立代理，或通过相同 `ProxyManager.acquire()` 协调。无法知道未声明且暂无连接的外部任务未来是否需要代理。
- 调度器退出不影响独立 worker；异常退出后，进程锁由内核释放，resume 在模型阶段重新核对残留所有权。若在启动与记录所有权之间崩溃、身份不明确、端口被替换或仍有外部连接，宁可保留实例，不冒险停止。若启动超时、控制报错请查看 `call-*/worker.log` 和 `done.json`，人工确认代理状态。未启用代理的旧运行和独立终端不参与租约。
- 训练与评估阶段不启停代理、不进行网络探测。`offline.py` 在实际 Python/Conda 环境内再次清理所有 `*_PROXY` 大小写变体，设置 Hugging Face、Transformers、Datasets、W&B、pip 和 Conda 离线标志。执行脚本前检查入口文件、清单列出的可读非空权重、非空数据目录/文件以及模块可发现性。**空数组表示没有声明该类资源，不能自动发现依赖**。请把必需文件逐项列出，数据和权重建议绝对路径；相对路径从每组 `src` 解析。示例：

```yaml
offline:
  weights: [/mnt/models/encoder.pt]
  datasets: [/mnt/data/train, /mnt/data/val, /mnt/data/splits.json]
  modules: [torch, numpy, monai]
```

清单不能证明数据语义正确或二进制依赖兼容。自定义库须显式禁用自动下载、远程跟踪和更新，使用本地路径。离线环境变量不等于系统断网；严格禁网应使用已隔离的训练容器。本工具不更改系统网络策略。

## 任务邮件通知

本机 `~/.config/codex-lab/mail-to` 保存 QQ 邮箱地址，使用同一邮箱给自己发信。首次使用在本机图形会话终端执行 `codex-agent mail-setup`，输入 QQ 邮箱开启 SMTP 后生成的**授权码**，不要输入登录密码，不要发到聊天或项目文件。通过系统 Python 的 libsecret 存入 GNOME 密钥环，使用 SMTP SSL 登录验证。需要用户密钥环可用、网络允许直连 SMTP。此命令同时补发队列中的真实通知。`codex-agent mail-retry` 可手动补发。移除 `mail-to` 即停止后续入队。

任务结束（达标、未达标、失败）或因异常暂停时发简短摘要，不发送训练数据、原始日志或提示词。主动 stop、额度等待、可恢复的单组失败不单独发送。未配置授权码或 SMTP 出错时，摘要保存在 `~/.local/state/codex-lab/mail/`，后续发信时重试；`.sent` 表示 SMTP 接受，不保证收件箱送达。系统突然断电或进程被 SIGKILL 时无法实时发送。

## 执行协议

1. 固化配置和源码基线。首次 `codex exec --sandbox workspace-write --json --skip-git-repo-check --output-schema ... -o ... -`，提示走 stdin。解析 JSONL `thread.started.thread_id` 立即保存 `session.json`。后续在 `exec` 的 sandbox 参数之后插入 `resume`，选项后传明确 ID 和 `-`，不用 `--last`、`--ephemeral` 或 `/goal`。这是新建的实验会话，不接管交互窗口。
2. CLI 完全退出才处理 `answer.json`。例如 `{"analysis":"比较两个学习率","jobs":["{\"lr\":0.0001}","{\"lr\":0.0003}"]}`。`jobs` 每项是编码后的 JSON 对象，空列表表示主动终止，不等于达标。调度器只执行固定脚本名，不解释模型返回的命令字符串。
3. 每组独立复制源码到 `round-*/job-*/src`。原 `lab.py` 入口以快照为 cwd，全局命令以项目为 cwd。两者的 `LAB_DIR` 都是该组 `job-*` 的绝对路径。读 `job.json` 的 `params`、`gpu`。训练写 `best.ckpt`，成功且文件非空才单独运行 `evaluate.py`，加载该 checkpoint 并只写验证结果 `validation.json`，如 `{"Dice":0.89,"mIoU":0.81,"HD95":4.2,"ASD":1.3}`，仅接受这四个有限数值。`train.log`、`evaluate.log` 合并各自标准输出和错误输出。
4. 训练脚本示意（调度器注入保留模块名 `lab_stop.py`；验证函数和保存函数由项目实现）：

```python
import json, os
from pathlib import Path
from lab_stop import EarlyStop

output = Path(os.environ['LAB_DIR'])
params = json.loads((output / 'job.json').read_text())['params']
stop = EarlyStop()
for epoch in range(100):
    train_epoch(params)
    if stop.update(validate()[os.environ['LAB_METRIC']], save_checkpoint):
        break
```

5. 整批结束后才恢复会话，发送退出码、路径、指标、历史最佳和预算。失败也等同批其他作业结束。达到目标或触及上限后要求只总结，调度器丢弃新作业。`report.md` 每阶段更新，含选优、各轮指标、失败和模型分析。`baseline/` 与各组 `src/` 可用 `diff -ru` 比较；快照保留符号链接而不复制其目标，外部依赖和数据需自行版本化。空间按约 `(1 + 搜索组数) × 过滤后源码 + 训练产物` 规划。

## 隔离、重启和错误

- 调度器通过 `Popen.wait()` 和阻塞 `flock` 等待，不用 Codex 查询进度。相同 HOME 的本工具实例通过 `~/.codex-lab.admit` 协调 `.codex-lab.gate`（实验）和 `.codex-lab.models`（模型），同类共享、不同类互斥。不要删除锁文件或混跑新旧版本。批次工作进程独立于调度器会话，继承阶段锁和作业锁；调度器被 kill 后也可继续。不要用会清理整个 cgroup 的服务策略来单独重启调度器。
- `scheduler.lock` 防同一运行重复控制；先原子替换状态，再持锁写 `claimed` 后启动。恢复时有锁就等待，有 `done.json` 就复用，已领取但失锁且无结果标为 `interrupted`，不重发同一作业。若在等待时 worker 异常消失，按报错再次 resume。机器重启不会复活 GPU 进程；修复轮可由项目自行加载旧 checkpoint。PID 仅供诊断，不据 PID 猜测进程身份。使用可靠本地盘，硬件断电及损坏文件不保证事务恢复。
- `quota` 尝试从 CLI 错误事件或 stderr 读 `resets_at`（Unix 秒/毫秒或 ISO 时间）、本地时钟、Retry-After 秒或相对时间；无法识别时用五小时配置。预计恢复后宽限 5 分钟再试，仍不足则每 10 分钟再试；原预计恢复时间后 30 分钟仍不可用时发邮件并终止本次运行。绝对恢复时间、最终截止时间和重试次数均写入状态，调度器重启不会重置窗口。`network` 从 60 秒指数退避至一小时。`auth`、模型超时、其他 CLI 错误暂停，先修复登录或环境再 resume。分类依赖错误文本，非计费接口。若首调尚未返回 ID 就中断，无法恢复未知会话。中途退出的模型可能已编辑项目，重试前检查工作副本。
- 训练非零退出按日志尾部识别 `cuda_oom` 或 `program`，缺失 checkpoint、错误指标文件也按失败处理。模型不可用时调度器仍可本地生成表格。运行目录含提示、模型事件、日志和代码，按私有数据管理。
- **可信边界**：互斥范围是本工具管理的进程，不是整机禁用模型。Codex 阶段隐藏 CUDA，项目规则禁止训练；训练脚本是普通本地 Python，不是安全沙箱。不要让脚本调用模型、逃逸进程组或派生未等待的后台作业。严格隔离请在外部容器/专用账号撤掉训练环境的联网和认证访问，并只挂载训练集、验证集。调度器只按固定验证指标排名，无法从数字本身证明数据来源或脚本确实正确实现了早停。测试集应始终离线，锁定方案后只做一次独立测试。

## 验证范围

`python3 -m unittest -v test_agent` 使用临时 HOME、模拟项目、假 Codex 和假 GPU 状态，验证全局命令、目录与任务快照、背景运行、双项目隔离、日志跟随、停止恢复及重复启动保护。

`python3 -m unittest -v test_proxy` 在临时 HOME 和随机回环端口启动模拟 HTTP 代理，覆盖并行 Agent、崩溃恢复、手动实例及替换保护、缺少控制命令、额度冷却、网络失败、缺少权重、失败修复与自动唤醒。HTTPS CONNECT 使用 mock 验证，不连接外部服务。需要允许本地 socket；仅运行无 socket 的旧测试用 `python3 -m unittest -v test_lab`。

`python3 -m unittest -v` 使用假 CLI 校验显式 resume ID，模拟双卡并行、CUDA OOM、修复后成功、checkpoint 选择、独立评估、调度器 SIGKILL 后重接、暂停恢复、额度冷却、认证错误、超时和共享锁。事件顺序断言检查训练/评估间没有插入模型调用。不会调用真实模型、下载数据或启动 GPU 作业。上线前建议在隔离的微型项目人工确认真实 CLI 输出和脚本契约。
