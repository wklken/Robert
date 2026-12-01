# Agent Memory 与 Dream 部署

[文档目录](../README.md) · [手工安装](../human-install.md) · [Agent 安装](../agent-install.md)

新机器部署 Robert 时，一并安装并配置 `agent-memory`、Basic Memory 和 Dream。
它们使用独立的工具环境、配置和状态目录；Robert 的包安装、`init`、`doctor` 和
`service install` 不会安装或验证这些组件。部署交付必须包含本页的验收结果。

`agent-memory` 从已登记的 Agent 会话采集工程观察，使用 Git 共享，并从人工认可的
长期知识中召回上下文。Dream 在协调机上读取固定的 Git 快照，生成 Reflect、Defrag、
Curate 报告及知识提案。人工审核并合入的知识才进入常规召回。
Robert 自带的[项目记忆](project-memory.md)仍由 Robert 管理，不能用这里的目录替代其数据库。

## 1. 确认部署输入

在实际运行 Robert Worker 的系统账号下安装。开始前确定：

| 输入 | 要求 |
| --- | --- |
| 工具和记忆仓库 | 已授权的私有 Git 仓库 URL；当前使用 `wklken/agent-memory`，同仓库包含工具及 `vault/` |
| 工具版本 | 经核验的完整提交 SHA；固定工具 checkout，单独保持用于同步的干净 `main` |
| Basic Memory 版本 | 固定与工具兼容的版本；部署基线使用 `basic-memory==1.0.0` |
| 系统账号与目录 | 可访问 Git、模型服务和实际 Agent native home；配置、索引、队列放在 Git 之外 |
| 来源登记 | 本机 ID、全部 `expected_sources`、各来源的 `expected_profiles`、唯一 `coordinator` 和 `legacy_source` |
| 项目目录 | 同版本 `deploy/projects.toml` 中已核实的工程 remote 和稳定项目 ID |
| Worker profiles | 本机实际启用的 Codex、Claude、tcodex、tclaude 等，以及各自的原生会话目录 |
| 模型与调度 | 获准的模型命令、现有登录或服务凭证、时区、首轮回填批次 ID |

接入已有记忆集群时，沿用其来源登记、项目目录和首轮批次；不要把其他机器从名单中删掉
来通过检查。同一集群只运行一个 Dream 协调机。新机器承担协调机职责时，需要可用的
首轮完成记录及 Dream 审阅状态；只有安装了工具不能证明它可以执行每日 Dream。
首次建立集群则按第 5 节完成回填。

完整工具命令与模型协议以选定工具 checkout 的 `docs/deployment.md`、
`docs/model-protocol.md`、`deploy/memory.example.toml` 和 CLI `--help` 为准。
私有仓库访问与实际内容进入模型的授权需要由操作者提供；凭证不写入 Robert YAML、
记忆 TOML、cron 或 Git。

## 2. 安装独立工具环境

以下 Linux 示例使用服务账号的默认目录。`MEMORY_REPO_URL` 和 `MEMORY_TOOL_SHA`
必须先设置为确认的仓库及完整提交；已有目录先检查，不重复克隆或覆盖。
工具与 Basic Memory 使用 Python 3.12 或更高版本，可独立于 Robert 的 Python 环境。
先按目标机的安装方式准备 `uv`，确认 `uv --version` 和所选 Python 可用；
以下命令在独立虚拟环境安装依赖，不修改 Robert 的解释器。

```bash
: "${MEMORY_REPO_URL:?set the approved private Git URL}"
: "${MEMORY_TOOL_SHA:?set the approved full tool commit SHA}"
MEMORY_ROOT="$HOME/.local/share/agent-memory"
MEMORY_CONFIG="$HOME/.config/agent-memory/memory.local.toml"

umask 077
mkdir -p "$MEMORY_ROOT" "$HOME/.config/agent-memory"
git clone --branch main "$MEMORY_REPO_URL" "$MEMORY_ROOT/main"
git clone "$MEMORY_REPO_URL" "$MEMORY_ROOT/tool"
git -C "$MEMORY_ROOT/tool" checkout --detach "$MEMORY_TOOL_SHA"
git -C "$MEMORY_ROOT/tool" rev-parse HEAD
git -C "$MEMORY_ROOT/main" var GIT_AUTHOR_IDENT

uv venv --python 3.12 "$MEMORY_ROOT/memory-venv"
uv pip sync --python "$MEMORY_ROOT/memory-venv/bin/python" \
  "$MEMORY_ROOT/tool/requirements.txt"
uv venv --python 3.12 "$MEMORY_ROOT/bm-venv"
uv pip install --python "$MEMORY_ROOT/bm-venv/bin/python" 'basic-memory==1.0.0'
mkdir -p "$MEMORY_ROOT/state" "$MEMORY_ROOT/bin"
cp "$MEMORY_ROOT/tool/deploy/memory.example.toml" "$MEMORY_CONFIG"
cp "$MEMORY_ROOT/tool/deploy/host_jobs.sh" "$MEMORY_ROOT/bin/host_jobs.sh"
chmod 700 "$MEMORY_ROOT" "$MEMORY_ROOT/state" "$MEMORY_ROOT/bin/host_jobs.sh"
chmod 600 "$MEMORY_CONFIG"
```

确认同步 clone 的真实提交身份及非交互 Git 认证。不要复用 Robert 业务仓库作为
`memory_repo`。`main` 保持干净，工具固定 SHA；人工编辑 `vault/` 使用另一个编辑 clone。
更新工具时，一并核对配置、依赖及复制到 `bin/` 的 `host_jobs.sh`。

## 3. 配置来源、模型和索引

编辑 Git 外的 `memory.local.toml`。下面是**新建单机集群**的最小示例，
将 `/home/robert`、Agent 路径和模型换成已确认的值。已有集群使用其完整来源名单。

```toml
machine = "robert"
expected_sources = ["robert"]
coordinator = "robert"
legacy_source = "robert-legacy"
project_catalog = "/home/robert/.local/share/agent-memory/tool/deploy/projects.toml"
memory_repo = "/home/robert/.local/share/agent-memory/main"
state_dir = "/home/robert/.local/share/agent-memory/state"
remote = "origin"
bm_command = ["/home/robert/.local/share/agent-memory/bm-venv/bin/bm"]
recall_timeout_seconds = 12

[expected_profiles]
robert = ["codex"]

[model]
name = "gpt-6.2-sol"
reasoning_effort = "high"
timeout_seconds = 180
dream_workers = 1
dream_shard_bytes = 32000
command = ["/home/robert/.local/share/agent-memory/memory-venv/bin/python", "/home/robert/.local/share/agent-memory/tool/deploy/codex_adapter.py", "/home/robert/.local/bin/codex", "/home/robert/.codex"]

[[profiles]]
id = "codex"
provider = "codex"
root = "/home/robert/.codex"
```

`expected_profiles` 必须覆盖 `expected_sources`，本机的名单必须与 `[[profiles]]`
完全一致。`tcodex` 的 provider 是 `codex`，`tclaude` 是 `claude`；其 `root`
使用实际 `.tcodex`、`.tclaude` 或自定义 native home。新项目通过共享项目目录登记，
项目 ID、fork 和 mirror 关系在所有机器上保持一致。

示例模型适配器使用已有 Codex 登录，以无工具 JSON 协议执行。实际 Codex 版本必须支持
该适配器的参数；用获准的合成输入验证后再处理真实内容。也可按工具模型协议配置
`deploy/responses_adapter.py`；它从服务环境读取 `AGENT_MEMORY_RESPONSES_URL` 和
`AGENT_MEMORY_MODEL_TOKEN`。模型名、命令和认证以部署现场验证为准。
为 cron 配置与交互终端相同的安全凭证加载入口，不能依赖交互 shell 自动加载。

在本 shell 定义工具入口，再注册和索引：

```bash
am() {
  PYTHONPATH="$MEMORY_ROOT/tool" "$MEMORY_ROOT/memory-venv/bin/python" -P \
    -m agent_memory --config "$MEMORY_CONFIG" "$@"
}
am --help
"$MEMORY_ROOT/bm-venv/bin/bm" --version
am setup-basic-memory
am index-memory
am index-memory --scope observations
BASIC_MEMORY_CONFIG_DIR="$MEMORY_ROOT/state/basic-memory" \
  BASIC_MEMORY_CLOUD_MODE=false BASIC_MEMORY_AUTO_UPDATE=false \
  "$MEMORY_ROOT/bm-venv/bin/bm" project list --local --json
```

知识和观察分别注册为 `agent-memory-<project-id>-knowledge`、
`agent-memory-<project-id>-observations`。Basic Memory 索引可重建的
`state/basic-memory-vault/` 副本，其自动修改不会写回 Git `vault/`。
自动召回读取知识；观察和未审 Dream 提案不进入默认召回。

需要 Agent 手动搜索时，在其实际 native home 注册 stdio MCP 命令
`bm mcp --project agent-memory-<project-id>-knowledge`，并配置同一个
`BASIC_MEMORY_CONFIG_DIR`、`BASIC_MEMORY_CLOUD_MODE=false` 和
`BASIC_MEMORY_AUTO_UPDATE=false`。stdio MCP 由客户端启动，其进程数量不代表
cron 作业是否配置成功。

## 4. 接入实际 Worker profiles

对每个已登记 profile 生成片段；例如：

```bash
am hook-config --profile codex \
  --python "$MEMORY_ROOT/memory-venv/bin/python" \
  --tool-root "$MEMORY_ROOT/tool"
```

把输出中的 `hooks` 合并到该 profile 原有配置：Codex 使用 native home 的
`hooks.json`，Claude Code 使用 `settings.json`。保留其他 hook、权限、模型和登录配置。
tcodex/tclaude 同样生成各自的片段，不能只修改交互式 Agent 的默认目录。
Robert Worker 的实际 native home、配置的环境 allowlist 和服务环境也要一致。

用获准的合成工程测试每个实际非交互 Worker 及 resume：确认已认可的知识通过
`UserPromptSubmit` 进入上下文，完成后写入本机队列，原始 stdin、结构化 stdout、
退出码及 Robert 的会话恢复绑定保持原契约。随后执行 `am drain`，核对采集结果。
`drain` 可能调用模型；没有 `--publish` 时，观察保留为待推送。

若已验证该非交互版本的 `Stop` 不能可靠入队，用 `hook-config --recall-only`
生成召回 hook，并将该 Worker 的原生 `command` 加上工具提供的完成事件包装。
以 Codex 为例，下面是命令数组，使用真实绝对路径并保留原适配器及已有参数：

```text
["/usr/bin/env", "PYTHONPATH=/home/robert/.local/share/agent-memory/tool", "/home/robert/.local/share/agent-memory/memory-venv/bin/python", "-P", "-m", "agent_memory", "--config", "/home/robert/.config/agent-memory/memory.local.toml", "worker", "--profile", "codex", "--", "/home/robert/.local/bin/codex"]
```

包装只采集完成事件并透传输出，召回仍由 hook 完成。修改后重新验证该 profile 的
真实调用及 resume，并执行 `robert config validate`。失败的 profile 记录为未完成接入。

## 5. 完成首轮回填并配置 cron

首次建立集群时，按固定工具版本的 `docs/deployment.md` 完成同一批次的
`inventory`、`assign`、`extract`、`publish-observations` 和最终 `manifest`。
协调机还需用具有 Robert 依赖的解释器执行只读 `import-robert`，提交独立的
`robert-legacy` 清单。每台机器都要交回与来源登记一致的最终清单；缺失或未完成的
来源必须处理后才能收口。在协调机执行：

```bash
am backfill --batch-id INITIAL_BATCH --manifests /absolute/private/final
```

将批次和目录换成真实值，确认返回成功并生成
`state/batches/INITIAL_BATCH/dream-completed.json`。该标记由成功的回填产生，
不能手工创建空文件来启动每日任务。已有集群使用已完成批次及其真实记录。

**采集和每日 Dream 使用 cron 定时调度。** Robert 常驻程序继续由部署现有的
Supervisor 或宿主服务管理器管理。无需为这两个定时作业新增 Supervisor program。
下面是服务账号的用户 crontab 示例，默认目录与本页安装步骤一致：

```cron
SHELL=/bin/sh
PATH=/home/robert/.local/bin:/usr/local/bin:/usr/bin:/bin
CRON_TZ=Asia/Shanghai
*/15 * * * * /bin/sh /home/robert/.local/share/agent-memory/bin/host_jobs.sh drain >> /home/robert/.local/share/agent-memory/state/drain.log 2>&1
0 4 * * * /bin/sh /home/robert/.local/share/agent-memory/bin/host_jobs.sh daily INITIAL_BATCH >> /home/robert/.local/share/agent-memory/state/dream.log 2>&1
```

用 `crontab -e` 合并，保留已有任务；替换账号路径和 `INITIAL_BATCH`。
每 15 分钟的 `drain` 会采集并推送观察；每日 04:00 的 `daily` 在协调机执行 Dream。
启用前确认观察发布和模型处理已获准。若使用 `/etc/cron.d/agent-memory`，
在时间字段后增加实际服务用户名，并设置符合该 cron 实现要求的文件权限。
确认 cron 服务运行并支持 `CRON_TZ`；否则按主机时区换算时间。macOS 使用
LaunchAgent 调用相同入口，并验证其账号、环境和日历调度。

`host_jobs.sh daily` 在默认 `MEMORY_ROOT/state` 中检查首轮完成标记；它可能无输出退出，
因此退出码 0 不能单独证明 Dream 执行过。自定义目录时设置 `AGENT_MEMORY_INSTALL_DIR`
和 `AGENT_MEMORY_CONFIG`；若 TOML 的 `state_dir` 不在安装目录的 `state/`，
调度器改为从固定工具目录直接执行 `am daily --initial-batch ...` 对应的绝对路径命令，
由 CLI 检查配置中的批次记录。对两个日志配置轮转及私有权限。

<a id="deployment-acceptance"></a>

## 6. 新机器部署验收

交付记录需要逐项说明已完成或具体阻塞原因，不能只报告 Robert `RUNNING`：

- **安装与配置**：工具 SHA、Basic Memory 版本、解释器、服务账号、配置和状态目录；
  完整来源名单、项目目录、协调机身份、全部实际 Worker profiles。
- **索引与召回**：两种 scope 注册及索引成功；在获准的项目中执行
  `bm tool search --project agent-memory-<project-id>-knowledge --mode text --json QUERY`
  查到合成知识，并通过实际 Worker 的 prompt 及 resume 验证召回。使用第 3 节的
  Basic Memory 环境配置，不把仅有进程或 watcher 状态当作成功。
- **采集与发布**：完成事件入队、`am drain` 能处理；在授权后验证
  `host_jobs.sh drain` 的结果和 Git 提交，只包含该批次观察，重跑不重复发布。
  原始 transcript、队列和凭证保留在 Git 外。
- **定时作业**：用 `crontab -l` 或读取实际 `/etc/cron.d` 文件确认两个作业、账号、
  时区、路径和凭证加载；检查 cron 服务以及真实执行日志。`drain` 返回的
  `retryable` 需要核查，即使进程退出成功也不能视为采集正常。
- **Dream**：首轮完成记录存在；在协调机按授权执行一次
  `host_jobs.sh daily INITIAL_BATCH`，检查实际输入 commit、项目结果及
  `state/dream/runs/<run-id>/` 的 `report.md`、`proposal.patch`、`manifest.json`。
  `no_new_observations` 和已有 `pending_review` 是有效结果，模型失败需记录并处理。
- **人工审阅**：Dream 提案通过 `apply-dream` 在干净的审阅 checkout 应用，
  操作者审阅并合入报告和认可的知识；随后同步和重索引，再验证召回。
  定时作业不自动批准或合并知识提案。

`robert doctor` 只覆盖 Robert 自身检查。新机器的 agent-memory、Worker 接入、cron
或 Dream 任一项未完成时，最终部署报告必须明确列出，不能宣称整机部署已完成。
