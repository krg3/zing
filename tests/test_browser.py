import curses
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from lftp_backend import RemoteEntry
from zing import GUIDE, Zing, guide_rows


class GuideTests(unittest.TestCase):
    def test_guide_uses_one_line_when_it_fits_and_wraps_at_shortcut_boundaries(self):
        self.assertEqual(len(guide_rows(140)), 1)
        rows = guide_rows(47)
        self.assertGreater(len(rows), 1)
        self.assertTrue(all(len(row) <= 47 for row in rows))
        self.assertEqual([shortcut for row in rows for shortcut in row.strip().split("  ")], list(GUIDE))


class SearchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.local = Path(temporary.name)
        (self.local / "Quarterly Reports").mkdir()
        (self.local / "pre-QUARTER.txt").touch()
        (self.local / "notes.txt").touch()
        self.browser = Zing(None, "lftp", self.local, None)
        self.browser.focus = 0

    def visible(self, pane):
        return [entry.name for entry in pane.entries]

    def type_search(self, text):
        for key in text:
            self.assertTrue(self.browser.handle(key))

    def test_search_filters_files_and_folders_and_can_open_a_match(self):
        self.type_search("/quarter")
        self.assertEqual(self.visible(self.browser.local), ["Quarterly Reports", "pre-QUARTER.txt"])
        self.type_search("ly-")
        self.assertEqual(self.visible(self.browser.local), [])
        self.browser.handle(curses.KEY_BACKSPACE)
        self.assertEqual(self.visible(self.browser.local), ["Quarterly Reports"])

        self.browser.handle("\n")
        self.assertFalse(self.browser.search_editing)
        self.browser.handle("\n")
        self.assertEqual(self.browser.local_path, self.local / "Quarterly Reports")
        self.assertEqual(self.browser.local.query, "")

    def test_filters_are_independent_and_escape_restores_the_focused_pane(self):
        self.browser.remote.replace([RemoteEntry("notes.csv", "-"), RemoteEntry("logs", "d")])
        self.type_search("/quarter\t\x06notes\n")
        self.assertEqual(self.visible(self.browser.remote), ["notes.csv"])
        self.browser.handle(curses.KEY_BTAB)
        self.assertEqual(self.visible(self.browser.local), ["Quarterly Reports", "pre-QUARTER.txt"])
        self.browser.handle("\x1b")
        self.assertEqual(
            self.visible(self.browser.local), ["..", "Quarterly Reports", "notes.txt", "pre-QUARTER.txt"]
        )
        self.assertEqual(self.visible(self.browser.remote), ["notes.csv"])


class SegmentShortcutTests(unittest.TestCase):
    def test_segment_keys_adjust_future_downloads_without_queuing(self):
        with tempfile.TemporaryDirectory() as local:
            browser = Zing(None, "lftp", Path(local), None)
            browser.site = "ftp://fixture.test"
            browser.remote.replace([RemoteEntry("sample.txt", "-")], "sample.txt")
            self.assertEqual(browser.segments, 2)

            browser.handle(curses.KEY_F3)
            browser.handle(curses.KEY_F3)
            self.assertEqual(browser.segments, 1)
            browser.handle(curses.KEY_F4)
            browser.handle(curses.KEY_F4)
            self.assertEqual(browser.segments, 3)
            self.assertEqual(browser.queue.items, [])

            browser.handle(curses.KEY_IC)
            browser.handle(curses.KEY_F3)
            self.assertEqual(browser.segments, 2)
            self.assertEqual([item.segments for item in browser.queue.items], [3])


@unittest.skipUnless(shutil.which("lftp"), "requires lftp")
class RemoteCacheTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.local = root / "local"
        self.remote = root / "remote"
        self.local.mkdir()
        self.remote.mkdir()
        (self.remote / "child").mkdir()
        self.browser = Zing(None, shutil.which("lftp"), self.local, self.remote.as_uri())
        self.addCleanup(self.browser.queue.close)
        self.addCleanup(self.close_listing)
        self.poll_until_idle()

    def close_listing(self):
        if self.browser.listing is not None:
            self.browser.listing.close()

    def poll_until_idle(self):
        deadline = time.monotonic() + 5
        while self.browser.listing is not None or self.browser.queue.running:
            self.assertLess(time.monotonic(), deadline, self.browser.status)
            self.browser.poll()
            time.sleep(0.01)

    def test_revisit_reuses_listing_until_f5_rescans(self):
        self.browser.remote.cursor = 1
        self.browser.navigate()
        self.poll_until_idle()
        (self.remote / "arrived").touch()

        self.browser.navigate(parent=True)
        self.assertIsNone(self.browser.listing)
        self.assertEqual(self.browser.remote.selected.name, "child")
        self.assertNotIn("arrived", [entry.name for entry in self.browser.remote.entries])

        self.browser.handle(curses.KEY_F5)
        self.assertIsNotNone(self.browser.listing)
        self.poll_until_idle()
        self.assertIn("arrived", [entry.name for entry in self.browser.remote.entries])
        self.assertEqual(self.browser.remote.selected.name, "child")

    def test_upload_invalidates_cached_destination_after_leaving(self):
        (self.local / "uploaded").touch()
        self.browser.refresh_local(self.local)
        self.browser.focus = 0
        self.browser.local.cursor = 1
        self.browser.handle(curses.KEY_IC)

        self.browser.focus = 1
        self.browser.remote.cursor = 1
        self.browser.navigate()
        self.poll_until_idle()
        self.browser.queue.running = True
        self.poll_until_idle()
        self.assertEqual(self.browser.queue.items[0].state, "Done")

        self.browser.navigate(parent=True)
        self.assertIsNotNone(self.browser.listing)
        self.poll_until_idle()
        self.assertIn("uploaded", [entry.name for entry in self.browser.remote.entries])
