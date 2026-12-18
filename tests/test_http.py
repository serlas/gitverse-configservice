"""Black-box checks against the documented CLI with only disposable Git repositories."""

from contextlib import contextmanager
import http.client
from pathlib import Path
import re
import selectors
import subprocess
import sys
import tempfile
import unittest

CLI = Path(__file__).resolve().parents[1] / "configservice.py"


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args])


@contextmanager
def serve(repo):
    with subprocess.Popen(
        [sys.executable, str(CLI), "--repo", str(repo), "--port", "0"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as proc:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                if not selector.select(timeout=10):
                    raise AssertionError("CLI startup timed out")
            line = proc.stdout.readline().strip()
            if not line and proc.poll() is not None:
                raise AssertionError(f"CLI failed to start: {proc.stderr.read()}")
            match = re.fullmatch(r"Serving on http://127\.0\.0\.1:(\d+)", line)
            if not match:
                raise AssertionError(f"unexpected startup message: {line!r}")
            yield int(match[1])
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def request(port, method, key, value=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, "/" + key, body=value)
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


class LocalDemo(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "config"

    def test_create_update_read_delete_and_commits(self):
        key = "ui/accent"
        with serve(self.repo) as port:
            self.assertEqual(request(port, "GET", key)[0], 404)
            self.assertEqual(request(port, "POST", key, b"violet"), (200, b"OK"))
            self.assertEqual(request(port, "GET", key), (200, b"violet"))
            initial = git(self.repo, "rev-parse", "HEAD").strip().decode()
            self.assertEqual(request(port, "POST", key, b"violet")[0], 200)
            self.assertEqual(git(self.repo, "rev-parse", "HEAD").strip().decode(), initial)
            self.assertEqual(request(port, "POST", key, b"blue")[0], 200)
            self.assertEqual(git(self.repo, "show", f"HEAD:{key}"), b"blue")
            self.assertEqual(git(self.repo, "show", f"{initial}:{key}"), b"violet")
            self.assertEqual(request(port, "DELETE", key), (200, b"OK"))
            self.assertEqual(request(port, "DELETE", key)[0], 404)
            self.assertEqual(request(port, "GET", key)[0], 404)
        self.assertEqual(git(self.repo, "rev-list", "--count", "HEAD").strip(), b"3")
        self.assertEqual(git(self.repo, "status", "--porcelain"), b"")

    def test_restart_preserves_empty_and_utf8_values(self):
        value = "синий\n".encode()
        with serve(self.repo) as port:
            self.assertEqual(request(port, "POST", "settings/note", value)[0], 200)
            self.assertEqual(request(port, "POST", "settings/empty", b"")[0], 200)
        with serve(self.repo) as port:
            self.assertEqual(request(port, "GET", "settings/note"), (200, value))
            self.assertEqual(request(port, "GET", "settings/empty"), (200, b""))
        self.assertEqual(git(self.repo, "rev-list", "--count", "HEAD").strip(), b"2")

    def test_key_grammar_namespace_and_value_limits(self):
        with serve(self.repo) as port:
            self.assertEqual(request(port, "POST", "site/front-page.v2", b"yes")[0], 200)
            self.assertEqual(request(port, "POST", "bad!name", b"value")[0], 400)
            self.assertEqual(request(port, "POST", "title", b"\xff")[0], 400)
            self.assertEqual(request(port, "POST", "site/front-page.v2/name", b"x")[0], 409)
            self.assertEqual(request(port, "POST", "site", b"x")[0], 409)
            self.assertEqual(request(port, "POST", "sample", b"a" * 65536)[0], 200)
            self.assertEqual(request(port, "POST", "sample", b"b" * 65537)[0], 413)
            self.assertEqual(request(port, "GET", "sample"), (200, b"a" * 65536))

    def test_case_contract_matches_across_filesystems(self):
        with serve(self.repo) as port:
            self.assertEqual(request(port, "POST", "demo/color", b"blue")[0], 200)
            for method, value in (("GET", None), ("POST", b"red"), ("DELETE", None)):
                with self.subTest(method=method):
                    self.assertEqual(request(port, method, "Demo/color", value)[0], 400)
            self.assertEqual(request(port, "GET", "demo/color"), (200, b"blue"))
        self.assertEqual(git(self.repo, "rev-list", "--count", "HEAD").strip(), b"1")
        self.assertEqual(git(self.repo, "status", "--porcelain"), b"")

    def test_legacy_mixed_case_file_is_not_renamed_or_served(self):
        with serve(self.repo):
            pass
        legacy = self.repo / "LegacyKey"
        legacy.write_bytes(b"synthetic legacy value")
        git(self.repo, "add", "--", "LegacyKey")
        git(self.repo, "-c", "user.name=Demo", "-c", "user.email=demo@localhost",
            "-c", "commit.gpgSign=false", "-c", "core.hooksPath=/dev/null", "commit", "-m", "fixture")
        before = git(self.repo, "rev-parse", "HEAD")
        cmd = [sys.executable, str(CLI), "--repo", str(self.repo), "--port", "0"]
        result = subprocess.run(cmd, capture_output=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"unsupported tracked key", result.stderr)
        self.assertFalse(result.stdout)
        self.assertEqual(git(self.repo, "ls-files"), b"LegacyKey\n")
        self.assertEqual(legacy.read_bytes(), b"synthetic legacy value")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), before)
        self.assertEqual(git(self.repo, "status", "--porcelain"), b"")

    def test_existing_unmanaged_directory_is_untouched(self):
        self.repo.mkdir()
        (self.repo / "keep.txt").write_text("sample")
        cmd = [sys.executable, str(CLI), "--repo", str(self.repo), "--port", "0"]
        result = subprocess.run(cmd, capture_output=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"empty directory", result.stderr)
        self.assertEqual([p.name for p in self.repo.iterdir()], ["keep.txt"])


if __name__ == "__main__":
    unittest.main()
