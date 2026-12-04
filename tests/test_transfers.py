import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from lftp_backend import (
    LftpClient, RemoteEntry, Transfer, TransferQueue, parse_listing, parse_progress, parse_segments,
)
from transfer_log import TransferLog


class ListingTests(unittest.TestCase):
    def test_classification_with_and_without_unix_permissions(self):
        location, entries = parse_listing(
            "ftp://example.test/%2Fpub\n"
            "data@\nfolder\nlink@\nsimple\n"
            "data@\nfolder/\nlrwxrwxrwx link@@\nsimple\n"
        )
        self.assertEqual(location, "ftp://example.test//pub")
        self.assertEqual(entries, [
            RemoteEntry("data@", "-"),
            RemoteEntry("folder", "d"),
            RemoteEntry("link@", "l"),
            RemoteEntry("simple", "-"),
        ])


class SegmentTests(unittest.TestCase):
    def test_requires_a_valid_lftp_connection_count(self):
        self.assertEqual(parse_segments(" 4 "), 4)
        for value in ("0", "-1", "1.5", "3; pwd", "2147483648"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_segments(value)


class ProgressTests(unittest.TestCase):
    def test_pget_uses_the_aggregate_progress_for_all_segments(self):
        report = (
            b"[0] repeat --weak 0.5s command jobs -v\n"
            b"[3] pget -n 2 ./data.bin\n"
            b"\tftp://fixture.test\n"
            b"\t`./data.bin', got 3145728 of 8388608 (37%)\n"
            b" \\chunk 0-4194303\n"
            b"\t`./data.bin' at 1048576 (12%) [Receiving data]\n"
        )
        self.assertEqual(parse_progress(report), (3145728, 37))

    def test_single_transfer_progress_can_have_an_unknown_total(self):
        report = b"[3] put local.bin -o ./data.bin\n\t`local.bin' at 524288 [Sending data]\n"
        self.assertEqual(parse_progress(report), (524288, None))
        self.assertIsNone(parse_progress(b"[3] put local.bin\n\tConnecting...\n"))


@unittest.skipUnless(shutil.which("lftp"), "requires lftp")
class QueueTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.local = root / "local"
        self.remote = root / "remote"
        self.local.mkdir()
        self.remote.mkdir()
        self.site = self.remote.as_uri()
        self.queue = TransferQueue(LftpClient(shutil.which("lftp")))
        self.addCleanup(self.queue.close)

    def add(self, name, upload=False, verify_sha256=False, segments=1):
        item = Transfer(
            upload, self.site, ".", self.local / name, self.site,
            verify_sha256=verify_sha256, segments=segments,
        )
        self.queue.add(item)
        return item

    def run_queue(self):
        self.queue.running = True
        deadline = time.monotonic() + 5
        completed = []
        while self.queue.running and time.monotonic() < deadline:
            item = self.queue.tick()
            if item is not None:
                completed.append(item)
            time.sleep(0.01)
        self.assertFalse(self.queue.running, "transfer queue did not finish")
        return completed

    def test_pending_order_and_removal_apply_to_real_transfers(self):
        name = "-quote's ; file@"
        for filename in ("alpha", "removed", name):
            (self.remote / filename).write_text(filename)
        first = self.add("alpha")
        self.add("removed")
        priority = self.add(name)
        self.assertIsNone(self.queue.tick())
        self.assertEqual(list(self.local.iterdir()), [])

        self.assertEqual(self.queue.move(2, -1), 1)
        self.assertEqual(self.queue.move(1, -1, to_front=True), 0)
        self.queue.remove(2)

        self.assertEqual(self.run_queue(), [priority, first])
        self.assertEqual([item.state for item in self.queue.items], ["Done", "Done"])
        self.assertEqual((self.local / name).read_text(), name)
        self.assertFalse((self.local / "removed").exists())
        self.assertTrue((self.remote / "removed").exists())

    def test_conflicts_fail_and_remaining_upload_runs(self):
        (self.local / "existing").write_text("local copy")
        (self.remote / "existing").write_text("remote copy")
        (self.local / "new").write_text("new file")
        download = self.add("existing", segments=3)
        upload = self.add("existing", upload=True)
        new = self.add("new", upload=True)

        self.assertEqual(self.run_queue(), [download, upload, new])
        self.assertEqual([item.state for item in self.queue.items], ["Failed", "Failed", "Done"])
        self.assertEqual((self.local / "existing").read_text(), "local copy")
        self.assertEqual((self.remote / "existing").read_text(), "remote copy")
        self.assertEqual((self.remote / "new").read_text(), "new file")

    def test_verifies_binary_download_and_upload(self):
        data = bytes(range(256)) * 16384
        download_name = "-binary's ; file@"
        (self.remote / download_name).write_bytes(data)
        (self.local / "empty").touch()
        download = self.add(download_name, verify_sha256=True, segments=3)
        upload = self.add("empty", upload=True, verify_sha256=True, segments=3)

        self.assertTrue(download.command.startswith("command pget -n 3 "))
        self.assertTrue(upload.command.startswith("command put "))
        self.assertEqual(self.run_queue(), [download, upload])
        self.assertEqual([item.state for item in self.queue.items], ["Verified", "Verified"])
        self.assertEqual((self.local / download_name).read_bytes(), data)
        self.assertEqual((self.remote / "empty").read_bytes(), b"")

    def test_mismatch_is_reported_and_remaining_transfer_runs(self):
        (self.remote / "change").write_bytes(b"original")
        (self.remote / "next").write_bytes(b"next")
        item = self.add("change", verify_sha256=True)
        after = self.add("next")
        run = self.queue.client.run

        def change_after_transfer(site, directory, command, **options):
            if options.get("stream"):
                item.local.write_bytes(b"modified")
            return run(site, directory, command, **options)

        with patch.object(LftpClient, "run", side_effect=change_after_transfer):
            self.assertEqual(self.run_queue(), [item, after])

        self.assertEqual(item.state, "Mismatch")
        self.assertIn("SHA-256", item.error)
        self.assertEqual(item.local.read_bytes(), b"modified")
        self.assertEqual(after.state, "Done")
        self.assertEqual([record.verification for record in self.queue.log.entries], ["Mismatch", "Skipped"])

    def test_log_keeps_completed_copies_after_queue_removal_and_restart(self):
        db_path = self.local.parent / "state" / "transfers.sqlite3"
        self.queue.close()
        self.queue = TransferQueue(LftpClient(shutil.which("lftp")), db_path)
        self.addCleanup(self.queue.close)
        (self.remote / "read").write_bytes(b"download")
        (self.local / "write").write_bytes(b"upload")
        (self.local / "collision").touch()
        (self.remote / "collision").touch()
        self.add("read", verify_sha256=True)
        self.add("write", upload=True)
        self.add("collision")
        self.run_queue()
        self.queue.remove(0)
        self.queue.remove(0)
        self.queue.close()

        log = TransferLog(db_path)
        self.addCleanup(log.close)
        self.assertFalse(log.storage_error)
        self.assertEqual(
            [(entry.name, entry.upload, entry.size, entry.verification) for entry in log.entries],
            [("read", False, 8, "Verified"), ("write", True, 6, "Skipped")],
        )
        for entry in log.entries:
            self.assertIsNotNone(entry.started.tzinfo)
            self.assertLessEqual(entry.started, entry.ended)
            self.assertGreater(entry.duration, 0)
            self.assertAlmostEqual(entry.average_rate, entry.size / entry.duration)

    def test_unreadable_copy_reports_unverified_after_upload(self):
        (self.local / "upload").write_bytes(b"sent")
        item = self.add("upload", upload=True, verify_sha256=True)
        run = self.queue.client.run

        def remove_local_after_upload(site, directory, command, **options):
            if options.get("stream"):
                item.local.unlink()
            return run(site, directory, command, **options)

        with patch.object(LftpClient, "run", side_effect=remove_local_after_upload):
            self.assertEqual(self.run_queue(), [item])

        self.assertEqual(item.state, "Unverified")
        self.assertIn("Could not read", item.error)
        self.assertEqual((self.remote / "upload").read_bytes(), b"sent")
