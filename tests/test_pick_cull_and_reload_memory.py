# -*- coding: utf-8 -*-
"""
計測のクリックの速さ（候補のふるい）と、続けて開くときのメモリ（QA_REPORT §6 の 13 と 20 (e)。2026-12-18）

利用者の依頼「一旦 4, 5」（手作業の重い所の残り・大きなファイルを続けて開くときのメモリ）から:
- 計測のクリックは、表示している点の全部を画面へ映していた（5,490 万点で約 1.4 秒）。クリックの近くの区画だけを調べる
- 別のファイルを開くとき、新しい点群の読み込みが終わるまで前の点群を持ち続け、2 つぶんのメモリを使っていた

守ること:
- 拾う点は、全部を調べたときと同じ（消した・戻したあとも）
- 前の点群を先に閉じるのは、合わせると収まらない見込みのときだけ（収まるなら、今までどおり。中止すれば前の点群が残る）
- 裏の処理は、終わったら引数（点群の座標）を手放す
"""
import gc
import os
import sys
import unittest
import weakref

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.settings_sandbox import use_sandbox_settings  # noqa: E402

use_sandbox_settings()  # この PC の本番アプリの保存設定を、テストで書き換えない

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from core.sysinfo import MB  # noqa: E402
from gui import load_guard as LG  # noqa: E402
from gui.select_cull import CULL_BLOCK, CULL_MIN_POINTS  # noqa: E402
from gui.worker_thread import FunctionWorker  # noqa: E402
from tests.test_load_guard import BIG_PC, _WinCase  # noqa: E402

_APP = QApplication.instance() or QApplication(sys.argv)


class TestPickCull(unittest.TestCase):
    def setUp(self):
        from gui.gl_viewer import PointCloudViewer

        self.v = PointCloudViewer()
        self.v.resize(800, 600)
        self.v.show()
        self._pump()
        # 4m × 3m の面 12 万点（行の順）+ その上 1m に浮いた小さな面（奥と手前がある場面）
        gx, gy = np.meshgrid(np.arange(400) * 0.01, np.arange(300) * 0.01)
        floor = np.column_stack([gx.ravel(), gy.ravel(), np.zeros(gx.size)])
        bx, by = np.meshgrid(1.0 + np.arange(100) * 0.01, 1.0 + np.arange(100) * 0.01)
        box = np.column_stack([bx.ravel(), by.ravel(), np.ones(bx.size)])
        self.pts = np.vstack([floor, box]).astype(np.float64)
        self.assertGreater(len(self.pts), CULL_MIN_POINTS)
        self.v.set_point_cloud(self.pts.copy(), None, None)
        self.v.set_point_budget(0)          # 全点表示
        self._pump()

    def tearDown(self):
        self.v.close()
        self.v.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        self._pump()

    def _pump(self, n=6):
        for _ in range(n):
            QApplication.processEvents()

    def _pick_both(self, pos):
        """ふるって拾った結果と、全部を調べて拾った結果"""
        v = self.v
        fast = v._pick_nearest_point(pos)
        fast_px = v.last_pick_px
        orig = v._display_candidates_near
        v._display_candidates_near = lambda *a: None
        try:
            slow = v._pick_nearest_point(pos)
            slow_px = v.last_pick_px
        finally:
            v._display_candidates_near = orig
        return fast, fast_px, slow, slow_px

    def _assert_same(self, pos, msg=""):
        fast, fast_px, slow, slow_px = self._pick_both(pos)
        self.assertEqual(fast is None, slow is None, f"{msg} {pos}")
        if fast is not None:
            np.testing.assert_array_equal(fast[0], slow[0], f"{msg} {pos}")
            np.testing.assert_array_equal(fast[1], slow[1], f"{msg} {pos}")
            self.assertEqual(fast_px, slow_px)
        return fast

    def test_candidates_are_a_small_superset(self):
        v = self.v
        v.set_view_top()
        self._pump()
        sub = v._display_candidates_near(380, 420, 280, 320)
        self.assertIsNotNone(sub, "12 万点なら、ふるう")
        self.assertLess(len(sub), len(v.display_points) // 2, "調べる点が減っている")
        sx, sy, vz = v._project_to_screen(v.display_points)
        inside = np.flatnonzero(vz & (sx >= 380) & (sx <= 420) & (sy >= 280) & (sy <= 320))
        self.assertGreater(len(inside), 0)
        self.assertTrue(np.isin(inside, sub).all(), "四角の中の点を、1 つも落とさない")
        self.assertTrue((np.diff(sub) > 0).all())

    def test_pick_is_the_same_as_checking_every_point(self):
        v = self.v
        rng = np.random.default_rng(1)
        hits = 0
        for view in (v.set_view_top, v.set_view_front, v.set_view_side, v.reset_view):
            view()
            self._pump()
            for _ in range(25):
                pos = QPoint(int(rng.integers(0, 800)), int(rng.integers(0, 600)))
                hits += self._assert_same(pos, view.__name__) is not None
        self.assertGreaterEqual(hits, 10, "点のある所も、無い所も試している")

    def test_pick_stays_right_after_delete_and_restore(self):
        """消す・戻す（表示の部分更新）のあとも、区画の箱が合っている"""
        v = self.v
        v.set_view_top()
        self._pump()
        sx, sy, _ = v._project_to_screen(v.display_points)
        target = int(np.argmin((sx - 400) ** 2 + (sy - 300) ** 2))
        pos = QPoint(int(sx[target]), int(sy[target]))
        self._assert_same(pos, "消す前")
        boxes_before = v._display_boxes
        self.assertIsNotNone(boxes_before)
        # クリックした所のまわり 2,000 点（区画の境目をまたぐ）を消す
        idx = np.arange(max(0, v.display_orig_indices[target] - 1000), v.display_orig_indices[target] + 1000, dtype=np.int64)
        v.move_indices_to_noise(idx)
        self._pump()
        self.assertIs(v._display_boxes, boxes_before, "部分更新なら、変わった区画の箱だけを作り直す")
        for dx in (-60, -20, 0, 20, 60):
            self._assert_same(QPoint(pos.x() + dx, pos.y()), "消したあと")
        got = v._pick_nearest_point(pos, max_px=3.0)
        if got is not None:
            self.assertFalse(np.any(np.all(np.isclose(self.pts[idx], got[1]), axis=1)), "消した点は拾わない")
        v.restore_indices_to_normal(idx)
        self._pump()
        for dx in (-60, -20, 0, 20, 60):
            self._assert_same(QPoint(pos.x() + dx, pos.y()), "戻したあと")
        lo, hi = v._display_boxes[1], v._display_boxes[2]
        from gui.select_cull import block_boxes_of

        want_lo, want_hi = block_boxes_of(v.display_points, CULL_BLOCK)
        np.testing.assert_array_equal(lo, want_lo)
        np.testing.assert_array_equal(hi, want_hi)

    def test_small_cloud_is_not_culled(self):
        v = self.v
        v.set_point_cloud(self.pts[:5000].copy(), None, None)
        self._pump()
        self.assertIsNone(v._display_candidates_near(0, 10, 0, 10))
        self._assert_same(QPoint(400, 300))


class TestMoveSelectionToNoise(unittest.TestCase):
    """選んでいる点を消す近道（色の作り直しが 1 回）は、今までの 2 段（移す → 選択を外す）と同じ結果になる"""

    def _viewer(self, colors=True):
        from gui.gl_viewer import PointCloudViewer

        v = PointCloudViewer()
        v.resize(640, 480)
        v.show()
        rng = np.random.default_rng(4)
        pts = rng.uniform(0, 5, (40_000, 3))
        cols = rng.uniform(0, 1, (40_000, 3)).astype(np.float32) if colors else None
        v.set_point_cloud(pts, cols, None)
        v.set_point_budget(0)
        for _ in range(6):
            QApplication.processEvents()
        return v

    def _close(self, *viewers):
        for v in viewers:
            v.close()
            v.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def _same_state(self, a, b, msg):
        np.testing.assert_array_equal(a.layer_ids, b.layer_ids, msg)
        np.testing.assert_array_equal(a.active_colors, b.active_colors, msg)
        self.assertEqual(len(a.selected_indices), 0)
        self.assertEqual(len(a._colored_selection), 0)
        shown_a = np.unique(a.display_orig_indices)
        shown_b = np.unique(b.display_orig_indices)
        np.testing.assert_array_equal(shown_a, shown_b, msg)
        np.testing.assert_array_equal(a.display_colors[np.searchsorted(a.display_orig_indices, shown_a)],
                                      b.display_colors[np.searchsorted(b.display_orig_indices, shown_b)], msg)
        a.validate_invariants()

    def test_same_as_move_then_clear(self):
        for label, sel in (("少し", np.arange(100, 900)), ("たくさん（全部を作り直す道）", np.arange(0, 30_000))):
            a, b = self._viewer(), self._viewer()
            try:
                for v in (a, b):
                    v._apply_selection_with_modifiers(sel.astype(np.int64), "テスト", Qt.NoModifier)
                self.assertEqual(a.move_selection_to_noise(), len(sel))
                b.move_indices_to_noise(b.selected_indices)
                b.clear_selection()
                self._same_state(a, b, label)
            finally:
                self._close(a, b)

    def test_points_in_a_locked_layer_stay_and_lose_the_highlight(self):
        a, b = self._viewer(), self._viewer()
        try:
            sel = np.arange(200, 1200, dtype=np.int64)
            for v in (a, b):
                v.add_custom_layer("守る", layer_id=5)
                v.move_indices_to_layer(np.arange(500, 700, dtype=np.int64), 5)
                v._apply_selection_with_modifiers(sel, "テスト", Qt.NoModifier)
                v.layers[5].locked = True      # 選んだあとでロックした（選択に、守られた点が混じっている）
            self.assertEqual(a.move_selection_to_noise(), 800)
            b.move_indices_to_noise(b.selected_indices)
            b.clear_selection()
            self._same_state(a, b, "ロック中の点は移らず、黄色も残らない")
            self.assertTrue((a.layer_ids[500:700] == 5).all())
        finally:
            self._close(a, b)

    def test_nothing_selected(self):
        v = self._viewer()
        try:
            self.assertEqual(v.move_selection_to_noise(), 0)
        finally:
            self._close(v)


class TestFunctionWorkerReleasesInputs(unittest.TestCase):
    def test_arguments_are_dropped_when_done(self):
        big = np.zeros(1000)
        ref = weakref.ref(big)
        got = []
        w = FunctionWorker(lambda a, k=None: float(a.sum()), big, k=big)
        w.finished_success.connect(got.append)
        del big
        w.run()
        gc.collect()
        self.assertEqual(got, [0.0])
        self.assertIsNone(ref(), "終わったワーカーが、点群の座標を持ち続けない")

    def test_arguments_are_dropped_on_error_and_cancel(self):
        for kind in ("error", "cancel"):
            big = np.zeros(1000)
            ref = weakref.ref(big)

            def work(a, kind=kind):
                if kind == "error":
                    raise ValueError("boom")
                raise InterruptedError()

            w = FunctionWorker(work, big)
            del big
            w.run()
            gc.collect()
            self.assertIsNone(ref(), kind)


class TestReleasePreviousCloud(_WinCase):
    """続けて開くとき: 前の点群と合わせると収まらない見込みのときだけ、前を先に閉じる"""

    def _open(self, path):
        self.win.input_edit.setText(path)
        self.assertIsNot(self.win._load_file_to_viewer(path), False)
        self._wait_load()

    def test_held_bytes_counts_each_array_once(self):
        win = self.win
        self.assertEqual(LG.held_cloud_bytes(win), 0)
        self._open(self.path)
        held = LG.held_cloud_bytes(win)
        n = self._n_loaded()
        self.assertGreater(held, n * 60, "座標・色・レイヤーなどを数えている")
        self.assertLess(held, n * 400, "同じ配列を、何度も数えていない")

    def test_fits_together_keeps_the_previous_cloud(self):
        self._open(self.small)
        lim = LG.resolve_load_limit(self.win, self.path)
        self.assertFalse(lim.release_previous)
        self.assertEqual(lim.note, "")

    def test_too_big_together_releases_first(self):
        win = self.win
        self._open(self.path)                    # 20 万点（見込み 約 39MB）
        n_first = self._n_loaded()
        held = LG.held_cloud_bytes(win)
        # 新しい点群だけなら収まるが、前の点群と合わせると収まらない PC（使える量 = 載っている量の半分）
        need_mb = 39
        total = int((need_mb + held / MB / 2 + 4) * 2) * MB
        LG.HOOKS.memory_status = lambda: (total, total // 2)
        lim = LG.resolve_load_limit(win, self.path)
        self.assertFalse(lim.cancelled)
        self.assertTrue(lim.release_previous)
        self.assertIn("読み込みの前に閉じます", lim.note)
        self.assertIn("中止しても、前の点群には戻りません", lim.note)
        self.assertEqual(self.asked, [], "確認の窓は出さない（いつもの設定で、2 つ目のファイルのたびに聞かない）")
        # 実際に開く: 始める前に、前の点群が閉じられる
        seen = []
        orig = LG.release_previous_cloud

        def spy(w, note=""):
            orig(w, note)
            seen.append((w.viewer.points_raw is None, len(w.current_scans), LG.held_cloud_bytes(w)))

        import gui.main_window as MW

        MW.release_previous_cloud = spy
        try:
            self._open(self.path)
        finally:
            MW.release_previous_cloud = orig
        self.assertEqual(seen, [(True, 0, 0)], "読み込みを始める前に、前の点群を手放している")
        self.assertEqual(self._n_loaded(), n_first, "そのあと、新しい点群が開いている")
        self.assertIn("読み込みの前に閉じます", win.log_text.toPlainText())

    def test_nothing_open_never_releases(self):
        LG.HOOKS.memory_status = lambda: BIG_PC
        lim = LG.resolve_load_limit(self.win, self.path)
        self.assertFalse(lim.release_previous)


if __name__ == "__main__":
    unittest.main()
