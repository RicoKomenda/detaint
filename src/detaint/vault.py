"""Encrypts saved copies in a way that the recorder can write them but not read them.

`create` makes a key pair. The recorder only needs the public half. The private half is locked with a passphrase that
only the person knows, so an agent that gets hold of this folder can't read old versions from it.

The system's OpenSSL does the encryption: CMS with a new AES-256 key for every pack, wrapped with RSA-OAEP. CMS alone
doesn't notice changed data, so callers must compare what they get with the version in the log.
"""

from __future__ import annotations

import hashlib
import json
import os
import zlib

TOOLS = ("/usr/bin/openssl", "/bin/openssl", "/usr/local/bin/openssl", "/opt/homebrew/bin/openssl")
ROUNDS = 1_000_000  # makes guessing the passphrase slow
KEEP_DAYS = 90


class VaultError(OSError):
    """Something could not be encrypted or decrypted."""


class WrongPassphrase(Exception):
    pass


class Vault:
    def __init__(self, home: str) -> None:
        self.folder = os.path.join(home, "vault")
        self.public = os.path.join(self.folder, "public.pem")
        self.private = os.path.join(self.folder, "private.pem")
        self.secret: bytes | None = None

    def exists(self) -> bool:
        return os.path.exists(self.public)

    def usable(self) -> bool:
        try:
            return {"salt", "rounds", "keep_days"} <= set(self.settings()) and os.path.exists(self.private)
        except (OSError, ValueError):
            return False

    def settings(self) -> dict[str, int | str]:
        with open(os.path.join(self.folder, "settings.json"), encoding="utf-8") as fh:
            return dict(json.load(fh))

    def keep(self, days: int) -> None:
        self._write_settings(self.folder, {**self.settings(), "keep_days": days})

    def create(self, passphrase: str, keep_days: int = KEEP_DAYS) -> None:
        if os.path.exists(self.folder):
            raise VaultError("there is already a key")
        folder = f"{self.folder}.{os.getpid()}"
        os.mkdir(folder, 0o700)
        try:
            secret = self._make(folder, passphrase, keep_days)
            os.rename(folder, self.folder)
        except BaseException:
            for name in os.listdir(folder):
                os.unlink(os.path.join(folder, name))
            os.rmdir(folder)
            raise
        self.secret = secret

    def _make(self, folder: str, passphrase: str, keep_days: int) -> bytes:
        settings: dict[str, int | str] = {"salt": os.urandom(16).hex(), "rounds": ROUNDS, "keep_days": keep_days}
        self._write_settings(folder, settings)
        secret = _stretch(passphrase, settings)
        private, public = os.path.join(folder, "private.pem"), os.path.join(folder, "public.pem")
        os.close(os.open(private, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        _openssl("genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:3072", "-aes-256-cbc", "-pass", "stdin",
                 "-out", private, data=secret)  # fmt: skip
        _openssl("req", "-x509", "-new", "-key", private, "-passin", "stdin", "-sha256", "-days", "36500", "-subj",
                 "/CN=detaint", "-out", public, data=secret)  # fmt: skip
        return secret

    @staticmethod
    def _write_settings(folder: str, settings: dict[str, int | str]) -> None:
        path = os.path.join(folder, "settings.json")
        with open(os.open(path + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
            json.dump(settings, fh)
        os.replace(path + ".new", path)

    def unlock(self, passphrase: str) -> bool:
        """Allow reading. The result is False if the public key doesn't belong to the private one any more."""
        secret = _stretch(passphrase, self.settings())
        try:
            own = _openssl("pkey", "-in", self.private, "-passin", "stdin", "-pubout", data=secret)
        except VaultError:
            raise WrongPassphrase from None
        self.secret = secret
        return own.split() == _openssl("x509", "-in", self.public, "-pubkey", "-noout").split()

    def seal(self, contents: list[bytes], path: str) -> None:
        """Encrypt several contents into one new file."""
        packed = [zlib.compress(c, 1) for c in contents]
        data = json.dumps([len(p) for p in packed]).encode() + b"\n" + b"".join(packed)
        sealed = _openssl("cms", "-encrypt", "-binary", "-aes-256-cbc", "-outform", "DER", "-recip", self.public,
                          "-keyopt", "rsa_padding_mode:oaep", data=data)  # fmt: skip
        tmp = f"{path}.{os.getpid()}"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as fh:
            fh.write(sealed)
        os.replace(tmp, path)

    def open(self, path: str) -> list[bytes]:
        """The contents of a sealed file, still compressed. Use `expand` for the ones you need."""
        if self.secret is None:
            raise VaultError("the saved copies are locked")
        data = _openssl("cms", "-decrypt", "-binary", "-inform", "DER", "-in", path, "-inkey", self.private,
                        "-passin", "stdin", data=self.secret)  # fmt: skip
        head, _, body = data.partition(b"\n")
        found, at = [], 0
        try:
            for size in json.loads(head):
                found.append(body[at : at + size])
                at += size
        except (ValueError, TypeError):
            raise VaultError("this copy is damaged") from None
        return found


def expand(packed: bytes) -> bytes:
    try:
        return zlib.decompress(packed)
    except zlib.error:
        raise VaultError("this copy is damaged") from None


def _stretch(passphrase: str, settings: dict[str, int | str]) -> bytes:
    salt, rounds = bytes.fromhex(str(settings["salt"])), int(settings["rounds"])
    return hashlib.pbkdf2_hmac("sha256", passphrase.encode(), salt, rounds).hex().encode() + b"\n"


def _openssl(*args: str, data: bytes = b"") -> bytes:
    import subprocess  # slow to import, and most hook events don't need it

    tool = next((t for t in TOOLS if os.path.exists(t)), None)
    if tool is None:
        raise VaultError("OpenSSL was not found in the usual places")
    # an empty environment, so that no variable set by a project can change what OpenSSL does
    done = subprocess.run([tool, *args], input=data, capture_output=True, env={}, cwd="/")
    if done.returncode:
        raise VaultError(f"OpenSSL could not {args[0]}: " + done.stderr.decode(errors="replace").strip()[-200:])
    return done.stdout
