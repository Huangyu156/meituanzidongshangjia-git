"""进度持久化的 JSON 安全性测试。"""

import json
import tempfile
import unittest
from enum import Enum
from pathlib import Path
from unittest.mock import patch

from meituan_lister.domain.models import ProcessResult
from meituan_lister.domain.rules import Outcome
from meituan_lister.io.progress import append_result, handled_row_keys


class _Status(Enum):
    READY = "ready"


class _Unserializable:
    def __repr__(self) -> str:
        return "<不可序列化对象>"


class ProgressTests(unittest.TestCase):
    def test_append_result_converts_extra_to_json_safe_values(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            progress_file = Path(directory) / "progress.json"
            result = ProcessResult(
                "测试商品",
                Outcome.FAIL,
                extra={
                    "error": {
                        "row_key": "row-1",
                        "page": 3,
                        "stage": "process_one",
                        "error_type": "TimeoutError",
                        "message": "保存超时",
                    },
                    "nested": (_Status.READY, Path("C:/临时"), _Unserializable()),
                },
            )

            with patch("meituan_lister.io.progress.config.PROGRESS_FILE", str(progress_file)):
                append_result(result)

            with progress_file.open(encoding="utf-8") as file:
                saved = json.load(file)

        extra = saved["results"][0]["extra"]
        self.assertEqual(extra["error"]["page"], 3)
        self.assertEqual(extra["nested"], ["ready", "C:\\临时", "<不可序列化对象>"])

    def test_handled_row_keys_skips_terminal_downlist_rows_but_keeps_failures(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            progress_file = Path(directory) / "progress.json"
            progress_file.write_text(
                json.dumps(
                    {
                        "results": [
                            {
                                "outcome": "done",
                                "extra": {"phase": "downlist", "row_key": "done-1"},
                            },
                            {
                                "outcome": "need_human",
                                "extra": {"phase": "downlist", "row_key": "human-1"},
                            },
                            {
                                "outcome": "fail",
                                "extra": {"phase": "downlist", "row_key": "retry-1"},
                            },
                            {
                                "outcome": "done",
                                "extra": {
                                    "phase": "audit_rejected",
                                    "row_key": "audit-1",
                                },
                            },
                            {
                                "outcome": "done",
                                "extra": {"phase": "downlist", "row_key": ""},
                            },
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            with patch(
                "meituan_lister.io.progress.config.PROGRESS_FILE",
                str(progress_file),
            ):
                keys = handled_row_keys("downlist")

        self.assertEqual(keys, {"done-1", "human-1"})


if __name__ == "__main__":
    unittest.main()
