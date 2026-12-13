#!/usr/bin/env python3
"""Best-effort preview artifacts for a trained Gaussian Splat.

Implements the preview-image (#5) and preview-video (#6) bounties against the
current pipeline: after ``splatter_pipeline.run_colmap_single_splat`` produces
the rotated splat PLY, this module renders

- ``preview_top.jpg``   -- top-down view (camera above the centroid, looking
  straight down, framing the full XZ footprint),
- ``preview_angle.jpg`` -- angled 3/4 view (camera at an elevated corner,
  ~45 degrees above horizontal, looking at the centroid), and
- ``preview.mp4``       -- a 6 s, 30 fps H.264 orbit video (360 degrees at
  ~35 degrees elevation, always looking at the centroid).

The renderer is a self-contained software splat rasterizer (numpy + plyfile,
both existing pipeline dependencies): Gaussian centers are projected through a
pinhole camera, depth-sorted back-to-front, and drawn as alpha-blended discs
whose radius comes from the Gaussian scale and whose color comes from the
SH DC term (``f_dc_0..2``) and ``opacity`` when present. No GPU, nerfstudio,
or LichtFeld binary is required, so previews also work on CPU-only stages.

Everything here is best-effort by design: ``generate_previews`` never raises;
failures are logged as warnings and reported in the returned dict so the
training job itself never fails because a preview could not be rendered.
"""

from __future__ import annotations

import math
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
from plyfile import PlyData

SH_C0 = 0.28209479177387814
DEFAULT_WIDTH = 1280
DEFAULT_HEIGHT = 720
VIDEO_FPS = 30
VIDEO_SECONDS = 6
VIDEO_ELEVATION_DEG = 35.0
ANGLE_ELEVATION_DEG = 45.0
MAX_GAUSSIANS = 250_000
BACKGROUND = (16, 16, 16)


# --------------------------------------------------------------------------
# PLY loading / bounds
# --------------------------------------------------------------------------

def load_splat(ply_path: Path) -> dict:
    """Load Gaussian centers, colors (0..1 RGB), opacities and scales."""
    vertex = PlyData.read(str(ply_path))["vertex"].data
    names = vertex.dtype.names or ()
    positions = np.stack(
        [np.asarray(vertex["x"], dtype=np.float64),
         np.asarray(vertex["y"], dtype=np.float64),
         np.asarray(vertex["z"], dtype=np.float64)],
        axis=1,
    )
    if {"f_dc_0", "f_dc_1", "f_dc_2"} <= set(names):
        colors = np.stack(
            [0.5 + SH_C0 * np.asarray(vertex[f"f_dc_{i}"], dtype=np.float64)
             for i in range(3)],
            axis=1,
        )
        colors = np.clip(colors, 0.0, 1.0)
    else:
        colors = np.full_like(positions, 0.8)
    if "opacity" in names:
        raw = np.asarray(vertex["opacity"], dtype=np.float64)
        opacities = 1.0 / (1.0 + np.exp(-raw))
    else:
        opacities = np.full(len(positions), 0.85)
    scale_names = [f"scale_{i}" for i in range(3) if f"scale_{i}" in names]
    if scale_names:
        scales = np.exp(
            np.stack([np.asarray(vertex[n], dtype=np.float64) for n in scale_names], axis=1)
        )
        radii = scales.mean(axis=1)
    else:
        radii = np.full(len(positions), 0.01)
    return {
        "positions": positions,
        "colors": colors,
        "opacities": opacities,
        "radii": radii,
    }


def splat_bounds(positions: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Return (centroid, axis-aligned extent) of the point cloud."""
    if len(positions) == 0:
        raise ValueError("splat PLY contains no vertices")
    centroid = positions.mean(axis=0)
    extent = positions.max(axis=0) - positions.min(axis=0)
    return centroid, extent


# --------------------------------------------------------------------------
# Camera math (world: +Y up, as produced by the pipeline's rotated PLY)
# --------------------------------------------------------------------------

def _look_at_basis(eye: np.ndarray, target: np.ndarray, up_hint: np.ndarray):
    forward = target - eye
    forward = forward / np.linalg.norm(forward)
    right = np.cross(forward, up_hint)
    right = right / np.linalg.norm(right)
    up = np.cross(right, forward)
    return right, up, forward


def _fit_distance(extent: np.ndarray, fov_deg: float) -> float:
    """Distance at which the full extent fits the frame, with margin."""
    radius = 0.5 * float(np.linalg.norm(extent))
    radius = max(radius, 1e-6)
    return radius / math.sin(math.radians(fov_deg) / 2.0) * 1.15


def top_down_pose(centroid, extent, fov_deg: float = 50.0):
    """Camera directly above the centroid looking straight down (-Y).

    The world up hint degenerates when looking straight down, so the view's
    up direction is pinned to -Z (scene "north" at the top of the frame).
    """
    distance = _fit_distance(extent, fov_deg)
    eye = centroid + np.array([0.0, distance, 0.0])
    return eye, centroid.copy(), np.array([0.0, 0.0, -1.0])


def angled_pose(centroid, extent, elevation_deg: float = ANGLE_ELEVATION_DEG,
                azimuth_deg: float = 45.0, fov_deg: float = 50.0):
    """Camera at an elevated corner, ~45 deg above horizontal, at centroid."""
    distance = _fit_distance(extent, fov_deg)
    el = math.radians(elevation_deg)
    az = math.radians(azimuth_deg)
    offset = distance * np.array([
        math.cos(el) * math.cos(az),
        math.sin(el),
        math.cos(el) * math.sin(az),
    ])
    eye = centroid + offset
    return eye, centroid.copy(), np.array([0.0, 1.0, 0.0])


def orbit_poses(centroid, extent, frames: int, elevation_deg: float = VIDEO_ELEVATION_DEG,
                fov_deg: float = 50.0):
    """Smooth full-360 orbit poses at a fixed elevation, looking at centroid."""
    distance = _fit_distance(extent, fov_deg)
    el = math.radians(elevation_deg)
    poses = []
    for i in range(frames):
        az = 2.0 * math.pi * i / frames
        offset = distance * np.array([
            math.cos(el) * math.cos(az),
            math.sin(el),
            math.cos(el) * math.sin(az),
        ])
        poses.append((centroid + offset, centroid.copy(), np.array([0.0, 1.0, 0.0])))
    return poses


# --------------------------------------------------------------------------
# Software splat rasterizer
# --------------------------------------------------------------------------

def render_view(splat: dict, eye, target, up_hint,
                width: int = DEFAULT_WIDTH, height: int = DEFAULT_HEIGHT,
                fov_deg: float = 50.0) -> np.ndarray:
    """Render one view as an HxWx3 uint8 RGB image."""
    positions = splat["positions"]
    colors = splat["colors"]
    opacities = splat["opacities"]
    radii = splat["radii"]

    if len(positions) > MAX_GAUSSIANS:
        keep = np.argsort(opacities * radii)[::-1][:MAX_GAUSSIANS]
        positions, colors = positions[keep], colors[keep]
        opacities, radii = opacities[keep], radii[keep]

    right, up, forward = _look_at_basis(
        np.asarray(eye, dtype=np.float64),
        np.asarray(target, dtype=np.float64),
        np.asarray(up_hint, dtype=np.float64),
    )
    rel = positions - np.asarray(eye, dtype=np.float64)
    cam_x = rel @ right
    cam_y = rel @ up
    cam_z = rel @ forward
    in_front = cam_z > 1e-6
    if not in_front.any():
        raise ValueError("no gaussians in front of the camera")

    focal = (width / 2.0) / math.tan(math.radians(fov_deg) / 2.0)
    px = width / 2.0 + focal * cam_x / np.where(in_front, cam_z, 1.0)
    py = height / 2.0 - focal * cam_y / np.where(in_front, cam_z, 1.0)
    pr = np.clip(focal * radii / np.where(in_front, cam_z, 1.0), 0.75, 64.0)

    img = np.zeros((height, width, 3), dtype=np.float64)
    img[:, :] = np.array(BACKGROUND, dtype=np.float64) / 255.0

    order = np.argsort(-cam_z)  # back to front
    for idx in order:
        if not in_front[idx] or opacities[idx] <= 0.0:
            continue
        cx, cy, r = px[idx], py[idx], pr[idx]
        x0, x1 = int(max(0, math.floor(cx - r))), int(min(width, math.ceil(cx + r)))
        y0, y1 = int(max(0, math.floor(cy - r))), int(min(height, math.ceil(cy + r)))
        if x0 >= x1 or y0 >= y1:
            continue
        ys, xs = np.mgrid[y0:y1, x0:x1]
        falloff = np.exp(-(((xs - cx) ** 2 + (ys - cy) ** 2) / (2.0 * (r / 2.0) ** 2)))
        alpha = (opacities[idx] * falloff)[:, :, None]
        img[y0:y1, x0:x1] = colors[idx] * alpha + img[y0:y1, x0:x1] * (1.0 - alpha)
    return (np.clip(img, 0.0, 1.0) * 255.0).astype(np.uint8)


def save_image(img: np.ndarray, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        import cv2

        cv2.imwrite(str(path), cv2.cvtColor(img, cv2.COLOR_RGB2BGR))
    except ImportError:
        from PIL import Image

        Image.fromarray(img).save(str(path))
    if not path.exists():
        raise RuntimeError(f"image writer produced no file: {path}")


def encode_video(frames_dir: Path, output_path: Path, fps: int = VIDEO_FPS) -> None:
    """Encode rendered frames into an H.264 MP4 (issue's ffmpeg recipe)."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        cmd = [
            ffmpeg, "-y", "-framerate", str(fps),
            "-i", str(frames_dir / "%05d.png"),
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "23",
            "-movflags", "+faststart", str(output_path),
        ]
        subprocess.run(cmd, check=True, capture_output=True)
    else:
        import cv2

        first = cv2.imread(str(frames_dir / "00000.png"))
        if first is None:
            raise RuntimeError(f"no frames found in {frames_dir}")
        h, w = first.shape[:2]
        writer = cv2.VideoWriter(
            str(output_path), cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h)
        )
        try:
            for frame_path in sorted(frames_dir.glob("*.png")):
                frame = cv2.imread(str(frame_path))
                if frame is not None:
                    writer.write(frame)
        finally:
            writer.release()
    if not output_path.exists():
        raise RuntimeError(f"video encoder produced no file: {output_path}")


# --------------------------------------------------------------------------
# Entry point used by the pipeline
# --------------------------------------------------------------------------

def generate_previews(ply_path: Path, output_dir: Path) -> dict:
    """Render preview_top.jpg, preview_angle.jpg and preview.mp4.

    Best-effort: returns a dict of artifact name -> path for the artifacts
    that were produced; any failure is logged and yields an empty/partial
    dict instead of raising.
    """
    produced: dict[str, Path] = {}
    try:
        splat = load_splat(ply_path)
        centroid, extent = splat_bounds(splat["positions"])

        for name, pose in (
            ("preview_top.jpg", top_down_pose(centroid, extent)),
            ("preview_angle.jpg", angled_pose(centroid, extent)),
        ):
            try:
                img = render_view(splat, *pose)
                out = output_dir / name
                save_image(img, out)
                produced[name] = out
            except Exception as exc:  # best-effort per artifact
                print(f"[preview] WARNING: {name} failed: {exc}", file=sys.stderr, flush=True)

        try:
            frames = VIDEO_FPS * VIDEO_SECONDS
            frames_dir = output_dir / "preview_frames"
            frames_dir.mkdir(parents=True, exist_ok=True)
            try:
                for i, pose in enumerate(orbit_poses(centroid, extent, frames)):
                    img = render_view(
                        splat, *pose,
                        width=DEFAULT_WIDTH // 2, height=DEFAULT_HEIGHT // 2,
                    )
                    save_image(img, frames_dir / f"{i:05d}.png")
                video_path = output_dir / "preview.mp4"
                encode_video(frames_dir, video_path)
                produced["preview.mp4"] = video_path
            finally:
                shutil.rmtree(frames_dir, ignore_errors=True)
        except Exception as exc:  # best-effort per artifact
            print(f"[preview] WARNING: preview.mp4 failed: {exc}", file=sys.stderr, flush=True)
    except Exception as exc:  # previews must never fail the job
        print(f"[preview] WARNING: preview generation failed: {exc}", file=sys.stderr, flush=True)
    return produced


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Render splat preview artifacts")
    parser.add_argument("ply_path", type=Path)
    parser.add_argument("output_dir", type=Path)
    args = parser.parse_args()
    result = generate_previews(args.ply_path, args.output_dir)
    for name, path in sorted(result.items()):
        print(f"{name}: {path}")
