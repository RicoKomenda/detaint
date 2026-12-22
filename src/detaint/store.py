"""The log: a local SQLite database, saved file versions and a secret key.

What an agent read is stored as keyed fingerprints of its words, not as text. Old versions of watched
files are stored with their content, because clean-up needs them. They are encrypted, and deleted some time
after they were replaced. Files that usually hold secrets are only fingerprinted.
"""

from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import json
import os
import re
import sqlite3
import sys
import time

from .vault import Vault, VaultError, expand

TYPE_CHECKING = False  # importing typing would slow down every tool call
if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator
    from typing import Any, Optional

    # path, version before, version after, permissions before
    Change = tuple[str, Optional[str], Optional[str], Optional[int]]

SKIP_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
}
SECRET_FILES = (
    ".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*", "id_ed25519*", "id_ecdsa*", "*credentials*",
    "auth.json", ".npmrc", ".pypirc", ".netrc",
)  # fmt: skip
SECRET_PATHS = ("*/.git/config", "*/.claude/settings*.json", "*/.codex/config.toml", "*/.aws/*", "*/.ssh/*")
MAX_SAVED = 5_000_000  # larger files are tracked by size and time only, so they cannot be restored
MAX_FILES = 50_000  # a project with more files or bytes than this is only watched in part
MAX_BYTES = 1_000_000_000
MAX_NEW = 100_000_000  # changed bytes one later scan reads, so that a big build doesn't take longer than a hook may
MAX_NEW_FILES = 5_000  # the same for the number of changed files
PACK_FILES, PACK_BYTES = 200, 4_000_000  # copies are encrypted together in packs of about this size
DAY = 86_400
MAX_TEXT = 1_000_000  # characters of one input that are fingerprinted

# Raise this when an older detaint could no longer read something in the folder correctly: the tables, the saved copies
# or the clean-ups. Then also convert older logs in Store._prepare.
FORMAT = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS steps (n INTEGER PRIMARY KEY AUTOINCREMENT, time REAL, project TEXT, tool TEXT, session TEXT,
                                  agent TEXT, kind TEXT, body TEXT, chain TEXT);
CREATE TABLE IF NOT EXISTS inputs (item TEXT, version TEXT, words BLOB, PRIMARY KEY (item, version));
CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, sig TEXT, version TEXT, mode INTEGER);
CREATE TABLE IF NOT EXISTS roots (project TEXT, path TEXT, PRIMARY KEY (project, path));
CREATE TABLE IF NOT EXISTS partial (project TEXT PRIMARY KEY, reason TEXT);
CREATE TABLE IF NOT EXISTS scanned (path TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS touched (path TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS saved (version TEXT PRIMARY KEY, pack TEXT, place INTEGER, replaced REAL);
CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value REAL);
CREATE TABLE IF NOT EXISTS calls (id TEXT PRIMARY KEY, project TEXT, session TEXT, agent TEXT, label TEXT, targets TEXT,
                                  writes INTEGER, time REAL);
"""


def words(text: str) -> set[str]:
    """Words of four or more characters. HTML tag names are dropped, attribute values are kept."""
    text = re.sub(r"</?[a-zA-Z][\w-]*", " ", text[:MAX_TEXT]).casefold()
    return {w for w in (m.strip(".-") for m in re.findall(r"\w[\w.-]{3,}", text)) if len(w) >= 4}


def is_secret(path: str) -> bool:
    name = os.path.basename(path)
    return any(fnmatch.fnmatch(name, p) for p in SECRET_FILES) or any(fnmatch.fnmatch(path, p) for p in SECRET_PATHS)


def escape(path: str) -> str:
    """Linux allows names that aren't valid text, and SQLite doesn't. Write their odd bytes as codes."""
    try:
        path.encode()
        return path
    except UnicodeEncodeError:
        return path.encode("utf-8", errors="backslashreplace").decode()


def real_path(path: str) -> str:
    """The file that an escaped path stands for."""
    if "\\udc" not in path or os.path.lexists(path):
        return path
    return re.sub(r"\\udc([89a-f][0-9a-f])", lambda m: chr(0xDC00 + int(m[1], 16)), path)


class LogError(Exception):
    """The log can't be used by this version of detaint."""


class Store:
    def __init__(self, home: str | None = None) -> None:
        self.home = home or os.environ.get("DETAINT_HOME") or os.path.expanduser("~/.detaint")
        self.objects = os.path.join(self.home, "objects")
        os.makedirs(self.objects, mode=0o700, exist_ok=True)
        os.chmod(self.home, 0o700)
        self.key = self._load_key()
        self.db = sqlite3.connect(os.path.join(self.home, "log.db"), timeout=30, isolation_level=None)
        os.chmod(os.path.join(self.home, "log.db"), 0o600)
        self.db.execute("PRAGMA secure_delete = ON")  # otherwise deleted rows stay readable in the file
        self.vault = Vault(self.home)
        self.new: dict[str, bytes] = {}  # contents that are not encrypted yet
        self.packs: dict[str, list[bytes]] = {}  # packs that were decrypted
        self._prepare()

    def _prepare(self) -> None:
        """Create the tables of a new log and mark its format. Don't touch the log of a newer detaint."""
        if self._format() == FORMAT:
            return
        with self.locked():
            if self._format() < FORMAT:  # 0: a new log, or one from detaint 0.1.0, which already had format 1
                for statement in SCHEMA.split(";"):
                    self.db.execute(statement)
                self.db.execute(f"PRAGMA user_version = {FORMAT}")

    def _format(self) -> int:
        found = int(self.db.execute("PRAGMA user_version").fetchone()[0])
        if found > FORMAT:
            raise LogError(
                f"The log in {self.home} has format {found}, but this detaint only knows format {FORMAT}. "
                "Update detaint. If you never used a newer version, someone changed the log."
            )
        return found

    def _load_key(self) -> bytes:
        path = os.path.join(self.home, "key")
        if not os.path.exists(path):
            tmp = f"{path}.{os.getpid()}"
            with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as fh:
                fh.write(os.urandom(32))
            with contextlib.suppress(FileExistsError):  # another hook was faster: use its key
                os.link(tmp, path)
            os.unlink(tmp)
        with open(path, "rb") as fh:
            return fh.read()

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        """One writer at a time, across all sessions on this machine. Rolls back if the hook is killed."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._seal()
        except BaseException:
            self.new = {}
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    # versions and content

    def version(self, data: bytes | str) -> str:
        data = data.encode(errors="replace") if isinstance(data, str) else data
        return hashlib.blake2b(data, key=self.key, digest_size=12).hexdigest()

    def save(self, data: bytes) -> str:
        """Keep a copy. It is written, encrypted, when the lock is released."""
        version = self.version(data)
        if self.vault.exists() and not self.db.execute("SELECT 1 FROM saved WHERE version = ?", (version,)).fetchone():
            self._keep(version, data)
        return version

    def _keep(self, version: str, data: bytes) -> None:
        self.new[version] = data
        if len(self.new) >= PACK_FILES or sum(map(len, self.new.values())) >= PACK_BYTES:
            self._seal()

    def _seal(self) -> None:
        if not self.new:
            return
        contents, self.new = self.new, {}
        name = os.urandom(12).hex()
        try:
            self.vault.seal(list(contents.values()), os.path.join(self.objects, name))
        except OSError as e:  # go on recording: a missing copy is better than a missing step
            from .hook import report

            report(self.home, f"{len(contents)} file versions could not be saved, so they can't be restored: {e}")
            return
        rows = [(version, name, place) for place, version in enumerate(contents)]
        self.db.executemany("INSERT OR REPLACE INTO saved VALUES (?, ?, ?, NULL)", rows)

    def meta(self, name: str) -> float:
        row = self.db.execute("SELECT value FROM meta WHERE name = ?", (name,)).fetchone()
        return float(row[0]) if row else 0.0

    def content(self, version: str | None) -> str | None:
        """Text of a saved version for comparing words, or None if there is no copy."""
        data = b"" if version is None else self.data(version)
        return None if data is None else data.decode("utf-8", errors="replace")

    def data(self, version: str) -> bytes | None:
        """A saved version byte for byte, or None if there is no copy. The vault must be unlocked."""
        row = self.db.execute("SELECT pack, place FROM saved WHERE version = ?", (version,)).fetchone()
        if row is None:
            return None
        if self.vault.secret is None:
            raise VaultError("the saved copies are locked")
        self.load([version])
        try:
            data = expand(self.packs[row[0]][row[1]])
        except (VaultError, IndexError):
            return None
        return data if self.version(data) == version else None

    def load(self, versions: Iterable[str | None]) -> None:
        """Decrypt the packs of these versions, several at a time."""
        wanted = set()
        for version in versions:
            row = self.db.execute("SELECT pack FROM saved WHERE version = ?", (version,)).fetchone()
            if row and row[0] not in self.packs:
                wanted.add(row[0])
        if wanted and self.vault.secret is not None:
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(8) as pool:
                self.packs.update(zip(wanted, pool.map(self._open, wanted)))

    def _open(self, pack: str) -> list[bytes]:
        try:
            return self.vault.open(os.path.join(self.objects, pack))
        except VaultError:
            return []

    # deleting old copies

    def unlock(self, passphrase: str) -> bool:
        return self.vault.unlock(passphrase)

    def tidy(self, now: float | None = None, again: bool = False) -> None:
        """Once a day: delete copies some time after their file was changed or deleted.

        The copy of a file's current version is always kept, because the next change could be the bad one.
        """
        now = time.time() if now is None else now
        if not self.vault.exists() or (now - self.meta("tidied") < DAY and not again):
            return
        try:
            cutoff = now - int(self.vault.settings()["keep_days"]) * DAY
        except (OSError, ValueError, KeyError):  # `check` reports this
            return
        with self.locked():
            self.db.execute("INSERT OR REPLACE INTO meta VALUES ('tidied', ?)", (now,))
            current: dict[str, list[str]] = {}
            for path, version in self.db.execute("SELECT path, version FROM files"):
                if os.path.lexists(real_path(path)):
                    current.setdefault(version, []).append(real_path(path))
            saved = dict(self.db.execute("SELECT version, replaced FROM saved"))
            back = [(v,) for v, replaced in saved.items() if replaced is not None and v in current]
            gone = [(now, v) for v, replaced in saved.items() if replaced is None and v not in current]
            self.db.executemany("UPDATE saved SET replaced = NULL WHERE version = ?", back)
            self.db.executemany("UPDATE saved SET replaced = ? WHERE version = ?", gone)
            # A pack can only be deleted as a whole, so move current versions out of packs with replaced ones.
            # They are still on disk, so nothing has to be decrypted. Files without a copy get one here too.
            mixed = """SELECT version FROM saved WHERE replaced IS NULL AND pack IN
                       (SELECT pack FROM saved WHERE replaced IS NOT NULL)"""
            for version in [v for (v,) in self.db.execute(mixed)] + [v for v in current if v not in saved]:
                self._copy_again(version, current[version])
            self._seal()
            self.db.execute(
                "DELETE FROM saved WHERE pack IN (SELECT pack FROM saved GROUP BY pack HAVING MAX(replaced) < ?)",
                (cutoff,),
            )
        used = {pack for (pack,) in self.db.execute("SELECT pack FROM saved")}
        for entry in os.scandir(self.objects):
            if entry.name not in used and now - entry.stat().st_mtime > DAY / 24:  # newer: maybe still being written
                os.unlink(entry.path)
        self._tidy_cleanups(cutoff)

    def _copy_again(self, version: str, paths: list[str]) -> None:
        for path in paths:
            with contextlib.suppress(OSError):
                if is_secret(path) or os.path.islink(path) or os.path.getsize(path) > MAX_SAVED:
                    continue
                with open(path, "rb") as fh:
                    data = fh.read()
                if self.version(data) == version:
                    return self._keep(version, data)

    def _tidy_cleanups(self, cutoff: float) -> None:
        folder = os.path.join(self.home, "cleanups")
        for name in os.listdir(folder) if os.path.isdir(folder) else []:
            place = os.path.join(folder, name)
            if os.stat(place).st_mtime < cutoff:
                for file in os.listdir(place):
                    os.unlink(os.path.join(place, file))
                os.rmdir(place)

    def fingerprint(self, word: str) -> bytes:
        return hashlib.blake2b(word.encode(errors="replace"), key=self.key, digest_size=8).digest()

    def add_input(self, item: str, text: str, version: str | None = None) -> str:
        version = version or self.version(text)
        # a file can be read in several parts
        found = self.input_words(item, version) | {self.fingerprint(w) for w in words(text)}
        self.db.execute("INSERT OR REPLACE INTO inputs VALUES (?, ?, ?)", (item, version, b"".join(sorted(found))))
        return version

    def add_file(self, path: str, text: str) -> str | None:
        """A file that was read but isn't watched. Its version is the same as in a scan by another project."""
        try:
            stat = os.stat(path)
            if not os.path.isfile(path):
                return None
            data = b""
            if stat.st_size <= MAX_SAVED:
                with open(path, "rb") as fh:
                    data = fh.read()
        except OSError:
            return None
        sig = _signature(stat)
        version = self.version(data) if stat.st_size <= MAX_SAVED else self._by_size(path, sig)
        # a scan may have noted it by size only, because too much had changed at once
        row = self.db.execute("SELECT version FROM files WHERE path = ? AND sig = ?", (escape(path), sig)).fetchone()
        version = row[0] if row else version
        if not text and b"\0" not in data[:8000]:
            text = data.decode("utf-8", errors="replace")
        return self.add_input("file:" + escape(path), text, version)

    def missing_inputs(self) -> int:
        """Inputs that steps mention but that were removed."""
        kept = set(self.db.execute("SELECT item, version FROM inputs"))
        read = {(r["item"], r["version"]) for s in self.steps() for r in s.get("reads", []) if r["item"][:5] != "file:"}
        return len(read - kept)

    def input_words(self, item: str, version: str | None) -> set[bytes]:
        row = self.db.execute("SELECT words FROM inputs WHERE item = ? AND version = ?", (item, version)).fetchone()
        return {row[0][i : i + 8] for i in range(0, len(row[0]), 8)} if row else set()

    # watched files

    def watch(self, project: str, paths: Iterable[str]) -> None:
        self.db.executemany("INSERT OR IGNORE INTO roots VALUES (?, ?)", [(project, p) for p in paths])

    def roots(self, project: str) -> list[str]:
        return [r[0] for r in self.db.execute("SELECT path FROM roots WHERE project = ? ORDER BY path", (project,))]

    def too_broad(self, project: str) -> str | None:
        """Why this folder should not be watched as a whole. Decided once, when it is first seen."""
        if self.db.execute("SELECT 1 FROM scanned WHERE path = ?", (project,)).fetchone():
            return None
        row = self.db.execute("SELECT reason FROM partial WHERE project = ?", (project,)).fetchone()
        reason = str(row[0]) if row else _breadth(project)
        if reason and not row:
            self.db.execute("INSERT INTO partial VALUES (?, ?)", (project, reason))
        return reason

    def partial(self) -> dict[str, str]:
        return dict(self.db.execute("SELECT project, reason FROM partial"))

    def scan(self, project: str) -> tuple[dict[str, str], list[Change]]:
        """Current version of every watched file, and what changed since any session last looked.

        A file is only read again if its size or times changed. The first scan of a place is the baseline.
        """
        now: dict[str, str] = {}
        changes: list[Change] = []
        spent = count = 0
        for root in self.roots(project):
            known = self._scanned(root)
            first = not self.db.execute("SELECT 1 FROM scanned WHERE path = ?", (root,)).fetchone()
            old = {
                p: (sig, v, mode)
                for p, sig, v, mode in self.db.execute(
                    "SELECT path, sig, version, mode FROM files WHERE path = ? OR (path > ? AND path < ?)",
                    (root, root + "/", root + "0"),
                )
            }  # "0" is the character after "/"
            seen: dict[str, str] = {}
            fresh = []
            for real, stat in _walk(root):
                path, sig = escape(real), _signature(stat)
                if path in old and old[path][0] == sig:
                    seen[path] = old[path][1]
                else:
                    fresh.append((stat.st_size, path, real, sig, stat.st_mode & 0o777))
            for size, path, real, sig, mode in sorted(fresh):  # small files first: instructions are small
                before = old.get(path)
                spent += size if known else 0
                count += 1 if known else 0
                version = self._read(real, sig, size, spent <= MAX_NEW and count <= MAX_NEW_FILES)
                if version is None:
                    continue
                seen[path] = version
                self.db.execute("INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?)", (path, sig, version, mode))
                # The first scan is the baseline, except for files that another project already watches.
                if before[1] != version if before else known:
                    changes.append((path, before[1] if before else None, version, before[2] if before else None))
            # A nested root is walked on its own: only report files gone from places this walk covers.
            for path in set(old) - set(seen):
                if not os.path.lexists(real_path(path)):
                    self.db.execute("DELETE FROM files WHERE path = ?", (path,))
                    changes.append((path, old[path][1], None, old[path][2]))
            if first:
                self.db.execute("INSERT INTO scanned VALUES (?)", (root,))
            now.update(seen)
        self.db.executemany("INSERT OR IGNORE INTO touched VALUES (?)", [(c[0],) for c in changes])
        return now, sorted(set(changes), key=lambda c: c[0])

    def _scanned(self, path: str) -> bool:
        """Was this place, or a folder that contains it, already watched?"""
        above = path
        while True:
            if self.db.execute("SELECT 1 FROM scanned WHERE path = ?", (above,)).fetchone():
                return above == path or not left_out(path + "/x", above)
            if above == os.path.dirname(above):
                return False
            above = os.path.dirname(above)

    def known(self, path: str) -> str | None:
        """The version of a file at the last scan."""
        row = self.db.execute("SELECT version FROM files WHERE path = ?", (escape(path),)).fetchone()
        return str(row[0]) if row else None

    def touched(self) -> set[str]:
        return {r[0] for r in self.db.execute("SELECT path FROM touched")}

    def _by_size(self, path: str, sig: str) -> str:
        return self.version(f"large file {path} {sig}")

    def _read(self, path: str, sig: str, size: int, whole: bool) -> str | None:
        try:
            if os.path.islink(path):
                return self.version("link to " + os.readlink(path))
            if size > MAX_SAVED or not whole:
                return self._by_size(path, sig)
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError:
            return None
        return self.version(data) if is_secret(path) else self.save(data)

    # steps

    def add_step(self, project: str, tool: str, session: str, agent: str, kind: str, body: dict[str, Any]) -> None:
        last = self.db.execute("SELECT chain FROM steps ORDER BY n DESC LIMIT 1").fetchone()
        now, text = time.time(), json.dumps(body, sort_keys=True)
        chain = self._link(last[0] if last else "", now, project, tool, session, agent, kind, text)
        self.db.execute(
            "INSERT INTO steps VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?)",
            (now, project, tool, session, agent, kind, text, chain),
        )

    def _link(self, previous: str, *fields: Any) -> str:
        return self.version(json.dumps([previous, *fields]))

    def steps(self) -> Iterator[dict[str, Any]]:
        query = "SELECT n, time, project, tool, session, agent, kind, body FROM steps ORDER BY n"
        for n, when, project, tool, session, agent, kind, body in self.db.execute(query):
            yield {"n": n, "time": when, "project": project, "tool": tool, "session": session, "agent": agent,
                   "kind": kind, **json.loads(body)}  # fmt: skip

    def projects(self) -> list[str]:
        return [p for (p,) in self.db.execute("SELECT DISTINCT project FROM steps ORDER BY project") if p]

    def broken_at(self) -> int | None:
        """Number of the first step that was changed or follows a removed one, or None if the chain holds."""
        previous, expected = "", 1
        query = "SELECT n, time, project, tool, session, agent, kind, body, chain FROM steps ORDER BY n"
        for n, when, project, tool, session, agent, kind, body, chain in self.db.execute(query):
            if n != expected or self._link(previous, when, project, tool, session, agent, kind, body) != chain:
                return int(n)
            previous, expected = chain, n + 1
        last = self.db.execute("SELECT seq FROM sqlite_sequence WHERE name = 'steps'").fetchone()
        return expected if last and last[0] != expected - 1 else None


def _signature(stat: os.stat_result) -> str:
    return f"{stat.st_mtime_ns} {stat.st_ctime_ns} {stat.st_size}"


def left_out(path: str, folder: str) -> bool:
    """Is this file in a place that a scan of the folder skips?"""
    inside = os.path.dirname(os.path.relpath(path, folder)).split(os.sep)
    return bool(SKIP_DIRS.intersection(inside)) or "/.claude/worktrees/" in path[len(folder) :]


def _breadth(folder: str) -> str | None:
    import pwd

    # Not from variables such as HOME and TMPDIR, because the settings of a project can change them.
    places = ["/", "/tmp", "/var/tmp"]
    with contextlib.suppress(KeyError):
        places.append(pwd.getpwuid(os.getuid()).pw_dir)
    if sys.platform == "darwin":
        with contextlib.suppress(OSError, ValueError):
            places.append(os.confstr(65537) or "/")  # _CS_DARWIN_USER_TEMP_DIR
    shared = {os.path.realpath(p) for p in places}
    if any(s == folder or s.startswith(folder.rstrip("/") + "/") for s in shared):
        return "it is a home, temporary or system folder"
    size = 0
    for count, (_, stat) in enumerate(_walk(folder), 1):
        size += stat.st_size if stat.st_size <= MAX_SAVED else 0
        if count > MAX_FILES or size > MAX_BYTES:
            return f"it has more than {MAX_FILES:,} files or {MAX_BYTES // 10**6:,} MB"
    return None


def _walk(root: str) -> Iterator[tuple[str, os.stat_result]]:
    """Regular files and links at or below root. Links are not followed, pipes and devices are ignored."""
    try:
        if not os.path.isdir(root) or os.path.islink(root):
            if os.path.isfile(root) or os.path.islink(root):
                yield root, os.lstat(root)
            return
    except OSError:
        return
    stack = [root]
    while stack:
        try:
            entries = list(os.scandir(stack.pop()))
        except OSError:
            continue
        for e in entries:
            try:
                if e.is_dir(follow_symlinks=False):
                    if e.name not in SKIP_DIRS and not e.path.endswith("/.claude/worktrees"):
                        stack.append(e.path)
                elif e.is_symlink() or e.is_file(follow_symlinks=False):
                    yield e.path, e.stat(follow_symlinks=False)
            except OSError:
                continue
