# Whip Codex

> **⚠️ 注意：这是给 Antigravity（AGY）用的插件，不是给 Codex 用的，请勿安装到 Codex 里！**（安装到 Antigravity 后，由 Antigravity 负责规划、派发与审查验收，自动调用你本机的 `codex` CLI / Codex Desktop 来写代码和跑测试。）

在 Antigravity（AGY）中开启“**AGY 规划与审查 + 驱动 Codex 执行**”的协同开发模式（`whip-codex`）。

## 安装方式（仅限 Antigravity）

1. **一行命令安装（无需在本地保留仓库）**：

   ```bash
   agy plugin install https://github.com/ultimateHandsomeBoy666/whip-codex
   ```

   CLI 与 Antigravity App 共用同一插件目录（`~/.gemini/config/plugins/`），装完即可在 App 的 **Skills & Customizations** 中看到，无需重启。

2. **验证、更新与卸载**：
   - 查看已安装插件：`agy plugin list`
   - 更新插件：重新执行上方同一行安装命令即可覆盖更新
   - 卸载插件：`agy plugin uninstall whip-codex`（或在 Antigravity 的 **Skills & Customizations** 页面操作）

3. **前置条件**：
   - macOS、Python 3，以及本机已安装并登录的 `codex` CLI / Codex Desktop

## 核心机制

1. **提供 Codex `thread_id` 时（默认走 `codex queue`）**：
   - AGY 给出方案后，自动通过 `codex queue --thread <thread_id> --resume` 把任务推送到你指定的 Codex Desktop 会话中实时执行；
   - 通过 macOS `kqueue` 事件驱动等待 Codex 完工并调用 `whip_codex.py reply` 回传，**零轮询、零额外等待 Token 消耗**；
   - 也可以显式指定走 `--transport app-server` 或 `--transport exec`。
2. **未提供 `thread_id` 时（默认走 `desktop-queue` 热加载模式）**：
   - 自动用 `codex app-server --stdio` 建好持久化线程并设好标题（`source = 'vscode'`、`thread_source = 'user'`、`originator = 'whip-codex'`）后立刻释放写锁；
   - 通过 `open -g "codex://threads/<thread_id>"` **自动在 Codex Desktop App 中静默热打开**（**无需重启 Codex、无需 `Cmd+R`、不会出现「已在另一个应用中打开」写锁提示**）；
   - 随后立即通过 `codex queue` + macOS `kqueue` 由 Codex Desktop 自己实时执行并回传（若本机未运行 Codex Desktop，则自动回退到 `app-server` 后台执行）；
   - 后续打回修改或追加需求时，直接沿用这个新 `thread_id` 继续对话即可。
3. **轻量 Tech Lead 派发与非阻塞空闲（v1.5.1）**：
   - **极简派发、省 AGY Token**：除非你明确要求先出详细方案，AGY 不提前翻海量源码、不保姆式写脚本细节，通常 1～3 句话说清目标即可（边界与验收有则写、无则省，不为了凑验收去翻代码；续轮只传增量，不复述旧上下文）；验收时优先看精简 `reply` + `git.diff_stat` 并抽查关键 diff，不重复跑已给出实测的耗时构建；
   - **执行期实时捕获中断与漏回传**：`dispatch` 期间通过 `kqueue` 双通道同时监听 `reply` 与 Codex `rollout` 日志，即使你在 Codex 里手动点击停止中断，或 Codex 忘了运行 `whip_codex.py reply`，AGY 也会立刻醒来并准确识别状态（`interrupted` / `done`）；
   - **空闲期不挂后台任务 + 续轮 ~50ms 自动同步**：任务完成或阻塞汇报后 AGY 立即释放回空闲态，不再自动常驻 `watch` 导致你在 AGY 发消息被放进 `Queued Messages`；期间若你在 Codex App 里直接发过新消息，下次在 AGY 对话时先跑一次 `whip_codex.py sync` 自动拉齐全部增量轮次（仅当你明确要求“盯着线程自动接管”时才按需挂 `watch`）；
   - **精简 stdout 摘要 + 完整落盘**：`dispatch` / `watch` / `sync` 默认去重回传，要求 Codex `--summary` 写清「结论 / 关键改动与文件路径 / 验证结果或卡点」，单段正文默认上限 4000 字符（支持 `--max-stdout-chars` / `--full` 调试），完整报告与轮次始终落盘到 `reply.md` 与 `turns.json` 供按需读取。
4. **审查与自动迭代**：
   - Codex 完工后自动唤醒 AGY；
   - AGY 结合 `reply`、`git.diff_stat` 与关键改动点抽查验收；若发现问题，用几句话把修改意见发回同一线程优化（默认最多自动迭代 3 轮），通过后再向你交付。

## 使用示例

- **复用现有 Codex Desktop 会话**：
  > 用 whip-codex 驱动线程 `<THREAD_ID>` 给这个项目加上参数校验和单元测试，先给方案再让 Codex 执行并帮我验收。
- **新建 Codex 线程**：
  > 进入 whip-codex 模式，帮我分析并重构 `src/` 下的冗余逻辑，给出方案后自动让 Codex 执行，不传 thread id。

## 插件管理

可在 Antigravity 的 **Skills & Customizations** 页面随时开启或关闭 **Whip Codex**。
