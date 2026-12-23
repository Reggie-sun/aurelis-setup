"""Tk regression tests for the shared setup progress panel."""
import os
import time
import tkinter as tk
import unittest

from ui_theme import OnboardingProgress


@unittest.skipUnless(os.name == 'nt' or os.environ.get('DISPLAY'), 'needs Tk desktop')
class OnboardingProgressTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.addCleanup(self.root.destroy)
        self.addCleanup(self.root.tk.call, 'tk', 'scaling',
                        self.root.tk.call('tk', 'scaling'))
        self.panel = tk.Frame(self.root)
        self.panel.pack(fill='both', expand=True)
        self.progress = OnboardingProgress(self.panel)
        self.canvas = self.progress.canvas

    def test_stage_copy_fits_supported_sizes_and_scaling(self):
        for scaling, width, height in ((1.33, 420, 260), (2.0, 640, 430)):
            self.root.tk.call('tk', 'scaling', scaling)
            self.root.geometry(f'{width}x{height}')
            self.root.update()
            for stage, (title, _) in self.progress.CONTENT.items():
                self.progress.update_stage(stage, '检查现有设置与独立配置。' * 80)
                self.root.update_idletasks()
                with self.subTest(stage=stage, width=width):
                    labels = [self.canvas.itemcget(item, 'text')
                              for item in self.canvas.find_withtag('copy')]
                    self.assertIn(title, labels)
                    self.assertTrue(any(label.endswith('…') for label in labels))
                    self.assertNotIn('%', ''.join(labels))
                    for item in self.canvas.find_withtag('copy'):
                        x1, y1, x2, y2 = self.canvas.bbox(item)
                        self.assertTrue(0 <= x1 < x2 <= width, (x1, x2))
                        self.assertTrue(0 <= y1 < y2 <= height, (y1, y2))

    def test_animation_stops_when_hidden_and_is_removed_when_destroyed(self):
        self.root.update()
        angle = self.progress._angle
        end = time.monotonic() + .7
        while self.progress._angle == angle and time.monotonic() < end:
            time.sleep(.01)
            self.root.update()
        self.assertNotEqual(self.progress._angle, angle)
        self.panel.pack_forget()
        self.root.update()
        self.assertIsNone(self.progress._timer)
        self.panel.pack(fill='both', expand=True)
        self.root.update()
        timer = self.progress._timer
        self.assertIsNotNone(timer)
        self.panel.destroy()
        self.root.update()
        self.assertNotIn(timer, self.root.tk.splitlist(self.root.tk.call('after', 'info')))

    def test_font_is_released_at_destroy_even_when_callback_keeps_panel_alive(self):
        # A callback cycle can survive until a new worker collects it. Tcl font
        # deletion must already have happened in the owning event loop.
        for close_parent in (False, True):
            with self.subTest(close_parent=close_parent):
                parent = tk.Frame(self.root)
                panel = OnboardingProgress(parent)
                name = str(panel._font)
                self.assertIn(name, self.root.tk.call('font', 'names'))
                if close_parent:
                    parent.destroy()
                else:
                    panel.destroy()
                self.assertNotIn(name, self.root.tk.call('font', 'names'))
                self.assertIsNone(panel._timer)
