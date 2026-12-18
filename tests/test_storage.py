"""Inject an ordinary storage error in a disposable repo; no external services required."""

from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from configservice import ConfigService


class StorageFailure(unittest.TestCase):
    def test_failed_commits_restore_only_the_attempted_key(self):
        with tempfile.TemporaryDirectory() as repo:
            service = ConfigService(Path(repo))
            service.set_value("demo/existing", "before")
            original = service.git
            head = original("rev-parse", "HEAD").stdout

            def unavailable_commit(*args, **kwargs):
                if args[0] == "commit":
                    raise subprocess.CalledProcessError(1, ["git", "commit"])
                return original(*args, **kwargs)

            with patch.object(service, "git", side_effect=unavailable_commit):
                for key, value in (("demo/new", b"value"), ("demo/existing", b"after"),
                                   ("demo/existing", None)):
                    with self.subTest(key=key, value=value):
                        with self.assertRaises(subprocess.CalledProcessError):
                            service.change(key, value)
                        self.assertEqual(service.get_value("demo/existing"), "before")
                        self.assertIsNone(service.get_value("demo/new"))
                        self.assertEqual(original("rev-parse", "HEAD").stdout, head)
                        self.assertEqual(original("status", "--porcelain").stdout, b"")


if __name__ == "__main__":
    unittest.main()
