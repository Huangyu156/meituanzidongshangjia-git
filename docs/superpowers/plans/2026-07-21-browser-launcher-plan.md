# 一键启动浏览器 v1.0.3 实现计划

> **面向 AI 代理的工作者：** 必需子技能：使用 superpowers:subagent-driven-development（推荐）或 superpowers:executing-plans 逐任务实现此计划。步骤使用复选框（`- [ ]`）语法来跟踪进度。

**目标：** 在 EXE 中增加安全的一键启动真实 Chrome/CDP 功能，使用独立登录目录打开美团买药商品列表，并保持现有商品自动化流程不变。

**架构：** 新增浏览器启动器负责查找 Chrome、检测 9222、启动专用 profile、轮询 CDP 和打开商品列表；GUI 通过后台线程调用启动器，显示连接状态和日志。已运行的 9222 Chrome 直接复用，普通 Chrome 不关闭，非 Chrome 占用端口时拒绝接管。

**技术栈：** Python 3.11、Playwright CDP、Tkinter、PyInstaller、unittest。

---

## 文件结构与职责

- 创建：`meituan_lister/browser/launcher.py` — Chrome 路径查找、CDP 探测、专用实例启动、商品列表页面打开。
- 修改：`app.py` — 增加浏览器连接区域、启动/检测按钮、状态徽标和后台线程。
- 创建：`tests/test_launcher.py` — 启动器纯函数和进程启动参数测试。
- 修改：`tests/test_tdd_safety_contracts.py` — 保持现有 CLI 和安全门禁回归覆盖。
- 修改：`README.md` — 更新 EXE 使用步骤和专用 profile 说明。
- 生成：`dist/MeituanAutoListerApp-v1.0.3.exe` — Windows 图形版交付物。
- 修改：`.gitignore` — 忽略 `build/`、`dist/`、PyInstaller spec 和临时原型目录（如尚未存在）。

### 任务 1：为启动器定义失败测试

**文件：**
- 创建：`tests/test_launcher.py`

- [ ] **步骤 1：编写启动器测试**

覆盖以下纯行为：

```python
class LauncherTests(unittest.TestCase):
    def test_profile_dir_uses_local_app_data(self):
        self.assertEqual(
            profile_dir(r"C:\Users\A"),
            Path(r"C:\Users\A\MeituanAutoLister\ChromeProfile"),
        )

    def test_build_chrome_args_contains_cdp_profile_and_product_list(self):
        args = build_chrome_args(Path(r"C:\Chrome"), "http://127.0.0.1:9222")
        self.assertIn("--remote-debugging-port=9222", args)
        self.assertIn("--user-data-dir=C:\\Chrome", args)
        self.assertTrue(args[-1].startswith("https://yiyao.meituan.com/main/frame#"))

    def test_classify_cdp_response_rejects_non_chrome(self):
        self.assertEqual(classify_cdp_response({"Browser": "Firefox/1"}), "foreign")
        self.assertEqual(classify_cdp_response({"Browser": "Chrome/150"}), "chrome")
```

- [ ] **步骤 2：运行测试确认失败**

运行：`python -m unittest tests.test_launcher -v`
预期：因 `meituan_lister.browser.launcher` 尚不存在而失败。

### 任务 2：实现启动器纯函数和 CDP 探测

**文件：**
- 创建：`meituan_lister/browser/launcher.py`

- [ ] **步骤 1：实现固定常量和纯函数**

实现以下接口：

```python
CHROME_CANDIDATES = (
    Path(os.environ.get("PROGRAMFILES", "")) / "Google/Chrome/Application/chrome.exe",
    Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Google/Chrome/Application/chrome.exe",
    Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
)
PRODUCT_LIST_URL = "https://yiyao.meituan.com/main/frame#/page/product/list/single"

def profile_dir(local_app_data: str | None = None) -> Path: ...
def find_chrome() -> Path: ...
def build_chrome_args(chrome_profile: Path, endpoint: str) -> list[str]: ...
def classify_cdp_response(data: dict) -> str: ...
```

`build_chrome_args` 必须包含 `--remote-debugging-port=9222`、独立 user-data-dir、Default profile、恢复会话、禁止首次运行检查和 `PRODUCT_LIST_URL`。

- [ ] **步骤 2：实现只读 CDP 探测**

增加：

```python
def probe_cdp(endpoint: str) -> dict | None: ...
```

使用标准库 HTTP 请求访问 `/json/version`，成功返回 JSON；连接失败返回 `None`；返回非 Chrome 数据由 `classify_cdp_response` 标记为 `foreign`。不得终止任何进程。

- [ ] **步骤 3：运行测试确认通过**

运行：`python -m unittest tests.test_launcher -v`
预期：纯函数和 CDP 分类测试 PASS。

- [ ] **步骤 4：Commit**

```bash
git add tests/test_launcher.py meituan_lister/browser/launcher.py
git commit -m "feat: add safe chrome launcher primitives"
```

### 任务 3：实现安全启动、轮询和商品列表打开

**文件：**
- 修改：`meituan_lister/browser/launcher.py`
- 测试：`tests/test_launcher.py`

- [ ] **步骤 1：增加启动流程接口**

实现：

```python
@dataclass
class LaunchResult:
    ok: bool
    message: str
    reused: bool = False
    endpoint: str = ""

def ensure_chrome(endpoint: str = DEFAULT_ENDPOINT, timeout_seconds: float = 15) -> LaunchResult: ...
```

流程必须是：

1. `probe_cdp` 返回 Chrome：返回复用成功，不启动新进程。
2. `probe_cdp` 返回非 Chrome：返回端口冲突错误，不启动、不杀进程。
3. 端口不可用：查找 Chrome；找不到则返回安装提示。
4. 创建 `%LOCALAPPDATA%\\MeituanAutoLister\\ChromeProfile`。
5. `subprocess.Popen` 启动 Chrome，不使用 `taskkill`。
6. 轮询 `probe_cdp` 至超时。
7. 成功返回 `LaunchResult(ok=True)`，失败返回明确错误。

测试用 `unittest.mock.patch` 验证 `Popen` 参数，并确认非 Chrome 端口不会调用 `Popen`。

- [ ] **步骤 2：增加 Playwright 打开商品列表接口**

实现异步函数：

```python
async def open_product_list(endpoint: str = DEFAULT_ENDPOINT) -> None: ...
```

使用现有 `attach_browser` 连接 CDP；优先寻找 `yiyao.meituan.com` 页面，没有则新建页面；调用 `goto(PRODUCT_LIST_URL)`，然后 `bring_to_front()`。不关闭 Chrome，只停止 Playwright 驱动。

- [ ] **步骤 3：运行测试**

运行：`python -m unittest tests.test_launcher -v`
预期：所有启动器测试 PASS。

- [ ] **步骤 4：Commit**

```bash
git add meituan_lister/browser/launcher.py tests/test_launcher.py
git commit -m "feat: launch dedicated chrome without killing user browser"
```

### 任务 4：集成 GUI 按钮和状态显示

**文件：**
- 修改：`app.py`

- [ ] **步骤 1：增加浏览器连接区域**

在运行设置上方加入 CDP 地址、`一键启动浏览器`、`检测连接` 和红/绿状态徽标。按钮调用后台线程，不阻塞 Tkinter 主线程。

- [ ] **步骤 2：实现检测动作**

调用 `probe_cdp`：Chrome 返回绿色“已连接”；无响应返回红色“未连接”；非 Chrome 返回红色“端口被其他程序占用”。日志显示具体结果。

- [ ] **步骤 3：实现启动动作**

调用 `ensure_chrome`，成功后调用 `asyncio.run(open_product_list(endpoint))`；按钮运行期间禁用，完成后恢复。启动成功提示“浏览器已启动，若未登录请先登录，再进入商品列表 → 已下架”。

- [ ] **步骤 4：运行 GUI 语法和单元回归测试**

运行：`python -m unittest discover -s tests -v`
预期：全部测试 PASS；GUI 线程调用不影响既有扫描/真实处理逻辑。

- [ ] **步骤 5：Commit**

```bash
git add app.py tests
git commit -m "feat: add one-click browser launch to desktop app"
```

### 任务 5：更新使用文档和打包配置

**文件：**
- 修改：`README.md`
- 修改：`.gitignore`

- [ ] **步骤 1：更新中文使用说明**

说明双击 EXE 后先点“一键启动浏览器”，首次在专用 Chrome 登录；普通 Chrome 不会被关闭；之后点击“检测连接”，再进入“商品列表 → 已下架”，最后先只读扫描再真实处理。

- [ ] **步骤 2：确认打包产物忽略规则**

确保 `.gitignore` 包含：

```text
build/
dist/
*.spec
```

- [ ] **步骤 3：运行文档和格式检查**

运行：`git diff --check`
预期：无输出。

### 任务 6：测试、打包和交付验证

**文件：**
- 生成：`dist/MeituanAutoListerApp-v1.0.3.exe`

- [ ] **步骤 1：运行完整测试和编译检查**

运行：

```bash
python -m unittest discover -s tests -v
python -m compileall -q app.py main.py config.py meituan_lister tests
```

预期：所有测试 PASS，编译无输出。

- [ ] **步骤 2：打包 v1.0.3**

运行：

```bash
pyinstaller --noconfirm --clean --onefile --windowed --name MeituanAutoListerApp-v1.0.3 --collect-all playwright app.py
```

预期：生成 `dist/MeituanAutoListerApp-v1.0.3.exe`。

- [ ] **步骤 3：检查 EXE 文件**

运行：`Get-Item dist/MeituanAutoListerApp-v1.0.3.exe`
预期：文件存在且大小大于 40 MB。

- [ ] **步骤 4：最终检查**

确认启动器源码不包含 `taskkill` 或 `Stop-Process`，并执行：`git diff --check`。

- [ ] **步骤 5：交付说明**

告知 EXE 路径、启动流程、首次登录位置、端口默认值和“不关闭普通 Chrome”的安全行为；明确没有在用户账号上自动执行真实商品处理。
