"""Run lftp commands without blocking the terminal interface."""

import hashlib
import os
import re
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from io import BufferedReader
from pathlib import Path
from threading import Event, Thread
from time import monotonic
from urllib.parse import quote as url_quote, unquote, urlsplit
from urllib.request import url2pathname


DEFAULT_SEGMENTS = 2
MAX_SEGMENTS = 2_147_483_647  # lftp parses -n as a signed int.


def validate_site(value: str) -> str:
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("The server URL contains a control character.")
    parts = urlsplit(value)
    if parts.scheme == "file" and not parts.netloc and parts.path.startswith("/"):
        return value
    if parts.scheme not in {"ftp", "ftps", "sftp"} or not parts.hostname:
        raise ValueError("Enter an ftp://, ftps://, sftp://, or file:/// URL.")
    if parts.password is not None:
        raise ValueError("Use LFTP_PASSWORD or .netrc for your password.")
    _ = parts.port  # urlsplit validates the port on access.
    return value


def quote(value: str) -> str:
    if any(char in value for char in ("\n", "\r", "\0")):
        raise ValueError("This path contains a line break or NUL.")
    return "'" + value.replace("'", "'\\''") + "'"


def remote_argument(path: str) -> str:
    return quote("./" + path)


def parse_segments(value: str) -> int:
    text = value.strip()
    if not re.fullmatch(r"[0-9]+", text):
        raise ValueError("Enter a positive whole number of download segments.")
    digits = text.lstrip("0")
    if not digits or len(digits) > len(str(MAX_SEGMENTS)) or int(digits) > MAX_SEGMENTS:
        raise ValueError(f"Download segments must be between 1 and {MAX_SEGMENTS}.")
    return int(digits)


def backend_environment() -> dict[str, str]:
    environment = os.environ.copy()
    environment.pop("LFTP_PASSWORD", None)
    if os.name == "nt":
        environment["LC_ALL"] = "C.UTF-8"
    elif sys.platform.startswith("linux") and getattr(sys, "frozen", False):
        original = environment.get("LD_LIBRARY_PATH_ORIG")
        if original is None:
            environment.pop("LD_LIBRARY_PATH", None)
        else:
            environment["LD_LIBRARY_PATH"] = original
    return environment


def lftp_path(path: str) -> str:
    if os.name != "nt":
        return path
    try:
        converted = subprocess.run(
            ["cygpath.exe", "-u", "--", path],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
            env=backend_environment(),
            check=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise OSError(f"Could not convert the Windows path using MSYS2 cygpath: {path}") from error
    return converted.stdout.decode("utf-8").rstrip("\r\n")


@dataclass(frozen=True)
class RemoteEntry:
    name: str
    kind: str


def parse_listing(output: str) -> tuple[str, list[RemoteEntry]]:
    location, separator, listing = output.partition("\n")
    if not location or not separator:
        raise ValueError("lftp did not return a remote directory.")
    lines = listing.removesuffix("\n").split("\n") if listing else []
    count, extra = divmod(len(lines), 2)
    if extra:
        raise ValueError("The server returned an incomplete directory listing.")
    entries = []
    for name, classified in zip(lines[:count], lines[count:]):
        if not name or "/" in name or "\r" in name or "\0" in name:
            raise ValueError("The server returned an unsupported filename.")
        forms = {name: "-", name + "/": "d", name + "@": "l"}
        kind = forms.get(classified)
        if kind is None:
            match = re.fullmatch(r"([bcdlps?-])[rwxstST?-]{9} (.+)", classified)
            if not match or match[2] not in forms:
                raise ValueError("The server returned a listing Zing could not read.")
            kind = match[1]
        if name not in {".", ".."}:
            entries.append(RemoteEntry(name, kind))
    return unquote(location), entries


# FTP servers can omit Unix permissions. Compare the classified view against
# the plain names to distinguish symlinks from filenames ending in @.
LIST_DIRECTORY = "command pwd; command cls -1aB; command cls -1aBF --perms"


class LftpProcess:
    def __init__(
        self, executable: str, site: str, directory: str, command: str,
        password: str | None, *, stream: bool = False,
    ):
        environment = backend_environment()
        password_option = ""
        if password is not None:
            environment["LFTP_PASSWORD"] = password
            password_option = "--env-password "
        if os.name == "nt" and site.startswith("file:///"):
            path = urlsplit(site).path
            if re.match(r"/[A-Za-z]:/", path):
                site = "file://" + url_quote(lftp_path(url2pathname(path)))
        script = "; ".join((
            "set cmd:fail-exit yes",
            "set cmd:cls-default ''",
            "set color:use-color no",
            "set net:timeout 15s",
            "set net:max-retries 1",
            "set xfer:clobber no",
            "set xfer:auto-rename no",
            "command open " + password_option + quote(site),
            "command cd " + remote_argument(directory),
            command,
        ))
        self.output = None if stream else tempfile.TemporaryFile()
        self.errors = tempfile.TemporaryFile()
        try:
            self.process = subprocess.Popen(
                [executable, "-c", script],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE if stream else self.output,
                stderr=self.errors,
                env=environment,
                start_new_session=os.name != "nt",
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
            )
        except BaseException:
            if self.output is not None:
                self.output.close()
            self.errors.close()
            raise

    def result(self) -> tuple[str, str] | None:
        code = self.process.poll()
        if code is None:
            return None
        try:
            if code == 0:
                if self.output is None:
                    return "", ""
                self.output.seek(0)
                return os.fsdecode(self.output.read()), ""
            self.errors.seek(0, os.SEEK_END)
            self.errors.seek(max(0, self.errors.tell() - 4096))
            error = os.fsdecode(self.errors.read()).strip()
            return "", error or f"lftp exited with status {code}."
        finally:
            self.close_output()

    def close_output(self) -> None:
        if self.output is not None:
            self.output.close()
        if self.process.stdout is not None:
            self.process.stdout.close()
        self.errors.close()

    def close(self) -> None:
        try:
            if self.process.poll() is None:
                if os.name == "nt":
                    self.stop_windows_process()
                    return
                try:
                    os.killpg(self.process.pid, signal.SIGTERM)
                    self.process.wait(timeout=0.5)
                except ProcessLookupError:
                    self.process.wait()
                except subprocess.TimeoutExpired:
                    os.killpg(self.process.pid, signal.SIGKILL)
                    self.process.wait()
        finally:
            self.close_output()

    def stop_windows_process(self) -> None:
        try:
            subprocess.run(
                ["taskkill.exe", "/pid", str(self.process.pid), "/t", "/f"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
                timeout=2,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait()


@dataclass(frozen=True)
class LftpClient:
    executable: str
    password_site: str | None = None

    def run(self, site: str, directory: str, command: str, *, stream: bool = False) -> LftpProcess:
        password = os.environ.get("LFTP_PASSWORD") if site == self.password_site else None
        return LftpProcess(self.executable, site, directory, command, password, stream=stream)


@dataclass
class Transfer:
    upload: bool
    site: str
    directory: str
    local: Path
    remote_location: str
    state: str = "Pending"
    error: str = ""
    verify_sha256: bool = False
    segments: int = DEFAULT_SEGMENTS

    @property
    def command(self) -> str:
        local = quote(lftp_path(str(self.local)))
        remote = remote_argument(self.local.name)
        if self.upload:
            return f"command put {local} -o {remote}"
        if self.segments > 1:
            return f"command pget -n {self.segments} {remote} -o {local}"
        return f"command get {remote} -o {local}"


class FileVerifier:
    """Read back the remote file in binary mode and hash both copies off the UI thread."""

    def __init__(self, client: LftpClient, item: Transfer):
        self.local = item.local
        command = f"command cat -b {remote_argument(item.local.name)}"
        self.process = client.run(item.site, item.directory, command, stream=True)
        self.cancelled = Event()
        self.last_read = monotonic()
        self.outcome = ("Verified", "")
        self.worker = Thread(target=self.compare, daemon=True)
        try:
            self.worker.start()
        except RuntimeError:
            self.process.close()
            raise

    def digest(self, stream: BufferedReader) -> str:
        digest = hashlib.sha256()
        while not self.cancelled.is_set():
            chunk = stream.read1(1024 * 1024)
            if not chunk:
                break
            self.last_read = monotonic()
            digest.update(chunk)
        return digest.hexdigest()

    def compare(self) -> None:
        try:
            remote = self.process.process.stdout
            assert remote is not None
            remote_hash = self.digest(remote)
            if self.process.process.wait() != 0 or self.cancelled.is_set():
                return
            with self.local.open("rb") as local:
                local_hash = self.digest(local)
            if local_hash != remote_hash:
                self.outcome = "Mismatch", "Local and server SHA-256 sums differ."
        except (OSError, ValueError) as error:
            self.outcome = "Unverified", f"Could not read a file for SHA-256: {error}"

    def result(self) -> tuple[str, str] | None:
        if self.worker.is_alive():
            if monotonic() - self.last_read < 30:
                return None
            # Some lftp versions can stall after an error in cat.
            self.close()
            return "Unverified", "SHA-256 verification timed out while reading the file."
        if self.outcome[0] == "Unverified":
            self.close()
            return self.outcome
        result = self.process.result()
        assert result is not None
        _, error = result
        if error:
            return "Unverified", f"Could not read the server file for SHA-256: {error}"
        return self.outcome

    def close(self) -> None:
        self.cancelled.set()
        self.process.close()


class TransferQueue:
    def __init__(self, client: LftpClient):
        self.client = client
        self.items: list[Transfer] = []
        self.running = False
        self.active: Transfer | None = None
        self.process: LftpProcess | None = None
        self.verifier: FileVerifier | None = None

    def add(self, item: Transfer) -> int:
        quote(str(item.local))
        remote_argument(item.local.name)
        self.items.append(item)
        return len(self.items) - 1

    def move(self, index: int, direction: int, to_front: bool = False) -> int:
        if self.items[index].state != "Pending":
            raise ValueError("Only pending transfers can be reordered.")
        pending = [i for i, item in enumerate(self.items) if item.state == "Pending"]
        position = pending.index(index)
        target = 0 if to_front else position + direction
        if not 0 <= target < len(pending):
            return index
        step = 1 if target > position else -1
        while position != target:
            other = pending[position + step]
            self.items[index], self.items[other] = self.items[other], self.items[index]
            index = other
            position += step
        return index

    def remove(self, index: int) -> None:
        if self.items[index] is self.active:
            raise ValueError("The active transfer must finish before you can remove it.")
        del self.items[index]

    def tick(self) -> Transfer | None:
        if self.verifier is not None:
            verification = self.verifier.result()
            if verification is None:
                return None
            self.verifier = None
            return self.finish(*verification)

        if self.process is not None:
            result = self.process.result()
            if result is None:
                return None
            self.process = None
            output, error = result
            item = self.active
            assert item is not None
            if error:
                return self.finish("Failed", error)
            if item.state == "Checking":
                return self.start_upload(output)
            if item.verify_sha256:
                try:
                    self.verifier = FileVerifier(self.client, item)
                except (OSError, RuntimeError, ValueError) as error:
                    return self.finish("Unverified", f"Could not start SHA-256 verification: {error}")
                item.state = "Verifying"
                return None
            return self.finish("Done")

        if not self.running:
            return None
        item = next((item for item in self.items if item.state == "Pending"), None)
        if item is None:
            self.running = False
            return None
        self.active = item
        item.state = "Checking" if item.upload else "Active"
        try:
            command = LIST_DIRECTORY if item.upload else item.command
            self.process = self.client.run(item.site, item.directory, command)
        except (OSError, ValueError) as error:
            return self.finish("Failed", str(error))
        return None

    def start_upload(self, listing: str) -> Transfer | None:
        item = self.active
        assert item is not None
        try:
            _, entries = parse_listing(listing)
            if any(entry.name == item.local.name for entry in entries):
                raise ValueError("A remote entry with that name already exists.")
            self.process = self.client.run(item.site, item.directory, item.command)
            item.state = "Active"
        except (OSError, ValueError) as error:
            return self.finish("Failed", str(error))
        return None

    def finish(self, state: str, error: str = "") -> Transfer:
        item = self.active
        assert item is not None
        item.state = state
        item.error = error
        self.active = None
        return item

    def close(self) -> None:
        if self.verifier is not None:
            self.verifier.close()
        if self.process is not None:
            self.process.close()
