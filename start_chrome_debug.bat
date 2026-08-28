@echo off
setlocal
chcp 65001 >nul

set "PROFILE=%LOCALAPPDATA%\MeituanAutoLister\ChromeProfile"
set "CHROME=%ProgramFiles%\Google\Chrome\Application\chrome.exe"

rem 已有可用 CDP 连接时直接复用，绝不关闭正在运行的 Chrome。
powershell -NoProfile -Command "try { $response = Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 http://127.0.0.1:9222/json/version; if ($response.StatusCode -eq 200 -and $response.Content -match '\"Browser\"') { exit 0 } } catch {}; exit 1"
if not errorlevel 1 (
    echo 检测到 9222 已连接到 Chrome 调试端口，直接复用现有 Chrome。
    exit /b 0
)

rem 9222 被其他程序监听时不能安全启动，避免接管或影响现有进程。
netstat -ano | findstr /R /C:":9222 .*LISTENING" >nul
if not errorlevel 1 (
    echo 错误：9222 端口已被其他程序占用，且不是可复用的 Chrome 调试端口。
    echo 请关闭占用 9222 的程序，或改用其他调试端口后重试。
    exit /b 1
)

if not exist "%CHROME%" set "CHROME=%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"
if not exist "%CHROME%" set "CHROME=%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"

if not exist "%CHROME%" (
    echo 未找到 Google Chrome，请修改本文件中的 CHROME 路径。
    pause
    exit /b 1
)

if not exist "%PROFILE%" mkdir "%PROFILE%"

echo 将使用独立的 Chrome 配置目录启动调试浏览器。
echo 用户目录: %PROFILE%

start "美团自动上架 Chrome" "%CHROME%" ^
  --remote-debugging-port=9222 ^
  --user-data-dir="%PROFILE%" ^
  --profile-directory=Default ^
  --restore-last-session ^
  --no-first-run ^
  --no-default-browser-check ^
  "https://yiyao.meituan.com/"

echo.
echo 已启动带 9222 调试端口的独立 Chrome。
echo 请打开：商品管理 - 商品列表 - 已下架
echo 然后运行 scan_only.bat 或: python main.py --dry-run
pause
