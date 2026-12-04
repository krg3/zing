#!/usr/bin/env python3
"""Zing's keyboard-driven file browser and transfer queue."""

import argparse
import curses
import os
import posixpath
import shutil
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath

from lftp_backend import (
    LIST_DIRECTORY,
    LftpClient,
    LftpProcess,
    RemoteEntry,
    Transfer,
    TransferQueue,
    parse_listing,
    validate_site,
)


@dataclass
class Pane:
    entries: list[RemoteEntry] = field(default_factory=list)
    cursor: int = 0
    offset: int = 0

    @property
    def selected(self) -> RemoteEntry | None:
        return self.entries[self.cursor] if self.entries else None

    def replace(self, entries: list[RemoteEntry], preferred: str | None = None) -> None:
        ordered = sorted(entries, key=lambda item: (item.kind != "d", item.name.casefold()))
        self.entries = [RemoteEntry("..", "d"), *ordered]
        self.cursor = next(
            (index for index, entry in enumerate(self.entries) if entry.name == preferred), 0
        )
        self.offset = 0


def viewport(cursor: int, offset: int, height: int, count: int) -> int:
    offset = min(offset, cursor, max(0, count - height))
    return max(offset, cursor - height + 1)


def clipped(value: str, width: int) -> str:
    result = []
    for char in value:
        if not char.isprintable():
            char = ascii(char)[1:-1]
        char_width = len(char)
        if len(char) == 1:
            if unicodedata.combining(char):
                char_width = 0
            elif unicodedata.east_asian_width(char) in {"W", "F"}:
                char_width = 2
        if char_width > width:
            break
        result.append(char)
        width -= char_width
    return "".join(result)


HELP = (
    "Tab / Shift+Tab    Focus local, server, or queue",
    "↑ ↓ / PgUp PgDn    Move selection",
    "Enter / Backspace  Open a folder / go to its parent",
    "F2 / c             Connect to a server URL",
    "F5 / a             Queue upload (local) or download (server)",
    "F6 / p             Move pending transfer to the front",
    "F7 / v             Toggle SHA-256 for new transfers",
    "+ / -              Move pending transfer earlier / later",
    "F8 / Del           Remove the selected queue item",
    "F9 / Space         Run or pause the queue",
    "Enter (queue)      Show paths and transfer status",
    "Ctrl+R             Refresh both file panes",
    "F10 / q            Quit",
)


class Zing:
    def __init__(
        self, screen, executable: str, local_path: Path, site: str | None, verify_sha256: bool = False
    ):
        self.screen = screen
        self.client = LftpClient(executable, site)
        self.local_path = local_path
        self.local = Pane()
        self.remote = Pane()
        self.queue = TransferQueue(self.client)
        self.verify_sha256 = verify_sha256
        self.queue_cursor = 0
        self.queue_offset = 0
        self.focus = 1
        self.status = "Press F2 to connect."
        self.site = None
        self.directory = "."
        self.remote_location = ""
        self.listing: LftpProcess | None = None
        self.listing_target = None
        self.dialog: str | None = None
        self.url_input = ""
        self.details: tuple[str, ...] = ()
        self.refresh_local(local_path)
        if site is not None:
            self.browse(site, ".")

    def refresh_local(self, path: Path, preferred: str | None = None) -> None:
        try:
            entries = []
            for child in path.iterdir():
                if child.is_dir():
                    kind = "d"
                elif child.is_file():
                    kind = "-"
                else:
                    kind = "?"
                entries.append(RemoteEntry(child.name, kind))
        except OSError as error:
            self.status = str(error)
            return
        self.local_path = path
        self.local.replace(entries, preferred)

    def browse(self, site: str, directory: str, preferred: str | None = None) -> None:
        if self.listing is not None:
            self.status = "The server listing is still loading."
            return
        try:
            self.listing = self.client.run(site, directory, LIST_DIRECTORY)
        except (OSError, ValueError) as error:
            self.status = str(error)
            return
        self.listing_target = site, directory, preferred
        self.status = "Loading server directory…"

    def poll(self) -> None:
        if self.listing is not None:
            result = self.listing.result()
            if result is not None:
                self.listing = None
                site, directory, preferred = self.listing_target
                output, error = result
                try:
                    if error:
                        raise ValueError(error)
                    location, entries = parse_listing(output)
                except ValueError as failure:
                    self.status = str(failure)
                else:
                    self.site, self.directory, self.remote_location = site, directory, location
                    self.remote.replace(entries, preferred)
                    self.status = f"{len(entries)} server entries."

        finished = self.queue.tick()
        if finished is None:
            return
        if finished.upload and finished.state != "Failed":
            if self.listing is None and (self.site, self.directory) == (
                finished.site, finished.directory
            ):
                self.refresh_remote()
        elif not finished.upload and finished.state != "Failed" and finished.local.parent == self.local_path:
            selected = self.local.selected
            self.refresh_local(self.local_path, selected.name if selected else None)
        self.status = f"{finished.state}: {finished.local.name}"
        if finished.error:
            self.status += f" · {finished.error}"

    def refresh_remote(self) -> None:
        if self.site is not None:
            selected = self.remote.selected
            self.browse(self.site, self.directory, selected.name if selected else None)

    def navigate(self, parent: bool = False) -> None:
        pane = self.local if self.focus == 0 else self.remote
        entry = RemoteEntry("..", "d") if parent else pane.selected
        if entry is None or entry.kind != "d":
            return
        if self.focus == 0:
            path = self.local_path
            if entry.name == "..":
                self.refresh_local(path.parent, path.name)
            else:
                self.refresh_local(path / entry.name)
        elif self.site is not None:
            path = posixpath.normpath(posixpath.join(self.directory, entry.name))
            preferred = posixpath.basename(self.directory) if entry.name == ".." else None
            self.browse(self.site, path, preferred)

    def enqueue(self) -> None:
        if self.focus == 2:
            self.status = "Select a file in the local or server pane."
            return
        if self.site is None or self.listing is not None:
            self.status = "Wait for a server directory to load before queuing files."
            return
        upload = self.focus == 0
        entry = (self.local if upload else self.remote).selected
        if entry is None or entry.kind not in {"-", "l"}:
            self.status = "Select a file to transfer."
            return
        if os.name == "nt" and not upload:
            name = entry.name
            if (
                PureWindowsPath(name).is_reserved()
                or name.endswith((" ", "."))
                or any(char in '<>:"\\|?*' or ord(char) < 32 for char in name)
            ):
                self.status = "Windows cannot store a file with that name."
                return
        item = Transfer(
            upload, self.site, self.directory, self.local_path / entry.name, self.remote_location,
            verify_sha256=self.verify_sha256,
        )
        self.queue_cursor = self.queue.add(item)
        self.status = f"Queued {'upload' if upload else 'download'}: {entry.name}"

    def queue_action(self, key) -> None:
        if self.focus != 2 or not self.queue.items:
            self.status = "Select a transfer in the queue pane."
            return
        if key in (curses.KEY_F8, curses.KEY_DC):
            self.queue.remove(self.queue_cursor)
            self.queue_cursor = max(0, min(self.queue_cursor, len(self.queue.items) - 1))
            self.status = "Removed the selected transfer."
        else:
            self.queue_cursor = self.queue.move(
                self.queue_cursor, -1 if key != "-" else 1, to_front=key in (curses.KEY_F6, "p")
            )

    def move_cursor(self, key) -> None:
        rows = self.screen.getmaxyx()[0]
        queue_height = self.queue_height(rows)
        page = max(1, queue_height - 2 if self.focus == 2 else rows - queue_height - 5)
        if self.focus == 2:
            cursor, count = self.queue_cursor, len(self.queue.items)
        else:
            pane = self.local if self.focus == 0 else self.remote
            cursor, count = pane.cursor, len(pane.entries)

        if key == curses.KEY_HOME:
            cursor = 0
        elif key == curses.KEY_END:
            cursor = count - 1
        else:
            cursor += {
                curses.KEY_UP: -1, curses.KEY_DOWN: 1,
                curses.KEY_PPAGE: -page, curses.KEY_NPAGE: page,
            }[key]
        cursor = max(0, min(cursor, count - 1))

        if self.focus == 2:
            self.queue_cursor = cursor
        else:
            pane.cursor = cursor

    def dialog_keys(self, key) -> bool:
        if self.dialog == "connect":
            if key == "\x1b":
                self.dialog = None
            elif key in ("\n", "\r", curses.KEY_ENTER):
                site = validate_site(self.url_input.strip())
                self.dialog = None
                self.browse(site, ".")
            elif key in ("\b", "\x7f", curses.KEY_BACKSPACE):
                self.url_input = self.url_input[:-1]
            elif key == "\x15":
                self.url_input = ""
            elif isinstance(key, str) and key.isprintable():
                self.url_input += key
        elif self.dialog == "quit":
            if key in ("y", "Y"):
                return False
            if key in ("n", "N", "\x1b"):
                self.dialog = None
        elif key != curses.KEY_RESIZE:
            self.dialog = None
        return True

    def handle(self, key) -> bool:
        if self.dialog:
            return self.dialog_keys(key)
        if key in (curses.KEY_F10, "q", "\x1b"):
            if self.queue.active or any(item.state == "Pending" for item in self.queue.items):
                self.dialog = "quit"
            else:
                return False
        elif key in (curses.KEY_F1, "?"):
            self.dialog = "help"
        elif key in (curses.KEY_F2, "c"):
            self.url_input = ""
            self.dialog = "connect"
        elif key in ("\t", curses.KEY_BTAB):
            self.focus = (self.focus + (-1 if key == curses.KEY_BTAB else 1)) % 3
        elif key in (
            curses.KEY_UP, curses.KEY_DOWN, curses.KEY_HOME, curses.KEY_END,
            curses.KEY_PPAGE, curses.KEY_NPAGE,
        ):
            self.move_cursor(key)
        elif key in ("\n", "\r", curses.KEY_ENTER):
            if self.focus != 2:
                self.navigate()
            elif self.queue.items:
                item = self.queue.items[self.queue_cursor]
                self.details = (
                    f"{'Upload' if item.upload else 'Download'} · {item.state}",
                    f"Local   {item.local}",
                    f"Server  {item.remote_location.rstrip('/')}/{item.local.name}",
                    f"SHA-256 verification {'enabled' if item.verify_sha256 else 'disabled'}",
                    item.error,
                )
                self.dialog = "details"
        elif key in ("\b", "\x7f", curses.KEY_BACKSPACE) and self.focus != 2:
            self.navigate(parent=True)
        elif key in (curses.KEY_F5, "a"):
            self.enqueue()
        elif key in (curses.KEY_F6, "p", "+", "-", curses.KEY_F8, curses.KEY_DC):
            self.queue_action(key)
        elif key in (curses.KEY_F7, "v"):
            self.verify_sha256 = not self.verify_sha256
            mode = "on" if self.verify_sha256 else "off"
            self.status = f"SHA-256 verification {mode} for new transfers."
        elif key in (curses.KEY_F9, " "):
            self.queue.running = not self.queue.running
            self.status = "Queue running." if self.queue.running else "Queue paused."
        elif key == "\x12":
            selected = self.local.selected
            self.refresh_local(self.local_path, selected.name if selected else None)
            self.refresh_remote()
        return True

    def write(self, row: int, col: int, value: str, width: int, style: int = 0) -> None:
        if width < 1:
            return
        try:
            self.screen.addstr(row, col, clipped(value, width), style)
        except curses.error:
            pass

    def header(self, row: int, col: int, width: int, title: str, focused: bool) -> None:
        style = self.accent if focused else curses.A_BOLD
        self.screen.hline(row, col, " ", width, style)
        self.write(row, col, title, width, style)

    def draw_pane(self, pane: Pane, col: int, width: int, height: int, title: str, focused: bool):
        self.header(1, col, width, title, focused)
        pane.offset = viewport(pane.cursor, pane.offset, height, len(pane.entries))
        for index, item in enumerate(pane.entries[pane.offset:pane.offset + height], pane.offset):
            label = item.name + {"d": "/", "l": "@"}.get(item.kind, "")
            style = self.accent if focused and index == pane.cursor else 0
            self.write(index - pane.offset + 2, col, "  " + label, width, style)

    @staticmethod
    def queue_height(rows: int) -> int:
        return max(4, min(rows // 3, rows - 9))

    def draw_queue(self, top: int, height: int, width: int) -> None:
        items = self.queue.items
        pending = sum(item.state == "Pending" for item in items)
        mode = "Running" if self.queue.running else "Paused"
        verify = "on" if self.verify_sha256 else "off"
        title = f" Queue · {mode} · {pending} pending · SHA-256 {verify}"
        self.header(top, 0, width, title, self.focus == 2)
        visible = height - 1
        self.queue_offset = viewport(self.queue_cursor, self.queue_offset, visible, len(items))
        if not items:
            self.write(top + 1, 0, "  Select a file and press F5 to add it.", width)
        for index, item in enumerate(items[self.queue_offset:self.queue_offset + visible], self.queue_offset):
            direction = "Upload" if item.upload else "Download"
            label = f"  {item.state:<10} {direction:<8} {item.local.name}"
            style = self.accent if self.focus == 2 and index == self.queue_cursor else 0
            self.write(top + index - self.queue_offset + 1, 0, label, width, style)

    def draw_dialog(self, rows: int, cols: int) -> None:
        if self.dialog == "connect":
            lines = ("Connect to server", "FTP, FTPS, SFTP, or file URL", self.url_input[-(cols - 8):],
                     self.status if self.status != "Press F2 to connect." else "",
                     "Enter Connect   Esc Cancel")
        elif self.dialog == "help":
            lines = ("Keyboard shortcuts", *HELP, "Press any key to close.")
        elif self.dialog == "details":
            lines = ("Transfer details", *self.details, "Press any key to close.")
        else:
            active = self.queue.active
            message = (
                "The active verification will stop." if active and active.state == "Verifying"
                else "An active transfer will stop and may leave a partial file."
            )
            lines = ("Quit Zing?", "Pending transfers will be discarded.",
                     message, "Y Quit   N Stay")
        width = min(76, cols - 2)
        left = (cols - width) // 2
        top = max(0, (rows - len(lines) - 2) // 2)
        self.header(top, left, width, f" {lines[0]}", True)
        for row, line in enumerate(lines[1:rows - top], top + 1):
            self.screen.hline(row, left, " ", width)
            self.write(row, left + 1, line, width - 2)

    def draw(self) -> None:
        screen = self.screen
        screen.erase()
        rows, cols = screen.getmaxyx()
        if rows < 13 or cols < 48:
            self.write(0, 0, "Resize to at least 48 × 13. Q quits.", cols - 1)
            if self.dialog == "quit":
                self.write(1, 0, "Discard the queue? Y Quit   N Stay", cols - 1)
            screen.refresh()
            return

        self.write(0, 0, " ZING", cols, curses.A_BOLD)
        queue_height = self.queue_height(rows)
        queue_top = rows - queue_height - 3
        split = cols // 2
        screen.vline(1, split, curses.ACS_VLINE, queue_top - 1)
        remote_title = self.remote_location or "F2 to connect"
        self.draw_pane(self.local, 0, split, queue_top - 2, f" Local  {self.local_path}", self.focus == 0)
        self.draw_pane(self.remote, split + 1, cols - split - 1, queue_top - 2,
                       f" Server  {remote_title}", self.focus == 1)
        self.draw_queue(queue_top, queue_height, cols)
        self.write(rows - 3, 0, f" {self.status}", cols, curses.A_DIM)
        if cols >= 86:
            keys = (" F1 Help  F2 Connect  F5 Queue  F6 First  F7 SHA-256  F8 Remove  F9 Run/Pause  F10 Quit",)
        else:
            keys = (" F1 Help  F2 Connect  F5 Queue  F7 SHA-256", " F6 First  F8 Remove  F9 Run/Pause  F10 Quit")
        for row, legend in enumerate(keys, rows - 2):
            self.write(row, 0, legend, cols - 1)
        if self.dialog:
            self.draw_dialog(rows, cols)
        screen.refresh()

    def run(self) -> None:
        self.screen.timeout(100)
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        self.accent = curses.A_REVERSE
        if curses.has_colors() and curses.COLOR_PAIRS > 1:
            curses.init_pair(1, curses.COLOR_BLACK, curses.COLOR_CYAN)
            self.accent = curses.color_pair(1) | curses.A_BOLD
        try:
            while True:
                self.poll()
                self.draw()
                try:
                    key = self.screen.get_wch()
                except curses.error:
                    continue
                try:
                    if not self.handle(key):
                        break
                except (OSError, ValueError) as error:
                    self.status = str(error)
        finally:
            if self.listing is not None:
                self.listing.close()
            self.queue.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Browse servers and queue file transfers through lftp.")
    parser.add_argument("server", nargs="?", help="initial ftp://, ftps://, sftp://, or file:/// URL")
    parser.add_argument("--local", type=Path, default=Path.cwd(), help="initial local directory")
    parser.add_argument("--verify-sha256", action="store_true", help="verify uploads and downloads with SHA-256")
    args = parser.parse_args()
    executable = shutil.which("lftp")
    if executable is None:
        parser.error("lftp was not found on PATH")
    if os.name == "nt":
        if shutil.which("cygpath.exe") is None:
            parser.error("MSYS2 cygpath.exe was not found on PATH")
        if getattr(sys, "frozen", False):
            # Restore Windows' DLL search path for the external MSYS2 programs.
            import ctypes
            ctypes.windll.kernel32.SetDllDirectoryW(None)
    local_path = args.local.expanduser().resolve()
    if not local_path.is_dir():
        parser.error(f"local directory does not exist: {local_path}")
    try:
        site = validate_site(args.server) if args.server else None
    except ValueError as error:
        parser.error(str(error))
    try:
        curses.wrapper(lambda screen: Zing(screen, executable, local_path, site, args.verify_sha256).run())
    except KeyboardInterrupt:
        return 130
    except curses.error as error:
        print(f"zing: a curses-compatible terminal is required ({error})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
