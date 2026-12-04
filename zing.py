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
from datetime import timedelta
from pathlib import Path, PureWindowsPath

from lftp_backend import (
    DEFAULT_SEGMENTS,
    LIST_DIRECTORY,
    MAX_SEGMENTS,
    LftpClient,
    LftpProcess,
    RemoteEntry,
    Transfer,
    TransferQueue,
    parse_listing,
    parse_segments,
    validate_site,
)
from transfer_log import transfer_log_path


@dataclass
class Pane:
    entries: list[RemoteEntry] = field(default_factory=list)
    cursor: int = 0
    offset: int = 0
    query: str = ""
    all_entries: list[RemoteEntry] = field(default_factory=list, init=False, repr=False)

    @property
    def selected(self) -> RemoteEntry | None:
        return self.entries[self.cursor] if self.entries else None

    def replace(self, entries: list[RemoteEntry], preferred: str | None = None) -> None:
        self.all_entries = sorted(entries, key=lambda item: (item.kind != "d", item.name.casefold()))
        self.filter_entries(preferred)

    def search(self, query: str) -> None:
        selected = self.selected
        self.query = query
        self.filter_entries(selected.name if selected else None)

    def filter_entries(self, preferred: str | None) -> None:
        if self.query:
            needle = self.query.casefold()
            self.entries = [
                entry for entry in self.all_entries if needle in entry.name.casefold()
            ]
        else:
            self.entries = [RemoteEntry("..", "d"), *self.all_entries]
        self.cursor = next(
            (index for index, entry in enumerate(self.entries) if entry.name == preferred), 0
        )
        self.offset = 0


def viewport(cursor: int, offset: int, height: int, count: int) -> int:
    offset = min(offset, cursor, max(0, count - height))
    return max(offset, cursor - height + 1)


def clipped(value: str, width: int, *, tail: bool = False) -> str:
    result = []
    for char in reversed(value) if tail else value:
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
    return "".join(reversed(result) if tail else result)


HELP = (
    "Tab / Shift+Tab    Focus local, server, or queue",
    "/ or Ctrl+F        Search the focused file pane",
    "↑ ↓ / PgUp PgDn    Move selection",
    "Enter / Backspace  Open a folder / go to its parent",
    "F2 / c             Connect to a server URL",
    "F3 / F4            Decrease / increase download segments",
    "s                  Enter a download segment count",
    "Insert / a         Queue upload (local) or download (server)",
    "F5 / Ctrl+R        Rescan both file panes",
    "F6 / p             Move pending transfer to the front",
    "F7 / v             Toggle SHA-256 for new transfers",
    "+ / -              Move pending transfer earlier / later",
    "F8 / Del           Remove the selected queue item",
    "F9 / Space         Run or pause the queue",
    "Enter (queue)      Show paths and transfer status",
    "F10 / q            Quit",
    "F12 / h            Open the transfer log",
)


GUIDE = (
    "F1 Help", "F2 Connect", "F3/F4 Seg −/+", "Ins Queue", "F5 Rescan",
    "F6 First", "F7 SHA-256", "F8 Remove", "F9 Run/Pause", "F10 Quit", "F12 Log",
)


def guide_rows(width: int) -> list[str]:
    rows = []
    line = ""
    for shortcut in GUIDE:
        combined = f"{line}  {shortcut}" if line else f" {shortcut}"
        if line and len(combined) > width:
            rows.append(line)
            line = f" {shortcut}"
        else:
            line = combined
    return [*rows, line]


def format_bytes(count: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if count < 1024:
            return f"{count:.0f} {unit}" if unit == "B" else f"{count:.1f} {unit}"
        count /= 1024
    return f"{count:.1f} PiB"


class Zing:
    def __init__(
        self, screen, executable: str, local_path: Path, site: str | None,
        verify_sha256: bool = False, segments: int = DEFAULT_SEGMENTS, log_path: Path | None = None,
    ):
        self.screen = screen
        self.client = LftpClient(executable, site)
        self.local_path = local_path
        self.local = Pane()
        self.remote = Pane()
        self.queue = TransferQueue(self.client, log_path)
        self.verify_sha256 = verify_sha256
        self.segments = segments
        self.queue_cursor = 0
        self.queue_offset = 0
        self.log_cursor = 0
        self.log_offset = 0
        self.focus = 1
        self.search_editing = False
        self.status = "Press F2 to connect."
        self.site = None
        self.directory = "."
        self.remote_location = ""
        self.listing: LftpProcess | None = None
        self.listing_target = None
        self.remote_cache: dict[tuple[str, str], tuple[str, list[RemoteEntry]]] = {}
        self.uploads_during_listing: set[tuple[str, str]] = set()
        self.dialog: str | None = None
        self.dialog_input = ""
        self.dialog_error = ""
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
        if path != self.local_path:
            self.local.query = ""
            if self.focus == 0:
                self.search_editing = False
        self.local_path = path
        self.local.replace(entries, preferred)

    def browse(
        self, site: str, directory: str, preferred: str | None = None, *, rescan: bool = False
    ) -> None:
        if self.listing is not None:
            self.status = "The server listing is still loading."
            return
        cached = self.remote_cache.get((site, directory))
        if not rescan and cached is not None:
            location, entries = cached
            self.show_remote(site, directory, location, entries, preferred)
            self.status = f"{len(entries)} cached server entries. F5 rescans."
            return
        try:
            self.listing = self.client.run(site, directory, LIST_DIRECTORY)
        except (OSError, ValueError) as error:
            self.status = str(error)
            return
        self.listing_target = site, directory, preferred
        self.status = "Loading server directory…"

    def show_remote(
        self, site: str, directory: str, location: str, entries: list[RemoteEntry],
        preferred: str | None,
    ) -> None:
        if (site, directory) != (self.site, self.directory):
            self.remote.query = ""
            if self.focus == 1:
                self.search_editing = False
        self.site, self.directory, self.remote_location = site, directory, location
        self.remote.replace(entries, preferred)

    def poll_listing(self) -> None:
        if self.listing is None:
            return
        result = self.listing.result()
        if result is None:
            return
        self.listing = None
        site, directory, preferred = self.listing_target
        uploads = self.uploads_during_listing
        self.uploads_during_listing = set()
        output, error = result
        try:
            if error:
                raise ValueError(error)
            location, entries = parse_listing(output)
        except ValueError as failure:
            self.status = str(failure)
            return
        if (site, directory) in uploads or (site, location) in uploads:
            self.browse(site, directory, preferred, rescan=True)
            return
        self.remote_cache[site, directory] = location, entries
        self.show_remote(site, directory, location, entries, preferred)
        self.status = f"{len(entries)} server entries."

    def poll(self) -> None:
        self.poll_listing()
        finished = self.queue.tick()
        if finished is None:
            return
        if finished.upload and finished.state != "Failed":
            self.invalidate_upload_directory(finished)
            if self.listing is None and self.site == finished.site and (
                self.directory == finished.directory or self.remote_location == finished.remote_location
            ):
                self.refresh_remote()
        elif not finished.upload and finished.state != "Failed" and finished.local.parent == self.local_path:
            selected = self.local.selected
            self.refresh_local(self.local_path, selected.name if selected else None)
        self.status = f"{finished.state}: {finished.local.name}"
        if finished.error:
            self.status += f" · {finished.error}"

    def invalidate_upload_directory(self, item: Transfer) -> None:
        self.remote_cache.pop((item.site, item.directory), None)
        aliases = [
            key for key, (location, _) in self.remote_cache.items()
            if key[0] == item.site and location == item.remote_location
        ]
        for key in aliases:
            del self.remote_cache[key]
        if self.listing is not None:
            self.uploads_during_listing.update((
                (item.site, item.directory), (item.site, item.remote_location),
            ))

    def refresh_remote(self) -> None:
        if self.site is not None:
            selected = self.remote.selected
            self.browse(self.site, self.directory, selected.name if selected else None, rescan=True)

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
            verify_sha256=self.verify_sha256, segments=self.segments,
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
        rows, cols = self.screen.getmaxyx()
        queue_height = self.queue_height(rows)
        if self.focus == 2:
            page = max(1, queue_height - 1)
            cursor, count = self.queue_cursor, len(self.queue.items)
        else:
            pane = self.local if self.focus == 0 else self.remote
            search_row = bool(pane.query or self.search_editing)
            page = max(1, rows - queue_height - len(guide_rows(cols - 1)) - 3 - search_row)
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
        if self.dialog == "log":
            self.log_keys(key)
        elif self.dialog in {"connect", "segments"}:
            if key == "\x1b":
                self.dialog = None
            elif key in ("\n", "\r", curses.KEY_ENTER):
                try:
                    if self.dialog == "connect":
                        site = validate_site(self.dialog_input.strip())
                        self.browse(site, ".", rescan=True)
                    else:
                        self.segments = parse_segments(self.dialog_input)
                        self.status = f"New downloads use up to {self.segments} segments."
                except ValueError as error:
                    self.dialog_error = str(error)
                    return True
                self.dialog = None
            elif key in ("\b", "\x7f", curses.KEY_BACKSPACE):
                self.dialog_input = self.dialog_input[:-1]
            elif key == "\x15":
                self.dialog_input = ""
            elif isinstance(key, str) and key.isprintable():
                self.dialog_input += key
        elif self.dialog == "quit":
            if key in ("y", "Y"):
                return False
            if key in ("n", "N", "\x1b"):
                self.dialog = None
        elif key != curses.KEY_RESIZE:
            self.dialog = None
        return True

    def log_keys(self, key) -> None:
        if key in (curses.KEY_F12, "\x1b", "h"):
            self.dialog = None
            return
        page = self.log_list_height(self.screen.getmaxyx()[0])
        count = len(self.queue.log.entries)
        if key == curses.KEY_HOME:
            self.log_cursor = count - 1
        elif key == curses.KEY_END:
            self.log_cursor = 0
        else:
            self.log_cursor += {
                curses.KEY_UP: 1, curses.KEY_DOWN: -1,
                curses.KEY_PPAGE: page, curses.KEY_NPAGE: -page,
            }.get(key, 0)
        self.log_cursor = max(0, min(self.log_cursor, count - 1))

    def search_keys(self, key, pane: Pane) -> bool:
        if key == "\x1b" and (self.search_editing or pane.query):
            self.search_editing = False
            pane.search("")
            return True
        if key == "\x06" or (key == "/" and not self.search_editing):
            self.search_editing = True
            return True
        if not self.search_editing:
            return False
        if key in ("\n", "\r", curses.KEY_ENTER):
            self.search_editing = False
        elif key in ("\b", "\x7f", curses.KEY_BACKSPACE):
            pane.search(pane.query[:-1])
        elif key == "\x15":
            pane.search("")
        elif isinstance(key, str) and key.isprintable():
            pane.search(pane.query + key)
        else:
            return False
        return True

    def handle(self, key) -> bool:
        if self.dialog:
            return self.dialog_keys(key)
        if self.focus != 2:
            pane = self.local if self.focus == 0 else self.remote
            if self.search_keys(key, pane):
                return True
        elif key in ("/", "\x06"):
            self.status = "Focus the local or server pane to search."
            return True
        if key in (curses.KEY_F10, "q", "\x1b"):
            if self.queue.active or any(item.state == "Pending" for item in self.queue.items):
                self.dialog = "quit"
            else:
                return False
        elif key in (curses.KEY_F1, "?"):
            self.dialog = "help"
        elif key in (curses.KEY_F12, "h"):
            self.dialog = "log"
            self.log_cursor = max(0, len(self.queue.log.entries) - 1)
            self.log_offset = 0
        elif key in (curses.KEY_F2, "c", "s"):
            self.dialog_input = ""
            self.dialog_error = ""
            self.dialog = "connect" if key in (curses.KEY_F2, "c") else "segments"
        elif key in (curses.KEY_F3, curses.KEY_F4):
            step = -1 if key == curses.KEY_F3 else 1
            self.segments = min(MAX_SEGMENTS, max(1, self.segments + step))
            self.status = f"Segment limit for new downloads: {self.segments}"
        elif key in ("\t", curses.KEY_BTAB):
            self.search_editing = False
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
                )
                if not item.upload:
                    self.details += (f"Maximum download segments  {item.segments}",)
                if item.bytes_transferred is not None and item.percent != 100:
                    self.details += (f"Transferred  {format_bytes(item.bytes_transferred)}",)
                if item.error:
                    self.details += (item.error,)
                self.dialog = "details"
        elif key in ("\b", "\x7f", curses.KEY_BACKSPACE) and self.focus != 2:
            self.navigate(parent=True)
        elif key in (curses.KEY_IC, "a"):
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
        elif key in (curses.KEY_F5, "\x12"):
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
        editing = focused and self.search_editing
        if editing or pane.query:
            height -= 1
            query = clipped(pane.query, width - 9, tail=True)
            caret = "▏" if editing else ""
            self.header(height + 2, col, width, f" Search {query}{caret}", editing)
            if pane.query and not pane.entries:
                self.write(2, col, "  No matches", width, curses.A_DIM)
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
        rate = f" Net {format_bytes(self.queue.network_rate)}/s "
        title_width = width - len(rate)
        title = f" Queue · {mode} · {pending} pending"
        verification = f" · SHA-256 {verify}"
        if len(title + verification) < title_width:
            title += verification
        self.header(top, 0, width, clipped(title, title_width - 1), self.focus == 2)
        self.write(top, title_width, rate, len(rate), self.accent if self.focus == 2 else curses.A_BOLD)
        visible = height - 1
        self.queue_offset = viewport(self.queue_cursor, self.queue_offset, visible, len(items))
        if not items:
            self.write(top + 1, 0, "  Select a file and press Insert to queue it.", width)
        for index, item in enumerate(items[self.queue_offset:self.queue_offset + visible], self.queue_offset):
            direction = "Upload" if item.upload else "Download"
            if item.percent is not None:
                progress = f"{item.percent}%"
            elif item.bytes_transferred is not None:
                progress = format_bytes(item.bytes_transferred)
            else:
                progress = ""
            if width >= 68 and item.percent is not None:
                filled = item.percent * 8 // 100
                bar = "█" * filled + "░" * (8 - filled)
                progress = f"{bar} {progress:>4}"
            progress_width = 13 if width >= 68 else 8
            label = f"  {item.state:<10} {direction:<8} {progress:<{progress_width}} {item.local.name}"
            style = self.accent if self.focus == 2 and index == self.queue_cursor else 0
            self.write(top + index - self.queue_offset + 1, 0, label, width, style)

    @staticmethod
    def log_list_height(rows: int) -> int:
        return max(1, rows - 10)

    def draw_log(self, rows: int, cols: int) -> None:
        entries = self.queue.log.entries
        self.header(0, 0, cols, f" Transfer log · {len(entries)} completed", True)
        footer = " ↑↓ Select  PgUp/PgDn Page  Esc Back"
        if self.queue.log.storage_error:
            footer = " Log storage unavailable  ·  Esc Back"
        self.write(rows - 1, 0, footer, cols - 1, curses.A_DIM)
        if not entries:
            self.write(2, 0, "  No completed transfers.", cols, curses.A_DIM)
            return

        self.write(1, 0, "  Direction  Verification  File", cols, curses.A_BOLD)
        height = self.log_list_height(rows)
        cursor = len(entries) - 1 - self.log_cursor
        self.log_offset = viewport(cursor, self.log_offset, height, len(entries))
        verifying = self.queue.active_record if self.queue.verifier is not None else None
        for index in range(self.log_offset, min(len(entries), self.log_offset + height)):
            record = entries[len(entries) - 1 - index]
            direction = "Upload" if record.upload else "Download"
            verification = "Verifying" if record is verifying else record.verification
            label = f"  {direction:<9}  {verification:<12}  {record.name}"
            style = self.accent if index == cursor else 0
            self.write(index - self.log_offset + 2, 0, label, cols, style)

        record = entries[self.log_cursor]
        top = height + 2
        start = record.started.astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
        end = record.ended.astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
        duration = (
            f"{record.duration:.2f} s" if record.duration < 60
            else str(timedelta(seconds=int(record.duration)))
        )
        if record.size is None:
            size = "Unknown"
        elif record.size < 1024:
            size = format_bytes(record.size)
        else:
            size = f"{format_bytes(record.size)} ({record.size:,} B)"
        average = record.average_rate
        rate = f"{format_bytes(average)}/s" if average is not None else "Unavailable"
        verification = "Verifying" if record is verifying else record.verification
        self.header(top, 0, cols, f" {record.name}", False)
        details = (
            ("Start time", start), ("End time", end), ("Duration", duration), ("File size", size),
            ("Average rate", rate), ("SHA-256", verification),
        )
        for row, (label, value) in enumerate(details, top + 1):
            self.write(row, 0, f"  {label:<13} {value}", cols)

    def draw_dialog(self, rows: int, cols: int) -> None:
        width = min(76, cols - 2)
        if self.dialog == "connect":
            lines = (
                "Connect to server", "FTP, FTPS, SFTP, or file URL",
                self.dialog_input[-(width - 2):], self.dialog_error, "Enter Connect   Esc Cancel",
            )
        elif self.dialog == "segments":
            lines = (
                "Download segments", f"Current maximum  {self.segments}",
                self.dialog_input[-(width - 2):], self.dialog_error, "Enter Save   Esc Cancel",
            )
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
        if self.dialog == "log":
            self.draw_log(rows, cols)
            screen.refresh()
            return

        self.write(0, 0, f" ZING   / Search   Download segments: {self.segments}", cols, curses.A_BOLD)
        keys = guide_rows(cols - 1)
        status_row = rows - len(keys) - 1
        queue_height = self.queue_height(rows)
        queue_top = status_row - queue_height
        split = cols // 2
        screen.vline(1, split, curses.ACS_VLINE, queue_top - 1)
        remote_title = self.remote_location or "F2 to connect"
        self.draw_pane(self.local, 0, split, queue_top - 2, f" Local  {self.local_path}", self.focus == 0)
        self.draw_pane(self.remote, split + 1, cols - split - 1, queue_top - 2,
                       f" Server  {remote_title}", self.focus == 1)
        self.draw_queue(queue_top, queue_height, cols)
        self.write(status_row, 0, f" {self.status}", cols, curses.A_DIM)
        for row, legend in enumerate(keys, status_row + 1):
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
    parser.add_argument("--segments", metavar="N", default=DEFAULT_SEGMENTS, type=parse_segments,
                        help=f"maximum segments per download (default: {DEFAULT_SEGMENTS})")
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
        curses.wrapper(
            lambda screen: Zing(
                screen, executable, local_path, site, args.verify_sha256, args.segments,
                log_path=transfer_log_path(),
            ).run()
        )
    except KeyboardInterrupt:
        return 130
    except curses.error as error:
        print(f"zing: a curses-compatible terminal is required ({error})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
