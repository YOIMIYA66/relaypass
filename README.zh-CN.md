<div align="center">

<img src="docs/assets/icon.svg" alt="relaypass icon" width="80" height="80">

# relaypass

**多 Agent 本地 CLI 协作、双向交棒与机械安全门禁中继框架（原生 Windows + macOS/Linux）。**

把你本机已登录的官方编程 CLI（`qodercli`、`codex`、`claude`、`copilot`）组织成一个有纪律的多 Agent 协作小队——**零反代、零抓 Token**，原生支持**多轮会话续接**、**`.relaypass.toml` 档位配置**、**`--worktree` 隔离写**、**一键安全 `revert`**，以及 **`Worker → 文件门禁 → 本地验证门禁 → 独立只读 Reviewer → 协调者二度复核`** 自动闭环。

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

实际研发里往往是多模型分工协作：主协调者（Antigravity Gemini / Claude / Codex）负责规划、控边界与最终提交，执行 Agent 负责写码跑测试，再由不同模型家族的零上下文独立 Reviewer 把关。手动复制粘贴低效，而第三方反代又有封号风险。`relaypass` 提供一条低风险、可审计的本地多 Agent 协作通道：

- **只调官方原生 CLI（最低封号风险）**：直接复用本机官方登录态；零反代、零提取 Token、零伪造协议。
- **真正的双向多轮交棒**：执行 Agent 遇到歧义可用 `NEED_INPUT` 暂停发问，协调者用 `reply` 或 `cycle --resume-job` 续接**同一原生会话 ID**（`--resume` / `codex exec resume`），上下文零丢失。
- **一键双复核闭环（`cycle`）**：一条命令跑完 `Worker 执行 → 文件/Git 机械门禁 → 本地测试门禁（--enforce-verify）→ 零上下文独立 Reviewer → 失败自动续接同一 Worker 修复 → 交付协调者二度复核`。
- **外部机械门禁 + 一键安全 `revert`**：强校验 `--allow` 白名单、`--deny` 禁碰路径、`HEAD` 未变、`--audit-log-unchanged` 日志 SHA-256 不变、非 Git fail-closed 与 Reviewer 零改动；一旦触发违规，`relaypass revert <job_id>` 仅撤销该任务改动（精准恢复任务前已有的脏文件，绝不伤及无关 WIP）。
- **有界多开并发 + `--worktree` 隔离写**：默认支持 4 并发（纯标准库无 `fcntl`）；只读/复核自由并行，写任务既支持 `--allow` 不相交并行，也支持 `--worktree` 自动创建独立隔离 worktree 并导出 `changes.patch`。
- **零第三方依赖 + `.relaypass.toml` 档位配置**：纯 Python 3.11+ 标准库（`tomllib`），附带 Windows 免装 `.cmd` 启动器与通用 `SKILL.md`。

---

## 多 Agent 协作闭环架构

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
5. 运行只读校验：`relaypass --version` 与 `relaypass probe`，并向我汇报本机已就绪的官方 CLI（`qodercli` / `codex` / `claude` / `copilot`）。
6. 安全边界：不要消耗任何模型额度，不要改动现有官方 CLI 的登录态或 Token；如需新建 `~/.config/relaypass/config.toml` 或项目 `.relaypass.toml`，请先征得我确认。
```

### 手动安装

```bash
git clone https://github.com/YOIMIYA66/relaypass.git
cd relaypass
pip install -e .        # 或在 Windows 上直接把 <目录>\bin 加入用户 PATH
relaypass probe         # 探测本机已安装的官方 CLI 与可用模型
```

注册通用 Agent Skill（支持 Antigravity、Claude Code、Codex、Copilot、Qoder、Magpie 等）：

```bash
mkdir -p ~/.agents/skills/relaypass
cp skills/relaypass/SKILL.md ~/.agents/skills/relaypass/SKILL.md
```

### 用 `.relaypass.toml` 把 10 行命令缩成 1 行

在项目根目录放置 `.relaypass.toml`（或全局 `~/.config/relaypass/config.toml`）：

```toml
[defaults]
backend = "qoder"
model = "GLM-5.4"
effort = "high"
reviewer_backend = "qoder"
reviewer_model = "Kimi-K3.1-Pro"
reviewer_effort = "high"
deny = ["data/sealed/**"]
audit_logs = ["runs/test_access.log"]
enforce_verify = true
max_fix_rounds = 1

[profiles.fast]
model = "DeepSeek-Flash"

[profiles.cross-codex]
model = "GLM-5.4"
reviewer_backend = "codex"
```

```powershell
# 查看合并后的生效配置
relaypass config show --cwd "path\to\repo" --profile fast

# 一键运行多 Agent 闭环（可选 --worktree 全隔离执行）
relaypass cycle --cwd "path\to\repo" --profile fast --worktree `
  --allow "src/module.py" --allow "tests/test_module.py" `
  --verify-cmd "python -m pytest -q tests/test_module.py" `
  --brief "修复 src/module.py 的边界问题并补充回归测试。"
```

常用后续动作：

```bash
# 代理暂停提问（退出码 2）时，续接同一原生会话并自动进入复核：
relaypass cycle --resume-job <job_id> --message "采用方案 B，保持公开签名不变。"

# 命中门禁违规（退出码 5）时，一键精准回滚该任务改动（不碰无关未提交修改）：
relaypass revert <job_id> --reason "gate_failed cleanup"

# 协调者二度复核并本地提交后收口（默认自动清理隔离 worktree，可加 --keep-worktree 保留）：
relaypass accept <job_id> --note "2nd review PASS; committed as <sha>"
```

### 推荐积分平衡搭配（Qoder 后端实测）

| 角色 | 推荐模型 | 推理档位 | 实测积分参考（详见 [ACCEPTANCE.md](ACCEPTANCE.md)） |
| :--- | :--- | :--- | :--- |
| **执行写码（Worker）** | `GLM-5.4` 或 `DeepSeek-Flash` | `high` | 小修约 `1.68` 积分；多文件实战任务约 `74.72` 积分 |
| **独立复核（Reviewer）** | `Kimi-K3.1-Pro` | `high` | 小改动约 `1.63` 积分；多文件审计约 `22.83` 积分（跨家族高智商把关） |
| **只读问答 / 轻调研** | `DeepSeek-Flash` | `high` | 单轮约 `0.05 – 0.11` 积分 |
| **备选兜底** | `Qwen4-Max` | `xhigh` | 主选限流或不可用时切换 |

默认拒绝黑盒档位（`Auto`、`Ultimate`、`Fast`、`Efficient`、`Sonus`、`Cantus`），除非显式传入 `--allow-opaque`。

---

## 语义化退出码

| 退出码 | 状态 | 含义与协调者动作 |
| :---: | :--- | :--- |
| `0` | `ready_for_final_review` / `completed` / `awaiting_review` / `accepted` / `cancelled` / `reverted` | 完成或已通过独立复核，进入下一阶段或协调者二度复核与提交 |
| `1` | `error` | 运行、校验、配置、适配器或并发限制错误；CLI 参数错误同样返回退出码 `1` 与纯 JSON（`invalid_args`，不与退出码 `2` 冲突） |
| `2` | `need_input` | 代理发问，调用 `cycle --resume-job <id> --message "..."` 回复 |
| `3` | `blocked` | 命中硬关卡，立即停止并向用户汇报 |
| `4` | `review_failed` | 自动复修预算用尽后 Reviewer 仍判 `FAIL` |
| `5` | `gate_failed` | 触发机械安全门禁——可直接执行 `relaypass revert <job_id>` 安全撤销改动 |
| `6` | `verify_failed` | 本地 `--enforce-verify` 验证命令在复修预算用尽后仍失败（已跳过 Reviewer 以省积分） |

---

## 许可与致谢

本项目采用 [MIT License](LICENSE) 开源。

`qodercli 1.1.103` 的 `stream-json` 结构、内置 `mcp_call` / `mcp_get` / `mcp_list` 代理工具禁用与本地会话 transcript 核验思路参考了 MIT 协议项目 [rullerzhou-afk/codex-cli-delegate](https://github.com/rullerzhou-afk/codex-cli-delegate)，并在此基础上从零重构为原生支持 Windows + POSIX 的多 Agent 协作与机械门禁框架。
