"""Preview camera geometry, image contents and independent export failures."""

import math
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import cv2
import numpy as np
from plyfile import PlyData, PlyElement

import splat_preview as preview


class PreviewTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ply = self.root / "filtered.ply"
        fields = ("x y z f_dc_0 f_dc_1 f_dc_2 opacity scale_0 scale_1 scale_2 "
                  "rot_0 rot_1 rot_2 rot_3").split()
        # The red and blue splats coincide in plan. Red is higher along +X.
        points = np.zeros(4, dtype=[(field, "f4") for field in fields])
        points["x"] = [1, -1, 0, 0]
        points["y"] = [0, 0, 1, -1]
        points["z"] = [0, 0, 0.25, -0.25]
        points["opacity"] = 10
        points["rot_0"] = 1
        points["scale_0"] = points["scale_2"] = -3
        points["scale_1"] = -1.8
        points["f_dc_0"] = [2, -2, 1, 0]
        points["f_dc_2"] = [-2, 2, 1, 0]
        PlyData([PlyElement.describe(points, "vertex")]).write(str(self.ply))

    def test_plan_is_orthogonal_and_orders_splats_along_up(self):
        scene = preview._load(self.ply)
        for up, channel in (("+X", 2), ("-X", 0)):
            camera = preview._camera(up, 90, 0)
            np.testing.assert_allclose(camera @ camera.T, np.eye(3), atol=1e-6)
            image = preview._render(scene, camera, (160, 96))
            self.assertGreater(image[48, 80, channel], 250)
            self.assertLess(image[48, 80, 2 - channel], 5)
            self.assertGreater(image[48, 87, channel], image[55, 80, channel])

    def test_invalid_input_is_rejected_before_writing_previews(self):
        data = PlyData.read(str(self.ply), mmap=False)
        data["vertex"]["x"][:] = np.nan
        data.write(str(self.ply))
        with self.assertRaisesRegex(ValueError, "no finite Gaussian"):
            preview.render_previews(self.ply, self.root)
        self.assertEqual(list(self.root.iterdir()), [self.ply])

    def test_rotation_turns_the_long_axis(self):
        data = PlyData.read(str(self.ply), mmap=False)
        data["vertex"]["rot_0"][:] = math.sqrt(0.5)
        data["vertex"]["rot_1"][:] = math.sqrt(0.5)
        data.write(str(self.ply))
        image = preview._render(preview._load(self.ply), preview._camera("+X", 90, 0),
                                (160, 96))
        self.assertLess(image[48, 87, 2], image[55, 80, 2])

    def test_failed_still_and_encoder_leave_only_complete_artifacts(self):
        def fail_encode(scene, up, path, size):
            path.write_bytes(b"partial")
            raise RuntimeError("encoder failed")

        encode = cv2.imencode
        calls = iter([False, True])

        def fail_first(ext, frame):
            return encode(ext, frame) if next(calls) else (False, None)

        with patch.object(preview, "_orbit", fail_encode), patch.object(
            cv2, "imencode", fail_first
        ), self.assertLogs("splat_preview", "WARNING") as warnings:
            result = preview.render_previews(self.ply, self.root, (160, 96))
        self.assertEqual(len(warnings.output), 2)
        self.assertEqual(result, [self.root / "preview_angle.jpg"])
        self.assertEqual(set(self.root.iterdir()), {self.ply, *result})

    @unittest.skipUnless(shutil.which("ffmpeg"), "requires ffmpeg with libx264")
    @patch.dict(os.environ, {"SPLAT_PREVIEW_UP": "+X"})
    def test_real_encoders(self):
        top, angle, movie = preview.render_previews(self.ply, self.root, (160, 96))
        images = [cv2.imdecode(np.frombuffer(path.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
                  for path in (top, angle)]
        for image in images:
            self.assertGreater(image.max(), 150)
        self.assertGreater(cv2.norm(*images, cv2.NORM_L1), 10000)
        content = movie.read_bytes()
        self.assertLess(content.index(b"moov"), content.index(b"mdat"))
        self.assertIn(b"avc1", content)
        stream = cv2.VideoCapture(str(movie))
        self.addCleanup(stream.release)
        self.assertEqual(stream.get(cv2.CAP_PROP_FPS), 30)
        frames = []
        while True:
            ok, frame = stream.read()
            if not ok:
                break
            self.assertGreater(frame.max(), 100)
            frames.append(frame)
        self.assertEqual(len(frames), 180)
        self.assertGreater(cv2.norm(frames[0], frames[45], cv2.NORM_L1), 10000)
