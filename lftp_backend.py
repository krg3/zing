"""Run lftp commands without blocking the terminal interface."""

import hashlib
import os
import re
import signal
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
from io import BufferedReader
from pathlib import Path
from threading import Event, Thread
from time import monotonic
from urllib.parse import quote as url_quote, unquote, urlsplit
from urllib.request import url2pathname

from transfer_log import TransferLog, TransferRecord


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
PROGRESS_REPORT = (
    "command repeat --weak 0.5s "
    "'command echo ZING_PROGRESS; command jobs -v; command echo ZING_PROGRESS_END' & "
)


def parse_progress(report: bytes) -> tuple[int, int | None] | None:
    """Read the foreground transfer's aggregate status from an lftp jobs report."""
    in_transfer = False
    for line in report.splitlines():
        if line.startswith(b"["):
            in_transfer = bool(re.match(rb"\[\d+\] (?:get|pget|put) ", line))
        elif line.lstrip().startswith(rb"\chunk"):
            in_transfer = False
        elif in_transfer:
            match = re.match(rb"\s+[`'].*'(?: at |, got )(\d+)(?: of \d+)?(?: \((\d+)%\))?", line)
            if match:
                count, percent = match.groups()
                return int(count), min(100, int(percent)) if percent else None
    return None


class LftpProcess:
    def __init__(
        self, executable: str, site: str, directory: str, command: str,
        password: str | None, *, stream: bool = False, monitor: bool = False,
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
        if monitor:
            # Keep filenames in the user's encoding and make the status field labels predictable.
            locale = environment.pop("LC_ALL", None)
            if locale:
                environment["LC_CTYPE"] = locale
            environment["LC_MESSAGES"] = "C"
            environment["LC_NUMERIC"] = "C"
            command = PROGRESS_REPORT + command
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
        self.output = None
        self.progress_directory = tempfile.TemporaryDirectory() if monitor else None
        self.progress_fragment = b""
        self.errors = tempfile.TemporaryFile()
        try:
            with ExitStack() as files:
                if self.progress_directory is not None:
                    path = Path(self.progress_directory.name) / "progress"
                    # Independent open handles keep polling from moving lftp's write offset.
                    stdout = files.enter_context(path.open("wb"))
                    self.output = path.open("rb")
                elif stream:
                    stdout = subprocess.PIPE
                else:
                    self.output = stdout = tempfile.TemporaryFile()
                self.process = subprocess.Popen(
                    [executable, "-c", script],
                    stdin=subprocess.DEVNULL,
                    stdout=stdout,
                    stderr=self.errors,
                    env=environment,
                    start_new_session=os.name != "nt",
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                )
        except BaseException:
            if self.output is not None:
                self.output.close()
            if self.progress_directory is not None:
                self.progress_directory.cleanup()
            self.errors.close()
            raise

    def progress(self) -> tuple[int, int | None] | None:
        if self.progress_directory is None or self.output is None:
            return None
        data = self.output.read()
        if not data:
            return None
        reports = (self.progress_fragment + data).replace(b"\r\n", b"\n").split(
            b"\nZING_PROGRESS_END\n"
        )
        self.progress_fragment = reports.pop()
        for report in reversed(reports):
            sample = parse_progress(report)
            if sample is not None:
                return sample
        return None

    def result(self) -> tuple[str, str] | None:
        code = self.process.poll()
        if code is None:
            return None
        try:
            if code == 0:
                if self.output is None or self.progress_directory is not None:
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
        if self.progress_directory is not None:
            self.progress_directory.cleanup()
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

    def run(
        self, site: str, directory: str, command: str, *, stream: bool = False, monitor: bool = False
    ) -> LftpProcess:
        password = os.environ.get("LFTP_PASSWORD") if site == self.password_site else None
        return LftpProcess(
            self.executable, site, directory, command, password, stream=stream, monitor=monitor
        )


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
    bytes_transferred: int | None = None
    percent: int | None = None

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
        self.bytes_received = 0
        self.outcome = ("Verified", "")
        self.worker = Thread(target=self.compare, daemon=True)
        try:
            self.worker.start()
        except RuntimeError:
            self.process.close()
            raise

    def digest(self, stream: BufferedReader, *, remote: bool = False) -> str:
        digest = hashlib.sha256()
        while not self.cancelled.is_set():
            chunk = stream.read1(1024 * 1024)
            if not chunk:
                break
            self.last_read = monotonic()
            if remote:
                self.bytes_received += len(chunk)
            digest.update(chunk)
        return digest.hexdigest()

    def compare(self) -> None:
        try:
            remote = self.process.process.stdout
            assert remote is not None
            remote_hash = self.digest(remote, remote=True)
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
    def __init__(self, client: LftpClient, log_path: Path | None = None):
        self.client = client
        self.log = TransferLog(log_path)
        self.items: list[Transfer] = []
        self.running = False
        self.active: Transfer | None = None
        self.process: LftpProcess | None = None
        self.verifier: FileVerifier | None = None
        self.copy_start: tuple[datetime, float] | None = None
        self.upload_size: int | None = None
        self.active_record: TransferRecord | None = None
        self.network_rate = 0.0
        self.rate_sample_time = monotonic()
        self.rate_sample_bytes = 0

    def reset_rate(self) -> None:
        self.network_rate = 0.0
        self.rate_sample_time = monotonic()
        self.rate_sample_bytes = 0

    def update_rate(self, item: Transfer, count: int) -> None:
        if urlsplit(item.site).scheme == "file":
            return
        now = monotonic()
        elapsed = now - self.rate_sample_time
        if elapsed >= 1:
            self.network_rate = max(0, count - self.rate_sample_bytes) / elapsed
            self.rate_sample_time = now
            self.rate_sample_bytes = count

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
            item = self.active
            assert item is not None
            self.update_rate(item, self.verifier.bytes_received)
            verification = self.verifier.result()
            if verification is None:
                return None
            self.verifier = None
            return self.finish(*verification)

        if self.process is not None:
            item = self.active
            assert item is not None
            if item.state == "Active":
                sample = self.process.progress()
                if sample is not None:
                    item.bytes_transferred, item.percent = sample
                self.update_rate(item, item.bytes_transferred or 0)
            result = self.process.result()
            if result is None:
                return None
            self.process = None
            output, error = result
            if error:
                return self.finish("Failed", error)
            if item.state == "Checking":
                return self.start_upload(output)
            item.percent = 100
            self.record_copy(item)
            if item.verify_sha256:
                try:
                    self.verifier = FileVerifier(self.client, item)
                except (OSError, RuntimeError, ValueError) as error:
                    return self.finish("Unverified", f"Could not start SHA-256 verification: {error}")
                item.state = "Verifying"
                self.reset_rate()
                return None
            return self.finish("Done")

        if not self.running:
            return None
        item = next((item for item in self.items if item.state == "Pending"), None)
        if item is None:
            self.running = False
            return None
        self.active = item
        self.reset_rate()
        try:
            if item.upload:
                item.state = "Checking"
                self.process = self.client.run(item.site, item.directory, LIST_DIRECTORY)
            else:
                self.start_copy(item)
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
            self.start_copy(item)
        except (OSError, ValueError) as error:
            return self.finish("Failed", str(error))
        return None

    @staticmethod
    def file_size(path: Path) -> int | None:
        try:
            return path.stat().st_size
        except OSError:
            return None

    def start_copy(self, item: Transfer) -> None:
        self.upload_size = self.file_size(item.local) if item.upload else None
        command = item.command
        self.copy_start = datetime.now(timezone.utc), monotonic()
        self.process = self.client.run(item.site, item.directory, command, monitor=True)
        item.state = "Active"
        self.reset_rate()

    def record_copy(self, item: Transfer) -> None:
        assert self.copy_start is not None
        started, start_tick = self.copy_start
        ended = datetime.now(timezone.utc)
        duration = monotonic() - start_tick
        size = self.upload_size if item.upload else self.file_size(item.local)
        self.active_record = TransferRecord(
            item.local.name, item.upload, started, ended, duration, size,
            "Unverified" if item.verify_sha256 else "Skipped",
        )
        self.log.append(self.active_record)

    def finish(self, state: str, error: str = "") -> Transfer:
        item = self.active
        assert item is not None
        item.state = state
        item.error = error
        if self.active_record is not None and item.verify_sha256:
            self.log.set_verification(self.active_record, state)
        self.active_record = None
        self.copy_start = None
        self.active = None
        self.reset_rate()
        return item

    def close(self) -> None:
        try:
            if self.verifier is not None:
                self.verifier.close()
            if self.process is not None:
                self.process.close()
        finally:
            self.log.close()
