---
name: whip-codex
description: >-
  Orchestrate Codex from Antigravity so AGY handles planning, code review, and
  acceptance while Codex executes implementation and tests. Activate when the
  user asks to enter Whip Codex mode ("whip-codex", "whip codex", "鞭策 codex",
  "进入 codex 模式", "用 codex 执行", "指挥 codex", "让 codex 来做") or supplies
  a Codex threadId for AGY to drive. Reuses a given threadId via `codex queue`,
  or creates and hot-opens a new Codex Desktop thread via `codex://` + `codex
  queue` (falling back to `codex app-server` when Desktop is unavailable).
---

# Whip Codex（AGY 规划验收 + 驱动 Codex 执行）

将 Antigravity（AGY）作为**架构师 / 方案评审 / 代码验收方**，将本地 Codex（Desktop 或 CLI）作为**执行方**，通过事件驱动桥接脚本 [whip_codex.py](./scripts/whip_codex.py) 协同完成开发与重构，严禁轮询等待。

> 脚本路径约定：下文中的 `<SKILL_DIR>` 指本 `SKILL.md` 所在目录（即 [whip_codex.py](./scripts/whip_codex.py) 所在的 skill 根目录）。执行命令前请按实际加载到的 `SKILL.md` 路径替换 `<SKILL_DIR>`。

## 1. 角色分工与模式边界

- **AGY 负责（轻量 Tech Lead）**：围绕**省 AGY Token** 协同——只定**目标**（边界与验收有则写、无则省）并做关键点抽查验收，**不替 Codex 翻代码、不写保姆级细节脚本**（除非用户明确要求先由 AGY 输出详细方案）。
- **Codex 负责（全权执行与调研）**：源码排查、细节设计、代码修改、单测编写与本地构建/测试执行。
- **行为约束**：进入 `whip-codex` 模式后，**AGY 默认不直接编辑业务代码**，全部交由 Codex 执行（除非用户明确要求 AGY 亲自改，或 Codex 连续失败需要用户确认接管）。
- **语言一致（强制）**：派发给 Codex 的指令（`--prompt` / `--prompt-file`）、线程标题（`--title`）以及打回修改意见，**必须与用户当前对话使用的语言保持一致**——用户用中文提问，就用中文下命令并要求 Codex 用中文汇报；用户用英文提问，就用英文下命令并要求用英文汇报（文件路径、符号名、命令与专有名词保持原样；若用户显式指定其他语言，以用户指定为准）。

## 2. 线程选择规则

1. **用户提供了 `thread_id`**：
   - 默认走 `queue` 模式（`--thread <id> --transport queue`），直接把任务推进 Codex Desktop 对应会话实时执行，用户可在桌面端直观看到过程。
   - 若用户明确表示“不使用 Desktop / 后台静默跑”，或该线程未打开桌面端导致 `queue` 无法消费，改用 `--thread <id> --transport app-server`（或 `--transport exec`）。
2. **用户未提供 `thread_id`**：
   - 不传 `--thread`（默认走 `desktop-queue` 模式），由 `whip_codex.py dispatch` 自动完成：
     1. 用 `codex app-server --stdio`（`threadSource: "user"` + `thread/name/set`）建好持久化空线程并立刻退出释放写锁；
     2. 自动执行 `open -g "codex://threads/<tid>"` **静默热加载到 Codex Desktop App**（无需重启、无需 `Cmd+R`、无「已在另一个应用中打开」写锁冲突）；
     3. 用 `codex queue` + macOS `kqueue` 零轮询把任务推给 Codex Desktop 自己实时执行并等待回传。
   - 若本机未打开 Codex Desktop（4 秒内桌面端未认领写锁），脚本会自动回退到 `app-server` 模式执行，并在返回 JSON 中标注 `"transport": "app-server"` 与 `"fallback_from": "desktop-queue"`。
   - 在本次对话的后续迭代（打回修改、追加需求）中，**必须沿用这个新捕获的 `thread_id`**：直接传 `--thread <new_id>`（走 `queue` 模式；仅当上一轮回退为 `transport: "app-server"` 时改传 `--thread <new_id> --transport app-server`）。

## 3. 派发与事件驱动等待（严禁轮询）

0. **行动前先同步（续轮必做）**：
   - 若当前对话已经绑定了 Codex `thread_id`（用户传入或上一轮新建），在用户于 AGY 发出下一句指令后、**开始决策、验收或执行下一轮 `dispatch` 前**，先用 ~50ms 跑一次只读 `sync` 拉取空档期内用户在 Codex App 里可能发生的新对话、完成结果或中断，并刷新记忆中的 `rollout_offset`：
     ```bash
     python3 "<SKILL_DIR>/scripts/whip_codex.py" sync --thread "<THREAD_ID>" --since-offset "<ROLLOUT_OFFSET>"
     ```
     （若尚无上次 `rollout_offset`，改用 `--limit 5`。）若发现有旧的后台 `watch` 任务还在跑，先用 `manage_task(kill)` 取消。
1. **轻量定标（把调研留给 Codex）**：
   - 除非用户明确要求“先给详细方案再执行”，否则 **AGY 不做深度源码调研**（不预先遍历大量文件、不抄行号、不写现成脚本或伪代码），直接把源码排查和细节设计留给本机 Codex。
   - 若用户要求“先给方案我确认后再执行”，仅用简明要点列出方向、涉及范围与验收标准等用户确认即可。
2. **精简派发（省 Token 硬约束）**：
   - **目标必填（1～3 句话即可），硬边界与验收标准有则写、无则省**：
     - **目标（必填）**：简洁说清要做什么；
     - **硬边界（可选）**：仅当存在明确雷区（如不能动某个分支/工作区、不能改对外接口、环境前提）时才写，没有直接省略；
     - **验收标准（可选）**：已知具体验证要求或用户明确提了才写；未知时让 Codex 自己按项目习惯跑最小验证并汇报即可。**严禁为了凑模板废话或“写验收命令”而提前去翻项目文件**，禁止保姆式罗列实现细节、冗长 CLI 清单或大段背景。
   - **续轮只发增量（严禁复述旧上下文）**：沿用已有 `thread_id` 追加需求或打回修改时，Codex 已有完整上下文，**只写本轮新增要求或要改的点**，禁止把项目背景、工作区路径、先前已立过的红线每轮重抄一遍。
   - **优先直接传 `--prompt`**：常规几句话能说清的任务，直接用 `--prompt "..."` 派发，不必额外写 `/tmp/whip-codex-task.md`（仅需转交大段外部材料/日志时用 `--prompt-file`）。语言须与用户保持一致；脚本会自动附加精简回传协议（要求 `--summary` 写清「结论 / 关键改动与文件路径 / 验证结果或卡点」）。
   - **沙箱参数选择**：默认 `--sandbox workspace-write`。当任务需要访问工作区之外的目录（例如 `xcodebuild` 写入默认 `DerivedData` / `CoreSimulator`，或操作 `/tmp` 下的独立 Git worktree）时，在向用户说明并确认范围/安全前提后，显式传入 `--sandbox danger-full-access`。
   - 新建线程建议同时传 `--title "<简短任务标题>"`，方便在 Codex Desktop 侧边栏直接识别。
   - 使用 `run_command` 调用桥接脚本（设置 `WaitMsBeforeAsync: 5000`, `NotificationTimeoutSeconds: 600`）：

```bash
# 情况 A：用户提供了 thread_id（或续轮，优先 --prompt 只传增量）
python3 "<SKILL_DIR>/scripts/whip_codex.py" dispatch \
  --cwd "<PROJECT_ROOT>" \
  --thread "<THREAD_ID>" \
  --prompt "<1~3句话说清目标；如有明确边界/验收再补充，没有就不写>"

# 情况 B：未提供 thread_id（默认走 desktop-queue：建空线程并热加载到 Codex App 实时执行；后续轮次加 --thread <NEW_ID>）
python3 "<SKILL_DIR>/scripts/whip_codex.py" dispatch \
  --cwd "<PROJECT_ROOT>" \
  --title "<简短任务标题>" \
  --prompt "<1~3句话说清目标；如有明确边界/验收再补充，没有就不写>"
```

3. **立即挂起等待唤醒**：
   - 当 `run_command` 转入后台任务后，**简短告知用户任务已派发（含 `thread_id` 或正在新建线程），并立即结束本轮工具调用**。
   - 系统会在桥接脚本完成时自动唤醒你。**严禁**使用 `sleep`、循环查询 `status` 或轮询文件。

## 4. 审查、验收与迭代闭环

被后台任务完成通知唤醒后，读取命令返回的精简 JSON（含 `thread_id`、`run_dir`、`rollout_offset`、`completed_via`、`turns`、`reply`、`truncated`、`reply_file`、`turns_file`、`git`）：

- **stdout 精简策略（默认单段正文上限 `4000` 字符）**：桥接脚本默认会自动去重（省略 `queue` 触发的 AGY 原始 prompt 回显、省略已完成轮次的中间进度播报、避免 `turns` 与 `reply` 重复拷贝）并限制超长输出（完整未截断记录始终落盘在 `reply_file` 与 `turns_file`；当 `reply` 超限且 Codex 提供了结构化 `--summary` 时优先输出该摘要，可按 `--max-stdout-chars` 调整）。
- 若返回 `truncated: true` 且你需要查看完整长报告、报错堆栈或历史对话细节，直接按 `reply_file` / `turns_file` 路径用 `read_file` 读取（或对 `sync` 加 `--full` 临时关闭裁剪）。

1. **自动捕获中断与漏回传**：
   - `dispatch` 通过 `kqueue` 双通道同时监听 `rollout` 与 `reply`：
     - **用户手动中断**：若返回 `status: "interrupted"`（`completed_via: "rollout_turn_aborted"`），向用户简明汇报中断前已完成的部分与当前现场，询问是继续还是调整方案。
     - **Codex 漏调 `reply`**：若返回 `completed_via: "rollout_task_complete"`，已自动从 `rollout` 提取最终答复，无需人工干预，正常进入下方核查流程。
2. **轻验收（不重复劳动，省 Token）**：
   - 优先依据返回的精简 `reply` + `git.diff_stat` 核查：
     - 抽查关键变更文件的 `git diff`（是否满足目标、边界、命名清晰无明显冗余），**不要把所有修改文件逐个全文重读一遍**；
     - **不重复跑耗时构建/测试**：若 Codex 已在回复中给出明确的实测命令与结果，直接采信；仅在结果缺失、模糊或存在疑点时再抽查复跑。
3. **打回或交付**：
   - **若存在问题**：用几句话只发本轮需修改的增量点与预期结果（保持与用户一致语言，禁止复述背景），通过同一个 `thread_id` 再次调用 `whip_codex.py dispatch`（继续传 `--thread <id>` 走 `queue` 模式；仅当上一轮回退为 `transport: "app-server"` 时传 `--transport app-server`）。
   - **自动迭代上限为 3 轮**：若连续 3 轮仍未通过，或 Codex 返回 `status: "blocked"` / `interrupted` / 失败，停止自动派发，向用户汇总当前进展、阻塞原因与下一步建议。
   - **验收通过**：向用户汇报改动摘要、核心文件路径、验证命令结果，以及本次使用的 Codex `thread_id`（方便用户后续复用）。
4. **空闲态禁止常驻 `watch`（防输入排队）+ 按需 `watch`**：
   - **重要**：在 Antigravity 中，只要存在运行中的普通后台任务，AGY 会持续显示 `working` 并将用户的下一条消息放入 `Queued Messages` 排队。因此，每当 `dispatch` 返回 `done`、`blocked` 或 `interrupted` 后，AGY **向用户汇报完毕即直接结束本轮、回到空闲态，严禁自动在后台常驻启动 `watch`**，让用户在 AGY 输入框随时秒发而不被排队阻塞（用户在空闲期间若在 Codex App 里新聊了内容，下一轮行动前会通过第 3 节的“行动前先 `sync`”自动拉齐）。
   - **仅按需启动 `watch`**：只有当用户**明确要求**“我去 Codex App 里操作/发消息，弄完后你自动醒来接管”（或主动要求盯着该线程）时，才在后台挂起一次零轮询 `watch` 监听器：
     ```bash
     python3 "<SKILL_DIR>/scripts/whip_codex.py" watch \
       --thread "<THREAD_ID>" \
       --cwd "<PROJECT_ROOT>" \
       --since-offset "<ROLLOUT_OFFSET>" \
       --run-dir "<RUN_DIR>" \
       --timeout 3600
     ```
     （`run_command` 设置 `WaitMsBeforeAsync: 500`, `NotificationTimeoutSeconds: 3600`，发出后直接结束本轮，等待系统唤醒。）
   - 若用户改为直接在 **AGY 对话框**里下发新指令（或要求退出 `whip-codex` 模式），先用 `manage_task(kill)` 取消仍在运行的后台 `watch` 任务，再同步/继续下一步。

## 5. 超时与异常兜底

- **`queue` 模式超时（`exit_code: 2` / `status: "timeout"`）**：通常是 Codex Desktop 未打开该线程或卡在授权确认弹窗。
  - 先检查目标仓库的 `git status`、`git diff` 与只读 `sync` 记录，判断 Codex 实际进度；
  - 再向用户说明情况（是否需要去 Codex Desktop 点确认，或改用 `--transport app-server` / `--transport exec` 在后台直接续跑该 `thread_id`）。
- **随时只读同步会话最新轮次** / **查看历史运行状态**：
  ```bash
  python3 "<SKILL_DIR>/scripts/whip_codex.py" sync --thread "<THREAD_ID>" --limit 5
  python3 "<SKILL_DIR>/scripts/whip_codex.py" status --list
  ```
