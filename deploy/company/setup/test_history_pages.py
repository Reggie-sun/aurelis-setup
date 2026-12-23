"""Protocol regression tests for cross-provider pages."""

from collections import deque
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "codex_handoff"), *sys.path]):
    from history_pages import HistoryError, ITEMS, TURNS, page
    from history_store import Segment


def turns(*ids):
    return [dict(id=identifier, items=[], status="completed") for identifier in ids]


def items(*ids):
    return [dict(turnId=turn_id, item=dict(id=item_id, type="agentMessage", text=item_id))
            for turn_id, item_id in ids]


class Native:
    """Provide paginated results, with continuation tokens scoped by method and thread."""

    def __init__(self):
        self.threads = {
            (TURNS, "root"): turns("r1", "r2", "r3-outside"),
            (TURNS, "branch"): turns("b1", "b2", "b3-outside"),
            (TURNS, "tail"): turns("t1", "t2", "t3"),
            (ITEMS, "root"): items(("r1", "same"), ("r3-outside", "exclude")),
            (ITEMS, "branch"): items(("b1", "b1a"), ("b1", "b1b"), ("b3-outside", "exclude")),
            (ITEMS, "tail"): items(("t1", "t1a"), ("t2", "same")),
        }
        self.pending = deque()
        self.calls = []
        self.looping_cursor = False

    def call(self, method, params, callback, client_id):
        self.calls.append((method, params, client_id))
        self.pending.append((method, params, callback))

    def drain(self):
        while self.pending:
            method, params, callback = self.pending.popleft()
            thread = params["threadId"]
            rows = self.threads[(method, thread)][::1 if params["sortDirection"] == "asc" else -1]
            native_prefix = f'{method}:{thread}:{params["sortDirection"]}:'
            cursor = params.get("cursor")
            start = 0 if cursor is None else int(cursor.removeprefix(native_prefix))
            # Enforce an intentionally smaller cap than the requested native page size.
            end = start + min(2, params["limit"])
            if self.looping_cursor and cursor is not None:
                continuation = cursor
            else:
                continuation = native_prefix + str(end) if len(rows) > end else None
            callback(dict(data=rows[start:end], nextCursor=continuation,
                          backwardsCursor="native-only", itemsRevision="native-revision"))


class HistoryPageTests(unittest.TestCase):
    def setUp(self):
        self.native = Native()
        self.chain = (
            Segment("root", "openai", "r2"),
            Segment("branch", "aurelis", "b2"),
            Segment("tail", "openai"),
        )

    def request(self, method=TURNS, chain=None, **params):
        result = []
        page(self.native.call, dict(id=11, method=method, params=dict(threadId="root", **params)),
             self.chain if chain is None else chain, result.append)
        self.native.drain()
        self.assertEqual(len(result), 1)
        return result[0]

    def collect(self, method, direction):
        pages = []
        cursor = None
        while True:
            result = self.request(method, cursor=cursor, sortDirection=direction, limit=2)
            pages.append(result)
            next_cursor = result["nextCursor"]
            if next_cursor is None:
                return pages
            self.assertNotEqual(cursor, next_cursor)
            cursor = next_cursor
            self.assertLess(len(pages), 10)

    def test_both_directions_cross_segments_and_exclude_later_native_turns(self):
        ascending = ["r1", "r2", "b1", "b2", "t1", "t2", "t3"]
        for direction, expected in [("asc", ascending), ("desc", ascending[::-1])]:
            with self.subTest(direction=direction):
                pages = self.collect(TURNS, direction)
                self.assertEqual([row["id"] for p in pages for row in p["data"]], expected)
                self.assertTrue(all(p["itemsRevision"] is None for p in pages))

    def test_reverse_uses_first_emitted_row_as_inclusive_anchor(self):
        first = self.request(sortDirection="desc", limit=2)
        second = self.request(sortDirection="desc", limit=2, cursor=first["nextCursor"])
        reversed_second = self.request(sortDirection="asc", limit=10,
                                       cursor=second["backwardsCursor"])
        self.assertEqual([r["id"] for r in second["data"]], ["t1", "b2"])
        self.assertEqual([r["id"] for r in reversed_second["data"]], ["t1", "t2", "t3"])

    def test_items_bound_to_native_turns_even_if_cutoff_has_no_items(self):
        expected = [("r1", "same"), ("b1", "b1a"), ("b1", "b1b"), ("t1", "t1a"), ("t2", "same")]
        for direction, wanted in [("asc", expected), ("desc", expected[::-1])]:
            with self.subTest(direction=direction):
                pages = self.collect(ITEMS, direction)
                self.assertEqual([(r["turnId"], r["item"]["id"]) for p in pages for r in p["data"]],
                                 wanted)

    def test_preserves_requested_payload_and_never_sends_virtual_cursor_to_native(self):
        first = self.request(sortDirection="desc", limit=1, itemsView="full", deferImages=True)
        self.request(sortDirection="desc", limit=1, cursor=first["nextCursor"],
                     itemsView="summary", deferImages=False)
        full = self.native.calls[0]
        summary = self.native.calls[1]
        self.assertEqual((full[0], full[1]["itemsView"], full[1]["deferImages"]), (TURNS, "full", True))
        self.assertEqual((summary[0], summary[1]["itemsView"], summary[1]["deferImages"]),
                         (TURNS, "summary", False))
        for _, params, client_id in self.native.calls:
            self.assertEqual(client_id, 11)
            self.assertFalse(str(params.get("cursor", "")).startswith("aurelis-history"))

    def test_stale_or_mismatched_cursor_never_reads_native_history(self):
        cursor = self.request(limit=1)["nextCursor"]
        self.native.calls.clear()
        for method, chain in [
            (ITEMS, self.chain),
            (TURNS, (*self.chain[:-1], Segment("new-tail", "openai"))),
        ]:
            with self.subTest(method=method, chain=chain), self.assertRaises(HistoryError):
                self.request(method, chain=chain, cursor=cursor)
        self.assertEqual(self.native.calls, [])

    def test_missing_cutoff_and_looping_native_cursor_refuse_to_return_partial_page(self):
        chain = (Segment("root", "openai", "missing"), *self.chain[1:])
        with self.assertRaisesRegex(HistoryError, "cutoff"):
            self.request(chain=chain, sortDirection="asc")
        self.native.looping_cursor = True
        with self.assertRaisesRegex(HistoryError, "did not advance"):
            self.request(sortDirection="desc")

    def test_empty_segment_and_missing_anchor(self):
        chain = (Segment("root", "openai", ""), *self.chain[1:])
        first = self.request(chain=chain, sortDirection="asc", limit=1)
        self.assertEqual(first["data"][0]["id"], "b1")
        self.assertFalse(any(params["threadId"] == "root" for _, params, _ in self.native.calls))
        self.native.threads[TURNS, "branch"] = turns("b2")
        with self.assertRaisesRegex(HistoryError, "anchor"):
            self.request(chain=chain, sortDirection="asc", cursor=first["nextCursor"])


if __name__ == "__main__":
    unittest.main()
