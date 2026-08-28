# 结构化详情扫描与三级类目多选实现计划

> **面向 AI 代理的工作者：** 必需子技能：使用 superpowers:subagent-driven-development（推荐）或 superpowers:executing-plans 逐任务实现此计划。步骤使用复选框（`- [ ]`）语法来跟踪进度。

**目标：** 将商品详情处理改为“先扫描控件、再按类型处理”，并在 EXE 中增加可扩展的完整三级类目多选门禁。

**架构：** 领域层新增完整类目路径和详情字段扫描模型，页面层负责只读扫描 DOM 并返回结构化结果，流程层根据用户勾选类目和字段类型执行处理。GUI 将勾选路径作为显式参数传入 CLI/循环，日志和进度文件保存每个商品的扫描、决策和处理摘要。

**技术栈：** Python 3.11、Playwright async API、Tkinter、unittest、PyInstaller。

---

## 文件结构

- 修改：`meituan_lister/domain/models.py` — 类目路径、字段探测、详情扫描和处理决策模型。
- 修改：`meituan_lister/domain/rules.py` — 可选完整类目路径和标题推荐规则。
- 修改：`meituan_lister/pages/edit_form.py` — 详情字段扫描、控件分类、标红识别和按类型处理。
- 修改：`meituan_lister/pages/category.py` — 完整类目路径读取和选择校验。
- 修改：`meituan_lister/pages/selectors.py` — 扫描容器与详情控件选择器。
- 修改：`meituan_lister/flow/list_one.py` — 扫描、类目门禁、处理、上架和兜底顺序。
- 修改：`meituan_lister/flow/loop.py` — 勾选类目传递和详细日志。
- 修改：`main.py` — `--categories` 参数解析与传递。
- 修改：`app.py` — 完整三级类目多选 UI、无勾选门禁和参数传递。
- 修改：`meituan_lister/io/progress.py` — 结构化 extra 输出。
- 新增：`tests/test_detail_scan.py` — 控件类型、标红识别和处理动作测试。
- 修改：`tests/test_rules.py`、`tests/test_loop.py`、`tests/test_tdd_safety_contracts.py`、`tests/test_app.py` — 类目门禁、流程和 GUI 回归测试。
- 修改：`README.md` — 新版扫描和类目多选说明。

### 任务 1：新增领域模型和可选类目配置

**文件：**
- 修改：`meituan_lister/domain/models.py`
- 修改：`meituan_lister/domain/rules.py`
- 测试：`tests/test_rules.py`

- [ ] **步骤 1：编写失败测试**

测试 `CategoryPath` 标准展示、完整路径解析、初始四条路径和标题推荐叶子：

```python
path = CategoryPath("日用百货(药)", "日用品", "卫生消杀")
self.assertEqual(path.display, "日用百货(药) > 日用品 > 卫生消杀")
self.assertEqual(CategoryPath.parse(path.display), path)
self.assertIn(path, SELECTABLE_CATEGORY_PATHS)
```

- [ ] **步骤 2：运行测试确认失败**

运行：`python -m unittest tests.test_rules -v`
预期：缺少 `CategoryPath` 或配置常量而失败。

- [ ] **步骤 3：实现模型**

新增不可变 `CategoryPath`、`FieldProbe`、`DetailScan`、`ProcessingDecision`。`FieldProbe.control_type` 限定为文本中列出的九种字符串；`DetailScan.red_fields` 从 fields 派生或显式保存。

- [ ] **步骤 4：实现类目配置**

新增 `SELECTABLE_CATEGORY_PATHS`，初始包含生活日用、五官用品、卫生消杀、保暖用品；`match_leaf()` 继续只负责推荐叶子。新增 `target_category_for_title(title)` 返回完整路径。

- [ ] **步骤 5：运行测试并提交**

运行：`python -m unittest tests.test_rules -v`
预期：PASS。

### 任务 2：实现只读详情字段扫描

**文件：**
- 修改：`meituan_lister/pages/edit_form.py`
- 修改：`meituan_lister/pages/selectors.py`
- 新增：`tests/test_detail_scan.py`

- [ ] **步骤 1：编写控件分类失败测试**

覆盖：

```text
普通 input → text
textarea → textarea
placeholder=请选择 的下拉内部 input → select
roo-cascader → cascader
radio → radio
checkbox → checkbox
file/upload → upload
disabled/readonly → readonly
无法识别 → unknown
```

- [ ] **步骤 2：实现纯分类函数**

实现 `classify_control(metadata: dict) -> str`，不得仅依据 `input[type=text]`；必须优先检查 readonly、upload、radio、checkbox、cascader、dropdown/select，再判断 text/textarea。

- [ ] **步骤 3：编写并实现扫描函数**

实现：

```python
async def scan_detail_fields(frame, product_key="", title="") -> DetailScan
```

扫描 `_category-attr-list_` 内每个字段组、商品类目、售卖状态和必要的规格字段。每个字段提取标签、类型、当前值、placeholder、可见错误文案、`has-error` 状态和 selector hint。函数禁止点击、填充、保存或上架。

- [ ] **步骤 4：运行扫描测试**

运行：`python -m unittest tests.test_detail_scan -v`
预期：全部 PASS。

### 任务 3：按扫描结果处理标红控件

**文件：**
- 修改：`meituan_lister/pages/edit_form.py`
- 测试：`tests/test_detail_scan.py`
- 测试：`tests/test_tdd_safety_contracts.py`

- [ ] **步骤 1：编写处理动作失败测试**

覆盖：

- 未标红空字段不修改。
- 标红 text/textarea 填“详见包装”。
- 标红未知文本字段也填“详见包装”。
- select/radio/checkbox/upload/readonly 不调用 `fill`。
- UPC/条形码不修改。
- 品牌有值保留；标红且空值填“国产”。
- 产地类型控件存在时主动选择“国产”。

- [ ] **步骤 2：实现规则分发**

让 `fill_required(frame, scan)` 消费 `DetailScan`，不再重新全量扫描所有空 input。专用函数按 selector hint 定位控件。未知非文本控件记录 `skip_unknown_control`，不得向其填入文本。

- [ ] **步骤 3：验证详情售卖状态函数**

保留并增强 `select_sell_status_up`：限定 `row_id_sellStatus`，点击后验证 `input[value='0']` 为 checked；失败抛出明确错误。

- [ ] **步骤 4：运行测试**

运行：`python -m unittest tests.test_detail_scan tests.test_tdd_safety_contracts -v`
预期：PASS。

### 任务 4：完整类目读取、选择和用户勾选门禁

**文件：**
- 修改：`meituan_lister/pages/category.py`
- 修改：`meituan_lister/flow/list_one.py`
- 测试：`tests/test_category_helpers.py`

- [ ] **步骤 1：编写路径读取和门禁测试**

覆盖完整路径解析，目标路径未勾选时返回 `SKIP` 且不调用类目选择、保存或上架；已勾选时继续。

- [ ] **步骤 2：实现当前路径读取**

新增 `read_category_path(page) -> CategoryPath | None`，从类目输入值解析完整三级路径；无法解析返回 None。

- [ ] **步骤 3：修改单品入口参数**

将 `process_one(page, row, selected_categories)` 和 `_repair_and_uplist` 接受 `frozenset[CategoryPath]`。目标完整路径不在集合时返回 `ProcessResult(SKIP)`，`extra.decision` 写入未勾选原因。

- [ ] **步骤 4：调整详情流程顺序**

```text
进入详情
→ 初始结构化扫描
→ 读取当前类目
→ 检查目标类目勾选
→ 选择目标类目
→ 第一次保存触发校验
→ 再扫描
→ 按类型处理标红字段
→ 选择产地国产
→ 选择详情上架
→ 第二次保存
→ 检查已下架列表
→ 必要时行级兜底
```

- [ ] **步骤 5：运行测试**

运行：`python -m unittest tests.test_category_helpers tests.test_tdd_safety_contracts -v`
预期：PASS。

### 任务 5：循环、CLI 和结构化日志

**文件：**
- 修改：`meituan_lister/flow/loop.py`
- 修改：`main.py`
- 修改：`meituan_lister/io/progress.py`
- 修改：`tests/test_loop.py`

- [ ] **步骤 1：编写参数和日志测试**

测试 `--categories` 接收逗号分隔完整路径，空集合正式/扫描模式均拒绝；循环将集合传入 `process_one`；日志包含目标路径、勾选结果、字段类型和标红字段。

- [ ] **步骤 2：实现 CLI 解析**

新增 `--categories` 必填参数，解析为 `frozenset[CategoryPath]`，拒绝未知路径和空集合。GUI 内部调用同样传入该参数。

- [ ] **步骤 3：修改循环签名和日志**

`run_current_page_loop(..., selected_categories=...)` 显式传递集合。dry-run 保持列表级只读；真实进入详情后的扫描摘要逐商品输出。`ProcessResult.extra` 原样写入 `progress.json`。

- [ ] **步骤 4：运行测试**

运行：`python -m unittest tests.test_loop tests.test_safety_boundaries -v`
预期：PASS。

### 任务 6：EXE 三级类目多选 UI

**文件：**
- 修改：`app.py`
- 修改：`tests/test_app.py`

- [ ] **步骤 1：编写 GUI 状态测试**

用不启动主循环的对象测试：多选变量生成；无勾选时 `_start` 弹错且不创建线程；勾选两项时 argv 包含两条完整路径的 `--categories` 值。

- [ ] **步骤 2：实现多选区域**

新增“处理类目（勾选项才处理）”LabelFrame，使用四个 Checkbutton 展示完整路径。初始默认不勾选。增加“全选/全不选”快捷操作可选，但不作为首版必需。

- [ ] **步骤 3：传递勾选参数**

`_start()` 汇总勾选路径；为空时中止；构造 argv 时加入 `--categories`。只读扫描和真实处理使用同一集合。

- [ ] **步骤 4：更新界面说明和版本号**

说明“只有勾选完整三级路径才处理”，并更新到下一版本号。

- [ ] **步骤 5：运行 GUI 测试**

运行：`python -m unittest tests.test_app -v`
预期：PASS。

### 任务 7：文档、完整验证与 EXE 打包

**文件：**
- 修改：`README.md`
- 生成：`dist/MeituanAutoListerApp-v1.1.0.exe`

- [ ] **步骤 1：更新 README**

说明结构化扫描、控件类型处理、多选类目、日志字段和未来扩展方式。明确默认不勾选，至少选择一个完整三级路径。

- [ ] **步骤 2：运行完整测试**

```bash
python -m unittest discover -s tests -p "test*.py" -v
python -m compileall -q app.py main.py config.py meituan_lister tests
git diff --check
```

预期：所有测试 PASS，编译与 diff 检查无输出。

- [ ] **步骤 3：打包新版 EXE**

```bash
pyinstaller --noconfirm --clean --onefile --windowed \
  --name MeituanAutoListerApp-v1.1.0 --collect-all playwright app.py
```

- [ ] **步骤 4：交付检查**

确认 EXE 存在且晚于最新 Python 源码；报告路径、大小、测试数量和未执行线上真实保存/上架的说明。
