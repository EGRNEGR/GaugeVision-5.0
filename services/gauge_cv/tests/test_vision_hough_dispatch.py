import unittest
from unittest.mock import patch

import numpy as np

from app import multigauge, vision


class HoughDispatchTests(unittest.TestCase):
    def setUp(self):
        self.frame = np.zeros((480, 640, 3), np.uint8)
        self.ellipse = (300., 220., 110., 125., 12., .8)
        patcher = patch.object(vision, "_ellipse_candidates", return_value=[self.ellipse])
        self.ellipses = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(vision.cv2, "HoughCircles",
                               return_value=np.array([[[300., 220., 110.]]], np.float32))
        self.hough = patcher.start()
        self.addCleanup(patcher.stop)

    def locate(self, bbox):
        with patch.object(vision, "_yolo_gauge_bbox", return_value=bbox):
            return vision.detect_dial(self.frame)

    def test_agreeing_yolo_ellipse_has_fixed_score_and_geometry(self):
        result = self.locate((185, 95, 230, 250))
        self.assertEqual((result.source, result.score), ("yolo+ellipse", 0.97))
        np.testing.assert_array_equal(
            result.matrix, vision.roi_from_ellipse(*self.ellipse[:5], score=0.97, source="yolo+ellipse").matrix,
        )
        self.hough.assert_not_called()

    def test_fragment_still_uses_circle_confirmation(self):
        for circles, score in ((self.hough.return_value, 0.95), (None, 0.90)):
            with self.subTest(score=score):
                self.hough.return_value = circles
                result = self.locate((290, 215, 20, 20))
                self.assertEqual((result.source, result.score), ("ellipse", score))
        self.assertEqual(self.hough.call_count, 2)

    def test_unrelated_ellipse_yields_yolo_fallback_without_hough(self):
        self.ellipses.side_effect = [[self.ellipse], []]
        result = self.locate((0, 0, 90, 90))
        self.assertEqual((result.source, result.score), ("yolo", 0.90))
        self.hough.assert_not_called()

    def test_hough_confirms_contour_if_yolo_missing(self):
        result = self.locate(None)
        self.assertEqual((result.source, result.score), ("ellipse", 0.95))
        self.hough.assert_called_once()

    def test_missing_contour_preserves_circle_candidate(self):
        self.ellipses.return_value = []
        result = self.locate(None)
        self.assertEqual((result.source, result.score, result.axes), ("opencv", 0.6, (110., 110.)))
        self.hough.assert_called_once()

    def test_multi_dial_discovery_reuses_full_frame_contours(self):
        self.ellipses.return_value.append((540., 210., 60., 63., 0., .4))
        with patch.object(vision, "_yolo_gauge_bbox", return_value=(185, 95, 230, 250)):
            found = vision.detect_all_dials(self.frame)
        self.assertEqual([roi.center for roi in found], [(300., 220.), (540., 210.)])
        self.ellipses.assert_called_once()
        self.hough.assert_not_called()

    def test_multi_yolo_crop_uses_geometry_without_contour_score(self):
        self.ellipses.return_value = [(145., 145., 100., 110., 12., .8)]
        result = multigauge._refine_in_box(self.frame, (180, 90, 240, 240))
        self.assertEqual((result.source, result.score), ("yolo+ellipse", 0.97))
        self.hough.assert_not_called()

    def test_multi_local_search_preserves_contour_score(self):
        expected = vision.roi_from_ellipse(300., 220., 110., 125., 12., score=0.97, source="test")
        self.ellipses.return_value = [(153., 153., 110., 125., 12., .8)]
        self.hough.return_value = np.array([[[153., 153., 110.]]], np.float32)
        result = multigauge.local_dial_search(self.frame, expected)
        self.assertIsNotNone(result)
        self.assertEqual(result.score, 0.76)
        self.hough.assert_called_once()
