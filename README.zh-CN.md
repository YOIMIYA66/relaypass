<div align="center">

<img src="docs/assets/icon.svg" alt="relaypass icon" width="80" height="80">

# relaypass

**厂商中立的多 CLI 委派、双向交棒与机械安全门禁工具（原生 Windows + macOS/Linux）。**

通过可组合原语使用本机已登录的官方编程 CLI（`agy`、`claude`、`codex`、`copilot`、`cursor`、`dsh`、`gemini`、`grok`、`kiro`、`opencode`、`qoder`）——**零反代、零抓 Token**，原生支持**多轮会话续接**、**`.relaypass.toml` 档位配置**、**`--worktree` 隔离写**、**一键安全 `revert`**，以及可选本地验证与可选独立复核。

<p>
  <a href="https://github.com/YOIMIYA66/relaypass/actions/workflows/ci.yml"><img src="https://github.com/YOIMIYA66/relaypass/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://pypi.org/project/relaypass/"><img src="docs/assets/badges/pypi-relaypass.svg" alt="PyPI: relaypass" height="20"></a>
  <img src="docs/assets/badges/python-3-11.svg" alt="Python 3.11+">
  <img src="docs/assets/badges/dependencies-zero-stdlib.svg" alt="Zero Dependencies">
  <img src="docs/assets/badges/platform-windows-macos-linux.svg" alt="Platforms">
  <a href="LICENSE"><img src="docs/assets/badges/license-mit.svg" alt="MIT License"></a>
</p>

[English](README.md) · **简体中文** · [开发路线图](docs/ROADMAP.md) · [更新日志](CHANGELOG.md) · [实测验收报告](ACCEPTANCE.md) · [Agent Skill](skills/relaypass/SKILL.md) · [卸载回滚](ROLLBACK.md)

</div>

<p align="center">
  <img alt="relaypass 15 秒终端演示：probe 探测、worktree 隔离机械门禁与盲审闭环、安全 apply 预检" src="docs/assets/terminal-demo.gif" width="92%">
</p>

---

## 为什么做 `relaypass`？

`relaypass` 是面向本机官方 CLI 的独立委派与机械安全门禁工具。你可以只委派单个 Agent，也可按需组合只读探索、本地验证、同后端或跨后端独立复核；它不预设宿主 Agent、模型家族或工作流：

- **只调官方原生 CLI**：直接复用 `agy`、`claude`、`codex`、`copilot`、`cursor-agent`、`dsh`、`gemini`、`grok`、`kiro-cli`、`opencode`、`qodercli` 共 11 个本机官方登录态；零反代、零提取 Token、零伪造协议。
- **真正的双向多轮交棒**：Agent 遇到歧义可用 `NEED_INPUT` 暂停发问，用 `reply` 或 `cycle --resume-job` 续接**同一原生会话 ID**，上下文零丢失。
- **可组合自动循环（`cycle`）**：按需组合 `Worker 执行 → 机械门禁 → 可选本地验证门禁 → 可选独立 Reviewer → 自动复修`，内置首轮 `verify_cmds` 前置注入、仅阻塞项返修反馈（绝不因 `P3` 建议浪费返修）、按适配器能力门控的 Stage 2 暖会话复审（`--resume-reviewer` / `--no-resume-reviewer`，附增量 fix diff 与反门柱移动规则）及一轮只读尾注补票。使用 `--no-review` 可仅运行执行与验证，也可用独立 `review` 命令显式复核。
- **外部机械门禁 + 一键安全 `revert`**：强校验 `--allow` 白名单（违规输出 `gate_details` 越界明细）、`--deny` 禁碰路径、默认 `HEAD` 未变（`forbid_commit=True`，可通过 `--allow-commit` 配置）、共享 `.git/config` 安全键白名单指纹（避免并发 worktree 写无关分支段误杀，同时保持 `config.worktree` 严格原始哈希）、`--audit-log-unchanged` 日志 SHA-256 不变、`--max-files-changed` / `--max-diff-lines` / `--block-secrets` 内容门禁、非 Git fail-closed 与 Reviewer 零改动；一旦触发违规，`relaypass revert <job_id>` 仅撤销该任务改动，不伤及无关 WIP。
- **有界多开并发 + `--worktree` 隔离写**：默认支持 4 并发（支持 `.relaypass.toml`、`RELAYPASS_MAX_CONCURRENT` 与 `--max-concurrent` 配置，纯 Python 标准库锁：Windows 使用 `msvcrt`，POSIX 使用 `fcntl`）；只读/复核自由并行，写任务既支持 `--allow` 不相交并行，也支持 `--worktree` 自动创建独立隔离 worktree 并导出 `changes.patch`。
- **声明式 TOML DAG + 零额度基准测试**：预览或执行经过校验的 run/cycle/synthesize 工作流，支持检查点与 Mermaid 轨迹；无需消耗模型额度即可测量探测缓存、快照与 fake 门禁循环性能。
- **完整 MCP 协议面**：通过 stdio 提供 15 个工具、flow 检查点资源、资源模板、内置提示词与可选实时进度通知。
- **零第三方依赖 + `.relaypass.toml` 档位配置**：纯 Python 3.11+ 标准库（`tomllib`），附带 Windows 免装 `.cmd` 启动器与通用 `SKILL.md`。

### 与其他方案对比

| 维度 | `relaypass` | 手动切换终端 | 单一厂商 SDK | 非官方 API 代理 |
| :--- | :--- | :--- | :--- | :--- |
| 只调官方 CLI（零封号风险） | 是 — 复用 11 个本机官方 CLI 的现有登录态 | 是 — 同样的 CLI，但全靠手动 | 否 — 使用厂商 SDK/API 而非官方 CLI | 否 — 依赖代理或抓取的凭据 |
| 跨厂商 11 个后端 | 是 — 一个工具，所有后端均为对等能力 | 部分 — 可以做到，但需逐个 CLI 人工照看 | 否 — 锁定单一厂商 | 部分 — 取决于代理暴露了什么 |
| 原生多轮会话续接 | 是 — `reply` / `cycle --resume-job` 续接同一原生会话 | 否 — 手工复制粘贴上下文 | 部分 — 仅厂商自有线程 API | 否 — 无状态或模拟会话 |
| 机械写/提交/验证门禁 | 是 — allow/deny、HEAD 守卫、审计日志 SHA-256、验证门禁 | 否 — 全凭人工自觉 | 否 — 不提供 | 否 — 不提供 |
| 零运行时依赖 | 是 — 仅 Python 3.11+ 标准库 | 是 — 无需安装任何东西 | 否 — 厂商 SDK 依赖树 | 部分 — 依赖代理服务 |
| 独立零上下文复核 | 是 — 全新只读 Reviewer，结论 fail-closed | 否 — 同一会话自审 | 部分 — 需自行搭建 | 否 — 不提供 |

---

## 设计原则

- **中立与独立**：`relaypass` 是通用、工作流无关的 CLI 工具，不内置任何厂商、模型或工作流偏向；所有真实后端均为对等能力。
- **可组合原语**：`start`/`reply`、`start --role readonly`、可选 `review`、`cycle` 与 `cycle --no-review` 均可独立使用或自由组合。
- **策略归用户所有**：个人模型路由、推理档位与多级复核策略应放在用户 `.relaypass.toml` 档位或外部包装工具中，而非 relaypass 默认值。

---

## 可组合委派与门禁架构

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/workflow-zh-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/workflow-zh-light.svg">
    <img alt="relaypass 多 Agent 协作与机械门禁闭环" src="docs/assets/workflow-zh-light.svg" width="100%">
  </picture>
</p>

<p align="center">
  <sub>交互式流程图：<a href="docs/assets/workflow-zh.html">docs/assets/workflow-zh.html</a></sub>
</p>

### 架构与机械安全门禁流程

```mermaid
flowchart LR
    A["协调方（IDE / Agent / Flow）"] --> B["start / cycle"]
    B --> C["官方无头 CLI（11 个后端，隔离 worktree）"]
    C --> D["机械门禁（allow/deny、.git 哈希守卫、verify）"]
    D --> E["零上下文 Reviewer"]
    E --> F["accept / apply / revert"]
```

---

## 快速安装与上手

### 方式一：从 PyPI 安装（推荐）

```bash
pip install relaypass
# 或无需全局安装，直接运行：
uvx relaypass doctor --pretty
```

`relaypass` 声明零运行时依赖，`pip install relaypass` 不会引入任何第三方包。

### 方式二：从源码安装（贡献者）

```bash
git clone https://github.com/YOIMIYA66/relaypass.git
cd relaypass
pip install -e .
relaypass --version
python -m relaypass --version
```

`python -m relaypass` 与 `relaypass` 可执行命令等价。安装包包含 PEP 561 `relaypass/py.typed` 标记，类型检查器可直接使用 `relaypass.flow` 及其他 Python API 的内联类型注解。

每个 GitHub Release 均附带已验证的 wheel、sdist 与 `SHA256SUMS.txt`；也可通过零 Token 的 PyPI OIDC Trusted Publishing 发布。配置与发布流程见 [Publishing relaypass](docs/PUBLISHING.md)。

### 方式三：Windows 免装启动器（无需 `pip`）

将 `<clone-dir>\bin` 加入用户 `PATH` 即可直接调用 `relaypass`（由 `bin\relaypass.cmd` 驱动；可用 `RELAYPASS_PYTHON` 指定 Python 3.11+ 解释器）。

### 一键复制给 AI 自动安装

直接复制以下提示词发给 **Claude Code / Codex CLI / Antigravity / Cursor / Qoder CLI**，即可自动完成安装、注册通用 Skill 与只读探测：

```text
请帮我在本机安装并验证 YOIMIYA66/relaypass：

1. 先检查环境：`git --version` 与 Python `3.11+`（`python --version` 或 `py -3 --version`）。
2. 将 `https://github.com/YOIMIYA66/relaypass.git` 克隆到合适的本地目录（如目录不明确请先向我确认）。
3. 执行 `pip install -e .` 安装（纯 Python 标准库、零第三方依赖）；或在 Windows 上将 `<clone-dir>\bin` 加入用户 `PATH`（直接调用 `bin\relaypass.cmd`，必要时用 `RELAYPASS_PYTHON` 指定解释器）。
4. 复制 `skills/relaypass/SKILL.md` 到 `~/.agents/skills/relaypass/SKILL.md`，完成跨工具通用 Agent Skill 注册。
5. 运行只读校验：`relaypass --version` 与 `relaypass probe`，并向我汇报本机已就绪的官方 CLI（`agy` / `claude` / `codex` / `copilot` / `cursor-agent` / `dsh` / `gemini` / `grok` / `kiro-cli` / `opencode` / `qodercli`）。
6. 安全边界：不要消耗任何模型额度，不要改动现有官方 CLI 的登录态或 Token；如需新建 `~/.config/relaypass/config.toml` 或项目 `.relaypass.toml`，请先征得我确认。
```

### 探测与诊断

```bash
relaypass probe         # 探测本机已安装的官方 CLI 与可用模型
relaypass probe --no-cache
relaypass doctor --pretty
relaypass doctor --no-cache --cwd "<repo>" --backend copilot --backend kiro
relaypass doctor --fix-dry-run --pretty
relaypass doctor --fix --pretty

# 从实时 CLI 解析器生成补全脚本
eval "$(relaypass completions bash)"
relaypass completions zsh
relaypass completions powershell | Out-String | Invoke-Expression
```

`relaypass doctor` 通过一份 JSON 报告检查运行时、Git/worktree 就绪状态、状态目录健康与后端可用性；`--cwd` 指定待检查仓库，`--backend` 可重复使用以限定探测后端。成功探测结果使用二进制指纹缓存；`probe` 与 `doctor` 均可传入 `--no-cache`，跳过缓存读写并执行实时探测。`--fix` 可安全修复缺失状态目录、失效槽位与损坏的 `probe_cache.json`；`--fix-dry-run` 仅预览修复，两个参数同时出现时优先预览。

补全命令默认输出可直接用于 Bash `eval` 或 PowerShell `Invoke-Expression` 的原始脚本；添加 `--json`（可选 `--pretty`）可获取包含脚本与安装提示的 JSON 封装。

### 初始化项目与 MCP 客户端

```bash
# 默认仅预览，不写入文件
relaypass init --cwd .

# 写入 .relaypass.toml 与 .cursor/mcp.json
relaypass init --cwd . --mcp cursor --write
```

初始化向导会探测已安装的 CLI，并在 JSON 预览中返回生成的 TOML。覆盖已有输出需加 `--force`；可用 `--profile-out` / `--mcp-out` 自定义目标路径，或用 `--no-cache` 实时探测。

注册通用 Agent Skill（适用于全部受支持官方 CLI 及各类通用 Skill 管理工具）：

```bash
mkdir -p ~/.agents/skills/relaypass
cp skills/relaypass/SKILL.md ~/.agents/skills/relaypass/SKILL.md
```

### 用 `.relaypass.toml` 把 10 行命令缩成 1 行

在项目根目录放置 `.relaypass.toml`（或全局 `~/.config/relaypass/config.toml`）：

```toml
[defaults]
backend = "claude"
model = "<model>"
effort = "<effort>"
reviewer_backend = "codex"
reviewer_model = "<model>"
reviewer_effort = "<effort>"
review = true
deny = ["data/sealed/**"]
audit_logs = ["runs/test_access.log"]
enforce_verify = true
max_fix_rounds = 1

[profiles.verify-only]
review = false

[profiles.cross-backend]
backend = "copilot"
model = "<model>"
reviewer_backend = "qoder"
reviewer_model = "<model>"
```

在任意档位设置 `review = false`，或传入 `--no-review`，即可跳过独立复核。安全限制列表（`deny`、`audit_logs`）在全局、项目与 CLI 三层之间取**并集**（union），因此更窄的档位也绝不会丢掉项目级的保护。由于 `--cwd` 下的项目 `.relaypass.toml` 会自动加载（且 `enforce_verify = true` 时会在本机执行 `verify_cmds`），对不可信外部仓库请显式传 `--config` 覆盖。

```bash
# 查看合并后的生效配置
relaypass config show --cwd "<repo>" --profile verify-only

# 1. 单 Agent 直接委派，带 allow/deny/audit/git 机械门禁
relaypass start --cwd "<repo>" --backend claude --model "<model>" \
  --allow "src/module.py" --brief "修复 src/module.py 的边界问题。"
relaypass reply <job_id> --message "保持公开签名不变。"

# 2. 只读探索或审计
relaypass start --cwd "<repo>" --backend codex --model "<model>" \
  --role readonly --brief "检查错误处理并报告发现。"

# 3. 仅执行 + 机械门禁 + 本地验证的自动复修循环
relaypass cycle --cwd "<repo>" --backend copilot --model "<model>" \
  --allow "src/module.py" --allow "tests/test_module.py" \
  --verify-cmd "python -m pytest -q tests/test_module.py" \
  --enforce-verify --no-review \
  --brief "修复边界问题并补充回归测试。"

# 4. 可选的同后端或跨后端独立复核
relaypass cycle --cwd "<repo>" --backend qoder --model "<model>" \
  --reviewer-backend claude --reviewer-model "<model>" \
  --allow "src/module.py" --brief "修复边界问题。"
# 也可在 start 后单独运行：relaypass review <job_id> --backend codex --model "<model>"

# 预览声明式 TOML DAG，不调用任何后端
relaypass flows run examples/flow_pipeline.toml --dry-run

# 运行可复现的离线基准测试，不消耗模型额度
relaypass bench --no-probe --runs 1

# 汇总本地任务与流程的耗时、门禁通过率、返工率、花费与高频门禁违规
relaypass stats --days 30 --format markdown --raw
relaypass stats --format csv --output stats.csv

# 输出或导出纯标准库 Draft 2020-12 JSON Schema（支持 VS Code / Cursor / Zed TOML 自动补全与校验）
relaypass schema config --pretty
relaypass schema --output ./schemas

# 运行静态 Schema + 语义预检，并预览声明式 Flow 的 ASCII / Mermaid DAG 图
relaypass validate .relaypass.toml --strict --raw
relaypass validate examples/flow_pipeline.toml --pretty
relaypass flows graph examples/flow_pipeline.toml --format ascii --raw

# 启用 Diff 规模 / 凭据防泄漏机械门禁，并在 stderr 输出纯 NDJSON 细粒度阶段进度流
relaypass cycle --cwd "<repo>" --backend qoder --model "<model>" \
  --allow "src/module.py" --max-files-changed 5 --max-diff-lines 200 --block-secrets \
  --stream-events --brief "修复边界问题。"
```

示例流程使用内置 `fake` 后端；去掉 `--dry-run` 即可执行并行只读分析与最终综合。`relaypass bench` 与 `relaypass stats` 均支持 `--format markdown --raw`（`stats` 亦支持 `csv`）与 `--output <path>` 导出。`docs/schemas/` 提供静态 IDE Schema（`relaypass-config.schema.json` 与 `flow-spec.schema.json`），可直接用于编辑器 TOML 校验；`start`/`reply`/`review`/`cycle` 均支持 `--stream-events`（以及 MCP `notifications/progress` 细粒度阶段进度推送）。

所有流程均可选 `--worktree` 隔离执行并导出 `changes.patch`。`cycle --max-credits <n> --max-cost-usd <usd>` 会在累计积分或美元成本达到任一上限时，于额外复核/复修轮次前停止，并返回 `state="budget_exceeded"` 与退出码 `6`。

常用后续动作：

```bash
# 代理暂停提问（退出码 2）时，续接同一原生会话并继续所选循环：
relaypass cycle --resume-job <job_id> --message "采用方案 B，保持公开签名不变。"

# 命中门禁违规（退出码 5）时，一键精准回滚该任务改动（不碰无关未提交修改）：
relaypass revert <job_id> --reason "gate_failed cleanup"

# 检查实际 diff/patch 与所需验证后验收（默认清理 worktree，可加 --keep-worktree 保留）：
relaypass accept <job_id> --note "已检查并验收"

# 预检或落地 worktree 补丁；--accept 同时验收任务并清理其 worktree：
relaypass apply <job_id> --check
relaypass apply <job_id> --accept

# 落地并行 worktree 补丁前，检测任务间的文件改动冲突：
relaypass apply --check-overlaps <job1> <job2>
```

`relaypass apply` 在修改目标文件前先运行 `git apply --check`；`--no-3way` 可关闭三方应用，`--target-cwd <dir>` 可指定其他目标目录。

### 清理非活动任务状态

```bash
# 预览默认保留策略（保留最新 20 个，并清理超过 7 天的符合条件任务）：
relaypass prune --dry-run

# 保留最新 50 个符合条件任务，并清理超过 30 天的符合条件任务：
relaypass prune --keep-last 50 --older-than-days 30
```

`--keep-last` 与 `--older-than-days` 是独立过滤器；同时设置时，符合任一条件的任务都会被清理。清理采用 fail-closed 策略：活动槽位、存活 worktree、运行中/取消中任务、近期不可读目录与符号链接均受保护。使用 `--dry-run` 可查看 JSON 清理计划而不删除任何内容。

### 实时监控与静态文档站

```bash
# 输出一次终端快照（含实时 PHASE 列）、NDJSON 快照，或单任务阶段时间线跟踪
relaypass watch --once --no-color
relaypass watch --once --format json
relaypass watch --job <job_id> --once --no-color

# 构建可搜索的零依赖静态文档站
python scripts/build_docs_site.py --out site
```

不带 `--once` 时，`relaypass watch` 默认每秒刷新；可用 `--interval`、`--limit` 与 `--flow-limit` 调整。文档构建器仅使用 Python 标准库，`.github/workflows/docs.yml` 提供可选启用的 GitHub Pages 部署流程。可查阅本地[兼容性矩阵](docs/COMPATIBILITY.md)或浏览[在线文档站](https://yoimiya66.github.io/relaypass/)。

## 本地工作台

使用内置工作台指向同一个状态目录，即可在本地浏览器检查协作线程、门禁透视（Gate X-Ray 行内批注）、返工血缘与遥测统计：

```bash
relaypass ui --state-dir ./state --open
```

仅监听本地回环地址、零运行时依赖、内置中英双语与浅/深色切换；加 `?mode=compact` 可切为窄侧栏布局，加 `--notify` 可开启待办桌面提醒。详见 [本地工作台指南](docs/WORKBENCH.md)。

<p align="center">
  <img alt="relaypass 本地工作台 — Gate X-Ray 门禁透视与行内 P1 批注演示" src="docs/assets/workbench-gate-xray.png" width="100%">
</p>

## MCP 服务与审计报告

零依赖 `relaypass mcp` 通过 stdio 提供全部 15 个工具（包括 `relaypass_flow_run`）、`relaypass://flow/<flow_id>` 检查点资源、`resources/list` / `resources/read` / `resources/templates/list`、经 `prompts/list` / `prompts/get` 获取的三个内置提示词，以及可选 `_meta.progressToken` `notifications/progress` 实时进度流；支持 NDJSON 与 `Content-Length` JSON-RPC 2.0 帧，stdout 仅用于协议消息。详见 [MCP 使用指南](docs/MCP.md) 与 [`examples/mcp/`](examples/mcp/)。通用 MCP 客户端配置示例：

```json
{
  "mcpServers": {
    "relaypass": {
      "command": "relaypass",
      "args": ["mcp", "--state-dir", "<state-dir>"]
    }
  }
}
```

可将任意持久化任务（包括失败终态）导出为独立 Markdown 或完全离线的单文件 HTML5 审计报告：

```bash
relaypass report <job_id>
relaypass report <job_id> --format html --output report.html
# --raw 直接输出正文；--no-patch 省略 changes.patch。

# 管理持久化的 flow 检查点：
relaypass flows list --pretty
relaypass flows show <flow_id> --pretty
relaypass flows prune --keep-last 20 --dry-run --pretty
```

## 带护栏的 Python 工作流 API

`relaypass.flow` 可在 Python 中复用相同的原生会话与机械门禁，提供类型化步骤结果、有界并行扇出、只读综合、可选门禁失败自动回滚与 Mermaid 轨迹：

```python
import sys
from relaypass.flow import agent, flow

writer = agent("codex", "<model>", allow=["src/**"], worktree=True)
reviewer = agent("codex", "<model>", role="readonly")

with flow(
    "<repo>", auto_revert_on_gate_fail=True,
    flow_id="implementation-options", event_stream=sys.stderr,
) as ctx:
    implementations = ctx.parallel([
        ("option-a", writer, "Implement option A in src/."),
        ("option-b", writer, "Implement option B in src/."),
    ])
    summaries = "\n".join(f"{item.stage}: {item.summary}" for item in implementations)
    _, comparison = ctx.synthesize(
        summaries,
        agents=[reviewer, reviewer],
        synthesizer=reviewer,
    )
    print(comparison.response_text)
    print(ctx.to_mermaid())
```

`flow_id` 启用原子 DAG 检查点，`event_stream` 输出结构化 NDJSON 事件。使用 `flow("<repo>", resume_from="implementation-options", event_stream=sys.stderr)` 可跳过已成功阶段并续跑；`ansi_progress=True` 可选启用 TTY 进度显示。详见 [Flow 使用指南](docs/FLOW.md) 与离线示例 [`examples/flow_resume.py`](examples/flow_resume.py)。

每个 `AgentSpec` 都携带 allow/deny/audit/git/verify 护栏。多个 writer 共享一个工作区时，`parallel()` 会强制要求所有 writer 设置 `worktree=True`；`synthesize()` 会强制投票者与综合者均为 `readonly`。`StepResult` 支持原生会话 `reply()`、可选 `review()`、`accept()` 与 `revert()`，`FlowContext.summary()` 则汇总门禁与耗时。

---

## 受支持的官方 CLI 后端

| 后端 | 官方 CLI 与无头传输 | 原生会话续接 | 角色隔离 | 推理档位 | 验证级别 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `agy` | `agy`（`1.5.25+`），stdin `stream-json` | `--conversation <conversation_id>` | 每轮独立 `--settings agy_settings.json`，按 worker/只读角色限制写文件、命令、MCP、URL 与 git 变更，并启用 `--sandbox` | `--effort`：`low`、`medium`、`high`、`xhigh`、`max`（严格校验） | 真机端到端验证（`1.5.25`） |
| `claude` | `claude -p --output-format json` | `--resume <session_id>` | worker 使用 `acceptEdits`，只读角色使用 `dontAsk`；按角色配置工具白名单、`--disallowed-tools` 与 git-push 拒绝规则 | `--effort` 透传原生 CLI | **离线契约测试覆盖** |
| `codex` | `codex exec --json`，stdin 管道输入 | `codex exec resume <thread_id>` | 按 worker/只读角色设置 `-s` 或 `-c sandbox_mode` | 透传 `model_reasoning_effort` | **离线契约测试覆盖** |
| `copilot` | `copilot --output-format json --silent`，stdin 管道输入 | `--resume=<session_id>` | 按角色允许/拒绝工具，覆盖写文件、shell 与 git 变更控制 | 透传 `--reasoning-effort` | 端到端实测通过（`1.0.124`；两轮只读 `start` + `--resume` `reply` + 门禁） |
| `cursor` | `cursor-agent`（回退 `agent`）`-p --output-format stream-json`，stdin 管道输入 | `--resume <session_id>` | 仅 `worker` 使用 `--force`，只读角色不使用 | 不支持；设置时立即报错 | **离线契约测试覆盖** |
| `dsh` | `dsh --profile headless --json --approval-policy never -`，stdin 管道输入，可选每轮 `--patch <round_dir/dsh_patch.json>` | `--session-id <session_id>` | worker 使用 `--permission-mode workspace-write`，其他角色使用 `read-only` | `off`、`low`、`high`、`max`（严格校验，其余立即报错） | **离线契约测试覆盖** |
| `gemini` | `gemini --output-format stream-json -p ""`，stdin 管道输入 | `--resume <session_id>` | worker 使用 `--approval-mode auto_edit`，其他角色使用 `plan` | 不支持；设置时立即报错 | **离线契约测试覆盖** |
| `grok` | `grok -p --prompt-file <round_dir/prompt.md> --output-format streaming-json --no-auto-update` | `--resume <session_id>` | worker 使用 `--permission-mode acceptEdits` 并拒绝 git-push；只读角色使用 `--sandbox read-only --permission-mode dontAsk` | 不支持；设置时立即报错 | **离线契约测试覆盖** |
| `kiro` | `kiro-cli chat --no-interactive --output-format stream-json`，stdin 管道输入 | 精确 `--resume-id <session_id>` | worker 使用 `--trust-all-tools`；只读角色使用 `--trust-tools read,grep,glob,fs_read` | `--effort`：`low`、`medium`、`high`、`xhigh`、`max`（严格校验） | 端到端实测通过（`kiro-cli 3.7.1`；ACP `stream-json` + credits；两轮只读 `start` + `--resume-id` `reply` + 门禁） |
| `opencode` | `opencode run --format json`，stdin 管道输入 | `--session <session_id>` | 每轮独立 `OPENCODE_PERMISSION`：worker 控制 edit/bash，只读角色拒绝 edit/bash | 不支持；设置时立即报错 | **离线契约测试覆盖** |
| `qoder` | `qodercli`（`1.1.103+`）`--print --output-format stream-json` | `--resume <uuid>` | 按角色设置 `--tools` / `--disallowed-tools`，并交叉核验原生 transcript | 透传 `--reasoning-effort` | 真机端到端验证（`1.1.103`） |

内置 `fake` 后端提供确定性的脚本化轮次，用于完整离线 CLI 与门禁测试。验证级别严格区分：`agy`、`copilot`（`1.0.124`）、`kiro`（`kiro-cli 3.7.1`）与 `qoder` 已在真实本机 CLI 上完成端到端验证；`claude`、`codex`、`cursor`、`dsh`、`gemini`、`grok`、`opencode` 共七个后端仅有离线契约测试覆盖，**不宣称真机 E2E**。没有已验证推理档位参数的后端会拒绝 `--effort`，绝不静默忽略。

第三方 `BackendAdapter` 子类可在包元数据中通过 `entry_points("relaypass.adapters")` 注册：

```toml
[project.entry-points."relaypass.adapters"]
my_backend = "my_package.adapters:MyAdapter"
```

插件采用懒加载发现机制，插件名称不得遮蔽内置官方适配器。

---

## 语义化退出码

| 退出码 | 状态 | 含义与后续动作 |
| :---: | :--- | :--- |
| `0` | `ready_for_final_review` / `completed` / `awaiting_review` / `accepted` / `cancelled` / `reverted` | 已完成当前阶段，可继续所选流程、可选复核或验收与收口 |
| `1` | `error` | 运行、校验、配置、适配器或并发限制错误；CLI 参数错误同样返回退出码 `1` 与纯 JSON（`invalid_args`，不与退出码 `2` 冲突） |
| `2` | `need_input` | 代理发问，调用 `cycle --resume-job <id> --message "..."` 回复 |
| `3` | `blocked` | 命中硬关卡，立即停止并向用户汇报 |
| `4` | `review_failed` | 自动复修预算用尽后 Reviewer 仍判 `FAIL` |
| `5` | `gate_failed` / `revert_incomplete` | 触发机械安全门禁（可执行 `relaypass revert <job_id>` 安全撤销），或 `revert` 存在未能安全还原的项（查看 `revert.skipped`） |
| `6` | `verify_failed` / `budget_exceeded` | 本地 `--enforce-verify` 验证命令在复修预算用尽后仍失败，或 `cycle --max-credits` / `--max-cost-usd` 达到配置的消费上限并停止后续轮次 |

---

## 开发与架构卫生

- `relaypass/prune.py` 提供 fail-closed 的非活动任务状态清理；`relaypass/policy_worktree.py` 与 `runner_common.py`、`runner_admin.py`、`runner_cycle.py`、`runner_worker.py` 构成无循环依赖的拆分架构。
- `python -B -X utf8 scripts/check_limits.py`：CI 中的标准库 AST 零债门禁，要求所有模块 `<= 600` 有效行、所有函数 `<= 120` 有效行，禁止内部循环导入，且不再保留祖父豁免基线。
- `ruff check relaypass tests scripts` 与全包 `mypy`（Linux 本机及 `--platform win32` typeshed 双平台校验）共同构成 lint 与类型门禁。
- `python scripts/live_e2e.py --backend <name> [--model <m>] [--effort <e>] [--timeout 90] [--mode readonly|worktree] [--json|--markdown]`：针对任意已安装官方 CLI 运行标准化一致性检查——先建一个带确定性 canary 文件的临时 Git 仓库，探测后端，在同一原生会话内执行两轮只读 `start` + `reply`，并可追加 `--worktree --allow notes.txt` 作用域写测试（要求导出 `changes.patch` 且源仓库保持干净），最终输出脱敏的 JSON 或 Markdown 报告（通过退出 `0`，失败退出 `1`）。离线验证请用 `--backend fake`，对应测试见 `tests/test_live_e2e_harness.py`。
- 适配器注册表采用线程安全懒加载；后端探测与各适配器探测并发执行，`capture_snapshot()` 批量执行 `git rev-parse` 并并行运行独立的只读 Git 查询。
- 开发流程见 [CONTRIBUTING.md](CONTRIBUTING.md)；支持版本与私密漏洞报告流程见 [SECURITY.md](SECURITY.md)。

---

## 许可与致谢

本项目采用 [MIT License](LICENSE) 开源。

`qodercli 1.1.103` 的 `stream-json` 结构、内置 `mcp_call` / `mcp_get` / `mcp_list` 代理工具禁用与本地会话 transcript 核验思路参考了 MIT 协议项目 [rullerzhou-afk/codex-cli-delegate](https://github.com/rullerzhou-afk/codex-cli-delegate)，并在此基础上从零重构为原生支持 Windows + POSIX 的多 Agent 协作与机械门禁框架。
