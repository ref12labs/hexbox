import contextlib
import importlib.util
import io
import os
from pathlib import Path
import unittest
from unittest.mock import MagicMock, patch

spec = importlib.util.spec_from_file_location("host", Path(__file__).parents[1] / "scripts/relay-host.py")
host = importlib.util.module_from_spec(spec)
spec.loader.exec_module(host)
ENV = {"RELAY_ID": "0123456789abcdef01234567", "RELAY_OS": {"Linux": "linux", "Windows": "windows", "Darwin": "macos"}[__import__("platform").system()]}


class HostHeartbeatTests(unittest.TestCase):
    def test_heartbeat_gets_outcome_on_success_skip_and_error(self):
        for answer, expect in (({"skip": True}, "Skipped"), (RuntimeError("boom"), "Error")):
            proc = MagicMock()
            with patch.dict(os.environ, ENV), patch.object(host, "start_heartbeat", return_value=proc), \
                    patch.object(host, "oidc_token", return_value="t"), patch.object(host, "summary"), \
                    patch.object(host, "ask_jit", side_effect=[answer] if isinstance(answer, Exception) else None, return_value=answer if isinstance(answer, dict) else None), \
                    contextlib.redirect_stdout(io.StringIO()):
                if isinstance(answer, Exception):
                    with self.assertRaises(RuntimeError):
                        host.main()
                else:
                    self.assertEqual(host.main(), 0)
            proc.stdin.write.assert_called_with(expect + "\n")
            proc.stdin.close.assert_called()

    def test_heartbeat_start_failure_never_fails_the_job(self):
        with patch.object(host.subprocess, "Popen", side_effect=OSError("nope")), contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(host.start_heartbeat())
        host.stop_heartbeat(None, "x")


if __name__ == "__main__":
    unittest.main()
