# 自动翻页持续处理与深色任务控制台实现计划

> **面向 AI 代理的工作者：** 必需子技能：使用 `superpowers:subagent-driven-development`（推荐）或 `superpowers:executing-plans` 逐任务实现此计划。步骤使用复选框（`- [ ]`）语法跟踪进度。

**目标：** 将现有 Tkinter 软件改为深色总览控制台，移除 `--max`/50 条限制，并通过独立分页调度器自动处理已下架列表直到最后一页完成。

**架构：** 保留 `process_one()` 及其详情页规范，在页面层补充分页元数据、下一页控件和数据变化等待，在流程层新增 `run_all_pages()` 负责页级调度、恢复和停止事件。GUI 通过线程安全队列接收结构化运行事件，负责展示状态而不直接实现业务流程。

**技术栈：** Python 3.11、Playwright async API、Tkinter、`asyncio.Event`、unittest、PyInstaller。

---

## 文件清单

### 创建

- `meituan_lister/flow/pagination.py`：页级扫描、翻页、恢复、停止和汇总调度器。
- `tests/test_pagination.py`：分页调度器的纯异步行为测试。
- `MeituanAutoListerApp-v1.2.0.spec`：新版本 GUI 打包配置。

### 修改

- `meituan_lister/domain/models.py`：增加运行状态、分页信息和运行汇总模型。
- `meituan_lister/pages/selectors.py`：增加分页容器、页码、总页数、下一页选择器。
- `meituan_lister/pages/product_list.py`：增加分页信息读取、下一页状态读取、点击和数据变化等待。
- `meituan_lister/flow/loop.py`：保留兼容入口，或将当前页处理逻辑抽成分页调度器可调用的单页函数。
- `main.py`：删除 `--max`，调用 `run_all_pages()`，传入停止事件和事件回调。
- `app.py`：重构为 A2 深色监控台/D1 总览优先布局，移除数量控件，新增状态、统计、当前任务、精确错误和安全停止。
- `config.py`：删除单次最大数量和连续失败自动停止配置，增加页面恢复等待配置。
- `run_current_page.bat`：删除 `--max 50`，调用无限分页执行入口。
- `scan_only.bat`：改为调用无数量上限的全页只读扫描入口。
- `tests/test_app.py`：更新 GUI 无上限启动、状态事件和安全停止测试。
- `tests/test_loop.py`：保留单页行为回归，增加停止事件传递相关测试。
- `tests/test_tdd_safety_contracts.py`：更新 CLI 无 `--max` 和分页安全门禁测试。
- `README.md`：说明全页处理、恢复等待、安全停止和新 UI。

---

### 任务 1：先固定分页领域模型和页面选择器

**文件：**
- 修改：`meituan_lister/domain/models.py`
- 修改：`meituan_lister/pages/selectors.py`
- 测试：`tests/test_pagination.py`

- [ ] **步骤 1：编写失败测试**

增加以下契约测试：

```python
class PaginationModelTests(unittest.TestCase):
    def test_page_info_tracks_current_total_and_next_state(self):
        info = PageInfo(current=3, total=12, has_next=True, first_row_key="row-3")
        self.assertEqual(info.current, 3)
        self.assertEqual(info.total, 12)
        self.assertTrue(info.has_next)

    def test_run_summary_counts_outcomes(self):
        summary = RunSummary()
        summary.add(ProcessResult("A", Outcome.DONE))
        summary.add(ProcessResult("B", Outcome.FAIL))
        self.assertEqual(summary.processed, 2)
        self.assertEqual(summary.done, 1)
        self.assertEqual(summary.fail, 1)
```

选择器测试还要断言分页选择器包含真实探测到的 `ul.roo-pagination`、页码跳转输入框和页大小控件范围。

- [ ] **步骤 2：运行测试确认失败**

运行：`python -m unittest tests.test_pagination -v`

预期：因 `PageInfo`、`RunSummary` 和分页选择器尚未定义而失败。

- [ ] **步骤 3：实现最少模型和选择器**

在 `models.py` 增加：

```python
@dataclass(frozen=True)
class PageInfo:
    current: int
    total: int | None
    has_next: bool
    first_row_key: str = ""
    row_keys: tuple[str, ...] = ()

@dataclass
class RunSummary:
    processed: int = 0
    done: int = 0
    skipped: int = 0
    blocked: int = 0
    failed: int = 0
    need_human: int = 0
    pages_completed: int = 0
    stop_reason: str = ""
    results: list[ProcessResult] = field(default_factory=list)

    def add(self, result: ProcessResult) -> None:
        self.results.append(result)
        self.processed += 1
        outcome = result.outcome
        if outcome == Outcome.DONE:
            self.done += 1
        elif outcome == Outcome.SKIP:
            self.skipped += 1
        elif outcome == Outcome.BLOCKED:
            self.blocked += 1
        elif outcome == Outcome.FAIL:
            self.failed += 1
        elif outcome == Outcome.NEED_HUMAN:
            self.need_human += 1
```

在 `selectors.py` 增加与探测结果对应的分页常量，例如 `PAGINATION`、`CURRENT_PAGE_INPUT`、`NEXT_PAGE_BUTTON`、`TOTAL_PAGE_TEXT`；下一页选择器必须限定在 `ul.roo-pagination` 或 `div.pagination-wrapper.tablePage` 内，禁止匹配其他工具栏按钮。

- [ ] **步骤 4：运行测试确认通过**

运行：`python -m unittest tests.test_pagination -v`

预期：模型和选择器契约测试 PASS。

- [ ] **步骤 5：Commit**

```bash
git add meituan_lister/domain/models.py meituan_lister/pages/selectors.py tests/test_pagination.py
git commit -m "feat: add pagination domain models and selectors"
```

---

### 任务 2：实现列表页分页读取和安全翻页

**文件：**
- 修改：`meituan_lister/pages/product_list.py`
- 修改：`meituan_lister/pages/selectors.py`
- 测试：`tests/test_pagination.py`

- [ ] **步骤 1：编写失败测试**

使用假的 `FrameLocator` 测试：

- 读取当前页、总页数、下一页 disabled 状态和当前行主键集合。
- 下一页点击后首行主键变化时返回成功。
- 点击后页码和行主键都不变时抛出明确的 `PaginationStalledError`。
- 下一页不存在时返回 `has_next=False`。

```python
async def test_wait_for_page_change_rejects_unchanged_rows(self):
    with self.assertRaisesRegex(PaginationStalledError, "翻页后页码和商品主键均未变化"):
        await wait_for_page_change(page, before=PageInfo(1, 2, True, "a", ("a",)))
```

- [ ] **步骤 2：运行测试确认失败**

运行：`python -m unittest tests.test_pagination -v`

预期：分页读取函数和 `PaginationStalledError` 尚未定义而失败。

- [ ] **步骤 3：实现列表页分页 API**

在 `product_list.py` 增加以下接口：

```python
class PaginationStalledError(RuntimeError):
    """点击下一页后页面没有确认发生变化。"""

async def read_page_info(page: Page) -> PageInfo:
    """读取当前页、总页数、下一页状态和当前页行主键。"""

async def click_next_page(page: Page, before: PageInfo) -> PageInfo:
    """点击分页器下一页并等待页码或行主键变化。"""

async def wait_for_page_change(
    page: Page,
    before: PageInfo,
    timeout_ms: int = 15000,
) -> PageInfo:
    """等待分页状态变化，超时抛出 PaginationStalledError。"""
```

从 URL hash 的 `pageNum` 读取页码作为优先来源，DOM 输入框作为回退；总页数从分页文本或页码控件读取。下一页按钮必须验证可见、启用且不带 disabled 状态。等待条件为当前页码变化，或当前页主键集合/首行主键变化。

- [ ] **步骤 4：运行测试确认通过**

运行：`python -m unittest tests.test_pagination -v`

预期：分页读取、下一页和卡死检测测试 PASS。

- [ ] **步骤 5：Commit**

```bash
git add meituan_lister/pages/product_list.py meituan_lister/pages/selectors.py tests/test_pagination.py
git commit -m "feat: add safe list pagination operations"
```

---

### 任务 3：抽取单页处理并实现全页调度器

**文件：**
- 创建：`meituan_lister/flow/pagination.py`
- 修改：`meituan_lister/flow/loop.py`
- 修改：`meituan_lister/domain/models.py`
- 测试：`tests/test_pagination.py`

- [ ] **步骤 1：编写失败测试**

覆盖：

```python
async def test_processes_current_page_then_next_page(self):
    # 页 1 返回 a，页 2 返回 b；process_one 被按 row_key 顺序调用。
    # 断言 summary.pages_completed == 2，summary.stop_reason == "全部页面完成"

async def test_item_failure_does_not_stop_page(self):
    # process_one side_effect=[FAIL, DONE]
    # 断言两行都被处理，summary.failed == 1，summary.done == 1

async def test_last_page_without_next_stops_completed(self):
    # has_next=False 时不点击下一页，返回 COMPLETED

async def test_page_stall_enters_recovery_without_declaring_complete(self):
    # click_next_page 抛 PaginationStalledError
    # 断言调用恢复回调/ensure_down_list，未返回 COMPLETED

async def test_stop_event_prevents_claiming_next_item(self):
    # 第一项完成后设置 stop_event，断言第二项未调用，stop_reason == "用户请求安全停止"
```

- [ ] **步骤 2：运行测试确认失败**

运行：`python -m unittest tests.test_pagination -v`

预期：`run_all_pages()` 尚未定义而失败。

- [ ] **步骤 3：实现 `run_all_pages()`**

在 `pagination.py` 实现：

```python
async def run_all_pages(
    page: Page,
    selected_categories: frozenset[CategoryPath],
    dry_run: bool = False,
    stop_event: asyncio.Event | None = None,
    on_event: Callable[[RunEvent], None] | None = None,
) -> RunSummary:
    ...
```

调度逻辑：

1. `assert_down_list_ready()`。
2. 读取 `PageInfo`，进入 `SCANNING_PAGE`。
3. 扫描当前页并按 `pick_actionable()` 过滤。
4. 每次领取前检查 `stop_event`，按 row_key 加入当前页尝试集合。
5. 调用既有 `process_one(page, row, selected_categories)`；单商品异常转换成带 `row_key`、页码和阶段的 `ProcessResult(FAIL)`，不退出页面循环。
6. 对 `NEED_HUMAN` 停止领取新商品并返回人工状态。
7. 当前页无新可处理商品时读取分页信息；`has_next=False` 返回 `COMPLETED`，否则调用 `click_next_page()`。
8. 页面故障进入 `RECOVERING_PAGE`，调用 `ensure_down_list()` 和 `read_page_info()`；恢复成功继续，恢复失败保持 `RECOVERING_PAGE`，不虚假完成。
9. 安全停止只在商品动作结束后生效，设置 `STOPPED` 和明确摘要。

`RunEvent` 至少包含 `kind`、`status`、`page`、`total_pages`、`row_key`、`title`、`stage`、`message`、`summary`，供 GUI 使用。

- [ ] **步骤 4：让旧当前页循环复用单页函数**

把 `run_current_page_loop()` 保留为兼容入口，内部调用分页模块的单页处理函数，保留现有测试和 dry-run 语义。不得在两个循环中复制单品领取逻辑。

- [ ] **步骤 5：运行分页和现有流程测试**

运行：`python -m unittest tests.test_pagination tests.test_loop tests.test_safety_boundaries -v`

预期：全部 PASS。

- [ ] **步骤 6：Commit**

```bash
git add meituan_lister/flow/pagination.py meituan_lister/flow/loop.py meituan_lister/domain/models.py tests/test_pagination.py tests/test_loop.py
git commit -m "feat: add continuous paginated processing"
```

---

### 任务 4：移除 CLI、配置和批处理入口的数量上限

**文件：**
- 修改：`main.py`
- 修改：`config.py`
- 修改：`run_current_page.bat`
- 修改：`scan_only.bat`
- 测试：`tests/test_tdd_safety_contracts.py`

- [ ] **步骤 1：编写失败测试**

增加断言：

```python
def test_parser_rejects_removed_max_option(self):
    with self.assertRaises(SystemExit):
        build_parser().parse_args(["--max", "50"])

async def test_main_uses_run_all_pages_without_max(self):
    # patch run_all_pages，断言调用参数没有 max_items
```

- [ ] **步骤 2：运行测试确认失败**

运行：`python -m unittest tests.test_tdd_safety_contracts -v`

预期：当前 parser 仍接受 `--max`，测试失败。

- [ ] **步骤 3：实现 CLI 变更**

删除 `_positive_int()`、`--max` 参数和 `config.MAX_ITEMS_PER_RUN` 引用；`amain()` 创建 `asyncio.Event()`，调用 `run_all_pages(page, selected_categories=args.categories, dry_run=args.dry_run, stop_event=stop_event)`。CLI 无 GUI 停止按钮时由 `KeyboardInterrupt` 结束运行。

- [ ] **步骤 4：更新批处理入口**

将 `run_current_page.bat` 的：

```bat
python main.py --execute --max 50 --categories "%CATEGORY_PATH%"
```

改为：

```bat
python main.py --execute --categories "%CATEGORY_PATH%"
```

扫描入口同样不传 `--max`，文案改为“扫描全部分页”。

- [ ] **步骤 5：运行测试和静态检查**

运行：`python -m unittest tests.test_tdd_safety_contracts tests.test_safety_boundaries -v`。
预期：CLI 无上限测试 PASS；错误输入仍在连接 CDP 前被拒绝。

- [ ] **步骤 6：Commit**

```bash
git add main.py config.py run_current_page.bat scan_only.bat tests/test_tdd_safety_contracts.py
git commit -m "refactor: remove single-run item limit"
```

---

### 任务 5：重构 Tkinter 为 A2/D1 任务控制台

**文件：**
- 修改：`app.py`
- 修改：`tests/test_app.py`

- [ ] **步骤 1：编写失败测试**

新增 GUI 契约：

- `_start()` 生成的 argv 不包含 `--max`。
- 不再读取 `max_var`。
- 选中类目后可以启动全页扫描/执行。
- `_request_stop()` 设置停止事件并向运行线程发送停止请求。
- `RunEvent` 能更新状态、页码、统计、当前商品和错误摘要。
- 弹窗不包含“常见原因”。

```python
def test_start_does_not_pass_removed_max(self):
    # 构造选中类目和 endpoint，断言 argv 中没有 --max

 def test_stop_requests_async_run_stop(self):
    gui = AutoListerApp.__new__(AutoListerApp)
    gui.stop_event = asyncio.Event()
    gui._request_stop()
    self.assertTrue(gui.stop_event.is_set())
```

- [ ] **步骤 2：运行测试确认失败**

运行：`python -m unittest tests.test_app -v`

预期：当前 GUI 仍依赖 `max_var`、使用旧布局且没有停止事件，测试失败。

- [ ] **步骤 3：实现深色总览布局**

`_build_ui()` 重构为：

- 深色根窗口和 `ttk.Style`。
- 顶部状态栏和状态颜色。
- 统计变量：`page_var`、`total_pages_var`、`processed_var`、`done_var`、`skipped_var`、`failed_var`、`human_var`。
- 左侧连接、类目和控制区；保留四个完整路径复选框。
- 中央当前任务区：标题、row key、阶段、页进度。
- 底部 `Text` 日志区，使用深色背景和等宽字体。
- 删除 `max_var` 和 Spinbox。
- 增加“安全停止”按钮，默认 disabled，仅运行时 enabled。

不把业务逻辑放进 UI 控件回调；回调只校验参数、创建线程、设置停止事件和发送事件。

- [ ] **步骤 4：实现事件队列和安全停止**

新增：

```python
def _request_stop(self) -> None:
    if self.running and self.stop_event is not None:
        self.stop_event.set()
        self.status_var.set("停止请求已发送，等待当前动作完成……")

def _handle_run_event(self, event: RunEvent) -> None:
    # 更新状态、页码、统计、当前商品、阶段和日志
```

后台线程通过 `asyncio.run(amain(..., event_sink=...))` 写入队列；Tk 主线程只在 `_drain_messages()` 中更新控件。运行结束后显示明确的“已完成”“已停止”“需要人工”或“等待恢复”状态和摘要。

- [ ] **步骤 5：运行 GUI 测试**

运行：`python -m unittest tests.test_app -v`。
预期：GUI 参数、无上限、停止请求和精确错误测试 PASS。

- [ ] **步骤 6：Commit**

```bash
git add app.py tests/test_app.py
git commit -m "feat: rebuild GUI as dark task console"
```

---

### 任务 6：精确错误、结构化事件和文档同步

**文件：**
- 修改：`meituan_lister/io/progress.py`
- 修改：`meituan_lister/domain/models.py`
- 修改：`README.md`
- 修改：`docs/superpowers/specs/2026-07-22-paginated-dark-console-design.md`
- 测试：`tests/test_pagination.py`、`tests/test_app.py`

- [ ] **步骤 1：编写失败测试**

断言单商品和页面错误都包含：

```python
required = ("row_key", "page", "stage", "error_type", "message")
for key in required:
    self.assertIn(key, result.extra["error"])
```

并断言日志不出现“常见原因”或“请查看日志后自行判断”。

- [ ] **步骤 2：运行测试确认失败**

运行：`python -m unittest tests.test_pagination tests.test_app -v`

预期：当前 `ProcessResult.extra` 和运行事件没有页码、阶段和错误分类字段，测试失败。

- [ ] **步骤 3：实现结构化错误和进度输出**

统一错误结构：

```python
{
    "row_key": row_key,
    "page": page_number,
    "stage": stage,
    "error_type": "item" | "page" | "human" | "pagination",
    "message": str(exc),
}
```

`append_result()` 以 JSON 安全形式保存 `extra`：元组转换为列表，枚举转换为其值，`Path` 转换为字符串，未知对象转换为 `repr`；`log_line()` 输出同一错误的精确摘要。GUI 只展示这条结构化错误，不拼接一组猜测原因。

- [ ] **步骤 4：更新 README 和批处理说明**

文档明确：

- v1.2.0 自动遍历全部分页。
- 无单次数量上限。
- 单商品错误跳过并继续。
- 页面故障进入等待恢复。
- 验证码/登录/人工字段停止自动领取。
- “安全停止”完成当前动作后退出。
- 最后一页完成后显示摘要并停止。
- 新 GUI 为深色任务控制台。

- [ ] **步骤 5：运行文档和全量检查**

运行：`git diff --check`，并搜索：

```text
--max
MAX_ITEMS_PER_RUN
最多处理
常见原因
未完成标记
FIXME
```

预期：生产代码、GUI 文案和入口脚本不再出现数量上限或泛化错误提示；历史日志和历史计划文件可保留，不作为运行代码检查对象。

- [ ] **步骤 6：Commit**

```bash
git add meituan_lister/io/progress.py meituan_lister/domain/models.py README.md docs/superpowers/specs/2026-07-22-paginated-dark-console-design.md tests/test_pagination.py tests/test_app.py
git commit -m "docs: document continuous pagination and precise errors"
```

---

### 任务 7：全量回归、打包和交付验证

**文件：**
- 创建：`MeituanAutoListerApp-v1.2.0.spec`
- 创建：`dist/MeituanAutoListerApp-v1.2.0.exe`

- [ ] **步骤 1：运行完整测试**

运行：

```powershell
python -m unittest discover -s tests -p "test*.py" -v
python -m compileall -q app.py main.py config.py meituan_lister tests
if ($LASTEXITCODE -eq 0) { 'compileall: OK' }
git diff --check
```

预期：所有测试 PASS，编译输出 `compileall: OK`，差异检查无输出。

- [ ] **步骤 2：运行 GUI 启动冒烟**

运行新 EXE，确认进程进入 Tk 主循环且不立即退出；测试后安全关闭进程。不得宣称线上分页或真实上架已验证，除非实际连接用户 Chrome 完成只读扫描。

- [ ] **步骤 3：打包 v1.2.0**

运行：

```powershell
pyinstaller --noconfirm --clean --onefile --windowed `
  --name MeituanAutoListerApp-v1.2.0 `
  --collect-all playwright app.py
```

预期：生成 `dist/MeituanAutoListerApp-v1.2.0.exe`。

- [ ] **步骤 4：核对交付文件**

运行：

```powershell
Get-Item dist/MeituanAutoListerApp-v1.2.0.exe | Select-Object Name,Length,LastWriteTime
Get-FileHash dist/MeituanAutoListerApp-v1.2.0.exe -Algorithm SHA256
```

记录文件大小、生成时间和 SHA-256；检查 spec、README、GUI 标题版本一致。

- [ ] **步骤 5：Commit**

```bash
git add MeituanAutoListerApp-v1.2.0.spec
git commit -m "build: add v1.2.0 packaging configuration"
```

---

## 规格覆盖检查

- 深色 A2/D1 UI：任务 5。
- 自动翻页到最后一页：任务 1、2、3。
- 完全移除数量上限：任务 4、5、6。
- 单商品错误跳过并继续：任务 3、6。
- 页面故障等待恢复：任务 3。
- 验证码、登录和人工门禁：任务 3。
- 安全停止：任务 3、5。
- 完成后停止：任务 3、5。
- 保留详情页结构化处理顺序：任务 3 的兼容要求和任务 7 回归。
- 精确错误信息：任务 5、6。
- GUI、CLI、批处理和文档：任务 4、5、6。
- EXE 打包与启动验证：任务 7。

## 计划自检

- 未使用未完成标记或省略式任务描述。
- 每个实现任务包含文件、失败测试、实现接口、验证命令和提交步骤。
- `PageInfo`、`RunSummary`、`RunEvent`、`run_all_pages()`、`PaginationStalledError` 的名称在后续任务中保持一致。
- 单页旧入口和新分页入口的职责已分离，避免复制详情处理逻辑。
- 页面故障不会被当作完成；仅单商品错误允许跳过继续。
