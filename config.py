"""运行配置：连接、限速、安全阀。"""

# CDP 调试地址（Chrome 启动时 --remote-debugging-port=9222）
CDP_ENDPOINT = "http://127.0.0.1:9222"

# 用于匹配商家后台标签页标题的关键字（买药商家中心标题含“美团买药”）
TAB_TITLE_KEYWORD = "美团买药"

# 操作间随机延时（秒）
ACTION_DELAY_RANGE = (0.4, 1.2)

# 页面故障恢复重试间隔（秒）
PAGE_RECOVERY_INTERVAL_SECONDS = 0.2

# 刷新后等待 iframe 稳定（毫秒）
RELOAD_WAIT_MS = 900

# 进度文件（仅记录结果，不是商品输入源）
PROGRESS_FILE = "progress.json"
RUN_LOG_FILE = "run.log"

# 已下架列表每页条数（后台默认 20，自动切换到 100）
LIST_PAGE_SIZE = 100
