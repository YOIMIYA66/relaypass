<div align="center">

<img src="docs/assets/icon.svg" alt="agent-relay icon" width="96" height="96">

# agent-relay

**跨平台（原生 Windows + macOS/Linux）、厂商中立的多代理 CLI 委派与双向复核中继工具。**

只调用你本机已登录的官方编程 CLI（`qodercli`、`codex`、`claude`、`copilot`）——**零反代、零抓 Token**，原生支持**多轮会话续接**、**外部机械安全门禁**与 **`Worker → 独立 Reviewer → 协调者二度复核`** 自动闭环。

<p>
  <a href="https://github.com/YOIMIYA66/agent-relay/actions/workflows/ci.yml">
    <img src="https://github.com/YOIMIYA66/agent-relay/actions/workflows/ci.yml/badge.svg" alt="CI">
  </a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/dependencies-zero%20(stdlib)-2ea44f" alt="Zero Dependencies">
  <img src="https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-0078D4" alt="Platforms">
  <a href="LICENSE">
    <img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="MIT License">
  </a>
</p>

[English](README.md) · **简体中文** · [更新日志](CHANGELOG.md) · [实测验收报告](ACCEPTANCE.md) · [Agent Skill](skills/agent-relay/SKILL.md) · [卸载回滚](ROLLBACK.md)

</div>

---

## 为什么做 `agent-relay`？

当你同时拥有多个编程 Agent（例如主协调者用 Antigravity Gemini / Claude / Codex，执行与独立复核用 Qoder CLI / Codex / Claude Code），手动复制粘贴会打断节奏，而第三方反代又有封号风险。`agent-relay` 提供一条低风险、可审计的本地协同通道：

- **只调官方原生 CLI（最低封号风险）**：复用各 CLI 官方登录态；零反代、零提取 Token、零伪造协议。
- **真正的双向多轮对话**：执行代理遇到歧义可用 `NEED_INPUT` 暂停发问，协调者通过 `reply` 或 `cycle --resume-job` 续接**同一个原生会话 ID**（`--resume` / `codex exec resume`），上下文不丢失。
- **一键双复核闭环（`cycle`）**：一条命令串联 `Worker 执行 → 机械门禁校验 → 零上下文独立只读 Reviewer → 失败自动复修同一 Worker 会话 → 交付协调者二度复核与提交`。
- **外部机械门禁（不盲信提示词）**：机械核验 `--allow` 白名单、`--deny` 禁碰路径、`HEAD` 未变动（默认禁止代理 `git commit`）、`--audit-log-unchanged` 日志 SHA-256 不变，以及只读 Reviewer **零文件改动**与缺裁决 fail-closed。
- **有界多开并发（原生 Windows，无 `fcntl`）**：默认允许最多 4 个并发任务；只读/复核自由并行，写任务按 `--allow` 不相交或独立 `git worktree` 并行，死进程 PID 锁自动回收。
- **零第三方运行时依赖**：纯 Python 3.11+ 标准库，自带 Windows `.cmd` 启动器与通用 `SKILL.md`。

---

## 工作流一览

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/workflow-zh-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/workflow-zh-light.svg">
    <img alt="agent-relay 双复核委派闭环架构" src="docs/assets/workflow-zh-light.svg" width="100%">
  </picture>
</p>

<p align="center">
  <sub>由 <a href="https://github.com/tt-a1i/archify">Archify</a> 基于源码实证生成并校验 · <a href="docs/assets/workflow-zh.html">独立交互式 HTML 图表</a></sub>
</p>

---

## 快速安装与上手

```bash
git clone https://github.com/YOIMIYA66/agent-relay.git
cd agent-relay
pip install -e .        # 或在 Windows 上直接把 <目录>\bin 加入用户 PATH
agent-relay probe       # 探测本机已安装的官方 CLI 与可用模型
```

将通用 Skill 注册到各代理（支持 Antigravity、Claude Code、Codex、Copilot、Qoder、Magpie 等）：

```bash
mkdir -p ~/.agents/skills/agent-relay
cp skills/agent-relay/SKILL.md ~/.agents/skills/agent-relay/SKILL.md
```

### 运行一次完整的双模型复核闭环

```powershell
agent-relay cycle `
  --cwd "path\to\repo" `
  --backend qoder --model GLM-5.4 --effort high `
  --reviewer-backend qoder --reviewer-model Kimi-K3.1-Pro --reviewer-effort high `
  --allow "src/module.py" --allow "tests/test_module.py" `
  --deny "data/sealed/**" `
  --audit-log-unchanged "runs/test_access.log" `
  --verify-cmd "python -m pytest -q tests/test_module.py" `
  --enforce-verify `
  --max-fix-rounds 1 `
  --brief "修复 src/module.py 的边界问题并补充回归测试。"
```

> **提示**：开启 `--enforce-verify` 后，`agent-relay` 会在 Worker 完成后先在本地自动执行 `--verify-cmd`，失败则直接把报错喂回同一 Worker 会话修复（或退出码 `6`），**避免在未过单测的代码上浪费 Reviewer 积分**；实时阶段进度会输出至 `stderr`，同时 `stdout` 保持严格纯 JSON（加 `-q` / `--quiet` 可关闭进度输出）。

当代理暂停提问（退出码 `2`）时，续接同一原生会话并自动进入独立复核：

```bash
agent-relay cycle --resume-job <job_id> --message "采用方案 B，保持公开函数签名不变。"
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
| `0` | `ready_for_final_review` / `completed` / `accepted` | 完成或已通过独立复核，进入协调者二度复核与提交 |
| `1` | `error` | 运行、校验、适配器或并发限制错误 |
| `2` | `need_input` | 代理发问，调用 `cycle --resume-job <id> --message "..."` 回复 |
| `3` | `blocked` | 命中硬关卡，立即停止并向用户汇报 |
| `4` | `review_failed` | 自动复修预算用尽后 Reviewer 仍判 `FAIL` |
| `5` | `gate_failed` | 触发机械安全门禁（越界改文件、非法提交、篡改审计日志、非 Git 目录或 Reviewer 改了工作区） |
| `6` | `verify_failed` | 本地 `--enforce-verify` 验证命令在复修预算用尽后仍失败（已跳过 Reviewer 以省积分） |

---

## 许可与致谢

本项目采用 [MIT License](LICENSE) 开源。

`qodercli 1.1.103` 的 `stream-json` 结构、内置 `mcp_call` / `mcp_get` / `mcp_list` 代理工具禁用与本地会话 transcript 核验思路参考了 MIT 协议项目 [rullerzhou-afk/codex-cli-delegate](https://github.com/rullerzhou-afk/codex-cli-delegate)，并在此基础上从零重构为原生支持 Windows + POSIX 的多后端双向编排与机械门禁框架。
