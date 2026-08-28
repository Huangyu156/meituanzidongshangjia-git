"""本地 DPAPI 凭据存储测试。"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from meituan_lister.security.credentials import (
    CredentialError,
    clear_credentials,
    load_credentials,
    save_credentials,
)


class _FakeCrypt:
    def CryptProtectData(self, data, *_args):
        return b"encrypted:" + data

    def CryptUnprotectData(self, data, *_args):
        return None, data.removeprefix(b"encrypted:")


class CredentialTests(unittest.TestCase):
    def test_save_load_and_clear_never_store_plaintext(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "credentials.json"
            with patch(
                "meituan_lister.security.credentials._win32crypt",
                return_value=_FakeCrypt(),
            ):
                save_credentials("account", "secret", path=path)
                self.assertNotIn("secret", path.read_text(encoding="utf-8"))
                self.assertEqual(load_credentials(path=path), ("account", "secret"))
                self.assertTrue(clear_credentials(path=path))
                self.assertIsNone(load_credentials(path=path))

    def test_rejects_empty_values_and_invalid_payload(self):
        with self.assertRaises(CredentialError):
            save_credentials("", "secret", path=Path("unused"))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "credentials.json"
            path.write_text(json.dumps({"data": "not-base64!"}), encoding="utf-8")
            with self.assertRaises(CredentialError):
                load_credentials(path=path)
