"""Run lftp commands without blocking the terminal interface."""

import os
import re
import signal
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit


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
        self, executable: str, site: str, directory: str, command: str, password: str | None
    ):
        environment = os.environ.copy()
        environment.pop("LFTP_PASSWORD", None)
        password_option = ""
        if password is not None:
            environment["LFTP_PASSWORD"] = password
            password_option = "--env-password "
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
        self.output = tempfile.TemporaryFile()
        self.errors = tempfile.TemporaryFile()
        try:
            self.process = subprocess.Popen(
                [executable, "-c", script],
                stdin=subprocess.DEVNULL,
                stdout=self.output,
                stderr=self.errors,
                env=environment,
                start_new_session=True,
            )
        except BaseException:
            self.output.close()
            self.errors.close()
            raise

    def result(self) -> tuple[str, str] | None:
        code = self.process.poll()
        if code is None:
            return None
        try:
            if code == 0:
                self.output.seek(0)
                return os.fsdecode(self.output.read()), ""
            self.errors.seek(0, os.SEEK_END)
            self.errors.seek(max(0, self.errors.tell() - 4096))
            error = os.fsdecode(self.errors.read()).strip()
            return "", error or f"lftp exited with status {code}."
        finally:
            self.output.close()
            self.errors.close()

    def close(self) -> None:
        try:
            if self.process.poll() is None:
                try:
                    os.killpg(self.process.pid, signal.SIGTERM)
                    self.process.wait(timeout=0.5)
                except ProcessLookupError:
                    self.process.wait()
                except subprocess.TimeoutExpired:
                    os.killpg(self.process.pid, signal.SIGKILL)
                    self.process.wait()
        finally:
            self.output.close()
            self.errors.close()


@dataclass(frozen=True)
class LftpClient:
    executable: str
    password_site: str | None = None

    def run(self, site: str, directory: str, command: str) -> LftpProcess:
        password = os.environ.get("LFTP_PASSWORD") if site == self.password_site else None
        return LftpProcess(self.executable, site, directory, command, password)


@dataclass
class Transfer:
    upload: bool
    site: str
    directory: str
    local: Path
    remote_location: str
    state: str = "Pending"
    error: str = ""

    @property
    def command(self) -> str:
        local = quote(str(self.local))
        remote = remote_argument(self.local.name)
        if self.upload:
            return f"command put {local} -o {remote}"
        return f"command get {remote} -o {local}"


class TransferQueue:
    def __init__(self, client: LftpClient):
        self.client = client
        self.items: list[Transfer] = []
        self.running = False
        self.active: Transfer | None = None
        self.process: LftpProcess | None = None
        self.checking_upload = False

    def add(self, item: Transfer) -> int:
        # Validate both paths before adding the job.
        item.command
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
        if self.process is not None:
            result = self.process.result()
            if result is None:
                return None
            self.process = None
            output, error = result
            if self.checking_upload and not error:
                return self.start_upload(output)
            return self.finish(error)

        if not self.running:
            return None
        item = next((item for item in self.items if item.state == "Pending"), None)
        if item is None:
            self.running = False
            return None
        self.active = item
        self.checking_upload = item.upload
        item.state = "Checking" if item.upload else "Active"
        try:
            command = LIST_DIRECTORY if item.upload else item.command
            self.process = self.client.run(item.site, item.directory, command)
        except (OSError, ValueError) as error:
            return self.finish(str(error))
        return None

    def start_upload(self, listing: str) -> Transfer | None:
        item = self.active
        assert item is not None
        try:
            _, entries = parse_listing(listing)
            if any(entry.name == item.local.name for entry in entries):
                raise ValueError("A remote entry with that name already exists.")
            self.checking_upload = False
            self.process = self.client.run(item.site, item.directory, item.command)
            item.state = "Active"
        except (OSError, ValueError) as error:
            return self.finish(str(error))
        return None

    def finish(self, error: str) -> Transfer:
        item = self.active
        assert item is not None
        item.state = "Failed" if error else "Done"
        item.error = error
        self.active = None
        return item

    def close(self) -> None:
        if self.process is not None:
            self.process.close()
