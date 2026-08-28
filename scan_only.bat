@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

set /p "CATEGORY_PATH=请输入要扫描全部分页的完整三级类目路径（例如 日用百货(药) ^> 日用品 ^> 生活日用）："
if not defined CATEGORY_PATH (
    echo 未输入类目路径，已取消扫描。
    pause
    exit /b 1
)

python main.py --dry-run --categories "%CATEGORY_PATH%"
pause
