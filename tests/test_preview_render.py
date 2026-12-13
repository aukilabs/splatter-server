"""Preview artifact contract for issues #5 (images) and #6 (video)."""

import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from plyfile import PlyData, PlyElement

import preview_render


def _write_synthetic_splat(path: Path) -> None:
    rng = np.random.default_rng(7)
    n = 600
    xs = rng.uniform(-2.0, 2.0, n)
    ys = rng.uniform(0.0, 1.0, n)
    zs = rng.uniform(-1.5, 1.5, n)
    vertex = np.zeros(
        n,
        dtype=[
            ("x", "f4"), ("y", "f4"), ("z", "f4"),
            ("f_dc_0", "f4"), ("f_dc_1", "f4"), ("f_dc_2", "f4"),
            ("opacity", "f4"),
            ("scale_0", "f4"), ("scale_1", "f4"), ("scale_2", "f4"),
        ],
    )
    vertex["x"], vertex["y"], vertex["z"] = xs, ys, zs
    vertex["f_dc_0"] = rng.uniform(-1.0, 1.0, n)
    vertex["f_dc_1"] = rng.uniform(-1.0, 1.0, n)
    vertex["f_dc_2"] = rng.uniform(-1.0, 1.0, n)
    vertex["opacity"] = 2.0
    vertex["scale_0"] = vertex["scale_1"] = vertex["scale_2"] = np.log(0.08)
    PlyData([PlyElement.describe(vertex, "vertex")], text=False).write(str(path))


class PreviewRenderTest(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.ply = self.dir / "splat.ply"
        _write_synthetic_splat(self.ply)
        self.splat = preview_render.load_splat(self.ply)
        self.centroid, self.extent = preview_render.splat_bounds(
            self.splat["positions"]
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_bounds_match_cloud(self):
        pos = self.splat["positions"]
        np.testing.assert_allclose(self.centroid, pos.mean(axis=0))
        np.testing.assert_allclose(self.extent, pos.max(axis=0) - pos.min(axis=0))
        self.assertEqual(len(pos), 600)
        self.assertTrue(((self.splat["colors"] >= 0) & (self.splat["colors"] <= 1)).all())
        self.assertTrue(((self.splat["opacities"] > 0) & (self.splat["opacities"] < 1)).all())

    def test_top_down_pose_looks_straight_down_at_centroid(self):
        eye, target, _up = preview_render.top_down_pose(self.centroid, self.extent)
        np.testing.assert_allclose(target, self.centroid)
        self.assertGreater(eye[1], self.centroid[1])
        np.testing.assert_allclose(eye[[0, 2]], self.centroid[[0, 2]])
        forward = (target - eye) / np.linalg.norm(target - eye)
        np.testing.assert_allclose(forward, [0.0, -1.0, 0.0])

    def test_angled_pose_is_45_degrees_above_horizontal(self):
        eye, target, _up = preview_render.angled_pose(self.centroid, self.extent)
        offset = eye - target
        elevation = np.degrees(np.arcsin(offset[1] / np.linalg.norm(offset)))
        self.assertAlmostEqual(elevation, 45.0, places=6)

    def test_orbit_poses_cover_full_circle_at_fixed_elevation(self):
        poses = preview_render.orbit_poses(self.centroid, self.extent, frames=180)
        self.assertEqual(len(poses), 180)
        azimuths = []
        for eye, target, _up in poses:
            np.testing.assert_allclose(target, self.centroid)
            offset = eye - target
            elevation = np.degrees(np.arcsin(offset[1] / np.linalg.norm(offset)))
            self.assertAlmostEqual(elevation, 35.0, places=6)
            azimuths.append(np.degrees(np.arctan2(offset[2], offset[0])) % 360.0)
        self.assertAlmostEqual(max(azimuths) - min(azimuths), 358.0, delta=1.0)

    def test_render_view_draws_visible_content(self):
        for pose_fn in (preview_render.top_down_pose, preview_render.angled_pose):
            img = preview_render.render_view(
                self.splat, *pose_fn(self.centroid, self.extent),
                width=320, height=180,
            )
            self.assertEqual(img.shape, (180, 320, 3))
            non_background = np.any(
                img != np.array(preview_render.BACKGROUND, dtype=np.uint8), axis=2
            )
            self.assertGreater(non_background.mean(), 0.05)

    def test_generate_previews_produces_all_artifacts(self):
        out_dir = self.dir / "splatter"
        produced = preview_render.generate_previews(self.ply, out_dir)
        self.assertIn("preview_top.jpg", produced)
        self.assertIn("preview_angle.jpg", produced)
        for name in ("preview_top.jpg", "preview_angle.jpg"):
            self.assertGreater((out_dir / name).stat().st_size, 0)
        self.assertFalse((out_dir / "preview_frames").exists())
        if shutil.which("ffmpeg") or _cv2_available():
            self.assertIn("preview.mp4", produced)
            self.assertGreater((out_dir / "preview.mp4").stat().st_size, 0)
            if shutil.which("ffprobe"):
                probe = subprocess.run(
                    ["ffprobe", "-v", "error", "-show_entries",
                     "format=duration", "-of", "csv=p=0",
                     str(out_dir / "preview.mp4")],
                    capture_output=True, text=True, check=True,
                )
                duration = float(probe.stdout.strip())
                self.assertGreaterEqual(duration, 5.0)
                self.assertLessEqual(duration, 7.0)

    def test_generate_previews_never_raises_on_bad_input(self):
        bad = self.dir / "missing.ply"
        self.assertEqual(preview_render.generate_previews(bad, self.dir / "o"), {})


def _cv2_available() -> bool:
    try:
        import cv2  # noqa: F401

        return True
    except ImportError:
        return False


if __name__ == "__main__":
    unittest.main()
