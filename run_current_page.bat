@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

echo 即将处理全部分页中可操作的「已下架 + 行级上架」商品。
echo 强烈建议先运行 scan_only.bat 核对扫描结果。
echo.
set /p "CATEGORY_PATH=请输入要处理的完整三级类目路径（例如 日用百货(药) ^> 日用品 ^> 生活日用）："
if not defined CATEGORY_PATH (
    echo 未输入类目路径，已取消处理。
    pause
    exit /b 1
)

python main.py --execute --categories "%CATEGORY_PATH%"
pause
