"""CPU previews of the filtered, pre-rotation Gaussian PLY for colmap/v1."""

import logging
import math
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

import cv2
from numba import njit
import numpy as np
from plyfile import PlyData

LOG = logging.getLogger(__name__)
FPS = 30
FRAMES = 6 * FPS


def _load(path):
    vertices = PlyData.read(str(path))["vertex"].data
    # Bound the cost of previews without biasing them towards the start of a scan.
    if len(vertices) > 500_000:
        vertices = vertices[np.linspace(0, len(vertices) - 1, 500_000, dtype=int)]

    def columns(names):
        return np.column_stack([vertices[name] for name in names]).astype(np.float32)

    xyz = columns("xyz")
    scale = columns(f"scale_{i}" for i in range(3))
    rotation = columns(f"rot_{i}" for i in range(4))
    dc = columns(f"f_dc_{i}" for i in (2, 1, 0))  # BGR for OpenCV and FFmpeg
    opacity = vertices["opacity"]
    valid = np.isfinite(opacity)
    for values in (xyz, scale, rotation, dc):
        valid &= np.isfinite(values).all(axis=1)
    if not valid.any():
        raise ValueError("no finite Gaussian splats")

    xyz = xyz[valid]
    xyz -= xyz.mean(axis=0, dtype=np.float64)
    alpha = 1 / (1 + np.exp(-np.clip(opacity[valid], -30, 30)))
    colors = np.clip(0.5 + 0.28209479 * dc[valid], 0, 1) * 255
    scales = np.exp(np.clip(scale[valid], -30, 30))
    # Columns of R(q) scaled by the three Gaussian standard deviations.
    q = rotation[valid]
    q /= np.maximum(np.linalg.norm(q, axis=1, keepdims=True), 1e-12)
    w, x, y, z = q.T
    axes = np.array([
        [1 - 2 * (y*y+z*z), 2 * (x*y-w*z), 2 * (x*z+w*y)],
        [2 * (x*y+w*z), 1 - 2 * (x*x+z*z), 2 * (y*z-w*x)],
        [2 * (x*z-w*y), 2 * (y*z+w*x), 1 - 2 * (x*x+y*y)],
    ]).transpose(2, 0, 1)
    axes = np.ascontiguousarray(axes * scales[:, None, :])
    radius = np.linalg.norm(xyz, axis=1).max()
    if not np.isfinite(radius) or radius <= 0:
        raise ValueError("degenerate scene extent")
    return xyz, axes, colors, alpha, radius


def _camera(up_axis, elevation, azimuth):
    up = np.eye(3)["XYZ".index(up_axis[-1])]
    if up_axis.startswith("-"):
        up *= -1
    east = np.roll(up, 1)
    north = np.cross(up, east)
    right = math.cos(azimuth) * east + math.sin(azimuth) * north
    horizontal = np.cross(right, up)
    pitch = math.radians(elevation)
    outward = math.cos(pitch) * horizontal + math.sin(pitch) * up
    # A basis defined by azimuth stays well conditioned directly overhead.
    return np.array([right, np.cross(right, outward), outward], dtype=np.float32)


@njit
def _composite(xyz, axes, colors, alpha, camera, order, width, height, zoom):
    """Orthographic EWA splatting, far to near, with a subpixel low-pass filter."""
    image = np.zeros((height, width, 3), np.float32)
    for i in order:
        u = width * 0.5
        v = height * 0.5
        for k in range(3):
            u += zoom * camera[0, k] * xyz[i, k]
            v += zoom * camera[1, k] * xyz[i, k]
        # Covariance projected onto the camera plane: (P R S) (P R S)^T.
        a, b, c = 0.3, 0.0, 0.3
        for axis in range(3):
            dx, dy = 0.0, 0.0
            for k in range(3):
                dx += camera[0, k] * axes[i, k, axis]
                dy += camera[1, k] * axes[i, k, axis]
            a += (zoom * dx) ** 2
            b += zoom ** 2 * dx * dy
            c += (zoom * dy) ** 2
        det = a * c - b * b
        if not math.isfinite(det) or det <= 0:
            continue
        # Limit the influence and cost of abnormally large background splats.
        rx = min(48, math.ceil(3 * math.sqrt(a)))
        ry = min(48, math.ceil(3 * math.sqrt(c)))
        for y in range(max(0, int(v) - ry), min(height, int(v) + ry + 1)):
            for x in range(max(0, int(u) - rx), min(width, int(u) + rx + 1)):
                dx, dy = x - u, y - v
                d2 = (c * dx * dx - 2 * b * dx * dy + a * dy * dy) / det
                if d2 <= 9:
                    weight = alpha[i] * math.exp(-0.5 * d2)
                    for k in range(3):
                        image[y, x, k] += weight * (colors[i, k] - image[y, x, k])
    return image.astype(np.uint8)


def _render(scene, camera, size):
    xyz, axes, colors, alpha, radius = scene
    # The same bounding sphere fits every orbit angle without zoom pumping.
    depth = np.einsum("ij,j->i", xyz, camera[2])
    frame = _composite(xyz, axes, colors, alpha, camera, np.argsort(depth),
                       *size, 0.46 * min(size) / radius)
    if not frame.any():
        raise ValueError("empty preview frame")
    return frame


def _orbit(scene, up, path, size):
    width, height = size
    command = [
        "ffmpeg", "-nostdin", "-loglevel", "error", "-f", "rawvideo",
        "-pix_fmt", "bgr24", "-s", f"{width}x{height}", "-r", str(FPS), "-i", "-",
        "-an", "-c:v", "libx264", "-crf", "23", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart", str(path),
    ]
    # Stream frames rather than writing hundreds of full-size images to disk.
    with subprocess.Popen(command, stdin=subprocess.PIPE) as process:
        try:
            for index in range(FRAMES):
                camera = _camera(up, 35, math.tau * index / FRAMES)
                process.stdin.write(_render(scene, camera, size).tobytes())
            process.stdin.close()
            if process.wait(timeout=60):
                raise RuntimeError(f"ffmpeg exited with {process.returncode}")
        finally:
            if process.poll() is None:
                process.kill()


def render_previews(ply: Path, output: Path, size=(1280, 720)) -> list[Path]:
    """Publish each complete preview independently. No GPU or training state needed."""
    up = os.getenv("SPLAT_PREVIEW_UP", "+X").strip().upper()
    if up not in ("+X", "-X", "+Y", "-Y", "+Z", "-Z"):
        raise ValueError(f"unsupported SPLAT_PREVIEW_UP: {up}")
    scene = _load(ply)
    results = []
    with TemporaryDirectory(dir=output) as temp:
        for name, elevation in (("preview_top.jpg", 90), ("preview_angle.jpg", 45),
                                ("preview.mp4", None)):
            path = Path(temp) / name
            try:
                if elevation is None:
                    _orbit(scene, up, path, size)
                else:
                    camera = _camera(up, elevation, 0 if elevation == 90 else math.pi / 4)
                    ok, data = cv2.imencode(".jpg", _render(scene, camera, size))
                    if not ok:
                        raise RuntimeError("JPEG encoder failed")
                    path.write_bytes(data.tobytes())
                if path.stat().st_size == 0:
                    raise ValueError("encoder wrote no data")
                results.append(path.replace(output / name))
            except Exception as exc:
                LOG.warning("Skipping %s: %s", name, exc)
    return results
