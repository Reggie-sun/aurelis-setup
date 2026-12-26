"""Join local Codex threads for display. Only native app-server reads hydrate turns."""
import json
import os
from pathlib import Path

from history_pages import page
from history_store import HistoryError, HistoryStore, Segment


def identity():
    home = Path(os.environ['CODEX_HOME'])
    if os.getenv('HANDOFF_FIXTURE') == '1':
        return HistoryStore(home, 'fixture', 'loopback')
    try:
        auth = home / 'auth.json'
        if auth.is_symlink():
            raise HistoryError()
        account = json.loads(auth.read_text(encoding='utf-8-sig'))['tokens']['account_id']
        profile = os.environ['HANDOFF_PROFILE']
        if not isinstance(account, str) or not account or not profile:
            raise HistoryError()
        scope = json.dumps([str(home.resolve()), profile, os.environ['HANDOFF_BASE']])
        return HistoryStore(os.environ['HANDOFF_ROOT'], account, scope)
    except (ValueError, KeyError, TypeError, OSError):
        raise HistoryError() from None


class History:
    def __init__(self, adapter, visible):
        self.adapter = adapter
        self.visible = visible
        self.store = identity()
        self.loaded = {}
        self.pending = {}
        self.generation = {}

    def load(self, view):
        if self.store.scope != identity().scope:
            raise HistoryError()
        return self.store.load(view)

    def guard(self, view):
        chain = self.load(view)
        if chain != self.loaded.get(view, ()):
            raise HistoryError()
        if chain and self.adapter.branch.get(view) != chain[-1].thread_id:
            raise HistoryError()
        return chain

    def stage(self, key, view, current, new):
        old = self.guard(view)
        turns = current['turns']
        cutoff = turns[-1]['id'] if turns else ''
        txn = self.store.stage(
            view, current['cwd'], Segment(current['id'], current['modelProvider'], cutoff),
            Segment(new['id'], new['modelProvider']), old)
        self.pending[key] = (txn, txn.__enter__(), view)

    def settle(self, key, accepted):
        txn, chain, view = self.pending.pop(key)
        if accepted:
            txn.__exit__(None, None, None)
            if self.adapter.branch.get(view) == chain[-1].thread_id:
                self.loaded[view] = chain
        else:
            txn.__exit__(HistoryError, HistoryError(), None)

    def close(self, view):
        self.loaded.pop(view, None)
        self.generation[view] = self.generation.get(view, 0) + 1

    def handle(self, msg):
        params = msg['params']
        view, method, key = params['threadId'], msg['method'], msg['id']
        chain = self.load(view)
        if not chain:
            if view in self.loaded:
                raise HistoryError()
            return False
        if view in self.loaded and chain != self.loaded[view]:
            raise HistoryError()
        cwd = self.store.cwd(view)
        app = self.adapter
        generation = self.generation.get(view, 0)
        all_turns, owners, prefix = [], {}, []
        threads = []
        paged = (method == 'thread/turns/list' or
                 (method == 'thread/items/list' and not params.get('turnId')))
        metadata_only = paged or (method == 'thread/read' and not params.get('includeTurns'))

        def check():
            if self.generation.get(view, 0) != generation or self.load(view) != chain:
                raise HistoryError()

        def reply(result):
            check()
            app.history_reply(key, result)

        def fetch(index):
            segment = chain[index]
            def receive(result):
                thread = result['thread']
                if (thread['id'] != segment.thread_id or thread['cwd'] != cwd
                        or thread['modelProvider'] != segment.provider
                        or segment.provider not in (app.source, 'aurelis')
                        or thread.get('archived')):
                    raise HistoryError()
                turns = thread['turns']
                if not metadata_only and segment.cutoff is not None:
                    # Never include later edits made outside this conversation.
                    if segment.cutoff:
                        stop = next((i for i, t in enumerate(turns)
                                     if t['id'] == segment.cutoff), None)
                        if stop is None:
                            raise HistoryError()
                        turns = turns[:stop + 1]
                        completed = next((t['id'] for t in reversed(turns)
                                          if t['status'] == 'completed'), None)
                        prefix.extend(self.visible(turns, completed))
                    else:
                        turns = []
                for turn in turns:
                    if turn['id'] in owners:
                        raise HistoryError()
                    owners[turn['id']] = segment.thread_id
                all_turns.extend(turns)
                threads.append(thread)
                if index + 1 < len(chain):
                    return fetch(index + 1)
                check()
                finish()
            app.call('thread/read', dict(threadId=segment.thread_id, includeTurns=not metadata_only),
                     receive, key)

        def resume():
            tip = chain[-1]
            if (params.get('history') is not None
                    or params.get('path') not in (None, threads[0].get('path'))
                    or params.get('cwd') not in (None, cwd)
                    or app.owner.get(tip.thread_id, view) != view
                    or view in app.switches.values()):
                raise HistoryError()
            options = dict(params, threadId=tip.thread_id, modelProvider=tip.provider,
                           excludeTurns=True)
            initial = options.pop('initialTurnsPage', None)
            options.pop('path', None)
            model = options.get('model')
            if model and model.startswith('aurelis/'):
                if tip.provider != 'aurelis' or model[8:] not in app.models:
                    raise HistoryError()
                options['model'] = model[8:]
            elif tip.provider == 'aurelis' and (not model or model == threads[0].get('model')):
                # A resume for the visible root may omit the model or repeat
                # the root's default. Native resume otherwise resets the tip.
                saved = threads[-1].get('model')
                if saved in app.models:
                    options['model'] = saved
            app.configure_thread(options)

            def opened(result):
                check()
                current = result['thread']
                if (current['id'] != tip.thread_id or current['cwd'] != cwd
                        or current['modelProvider'] != tip.provider
                        or result['modelProvider'] != tip.provider):
                    raise HistoryError()
                app.providers[tip.thread_id] = tip.provider
                app.branch[view] = tip.thread_id
                app.owner[tip.thread_id] = view
                app.inherited[view] = prefix
                self.loaded[view] = chain
                current.update(id=view, turns=[] if params.get('excludeTurns') else all_turns)
                for field in ('name', 'preview', 'path', 'createdAt'):
                    if field in threads[0]:
                        current[field] = threads[0][field]
                result.update(itemsBackwardsCursor=None, turnsBackwardsCursor=None,
                              itemsRevision=None)
                if initial is not None:
                    request = dict(id=key, method='thread/turns/list',
                                   params=dict(initial, threadId=view))
                    return page(app.call, request, chain,
                                lambda first: reply(dict(result, initialTurnsPage=first)))
                reply(result)
            app.call('thread/resume', options, opened, key)

        def finish():
            if method == 'thread/resume':
                return resume()
            if method == 'thread/read':
                thread = dict(threads[0], turns=all_turns if params.get('includeTurns') else [])
                for field in ('status', 'model', 'modelProvider', 'updatedAt'):
                    if field in threads[-1]:
                        thread[field] = threads[-1][field]
                return reply(dict(thread=thread))
            if paged:
                return page(app.call, msg, chain, reply)
            tid = owners.get(params.get('turnId'))
            if not tid:
                raise HistoryError()
            app.call(method, dict(params, threadId=tid), reply, key)

        fetch(0)
        return True
