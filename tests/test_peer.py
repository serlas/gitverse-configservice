"""One opt-in synchronization cycle using only Git directories under a temporary path."""

from pathlib import Path
import subprocess
import tempfile
import unittest

from configservice import ConfigService


class LocalPeer(unittest.TestCase):
    def test_explicit_main_fast_forwards_and_pushes_without_upstream(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data, peer, writer = (root / name for name in ("data", "peer.git", "writer"))
            service = ConfigService(data)
            service.set_value("version", "one")

            def git(repo, *args):
                return subprocess.run(
                    ["git", "-c", "user.name=Demo", "-c", "user.email=demo@localhost",
                     "-c", "commit.gpgSign=false", "-c", "core.hooksPath=/dev/null",
                     "-C", str(repo), *map(str, args)],
                    check=True, capture_output=True,
                ).stdout

            git(root, "clone", "--bare", data, peer)
            git(root, "clone", peer, writer)
            (writer / "upstream").write_text("blue", encoding="utf-8")
            git(writer, "add", "--", "upstream")
            git(writer, "commit", "-m", "synthetic peer change")
            git(writer, "push", "origin", "HEAD:refs/heads/main")

            service.sync_peer(str(peer))
            self.assertEqual(service.get_value("upstream"), "blue")
            service.set_value("local", "violet")
            service.sync_peer(str(peer))
            self.assertEqual(git(peer, "show", "main:local"), b"violet")
            self.assertEqual(git(peer, "rev-parse", "main"), git(data, "rev-parse", "HEAD"))
            self.assertEqual(git(data, "status", "--porcelain"), b"")


if __name__ == "__main__":
    unittest.main()
