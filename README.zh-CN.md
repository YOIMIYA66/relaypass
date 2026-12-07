<div align="center">

<img src="docs/assets/icon.svg" alt="relaypass icon" width="80" height="80">

# relaypass

**厂商中立的多 CLI 委派、双向交棒与机械安全门禁工具（原生 Windows + macOS/Linux）。**

通过可组合原语使用本机已登录的官方编程 CLI（`agy`、`claude`、`codex`、`copilot`、`qoder`）——**零反代、零抓 Token**，原生支持**多轮会话续接**、**`.relaypass.toml` 档位配置**、**`--worktree` 隔离写**、**一键安全 `revert`**，以及可选本地验证与可选独立复核。

<p>
  <a href="https://github.com/YOIMIYA66/relaypass/actions/workflows/ci.yml"><img src="https://github.com/YOIMIYA66/relaypass/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/dependencies-zero%20(stdlib)-2ea44f" alt="Zero Dependencies">
  <img src="https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-0078D4" alt="Platforms">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="MIT License"></a>
</p>

[English](README.md) · **简体中文** · [更新日志](CHANGELOG.md) · [实测验收报告](ACCEPTANCE.md) · [Agent Skill](skills/relaypass/SKILL.md) · [卸载回滚](ROLLBACK.md)

</div>

---

## 为什么做 `relaypass`？

`relaypass` 是面向本机官方 CLI 的独立委派与机械安全门禁工具。你可以只委派单个 Agent，也可按需组合只读探索、本地验证、同后端或跨后端独立复核；它不预设宿主 Agent、模型家族或工作流：

- **只调官方原生 CLI**：直接复用 `agy`、`claude`、`codex`、`copilot`、`qodercli` 的本机官方登录态；零反代、零提取 Token、零伪造协议。
- **真正的双向多轮交棒**：Agent 遇到歧义可用 `NEED_INPUT` 暂停发问，用 `reply` 或 `cycle --resume-job` 续接**同一原生会话 ID**，上下文零丢失。
- **可组合自动循环（`cycle`）**：按需组合 `Worker 执行 → 机械门禁 → 可选本地验证门禁 → 可选独立 Reviewer → 自动复修`。使用 `--no-review` 可仅运行执行与验证，也可用独立 `review` 命令显式复核。
- **外部机械门禁 + 一键安全 `revert`**：强校验 `--allow` 白名单、`--deny` 禁碰路径、默认 `HEAD` 未变（`forbid_commit=True`，可通过 `--allow-commit` 配置）、`--audit-log-unchanged` 日志 SHA-256 不变、非 Git fail-closed 与 Reviewer 零改动；一旦触发违规，`relaypass revert <job_id>` 仅撤销该任务改动，不伤及无关 WIP。
- **有界多开并发 + `--worktree` 隔离写**：默认支持 4 并发（纯 Python 标准库锁：Windows 使用 `msvcrt`，POSIX 使用 `fcntl`）；只读/复核自由并行，写任务既支持 `--allow` 不相交并行，也支持 `--worktree` 自动创建独立隔离 worktree 并导出 `changes.patch`。
- **零第三方依赖 + `.relaypass.toml` 档位配置**：纯 Python 3.11+ 标准库（`tomllib`），附带 Windows 免装 `.cmd` 启动器与通用 `SKILL.md`。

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

---

## 快速安装与上手

### 一键复制给 AI 自动安装

直接复制以下提示词发给 **Claude Code / Codex CLI / Antigravity / Cursor / Qoder CLI**，即可自动完成安装、注册通用 Skill 与只读探测：

```text
请帮我在本机安装并验证 YOIMIYA66/relaypass：

1. 先检查环境：`git --version` 与 Python `3.11+`（`python --version` 或 `py -3 --version`）。
2. 将 `https://github.com/YOIMIYA66/relaypass.git` 克隆到合适的本地目录（如目录不明确请先向我确认）。
3. 执行 `pip install -e .` 安装（纯 Python 标准库、零第三方依赖）；或在 Windows 上将 `<clone-dir>\bin` 加入用户 `PATH`（直接调用 `bin\relaypass.cmd`，必要时用 `RELAYPASS_PYTHON` 指定解释器）。
4. 复制 `skills/relaypass/SKILL.md` 到 `~/.agents/skills/relaypass/SKILL.md`，完成跨工具通用 Agent Skill 注册。
5. 运行只读校验：`relaypass --version` 与 `relaypass probe`，并向我汇报本机已就绪的官方 CLI（`agy` / `claude` / `codex` / `copilot` / `qodercli`）。
6. 安全边界：不要消耗任何模型额度，不要改动现有官方 CLI 的登录态或 Token；如需新建 `~/.config/relaypass/config.toml` 或项目 `.relaypass.toml`，请先征得我确认。
```

### 手动安装

```bash
git clone https://github.com/YOIMIYA66/relaypass.git
cd relaypass
pip install -e .        # 或在 Windows 上直接把 <目录>\bin 加入用户 PATH
relaypass probe         # 探测本机已安装的官方 CLI 与可用模型
```

注册通用 Agent Skill（支持 Antigravity、Claude Code、Codex、Copilot、Qoder 及各类通用 Skill 管理工具）：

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
```

所有流程均可选 `--worktree` 隔离执行并导出 `changes.patch`。

常用后续动作：

```bash
# 代理暂停提问（退出码 2）时，续接同一原生会话并继续所选循环：
relaypass cycle --resume-job <job_id> --message "采用方案 B，保持公开签名不变。"

# 命中门禁违规（退出码 5）时，一键精准回滚该任务改动（不碰无关未提交修改）：
relaypass revert <job_id> --reason "gate_failed cleanup"

# 检查实际 diff/patch 与所需验证后验收（默认清理 worktree，可加 --keep-worktree 保留）：
relaypass accept <job_id> --note "已检查并验收"
```

## 语义化退出码

| 退出码 | 状态 | 含义与后续动作 |
| :---: | :--- | :--- |
| `0` | `ready_for_final_review` / `completed` / `awaiting_review` / `accepted` / `cancelled` / `reverted` | 已完成当前阶段，可继续所选流程、可选复核或验收与收口 |
| `1` | `error` | 运行、校验、配置、适配器或并发限制错误；CLI 参数错误同样返回退出码 `1` 与纯 JSON（`invalid_args`，不与退出码 `2` 冲突） |
| `2` | `need_input` | 代理发问，调用 `cycle --resume-job <id> --message "..."` 回复 |
| `3` | `blocked` | 命中硬关卡，立即停止并向用户汇报 |
| `4` | `review_failed` | 自动复修预算用尽后 Reviewer 仍判 `FAIL` |
| `5` | `gate_failed` / `revert_incomplete` | 触发机械安全门禁（可执行 `relaypass revert <job_id>` 安全撤销），或 `revert` 存在未能安全还原的项（查看 `revert.skipped`） |
| `6` | `verify_failed` | 本地 `--enforce-verify` 验证命令在复修预算用尽后仍失败（已跳过 Reviewer 以省积分） |

---

## 许可与致谢

本项目采用 [MIT License](LICENSE) 开源。

`qodercli 1.1.103` 的 `stream-json` 结构、内置 `mcp_call` / `mcp_get` / `mcp_list` 代理工具禁用与本地会话 transcript 核验思路参考了 MIT 协议项目 [rullerzhou-afk/codex-cli-delegate](https://github.com/rullerzhou-afk/codex-cli-delegate)，并在此基础上从零重构为原生支持 Windows + POSIX 的多 Agent 协作与机械门禁框架。
