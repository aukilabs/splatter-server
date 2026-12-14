"""CPU-only tests for the optional COLMAP preview."""

import math
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
from plyfile import PlyData, PlyElement

import splat_preview as preview
from splatter_pipeline import _try_preview


def write_scene(path, opacity=3):
    fields = ("x y z scale_0 scale_1 scale_2 rot_0 rot_1 rot_2 rot_3 "
              "f_dc_0 f_dc_1 f_dc_2 opacity").split()
    vertices = np.zeros(3, dtype=[(name, "f4") for name in fields])
    vertices["x"] = [5.0, 5.2, 4.8]
    vertices["y"] = [-1.0, -0.5, -1.5]
    vertices["z"] = [3.2, 3.0, 3.5]
    vertices["rot_0"] = 1
    for i, size in enumerate([0.22, 0.13, 0.08]):
        vertices[f"scale_{i}"] = math.log(size)
        vertices[f"f_dc_{i}"][i] = 1.5
    vertices["opacity"] = opacity
    PlyData([PlyElement.describe(vertices, "vertex")]).write(str(path))


class PreviewTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ply = self.root / "filtered.ply"
        self.video = self.root / "preview.mp4"

    def test_colmap_camera_y_is_down(self):
        (self.root / "cameras.txt").write_text("1 PINHOLE 640 480 500 500 320 240\n")
        (self.root / "points3D.txt").write_text("")
        for quaternion, up in [
            ("1 0 0 0", [0, -1, 0]),
            ("0.7071067811865476 0 0 -0.7071067811865476", [1, 0, 0]),
            ("0.7071067811865476 0.7071067811865476 0 0", [0, 0, 1]),
        ]:
            (self.root / "images.txt").write_text(f"1 {quaternion} 0 0 3 1 view.jpg\n\n")
            np.testing.assert_allclose(preview.camera_up(self.root), up, atol=1e-10)

    def test_orbit_is_upright_and_loops_at_constant_speed(self):
        for up in (np.array([1., 0., 0.]), np.array([2., 2., -1.]) / 3):
            views = np.array(list(preview.orbit(up, preview.FRAMES)))
            self.assertEqual(len(views), 180)
            np.testing.assert_allclose(np.linalg.det(views), 1.0)
            np.testing.assert_allclose(views[:, 1] @ up, -math.cos(math.radians(35)))
            np.testing.assert_allclose(views[:, 2] @ up, -math.sin(math.radians(35)))
            right = views[:, 0]
            cos_step = (right * np.roll(right, -1, axis=0)).sum(axis=1)
            np.testing.assert_allclose(cos_step, math.cos(math.radians(2)))
            np.testing.assert_allclose(right[0], -right[90], atol=1e-10)

    def test_no_visible_splats(self):
        write_scene(self.ply, opacity=-100)
        with self.assertRaisesRegex(ValueError, "no visible"):
            preview.load_scene(self.ply)

    def test_failure_removes_stale_and_partial_video_but_keeps_splat(self):
        splat = self.root / "splat_rot.splat"
        splat.write_bytes(b"required")
        for error in (subprocess.TimeoutExpired("render", 300),
                      subprocess.CalledProcessError(1, "render"), FileNotFoundError()):
            self.video.write_bytes(b"stale")

            def fail(command, **kwargs):
                Path(command[-1]).write_bytes(b"partial")
                raise error

            with patch("splatter_pipeline.subprocess.run", side_effect=fail), \
                    patch("sys.stderr") as stderr:
                self.assertIsNone(_try_preview(self.ply, self.root))
                stderr.write.assert_called()
            self.assertEqual(list(self.root.iterdir()), [splat])
            self.assertEqual(splat.read_bytes(), b"required")

    @unittest.skipUnless(shutil.which("ffmpeg"), "requires ffmpeg with libx264")
    def test_real_encoder_motion_and_validation(self):
        write_scene(self.ply)
        preview.render(self.ply, np.array([1., 0., 0.]), self.video, width=160, height=90)
        data = self.video.read_bytes()
        self.assertIn(b"avc1", data)
        self.assertLess(data.index(b"moov"), data.index(b"mdat"))
        video = cv2.VideoCapture(str(self.video))
        try:
            self.assertEqual(video.get(cv2.CAP_PROP_FPS), 30)
            self.assertEqual(video.get(cv2.CAP_PROP_FRAME_COUNT), 180)
            _, first = video.read()
            video.set(cv2.CAP_PROP_POS_FRAMES, 90)
            _, opposite = video.read()
            self.assertGreater(cv2.absdiff(first, opposite).mean(), 1)
        finally:
            video.release()
        with self.assertRaisesRegex(ValueError, "incomplete"):
            preview.check_video(self.video, 181, 160, 90)
        self.assertEqual(set(self.root.iterdir()), {self.ply, self.video})

    def test_rejects_an_interior_blank_frame(self):
        image = np.zeros((90, 160, 3), dtype=np.uint8)
        image[:45] = 255
        with patch("splat_preview.cv2.VideoCapture") as capture:
            decoder = capture.return_value
            decoder.get.return_value = 30
            decoder.read.side_effect = [(True, image), (True, image * 0), (True, image)]
            with self.assertRaisesRegex(ValueError, "blank"):
                preview.check_video(self.video, 3, 160, 90)
            decoder.release.assert_called_once()


if __name__ == "__main__":
    unittest.main()
