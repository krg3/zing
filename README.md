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
| ↑ / ↓, Page Up / Page Down | Move the selection |
| Enter / Backspace | Open the selected directory or go to its parent |
| F2 / c | Connect to a server |
| F5 / a | Add the selected file to the queue |
| F6 / p | Move the selected pending transfer to the front |
| + / - | Move the selected pending transfer earlier or later |
| F8 / Delete | Remove the selected pending or finished queue entry |
| F9 / Space | Run or pause the queue |
| Enter in the queue | Show the selected transfer's paths, status, and any error |
| Ctrl+R | Refresh both file panes |
| F1 / ? | Show keyboard shortcuts |
| F10 / q | Quit |

The queue is stored in memory for the current session. Transfers handle individual files, and remote browsing uses lftp's line-oriented listing, which requires names without line breaks. Downloads refuse to overwrite existing files. Uploads check for an existing destination before starting. Interrupting an active transfer can leave a partial file.

## Tests

```sh
python3 -m unittest discover -s tests
```
