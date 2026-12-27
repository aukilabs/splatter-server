"""Offline coverage for the optional previews after COLMAP conversion."""

import math
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import cv2
import numpy as np
from plyfile import PlyData, PlyElement

import splat_preview as preview
from splatter_pipeline import render_colmap_previews


def fixture(path):
    fields = ("x y z f_dc_0 f_dc_1 f_dc_2 opacity scale_0 scale_1 scale_2 "
              "rot_0 rot_1 rot_2 rot_3").split()
    data = np.zeros(3, dtype=[(k, "f4") for k in fields])
    data["x"] = [-1, 0, 1]
    data["z"] = [0, 1, -1]
    data["f_dc_0"] = [-1.5, 0, 1.5]
    data["rot_0"] = 1
    data["scale_0"] = math.log(0.15)
    data["scale_1"] = data["scale_2"] = math.log(0.03)
    data["opacity"] = 6
    PlyData([PlyElement.describe(data, "vertex")]).write(str(path))


class PreviewTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "model.ply"
        fixture(self.source)

    def test_camera_looks_down_from_positive_y_and_frames_the_entire_orbit(self):
        view = preview.camera(0, math.pi / 2)
        np.testing.assert_allclose(view[2], [0, 1, 0], atol=1e-6)
        scene = preview.load_scene(self.source)
        elevation = math.radians(35)
        zoom = preview.framing(scene, 1280, 720, elevation)
        for angle in np.linspace(0, math.tau, preview.FRAMES, endpoint=False):
            view = preview.camera(angle, elevation)
            np.testing.assert_allclose(view @ view.T, np.eye(3), atol=1e-6)
            points, axes = preview.project(scene, view, zoom)
            bounds = np.abs(points[:, :2]) + 3 * np.linalg.norm(axes, axis=2)
            self.assertTrue((bounds < [640, 360]).all())

    def test_nearest_splat_wins_and_anisotropic_axes_survive_projection(self):
        # The near (red) splat comes first in file order.
        xyz = np.array([[0, 0, 1], [0, 0, -1]], dtype=np.float32)
        axes = np.array([np.diag([0.3, 0.02, 0.02])] * 2, dtype=np.float32)
        colours = np.array([[0, 0, 255, 1], [255, 0, 0, 1]], dtype=np.float32)
        image = preview.render((xyz, axes, colours), 128, 128, 0)(0)
        self.assertEqual(image[64, 64].tolist(), [0, 0, 255])
        self.assertGreater(image[64, 74, 2], image[74, 64, 2])

    def test_encoding_failure_keeps_stills_and_never_publishes_partial_video(self):
        def broken_encoder(scene, path):
            path.write_bytes(b"incomplete")
            raise BrokenPipeError("encoder stopped")

        with tempfile.TemporaryDirectory(dir=self.root) as staging, \
                patch.object(preview, "orbit", broken_encoder):
            preview.previews(self.source, Path(staging))
        for name in ("preview_top.jpg", "preview_angle.jpg"):
            image = cv2.imread(str(self.root / name))
            self.assertEqual(image.shape, (1024, 1024, 3))
            self.assertGreater(np.ptp(image), 100)
        self.assertFalse((self.root / "preview.mp4").exists())

    def test_timeout_does_not_reuse_a_stale_preview_or_touch_the_splat(self):
        product = self.root / "splat_rot.splat"
        product.write_bytes(b"required")
        (self.root / "preview.mp4").write_bytes(b"stale")
        with patch("splatter_pipeline.subprocess.run",
                   side_effect=subprocess.TimeoutExpired("worker", 300)):
            self.assertEqual(render_colmap_previews(self.source), [])
        self.assertEqual(set(self.root.iterdir()), {self.source, product})
        self.assertEqual(product.read_bytes(), b"required")

    @unittest.skipUnless(shutil.which("ffmpeg"), "requires ffmpeg with libx264")
    def test_real_encoder_produces_a_playable_fast_start_orbit(self):
        files = render_colmap_previews(self.source)
        self.assertEqual([Path(p).name for p in files],
                         ["preview_top.jpg", "preview_angle.jpg", "preview.mp4"])
        video = Path(files[-1])
        raw = video.read_bytes()
        self.assertLess(raw.index(b"moov"), raw.index(b"mdat"))
        self.assertIn(b"avc1", raw)
        capture = cv2.VideoCapture(str(video))
        self.addCleanup(capture.release)
        self.assertAlmostEqual(capture.get(cv2.CAP_PROP_FPS), 30)
        for index in range(180):
            ok, frame = capture.read()
            self.assertTrue(ok, index)
            self.assertEqual(frame.shape, (720, 1280, 3))
            if index == 0:
                first = frame
            if index == 90:
                self.assertFalse(np.array_equal(first, frame))
        self.assertFalse(capture.read()[0])
        self.assertEqual(set(self.root.iterdir()), {self.source, *map(Path, files)})
