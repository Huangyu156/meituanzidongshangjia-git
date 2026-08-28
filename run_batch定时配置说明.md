# MeituanAutoLister 定时任务配置说明

本文说明如何用 Windows 任务计划程序（schtasks）让**多账号批量上架任务**每天定时自动运行。

涉及文件（位于程序根目录）：

| 文件 | 作用 |
|---|---|
| `run_batch.bat` | 真正执行批量任务的入口脚本，被定时任务调用，也可手动双击运行 |
| `install_scheduled_task.bat` | 安装定时任务（创建计划任务，默认每天 02:30 触发） |
| `uninstall_scheduled_task.bat` | 卸载定时任务（删除计划任务） |
| `run_batch定时配置说明.md` | 本文档 |

---

## 1. 定时任务的运行原理

`run_batch.bat` 实际执行的是：

```bat
python -m meituan_lister.batch --execute
```

它会读取多账号配置文件（accounts.json），按账号顺序串行执行：每个账号拉起自己独立的 Chrome profile（如 `%LOCALAPPDATA%\MeituanAutoLister\ChromeProfile-A`）并附着 CDP 端口，进入「已下架」商品列表自动上架，全部账号跑完后退出。

### 定时任务「无需登录态」

任务运行**不需要**在登录界面输入账号密码：

- 登录态载体是每个账号独立 Chrome 用户目录（profile）内保存的 Cookie / 浏览器保存的凭据；
- 首次使用时，需要人工在对应 Chrome profile 里登录一次美团商家后台（含短信/图形验证码、扫码），登录成功后关闭该 profile 的 Chrome；
- 之后定时任务启动该 profile 的 Chrome 时，登录态直接复用，脚本自动进入已下架列表开始工作。

**因此：安装定时任务前，请务必先完整跑通一次各账号的首次人工登录并保存登录态。**

---

## 2. 安装定时任务

1. 打开程序所在文件夹；
2. 以**普通用户**身份双击 `install_scheduled_task.bat`（非管理员，详见第 3 节警告）；
3. 看到 "Scheduled task MeituanAutoListerDailyRun created successfully" 即安装成功。

脚本执行的核心命令等价于：

```bat
schtasks /create /tn "MeituanAutoListerDailyRun" /tr "C:\...\run_batch.bat" /sc DAILY /st 02:30 /f
```

- `/sc DAILY /st 02:30`：每天凌晨 02:30 运行一次；
- `/f`：若同名任务已存在则覆盖创建（重复安装不会报错）；
- **不指定 `/RU SYSTEM`**，任务默认绑定「当前交互用户」（详见下一节的警告）。

---

## 3. ⚠️ 必读警告：不允许选 SYSTEM 运行

**定时任务必须以「与你日常使用 Chrome 相同的那个 Windows 用户账户」运行，绝不能以 SYSTEM 运行。**

原因：

- 每个账号的登录态保存在**该用户自己的 `%LOCALAPPDATA%\MeituanAutoLister\ChromeProfile-*`** 目录下；
- 若任务以 `SYSTEM` 身份运行，其用户目录指向完全不同的位置（`C:\Windows\System32\config\systemprofile` 之类），**打不开你的 Chrome 用户目录**，登录态全部失效，任务必然失败；
- 即使强行指定路径，SYSTEM 也无权读取你的用户级凭据（DPAPI 凭据是按用户加密的）。

因此：

| 做法 | 结果 |
|---|---|
| ✅ 不加 `/RU`（默认当前用户），或 `/RU 你的Windows用户名` | 正常，复用登录态 |
| ❌ `/RU SYSTEM` / 任务计划程序界面里选「不管用户是否登录都要运行」+ 选择 SYSTEM | 无法打开用户目录，登录态丢失，任务失败 |
| ⚠️ 用管理员权限双击 bat 创建任务 | 可能把任务属性改写成高权限形态，请创建后到任务计划程序界面核对「常规 → 安全选项 → 只在用户登录时运行」且用户名为你自己 |

打开「任务计划程序」（Win+R 输入 `taskschd.msc`）核对方式：找到任务 `MeituanAutoListerDailyRun` → 「常规」页 → 安全选项应显示**你的用户名**，且勾选「只在用户登录时运行」；若显示 SYSTEM 或勾了「不管用户是否登录都要运行」，请先运行 `uninstall_scheduled_task.bat` 删除后重新安装。

---

## 4. 如何改运行时间

方法一（推荐，零风险）：在任务计划程序中修改
1. `taskschd.msc` → 找到 `MeituanAutoListerDailyRun`；
2. 右键 → 「属性」→ 「触发器」→ 选中 → 「编辑」→ 修改开始时间 → 确定。

方法二：命令行修改
```bat
schtasks /change /tn "MeituanAutoListerDailyRun" /st 05:00
```

方法三：直接改脚本后重装
编辑 `install_scheduled_task.bat` 中的 `set "TASK_TIME=02:30"` 为新时间，保存后**重跑一次**该脚本（`/f` 会覆盖旧任务）。

---

## 5. 如何手动触发一次

```bat
schtasks /run /tn "MeituanAutoListerDailyRun"
```

或在任务计划程序中右键该任务 → 「运行」。

不想走任务计划程序时，也可直接双击 `run_batch.bat` 手动执行一次（效果等同），输出会追加写进 `run.log`。

---

## 6. 卸载定时任务

双击 `uninstall_scheduled_task.bat`，确认提示 "deleted successfully" 即可。

等价命令：

```bat
schtasks /delete /tn "MeituanAutoListerDailyRun" /f
```

---

## 7. 日志位置

| 路径 | 内容 |
|---|---|
| 程序根目录 `run.log` | `run_batch.bat` 的启动/结束标记、Python 批量任务的全部 stdout/stderr（追加写入，不清空） |
| 程序根目录 `progress.json` | 各账号执行结果历史（batch 模块写入） |
| 各账号的运行明细 | 见批量模块输出（按账号维度记录，失败账号不阻塞后续账号） |

`run_batch.bat` 自身不可交互（无 `pause`），它只把日志追加到 `run.log` 后按退出码退出——定时任务场景下不要在里面加 `pause`，否则计划任务会挂起等待按键。

---

## 8. 常见问题

- **电脑关机 / 注销了还会跑吗？** 不会。任务绑定「只在用户登录时运行」，若 02:30 时未登录系统则本次不执行（下次手动触发或次日再跑）。需要关机后也能自动开机运行的场景需额外配置 BIOS 定时开机 + Windows 自动登录，属可选增强，不在本脚本范围内。
- **跑一半失败怎么办？** 批量模块按 accounts.json 的 `policy` 处理：单账号失败会重试或跳过继续下一账号（`on_login_failure` / `on_account_crash_retry`），整批不会因单个账号失败而全停；太久没跑完由 `global_timeout_minutes` 兜底。
- **想换任务名？** 需要同时改 `install_scheduled_task.bat` 和 `uninstall_scheduled_task.bat` 里的 `TASK_NAME`（两处一致）。

---

## 9. 内置定时器（v1.2.9 新增）

从 v1.2.9 开始，程序内置了基于 cron 表达式的定时器模块（`schedule.py`），可以在 GUI 中直接配置定时运行，无需依赖 Windows 任务计划程序。

### 与 schtasks 的区别

| 对比项 | 内置定时器 | Windows 计划任务（schtasks） |
|---|---|---|
| 依赖 | 需安装 `croniter` 库 | 无（Windows 原生） |
| 配置方式 | accounts.json + GUI | schtasks 命令 |
| 前提条件 | 保持 GUI 程序运行 | 可后台运行，但需用户登录 |
| 灵活性 | 支持任意 cron 表达式 | 按时间/周期，粒度较粗 |
| 优点 | 可实时看到定时状态和日志 | 独立于 GUI，GUI 关闭也触发 |

### 使用方法

1. 在 GUI 「定时配置」选项卡中，输入 cron 表达式；
2. 点击「启动定时器」；
3. 定时器会在后台每 30 秒检查一次，到期自动触发 `run_batch`。

### 常用 cron 表达式

| 含义 | 表达式 |
|---|---|
| 每天 9:00 | `0 9 * * *` |
| 工作日 9:00 | `0 9 * * 1-5` |
| 每天 8:30 | `30 8 * * *` |
| 每 2 小时 | `0 */2 * * *` |
| 每天 0:00 | `0 0 * * *` |

### 安装 croniter

```bash
pip install croniter
```