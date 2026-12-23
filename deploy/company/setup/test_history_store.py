"""Regression tests for the Codex cross-provider history index."""

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import os
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest


module_path = Path(__file__).resolve().parents[1] / "codex_handoff" / "history_store.py"
spec = importlib.util.spec_from_file_location("history_store", module_path)
history = importlib.util.module_from_spec(spec)
spec.loader.exec_module(history)
HistoryStore, HistoryError, Segment = history.HistoryStore, history.HistoryError, history.Segment


class HistoryStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.workspace = str(self.folder / "工作区")
        self.index = self.open()
        self.first = Segment("root", "openai", "turn-root")
        self.second = Segment("branch-1", "aurelis")
        self.third = Segment("branch-2", "openai")

    def open(self, account="official-account", profile="aurelis-profile"):
        return HistoryStore(self.folder, account, profile)

    def first_switch(self):
        return self.index.append("root", self.workspace, self.first, self.second, ())

    def test_failed_native_start_does_not_publish_an_empty_thread(self):
        with self.assertRaisesRegex(RuntimeError, "rejected"):
            with self.index.stage("root", self.workspace, self.first, self.second, ()):
                self.assertEqual(self.open().load("root"), ())
                raise RuntimeError("turn rejected")
        self.assertEqual(self.open().load("root"), ())
        self.first_switch()
        self.assertEqual(self.open().load("root"), (self.first, self.second))

    def test_reopens_three_segments_in_order_with_exact_cutoffs(self):
        self.assertEqual(self.index.load("root"), ())
        self.assertIsNone(self.index.cwd("root"))

        self.first_switch()
        restarted = self.open()
        before = restarted.load("root")
        closed = self.second._replace(cutoff="failed-terminal-turn")
        result = restarted.append("root", self.workspace, closed, self.third, before)

        self.assertEqual(result, (self.first, closed, self.third))
        self.assertEqual(self.open().load("root", self.workspace), result)
        self.assertEqual(self.open().cwd("root"), self.workspace)

    def test_empty_native_segment_has_explicit_cutoff(self):
        empty = self.first._replace(cutoff="")
        result = self.index.append("root", self.workspace, empty, self.second, ())
        self.assertEqual(self.open().load("root"), result)

    def test_account_profile_and_workspace_are_isolated(self):
        root_chain = self.first_switch()
        self.assertEqual(self.open(account="different-account").load("root"), ())
        self.assertEqual(self.open(profile="different-profile").load("root"), ())
        self.assertNotIn(b"official-account", self.index.path.read_bytes())
        self.assertNotIn(b"aurelis-profile", self.index.path.read_bytes())
        with self.assertRaises(HistoryError):
            self.index.load("root", str(self.folder / "other workspace"))
        self.assertEqual(self.index.load("root", self.workspace), root_chain)

    def test_competing_appends_cannot_overwrite_or_add_twice(self):
        snapshot = self.first_switch()
        barrier = Barrier(2)
        current = self.second._replace(cutoff="native-last-turn")

        def switch(new_id):
            index = self.open()
            barrier.wait(5)
            try:
                return index.append(
                    "root", self.workspace, current, Segment(new_id, "openai"), snapshot
                )
            except HistoryError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(switch, ["branch-left", "branch-right"]))
        successful = [outcome for outcome in outcomes if outcome is not None]
        self.assertEqual(successful, [self.index.load("root")])
        self.assertEqual(len(successful[0]), 3)

    def test_duplicate_native_id_between_conversations_rolls_back_update(self):
        original = self.first_switch()
        self.index.append(
            "other-root", self.workspace, Segment("other-root", "aurelis", ""), self.third, ()
        )
        closed = self.second._replace(cutoff="branch-terminal")
        with self.assertRaises(HistoryError) as caught:
            self.index.append("root", self.workspace, closed, self.third, original)
        self.assertNotIn("branch-2", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertEqual(self.index.load("root"), original)

    def test_missing_or_wrong_cutoff_never_updates_chain(self):
        before = self.first_switch()
        for current in (self.second, Segment("wrong-tail", "aurelis", "boundary")):
            with self.subTest(current=current), self.assertRaises(HistoryError):
                self.index.append("root", self.workspace, current, self.third, before)
        with sqlite3.connect(self.index.path) as conn:
            conn.execute("DELETE FROM segments WHERE position = 0")
        conn.close()
        with self.assertRaises(HistoryError):
            self.index.load("root")

    @unittest.skipIf(os.name == "nt", "depends on POSIX mode bits and unprivileged symlinks")
    def test_index_is_private_and_refuses_redirected_paths(self):
        self.first_switch()
        self.assertEqual(self.index.directory.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.index.path.stat().st_mode & 0o777, 0o600)
        self.index.path.chmod(0o644)
        with self.assertRaises(HistoryError):
            self.index.load("root")
        unrelated = self.folder / "unrelated"
        unrelated.write_text("unchanged")
        self.index.path.unlink()
        self.index.path.symlink_to(unrelated)
        with self.assertRaises(HistoryError):
            self.index.load("root")
        self.assertEqual(unrelated.read_text(), "unchanged")


if __name__ == "__main__":
    unittest.main()
