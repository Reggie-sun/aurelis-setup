"""Read a combined view through the app-server's native history pagination."""

import base64
import binascii
import hashlib
import json

from history_store import HistoryError


TURNS = "thread/turns/list"
ITEMS = "thread/items/list"
CURSOR_PREFIX = "aurelis-history-v1:"
# Fetch in native pages while holding just the requested output and one lookahead.
NATIVE_PAGE_SIZE = 32


def _row_ids(row, method):
    try:
        ids = [row["id"]] if method == TURNS else [row["turnId"], row["item"]["id"]]
    except (KeyError, TypeError):
        raise HistoryError("Native history row is invalid") from None
    if not all(isinstance(part, str) and 0 < len(part) <= 512 for part in ids):
        raise HistoryError("Native history row is invalid")
    return tuple(ids)


def _cursor(scope, direction, thread_id, ids, inclusive):
    raw = json.dumps([scope, direction, thread_id, list(ids), inclusive], separators=(",", ":"))
    return CURSOR_PREFIX + base64.urlsafe_b64encode(raw.encode()).decode()


def _anchor(cursor, scope, direction, method):
    if cursor is None:
        return None
    if not isinstance(cursor, str) or not cursor.startswith(CURSOR_PREFIX) or len(cursor) > 16384:
        raise HistoryError("History cursor is invalid")
    try:
        read_scope, expected_direction, thread_id, ids, inclusive = json.loads(
            base64.b64decode(cursor[len(CURSOR_PREFIX):], altchars=b"-_", validate=True)
        )
        if (read_scope != scope or expected_direction != direction
                or not isinstance(thread_id, str) or not isinstance(ids, list)
                or len(ids) != (1 if method == TURNS else 2)
                or not all(isinstance(part, str) and 0 < len(part) <= 512 for part in ids)
                or type(inclusive) is not bool):
            raise ValueError
    except (ValueError, TypeError, RecursionError, binascii.Error):
        raise HistoryError("History cursor is invalid") from None
    return thread_id, tuple(ids), inclusive


def _pages(call, method, params, client_id, accept, finished):
    visited = set()

    def receive(result):
        if not isinstance(result, dict) or not isinstance(result.get("data"), list):
            raise HistoryError("Native history page is invalid")
        cursor = result.get("nextCursor")
        if cursor is not None:
            if not isinstance(cursor, str) or not cursor or cursor in visited:
                raise HistoryError("Native history cursor did not advance")
            visited.add(cursor)
        if not accept(result):
            return
        if cursor is None:
            finished()
        else:
            call(method, dict(params, cursor=cursor), receive, client_id)

    call(method, params, receive, client_id)


def page(call, msg, chain, done):
    """Resolve virtual cursors against verified segments using only read operations."""
    method = msg["method"]
    params = dict(msg["params"])
    client_id = msg["id"]
    if (method not in (TURNS, ITEMS) or not chain or chain[0].thread_id != params.get("threadId")
            or (method == ITEMS and params.get("turnId") is not None)):
        raise HistoryError("History page target is invalid")

    native_default = "desc" if method == TURNS else "asc"
    direction = params.pop("sortDirection", None)
    direction = native_default if direction is None else direction
    if direction not in ("asc", "desc"):
        raise HistoryError("History direction is invalid")
    reverse = "asc" if direction == "desc" else "desc"

    limit = params.pop("limit", None)
    if limit is not None and (type(limit) is not int or limit < 0 or limit > 2**32 - 1):
        raise HistoryError("History page size is invalid")
    # Match the native turn and item limits on the supported app-server.
    size = 25 if limit is None else max(1, min(limit, 100))

    cursor = params.pop("cursor", None)
    scope = hashlib.sha256(json.dumps([method, chain]).encode()).hexdigest()
    anchor = _anchor(cursor, scope, direction, method)
    ordered = list(chain if direction == "asc" else reversed(chain))
    if anchor is not None:
        start_at = next((i for i, segment in enumerate(ordered) if segment.thread_id == anchor[0]), None)
        if start_at is None:
            raise HistoryError("History cursor thread is missing")
        ordered = ordered[start_at:]
    segments = iter(ordered)
    output = []
    first_result = None

    def finish(more=False):
        if anchor is not None:
            raise HistoryError("History cursor anchor is missing")
        result = dict(first_result or {})
        result.update(data=[row for _, _, row in output], nextCursor=None, backwardsCursor=None)
        if method == TURNS:
            # A native revision describes a single rollout. It cannot validate a combined page.
            result["itemsRevision"] = None
        if output:
            first_thread, first_ids, _ = output[0]
            result["backwardsCursor"] = _cursor(scope, reverse, first_thread, first_ids, True)
            if more:
                last_thread, last_ids, _ = output[-1]
                result["nextCursor"] = _cursor(scope, direction, last_thread, last_ids, False)
        done(result)

    def next_segment():
        segment = next(segments, None)
        while segment is not None and segment.cutoff == "":
            segment = next(segments, None)
        if segment is None:
            return finish()
        thread_id = segment.thread_id
        native_params = dict(params, threadId=thread_id, sortDirection=direction, limit=NATIVE_PAGE_SIZE)
        segment_ids = set()

        def read_rows(allowed):
            def accept(result):
                nonlocal anchor, first_result
                if first_result is None:
                    first_result = result
                for row in result["data"]:
                    ids = _row_ids(row, method)
                    if allowed is not None and ids[0] not in allowed:
                        if direction == "asc" and method == TURNS:
                            return conclude_segment()
                        continue
                    if ids in segment_ids:
                        raise HistoryError("Native history contains a duplicate row")
                    segment_ids.add(ids)
                    if anchor is not None:
                        if ids != anchor[1]:
                            continue
                        inclusive = anchor[2]
                        anchor = None
                        if not inclusive:
                            continue
                    if len(output) == size:
                        finish(more=True)
                        return False
                    output.append((thread_id, ids, row))
                return True

            _pages(call, method, native_params, client_id, accept, conclude_segment)

        def conclude_segment():
            if anchor is not None:
                raise HistoryError("History cursor anchor is missing")
            next_segment()
            return False

        if segment.cutoff is None:
            return read_rows(None)

        # A closed segment may have newer native activity, and the cutoff turn
        # can have zero items. Verify the turn prefix before returning any rows.
        allowed = set()

        def headers(result):
            for row in result["data"]:
                turn_id, = _row_ids(row, TURNS)
                if turn_id in allowed:
                    raise HistoryError("Native history contains a duplicate turn")
                allowed.add(turn_id)
                if turn_id == segment.cutoff:
                    read_rows(allowed)
                    return False
            return True

        def missing_cutoff():
            raise HistoryError("History segment cutoff is missing")

        _pages(call, TURNS, dict(threadId=thread_id, sortDirection="asc",
               itemsView="notLoaded", limit=NATIVE_PAGE_SIZE), client_id, headers, missing_cutoff)

    return next_segment()
