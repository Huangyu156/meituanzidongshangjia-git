"""PyInstaller 批量 CLI 薄入口：仅转发到 meituan_lister.batch.main。

打包命令（构建环境需已安装 playwright / pyinstaller）：
    pyinstaller --noconfirm --clean --onefile --console \
        --name MeituanAutoListerBatch-v2.0.1 \
        --collect-all playwright batch_cli.py

禁止在此复制任何批量逻辑；一切以 meituan_lister/batch.py 为准。
"""

import sys

from meituan_lister.batch import main


def _setup_utf8_when_redirected() -> None:
    """便携 exe 被重定向（run_batch.bat 写 run.log）时强制 UTF-8 输出；
    交互控制台保持系统默认编码以免中文乱码。"""
    try:
        for stream in (sys.stdout, sys.stderr):
            if stream and hasattr(stream, "isatty") and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass


if __name__ == "__main__":
    import sys

    _setup_utf8_when_redirected()
    raise SystemExit(main())