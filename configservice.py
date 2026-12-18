"""Loopback HTTP demo that records text configuration changes in a dedicated Git repository."""

import argparse
from contextlib import suppress
import http.server
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time


KEY_PART = re.compile(r"[a-z0-9][a-z0-9_.-]{0,62}", re.ASCII)
MAX_VALUE_BYTES = 64 * 1024
MARKER = "configservice.managed"


class InvalidKey(ValueError):
    pass


class KeyConflict(ValueError):
    pass


class ConfigService:
    def __init__(self, repo_path, port=8080, peers=None):
        self.repo_path = Path(repo_path).resolve()
        self.port = port
        self.peers = peers or []
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self.init_repo()

    def git(self, *args, check=True):
        # No global identity, hooks or signing key are needed for the demo.
        return subprocess.run(
            ["git", "-c", "user.name=ConfigService", "-c", "user.email=configservice@localhost",
             "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false",
             "-c", "core.autocrlf=false", "-C", str(self.repo_path), *args],
            check=check, capture_output=True,
        )

    def init_repo(self):
        self.repo_path.mkdir(parents=True, exist_ok=True)
        if not any(self.repo_path.iterdir()):
            self.git("-c", "init.templateDir=", "init", "-b", "main")
            self.git("config", "--local", MARKER, "true")
            return
        git_dir = self.repo_path / ".git"
        if (not git_dir.is_dir() or git_dir.is_symlink()
                or self.git("config", "--local", "--get", MARKER, check=False).stdout.strip() != b"true"):
            raise ValueError("use an empty directory or a dedicated repository created by ConfigService")
        if self.git("status", "--porcelain").stdout:
            raise ValueError("the managed repository has uncommitted changes; inspect it before restarting")
        # Never reinterpret a pre-existing mixed-case key via a lowercase alias
        # on a case-insensitive filesystem. Refuse to serve, without renaming it.
        self.validate_keys(self.git("ls-files", "-z").stdout)

    def validate_keys(self, raw_names):
        for raw in raw_names.split(b"\0"):
            if raw:
                try:
                    self.key_parts(os.fsdecode(raw))
                except InvalidKey as exc:
                    raise ValueError("unsupported tracked key; existing entries have not been renamed") from exc

    @staticmethod
    def key_parts(key):
        parts = key.split("/")
        if len(key) > 240 or any(not KEY_PART.fullmatch(part) for part in parts):
            raise InvalidKey("use lowercase ASCII key names that start with a letter or digit")
        return parts

    def key_path(self, key):
        parts = self.key_parts(key)
        path = self.repo_path
        for part in parts:
            if path != self.repo_path and path.is_file():
                raise KeyConflict("a parent is already a key")
            path = path / part
            if path.is_symlink():
                raise InvalidKey("keys cannot use symbolic links")
            if path.exists() and not (path.is_dir() or path.is_file()):
                raise InvalidKey("keys must be regular files")
        if path.is_dir():
            raise KeyConflict("the key is a directory")
        return path

    @staticmethod
    def write_bytes(path, value):
        # Replace just the target; never mutate the inode of another hard link.
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            tmp_path = Path(tmp.name)
            try:
                tmp.write(value)
                tmp.flush()
            except BaseException:
                tmp_path.unlink(missing_ok=True)
                raise
        try:
            tmp_path.replace(path)
        finally:
            tmp_path.unlink(missing_ok=True)

    def prune_empty_parents(self, path):
        for parent in path.parents:
            if parent == self.repo_path:
                break
            try:
                parent.rmdir()
            except OSError:
                break

    def get_bytes(self, key):
        with self._lock:
            path = self.key_path(key)
            return path.read_bytes() if path.is_file() else None

    def get_value(self, key):
        data = self.get_bytes(key)
        return None if data is None else data.decode("utf-8")

    def set_value(self, key, value):
        return self.change(key, value.encode("utf-8"))

    def delete_value(self, key):
        return self.change(key, None)

    def change(self, key, value):
        """Upsert bytes, or delete for None. Only successful mutations create a commit."""
        with self._lock:
            path = self.key_path(key)
            before = path.read_bytes() if path.is_file() else None
            if before == value:
                return False
            if value is None:
                path.unlink()
                verb = "delete"
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                self.write_bytes(path, value)
                verb = "set"
            try:
                self.git("add", "-A", "--", key)
                self.git("commit", "--only", "-m", f"{verb} {key}", "--", key)
            except (subprocess.CalledProcessError, OSError):
                # Restore just the affected working file and index entry. Do not
                # roll back or commit unrelated paths in the repository.
                if before is None:
                    path.unlink(missing_ok=True)
                    self.git("rm", "--cached", "--ignore-unmatch", "--", key)
                    self.prune_empty_parents(path)
                else:
                    self.write_bytes(path, before)
                    self.git("restore", "--staged", "--", key)
                raise
            if value is None:
                self.prune_empty_parents(path)
            return True

    def sync_peer(self, peer):
        # A configured peer must already have a compatible main (a clone of the
        # managed history). Never force, never implicitly choose a remote branch.
        with self._lock:
            self.git("fetch", "--no-tags", "--", peer, "refs/heads/main")
            self.validate_keys(self.git("ls-tree", "-r", "--name-only", "-z", "FETCH_HEAD").stdout)
            self.git("merge", "--ff-only", "FETCH_HEAD")
            self.git("push", "--", peer, "HEAD:refs/heads/main")

    def sync_with_peers(self):
        while not self._stop.is_set():
            for peer in self.peers:
                if self._stop.is_set():
                    break
                try:
                    self.sync_peer(peer)
                except (ValueError, subprocess.CalledProcessError, OSError):
                    print("Git peer sync failed", file=sys.stderr)
            self._stop.wait(10)

    def start_server(self, enable_ttl=False):
        with http.server.HTTPServer(("127.0.0.1", self.port), ConfigHandler) as server:
            server.service = self
            print(f"Serving on http://127.0.0.1:{server.server_port}", flush=True)
            if enable_ttl:
                threading.Thread(target=ttl_cleanup, args=(self,), daemon=True).start()
            if self.peers:
                threading.Thread(target=self.sync_with_peers, daemon=True).start()
            try:
                server.serve_forever()
            finally:
                self._stop.set()


# Original experimental, in-process helpers; these are not HTTP endpoints.
def cas_set(config_service, key, value, expected):
    with config_service._lock:
        if config_service.get_value(key) != expected:
            return False
        config_service.set_value(key, value)
        return True


def vector_clock_update(config_service, node_id):
    with config_service._lock:
        path = config_service.repo_path / ".git" / "configservice-vector-clock"
        if path.is_symlink():
            raise ValueError("the clock must be a regular file")
        clock = json.loads(path.read_bytes()) if path.is_file() else {}
        node = "node_" + node_id
        clock[node] = clock.get(node, 0) + 1
        config_service.write_bytes(path, json.dumps(clock).encode("utf-8"))


def ttl_cleanup(config_service):
    """Expire keys with a sibling .ttl file only when explicitly enabled."""
    while not config_service._stop.wait(5):
        with config_service._lock:
            for root, dirs, files in os.walk(config_service.repo_path):
                dirs[:] = [name for name in dirs if KEY_PART.fullmatch(name)]
                for name in files:
                    if not name.endswith(".ttl"):
                        continue
                    try:
                        rel = (Path(root) / name).relative_to(config_service.repo_path).as_posix()
                        marker = config_service.key_path(rel)
                        key = rel[:-4]
                        value = config_service.key_path(key)
                        if marker.is_file() and value.is_file():
                            ttl = int(marker.read_text(encoding="ascii").strip())
                            if ttl >= 0 and time.time() - value.stat().st_mtime > ttl:
                                config_service.delete_value(key)
                    except (ValueError, OSError, subprocess.CalledProcessError):
                        continue


class ConfigHandler(http.server.BaseHTTPRequestHandler):
    def reply(self, status, body):
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_key(self):
        # This is a CLI API, not a browser-facing or cross-origin service.
        expected = {"localhost", "127.0.0.1"}
        host = self.headers.get("Host", "").lower()
        port = self.server.server_port
        if host not in expected | {f"{name}:{port}" for name in expected}:
            return self.reply(400, b"Use the loopback address")
        if self.headers.get("Origin") is not None:
            return self.reply(403, b"Browser-origin requests are not supported")
        service = self.server.service
        # The request target is a key, not an arbitrary filesystem path or URL.
        key = self.path.removeprefix("/")
        try:
            service.key_path(key)
            if self.command == "GET":
                value = service.get_bytes(key)
                return self.reply(404, b"Not found") if value is None else self.reply(200, value)
            if self.command == "DELETE":
                changed = service.change(key, None)
                return self.reply(200, b"OK") if changed else self.reply(404, b"Not found")
            if self.headers.get("Transfer-Encoding") is not None:
                return self.reply(400, b"Use Content-Length")
            lengths = self.headers.get_all("Content-Length", [])
            if not lengths:
                return self.reply(411, b"Content-Length required")
            if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,10}", lengths[0]):
                return self.reply(400, b"Invalid Content-Length")
            size = int(lengths[0])
            if size > MAX_VALUE_BYTES:
                return self.reply(413, b"Value exceeds 64 KiB")
            body = self.rfile.read(size)
            if len(body) != size:
                return self.reply(400, b"Incomplete body")
            body.decode("utf-8")
            service.change(key, body)
            self.reply(200, b"OK")
        except (InvalidKey, UnicodeDecodeError):
            self.reply(400, b"Invalid key or UTF-8 text")
        except KeyConflict:
            self.reply(409, b"Key conflicts with an existing key or directory")
        except (OSError, subprocess.CalledProcessError):
            self.log_error("local storage operation failed")
            self.reply(500, b"Storage operation failed")

    do_GET = do_POST = do_DELETE = handle_key


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="empty directory or a previously managed repository")
    parser.add_argument("--port", type=int, default=8080, help="loopback TCP port (0 selects a free port)")
    parser.add_argument("--peers", nargs="*", help="optional trusted Git peers (not used by the local demo)")
    parser.add_argument("--enable-ttl", action="store_true", help="enable expiry from .ttl sidecar keys")
    args = parser.parse_args()
    try:
        with suppress(KeyboardInterrupt):
            ConfigService(args.repo, args.port, args.peers).start_server(enable_ttl=args.enable_ttl)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"ConfigService: {exc}\n")
