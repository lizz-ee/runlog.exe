import base64
import os
from pathlib import Path
import subprocess
import sys
import unittest

from app.runtime_credentials import protect_for_current_user, unprotect_for_current_user


@unittest.skipUnless(os.name == "nt", "User DPAPI is a Windows runtime contract")
class RuntimeCredentialTests(unittest.TestCase):
    def test_real_user_dpapi_roundtrip(self):
        secret = b"a" * 43
        protected = protect_for_current_user(secret)
        self.assertNotIn(secret, base64.b64decode(protected))
        self.assertEqual(unprotect_for_current_user(protected), secret)

    def test_fresh_private_process_can_decrypt_without_chromium_state(self):
        helper = Path(__file__).resolve().parents[1] / "app" / "runtime_credentials.py"
        secret = b"b" * 43
        options = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "check": True, "timeout": 5, "creationflags": subprocess.CREATE_NO_WINDOW}
        protected = subprocess.run([sys.executable, "-B", "-s", str(helper), "protect"], input=secret, **options).stdout
        recovered = subprocess.run([sys.executable, "-B", "-s", str(helper), "unprotect"], input=protected, **options).stdout
        self.assertEqual(recovered, secret)

    def test_invalid_or_oversized_data_is_rejected(self):
        with self.assertRaises(ValueError):
            unprotect_for_current_user("not base64")
        with self.assertRaises(ValueError):
            protect_for_current_user(b"x" * 4097)

    def test_tampered_protected_blob_is_rejected(self):
        protected = bytearray(base64.b64decode(protect_for_current_user(b"c" * 43)))
        protected[-1] ^= 1
        with self.assertRaises(OSError):
            unprotect_for_current_user(base64.b64encode(protected).decode("ascii"))


if __name__ == "__main__":
    unittest.main()
