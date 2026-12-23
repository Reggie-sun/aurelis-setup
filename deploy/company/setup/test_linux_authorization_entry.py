"""Linux masked authorization fields must support replacing text before submit."""
import gc
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import linux_setup
from engine import SetupError, prepare_unified
import unified_access

FIXTURE = 'fixture-authorized-code'


def widgets(parent):
    yield parent
    for child in parent.winfo_children():
        yield from widgets(child)


def replace_by_paste(root, entry, old):
    entry.insert(0, old)
    root.update()
    entry.focus_force()
    root.update()
    if root.focus_get() != entry:
        raise AssertionError('authorization field does not have focus')
    root.clipboard_clear()
    root.clipboard_append(FIXTURE)
    entry.event_generate('<Control-a>')
    entry.event_generate('<<Paste>>')


@unittest.skipUnless(sys.platform.startswith('linux') and os.getenv('DISPLAY'), 'needs Linux Tk desktop')
class AuthorizationEntryTests(unittest.TestCase):
    def setUp(self):
        gc.collect()
        self.previous_umask = os.umask(0o077)
        self.addCleanup(os.umask, self.previous_umask)

    def run_ui(self, ui, inspect):
        import tkinter as tk

        real_tk = tk.Tk
        errors = []

        def make_root():
            root = real_tk()

            def close():
                for callback in root.tk.splitlist(root.tk.call('after', 'info')):
                    root.after_cancel(callback)
                root.destroy()

            def poll():
                try:
                    if not inspect(root, close) and root.winfo_exists():
                        root.after(20, poll)
                except Exception as exc:
                    errors.append(exc)
                    close()

            root.after(20, poll)
            root.after(4000, lambda: (errors.append(AssertionError('expected screen did not open')), close()))
            return root

        with patch.object(tk, 'Tk', side_effect=make_root):
            result = ui()
        if errors:
            raise errors[0]
        return result

    def test_linux_paste_respects_selection_and_preserves_primary(self):
        import tkinter as tk
        from tkinter import ttk
        import ui_theme

        root = tk.Tk()
        self.addCleanup(root.destroy)
        entry = ttk.Entry(root, show='●')
        ui_theme.bind_authorization_select_all(entry)
        entry.pack()
        root.update()
        entry.focus_force()
        root.update()
        root.selection_handle(lambda offset, length: 'original'[int(offset):int(offset)+int(length)])
        root.selection_own()
        root.clipboard_clear()
        root.clipboard_append('new')
        entry.event_generate('<<Paste>>')
        self.assertEqual(entry.get(), 'new')
        entry.selection_range(1, 2)
        entry.event_generate('<<Paste>>')
        self.assertEqual(entry.get(), 'nneww')
        entry.event_generate('<Control-a>')
        self.assertEqual(root.selection_get(), 'original')
        root.clipboard_clear()
        entry.event_generate('<<Paste>>')
        self.assertEqual(entry.get(), 'nneww')
        root.clipboard_append('other')
        for state in ('disabled', 'readonly'):
            entry.configure(state=state)
            entry.event_generate('<Control-a>')
            entry.event_generate('<<Paste>>')
            self.assertEqual(entry.get(), 'nneww')

    def test_first_codex_app_setup_receives_only_pasted_authorization(self):
        from tkinter import ttk

        def choose_key(root, _close):
            controls = list(widgets(root))
            entry = next(w for w in controls if isinstance(w, ttk.Entry))
            submit = next(w for w in controls if isinstance(w, ttk.Button) and w['text'] == '一键接入')
            replace_by_paste(root, entry, 'Z')
            submit.invoke()
            return True

        with patch.object(unified_access, '_clock_check_worker'), \
                patch.object(unified_access, 'resolve_dynamic_line', return_value='unified'):
            line, key = self.run_ui(lambda: unified_access.choose({'unified': (None, {})}, {}), choose_key)
        self.assertEqual(line, 'unified')

        timeline = []

        def catalog(path, credential):
            timeline.append(('authenticate', path, credential))
            if credential != FIXTURE:
                raise SetupError('AUTH_DENIED', http_status=401)
            return {'data': [{'id': 'fixture-gpt', 'supported_endpoint_types': ['openai-response']}]}

        def setup(_merge, supplied, *, selected_clients, preserve_unselected, **_kwargs):
            prepare_unified(supplied, fetch=catalog, probe_v1beta=False)
            timeline.append(('configure', selected_clients, preserve_unselected))
            return [], []

        self.run_codex_ui(key, setup)
        self.assertEqual(timeline, [
            ('authenticate', '/v1/models', FIXTURE),
            ('configure', ('chatgpt',), True),
        ])

    def test_reenter_replaces_old_text_without_replaying_authentication(self):
        import tkinter as tk
        from tkinter import ttk

        used = []

        def setup(_merge, supplied, *, selected_clients, **_kwargs):
            used.append((selected_clients, supplied))
            if supplied != FIXTURE:
                raise SetupError('AUTH_DENIED', http_status=401)
            return [], []

        def recover(root, controls, close):
            if reenter := controls.get('重新输入授权码'):
                if len(used) > 1:
                    close()
                    return True
                else:
                    reenter.invoke()
                return False
            if submit := controls.get('继续配置'):
                entry = next(w for w in widgets(root) if isinstance(w, (tk.Entry, ttk.Entry)))
                replace_by_paste(root, entry, 'obsolete-fixture-code')
                submit.invoke()
            return False

        self.run_codex_ui('obsolete-fixture-code', setup, recover)
        self.assertEqual(used, [(('chatgpt',), 'obsolete-fixture-code'), (('chatgpt',), FIXTURE)])

    def run_codex_ui(self, key, setup, recover=None):
        import tkinter as tk
        from app_center import render as real_render
        configured = {}

        def choose_app(parent, rows, *, on_apply, **kwargs):
            frame = real_render(parent, rows, on_apply=on_apply, **kwargs)
            parent.after_idle(on_apply, ['chatgpt'])
            return frame

        def configure(*args, selected_clients, **kwargs):
            result = setup(*args, selected_clients=selected_clients, **kwargs)
            configured.update(dict.fromkeys(selected_clients))
            return result

        def inspect(root, close):
            controls = {w.cget('text'): w for w in widgets(root) if isinstance(w, (tk.Label, tk.Button))}
            if '配置已完成，可以打开客户端使用' in controls or ('接入未完成' in controls and recover is None):
                close()
                return True
            return recover(root, controls, close) if recover is not None else False

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(Path, 'home', return_value=Path(directory)), \
                patch.object(sys, 'argv', ['setup.pyz']), \
                patch('app_center.render', side_effect=choose_app), \
                patch.object(linux_setup, 'detect', return_value={'chatgpt': '/usr/bin/chatgpt'}), \
                patch.object(linux_setup.LinuxFleet, 'clients', side_effect=configured.copy), \
                patch.object(linux_setup.LinuxFleet, 'setup', side_effect=configure), \
                patch.object(linux_setup, 'get_json', Mock(side_effect=AssertionError('unexpected network'))):
            result = self.run_ui(lambda: linux_setup.main('unified', None, {}, unified=True, initial_key=key),
                                 inspect)
        self.assertEqual(result, 0)
