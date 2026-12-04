# Zing

Zing is a keyboard-driven file browser and transfer queue for [lftp](https://lftp.yar.ru/). The local and server panes sit side by side, with the upload and download queue below.

## Run

Install Python 3.10 or later and lftp, then open a terminal in this repository.

```sh
./zing.py
./zing.py --local ~/Downloads sftp://user@example.com
```

Press **F2** to connect to or switch between FTP, FTPS, and SFTP servers. A `file:///absolute/path` URL lets you try Zing with a second local directory. For SFTP, configure your SSH key or agent and verify the server host key with SSH before connecting. For password authentication, use lftp's `~/.netrc` support or set `LFTP_PASSWORD` in the environment and pass a URL with your username when launching Zing. The environment password applies to that startup URL.

## Browse and transfer

Select a file in the local pane to queue an upload, or select one in the server pane to queue a download. Each job captures both directories when you add it. The queue starts paused and runs one transfer at a time. You can pause it again to stop new jobs from starting while the active one finishes.

| Shortcut | Action |
| --- | --- |
| Tab / Shift+Tab | Cycle focus between the local pane, server pane, and queue |
| / or Ctrl+F | Start or edit a search in the focused file pane |
| ↑ / ↓, Page Up / Page Down | Move the selection |
| Enter / Backspace | Open the selected directory or go to its parent |
| F2 / c | Connect to a server |
| F3 / F4 | Decrease or increase the segment limit for new downloads |
| s | Enter a segment limit directly |
| Insert / a | Add the selected file to the queue |
| F5 / Ctrl+R | Rescan the local pane and fetch a fresh server listing |
| F6 / p | Move the selected pending transfer to the front |
| + / - | Move the selected pending transfer earlier or later |
| F7 / v | Toggle SHA-256 verification for newly queued transfers |
| F8 / Delete | Remove the selected pending or finished queue entry |
| F9 / Space | Run or pause the queue |
| Enter in the queue | Show the selected transfer's paths, status, and any error |
| F1 / ? | Show keyboard shortcuts |
| F10 / q | Quit |
| F12 / h | Open or close the transfer log |

The queue is stored in memory for the current session. Transfers handle individual files, and remote browsing uses lftp's line-oriented listing, which requires names without line breaks. Downloads refuse to overwrite existing files. Uploads check for an existing destination before starting. Interrupting an active transfer can leave a partial file.

The queue shows each file's percentage or transferred bytes when lftp has yet to report the file size. The **Net** indicator shows the current queue payload rate, including reads for SHA-256 verification. The shortcut guide wraps to fit the terminal width.

## Transfer log

Press **F12** to see completed uploads and downloads, newest first. Use the arrow keys or Page Up and Page Down to select a file and see its start time, end time, duration, size, average rate, and SHA-256 result. Timing and average rate cover the copy only. Press **Esc** or **F12** to return to the browser.

The log survives queue removal and app restarts. On Linux it is stored at `${XDG_STATE_HOME:-~/.local/state}/zing/transfers.sqlite3`. On Windows it is stored at `%LOCALAPPDATA%\zing\transfers.sqlite3`.

## Search a directory

Focus the local or server pane, press **/** or **Ctrl+F**, and type in the search box at the bottom of that pane. The listing narrows as you type and matches files and folders in the current directory by any part of their name, regardless of case.

Use the arrow keys to select a match and **Insert** to queue a file. **Enter** keeps the filter and returns to the listing, where you can open a matching folder. **Esc** clears the filter. Each pane keeps its own filter while you switch focus. Opening a different directory clears that pane's filter.

## Download segments and directory cache

Downloads default to two segments. Press **F3** to lower the segment limit by one or **F4** to raise it by one. The minimum is one. Press **s** to enter a value directly or launch with `./zing.py --segments 4`. Values above one use lftp's `pget -n`, which can use fewer segments for small files. Each download keeps the setting it had when queued. Uploads use lftp's `put`.

Zing caches server directory listings for the current session. Returning to a cached directory skips the server scan. Press **F5** to see changes made outside Zing. Completed uploads invalidate the destination's cached listing.

## SHA-256 verification

Verification is off by default. Press **F7** before queuing a file, or launch with `./zing.py --verify-sha256` to enable it at startup. Each job keeps the setting it had when it was queued.

After an upload or download, Zing hashes the local file and streams the server copy through lftp to compute its SHA-256. This reads the entire server file again and requires read access, including after an upload. The queue shows **Verified** for a match, **Mismatch** for differing hashes, and **Unverified** if a file could not be checked. Zing keeps the transferred file in each case.

## Tests

```sh
python3 -m unittest discover -s tests
```

## Executables

The **Package Zing** workflow on GitHub Actions builds x86-64 packages on Linux and Windows. Download the platform artifact from the completed run and extract the archive inside it. The packages contain `zing` on Linux and `zing.exe` on Windows. Both include the Python runtime and use a separately installed lftp.

On Linux, install lftp from your distribution and run `./zing` from a terminal. The workflow builds on Ubuntu 22.04 for glibc-based Linux systems.

On Windows, install [MSYS2](https://www.msys2.org/), then run `pacman -S lftp openssh` in its MSYS shell. Put the MSYS2 `usr\bin` directory first on your Windows terminal's PATH so Zing can find lftp, cygpath, and SSH. For the default MSYS2 installation, run these commands from the extracted folder in PowerShell.

```powershell
$env:Path = "C:\msys64\usr\bin;$env:Path"
.\zing.exe
```

Use `file:///C:/path/to/folder` to try a Windows local directory in the server pane.

To build locally, run these commands on the target operating system with Python 3.12 and pip installed. The result goes in `dist/`.

```sh
python -m pip install -r requirements-build.txt
python -m PyInstaller --noconfirm --clean --onefile --name zing --specpath build zing.py
```
