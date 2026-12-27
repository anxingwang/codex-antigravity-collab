# codex-antigravity-collab

[English](README.md) | **简体中文**

一个**零第三方依赖的本机桌面端协作桥接工具**，通过官方公开本地入口（MCP + Antigravity Sidecar + 官方 `Stop` Hook + `codex queue`）打通 **Codex 桌面端** 与 **Antigravity 桌面端**。

你可以用 **Codex 桌面端** 负责拆解任务、严格派工与独立验收，把中大型编码、跨文件重构、多篇文献精读与数据提取交给 **Antigravity 桌面端** 执行——全程**无需 API Key、不走任何反代、零轮询空转、0 Token 后台等待，完成后自动将完整回执推回你的 Codex 桌面端原对话**。

---

## 核心特色

市面上多数多 Agent 框架需要填 API Key 烧按量计费且在黑盒后台运行；而在日常同时使用 **Codex 桌面端** 与 **Antigravity 桌面端** 时，最常见的三大痛点是：

1. **任务交代不清导致理解/数据走偏**：提示词太简略，接收方容易自造口径、脑补文献缺失数值或误改边界外代码。
2. **轮询白烧 Token 和上下文**：主模型反复查询子任务状态，既浪费额度又污染主对话上下文。
3. **强行压缩/截断回执导致误解**：只传几百字摘要容易让验收方漏看关键细节，或被子模型的“自我感觉良好”误导。

`codex-antigravity-collab` 从协议层一次性解决这三个问题：

| 特性 | 实现方式 |
| --- | --- |
| **纯官方桌面端原生会话直连** | 直接复用已登录的 Codex 桌面端和 Antigravity 桌面端账号，零 API Key、零反代、不转发任何凭据，执行过程在桌面端全程可见。 |
| **结构化任务包硬门禁（Task Brief v2）** | `collab_desktop_send` 强制校验 4 项核心上下文（`goal_and_context` 背景与目标、`sources_and_anchors` 必读依据与精确锚点、`definitions_and_facts` 口径定义与已确认事实、`scope_and_constraints` 范围边界与禁止事项），缺项直接拦截打回；自动附加**反脑补硬规则**（缺失/冲突必须标 `MISSING` / `UNCERTAIN` / `CONFLICT` + 原文摘录）与**证据溯源要求**，且**不设自检放行门禁**，始终由 Codex 独立验收。 |
| **零轮询 + 后台 0 Token 自动回推原桌面端对话** | 派单后立即返回 `STOP_TURN_AND_WAIT` 让 Codex 结束本回合；本机纯 Python 守护进程监听 Antigravity 官方 `Stop` Hook，等原 Codex 桌面端对话空闲后，通过 `codex queue` 自动把回执排入你的 **Codex 桌面端原对话**。 |
| **完整保真回执（绝不静默截断）** | 完整回复 ≤ 12 KB 时 100% 全文直传；> 12 KB 时 100% 全文落盘至本地 `.md` 文件，并推送顶部「回执说明（Receipt Manifest）」+ 本地全文路径与 `collab_desktop_receipt` 指引，防止误解。 |
| **动态读取 Gemini 模型与思考档位** | 通过官方 `agy acp` 动态获取账号可用 Gemini 组合 ID（`Neon` / `Carbon` / `Helium` / `Hydrogen` / `Orchestrator` 及 `low`/`medium`/`high`/`xhigh`），本地缓存秒级选模，支持续聊切模（`--as-user --model`）。 |
| **纯 Python 3.11+ 标准库零依赖** | 无需 `pip install`，无需 Node 环境，解压即装。 |

---

## 工作流程

```mermaid
sequenceDiagram
    participant U as 用户
    participant C as Codex 桌面端（原对话）
    participant MCP as codex-antigravity-collab MCP
    participant SC as Antigravity Sidecar
    participant AGY as Antigravity 桌面端
    participant W as 本机后台监听进程 (0 Token)

    U->>C: 下达复杂开发 / 文献分析任务
    C->>MCP: 1. 读缓存秒选 Gemini 模型与思考档位
    C->>MCP: 2. collab_desktop_send(task_brief, originating_thread_id)
    Note over MCP: 硬拦截校验 Task Brief v2<br/>自动注入反脑补规则与完整回执说明契约
    MCP->>SC: 写入项目 Sidecar 收件箱
    MCP->>W: 登记并启动独立零 Token 后台监听
    MCP-->>C: 返回 receipt_id + STOP_TURN_AND_WAIT
    C-->>U: 简要汇报派单信息并立刻结束回合（0 轮询）

    SC->>AGY: agentapi new-conversation / send-message (--as-user --model)
    AGY-->>SC: 回合结束触发官方 Stop Hook (fullyIdle=true)
    W->>W: 结算终态并 100% 完整落盘回执
    W->>W: 等待 Codex 桌面端原对话空闲
    W->>C: codex queue --thread <原对话UUID> --message <完整回执 / 回执说明+全文路径>
    C->>C: 对照原文/代码独立核验并向用户汇报
```

---

## 环境要求

- **Windows 10 / 11**
- **Python 3.11+**（PATH 中有 `python` 或 `py -3`）
- **Codex 桌面端**（PATH 中有 `codex.exe`）
- **Antigravity 桌面端**（带官方 `agy` CLI 时支持按需动态刷新实时模型列表）

---

## 3 分钟一键安装

### 方式一：下载 GitHub Release 压缩包（最推荐）

1. 下载并完整解压 `codex-antigravity-collab-v0.3.0-win.zip`。
2. 先关闭 **Codex 桌面端** 和 **Antigravity 桌面端**。
3. 双击 **`Install.cmd`**（或在终端执行 `python packaging/install.py`）。
4. 重新打开 **Codex 桌面端** 和 **Antigravity 桌面端**。

### 方式二：从源码安装（`git clone`）

```powershell
git clone https://github.com/anxingwang/codex-antigravity-collab.git
cd codex-antigravity-collab
python packaging/install.py
```

### 安装程序会自动完成

- 复制核心运行代码到 `%LOCALAPPDATA%\codex-antigravity-collab\app\src`
- 在 Codex 中注册本地 MCP 插件（`codex-antigravity-collab`）
- 安装用户级 Codex Skill 到 `%USERPROFILE%\.codex\skills\antigravity-delegate\SKILL.md`
- 安装 Antigravity Sidecar 到 `%USERPROFILE%\.gemini\config\plugins\collab-desktop\`
- 安全合并官方 Antigravity `Stop` Hook 到 `%USERPROFILE%\.gemini\config\hooks.json`（自动备份旧配置，不覆盖你原有的其他 Hook）
- 自动执行一次 `--doctor` 健康体检

---

## 如何绑定 Antigravity 和 Codex 对应项目（3 种快捷方式）

前提：先在 **Antigravity 桌面端** 与 **Codex 桌面端** 中打开**同一个本地文件夹**（如果 Antigravity 里还没有该项目，先点 `Add Project → Add Folder` 选中该目录）。

提供 **3 种绑定方式**，按推荐程度排序：

### 方式 1：双击 `Bind-Project.cmd` 编号一键绑定（最快，完全不用找 UUID！）

1. 双击根目录下的 **`Bind-Project.cmd`**（或运行 `python packaging/install.py --bind`）。
2. 工具会自动扫描本机 `%USERPROFILE%\.gemini\config\projects\*.json`，把你所有 Antigravity 项目的名称、文件夹路径和 UUID 编号列出：
   ```text
   Discovered Antigravity Desktop Projects:
     [1] MyResearchProject
         Folder : D:\Projects\MyResearchProject
         UUID   : 12345678-1234-4123-8123-123456789abc   [not bound]
   Enter the number to bind: 1
   ```
3. 输入对应数字按回车，立即完成绑定。
4. 重启一次 **Antigravity 桌面端**，该项目的 Sidecar 即可上线。

也可以直接在命令行指定目录一步自动匹配绑定：

```powershell
python packaging/install.py --bind "D:\Projects\MyResearchProject"
```

### 方式 2：在 Codex 对话里一句话自动发现并绑定

在 **Codex 桌面端** 打开对应项目后，直接对 Codex 说：

> “帮我把当前项目绑定到 Antigravity。”

Codex 会调用 `collab_desktop_project(workspace, auto_discover=true)` 自动扫描匹配同一个文件夹的 Antigravity 项目，展示项目名和 UUID 请你确认后完成绑定。

### 方式 3：直接把 Antigravity 项目 UUID 告诉 Codex

如果你手里已经有 Antigravity 项目的 UUID（位于 `%USERPROFILE%\.gemini\config\projects\*.json` 中的 `"id"` 字段），直接在 Codex 里说：

> “帮我把当前项目绑定到 Antigravity 项目 UUID `<你的UUID>`。”

---

## 日常使用方式

1. **按需刷新模型（可选）**：对 Codex 说“刷新一下 Antigravity 模型”，工具会从 `agy acp` 拉取最新的 Gemini 组合 ID 并缓存。
2. **结构化派工**：对 Codex 提出大任务或文献/数据分析需求，明确让它派给 Antigravity（例如“用 Neon High 派给 Antigravity 核对这三篇文献的表格数据”）。
   - Codex 会按 7 段式 `task_brief` 写清背景、文件/页码锚点、指标口径、边界和禁止脑补规则；
   - 派单成功后 Codex 立刻结束本回合，**不会循环轮询**；
   - Antigravity 跑完后，本机 0 Token 后台守护进程自动把完整回执推回你的 **Codex 桌面端原对话**，Codex 立即进行独立核验。

### 推荐模型与思考档位分级（仅调度 Gemini）

| 任务分级 | 典型场景 | 默认推荐模型 ID |
| --- | --- | --- |
| `quick` | 简单格式整理、明确单点小事 | `gemini-4-hydrogen-low` |
| `standard` | 常规模块开发、单篇文献提取、单元测试 | `gemini-4-hydrogen-medium` / `high` |
| `complex` | 多篇文献交叉对比、易走偏数据口径核对、复杂重构 | `gemini-4-neon-high` 或 `gemini-4-carbon-high`（大型多步拆解可选 `gemini-pro-orchestrator-neon`） |
| `critical_review` | 极难根因排查、高价值文献深度批判核查 | `gemini-4-neon-xhigh` |

---

## 体检、打 Release 包与无损卸载

- **健康体检**：双击 **`Doctor.cmd`**（或运行 `python packaging/install.py --doctor`），一键检查 Python、Codex CLI、MCP、Skill、Sidecar、`Stop` Hook 与所有已绑定项目的在线状态。
- **一键无损卸载**：关闭两个桌面端后双击 **`Uninstall.cmd`**（或运行 `python packaging/install.py --uninstall`）。仅清理本工具注册的插件、Skill、Sidecar 和 `hooks.json` 中本工具条目，自动还原备份，**绝不删除你的项目代码与历史记录**。
- **生成发布压缩包**：
  ```powershell
  python packaging/build_release.py --version 0.3.0
  ```
- **运行自动化测试**：
  ```powershell
  python -m unittest discover -s tests -v
  ```

---

## 安全与官方边界声明

- 仅使用官方公开本地入口（Codex MCP + `codex queue`、Antigravity Sidecar `agentapi`、`agy acp`、官方 `Stop` Hook）。
- 不读取、不存储、不转发任何 API Key、令牌或账号凭据。
- 所有状态数据库与完整回执均 100% 留在本机 `%LOCALAPPDATA%\codex-antigravity-collab\`。

---

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
