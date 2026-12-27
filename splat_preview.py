"""Render optional colmap previews from the same rotated PLY as the .splat."""

import math
import subprocess
import sys
from pathlib import Path

import cv2
import numpy as np
from numba import njit
from plyfile import PlyData

FPS = 30
FRAMES = 6 * FPS
MAX_POINTS = 300_000


def load_scene(path):
    """Read 3DGS fields, retaining the DC colour used for the .splat export."""
    vertices = PlyData.read(str(path))["vertex"].data
    # Bound the per-frame sort and memory cost without changing the export.
    if len(vertices) > MAX_POINTS:
        vertices = vertices[np.linspace(0, len(vertices) - 1, MAX_POINTS, dtype=int)]

    def columns(*names):
        return np.column_stack([vertices[key] for key in names]).astype(np.float32)

    xyz = columns("x", "y", "z")
    colour = columns("f_dc_2", "f_dc_1", "f_dc_0")  # OpenCV BGR
    opacity = columns("opacity")
    logs = columns("scale_0", "scale_1", "scale_2")
    quat = columns("rot_0", "rot_1", "rot_2", "rot_3")
    valid = np.logical_and.reduce(
        [np.isfinite(a).all(axis=1) for a in (xyz, colour, opacity, logs, quat)]
    )
    if not valid.any():
        raise ValueError("no finite Gaussians to preview")

    xyz = xyz[valid]
    xyz -= xyz.mean(axis=0, dtype=np.float64)
    colour = np.clip(0.5 + 0.28209479 * colour[valid], 0, 1) * 255
    alpha = 1 / (1 + np.exp(-np.clip(opacity[valid], -30, 30)))
    scale = np.exp(np.clip(logs[valid], -30, 30))

    # Each column of R diag(scale) is a principal axis of a Gaussian.
    q = quat[valid]
    w, x, y, z = (q / np.maximum(np.linalg.norm(q, axis=1, keepdims=True), 1e-8)).T
    axes = np.stack([
        1 - 2*(y*y + z*z), 2*(x*y - z*w), 2*(x*z + y*w),
        2*(x*y + z*w), 1 - 2*(x*x + z*z), 2*(y*z - x*w),
        2*(x*z - y*w), 2*(y*z + x*w), 1 - 2*(x*x + y*y),
    ], axis=1).reshape(-1, 3, 3)
    axes *= scale[:, None, :]
    return xyz, axes, np.column_stack((colour, alpha))


def camera(azimuth, elevation):
    """Orthonormal screen right, screen down and toward-camera vectors (Y up)."""
    s, c = math.sin(azimuth), math.cos(azimuth)
    h, v = math.cos(elevation), math.sin(elevation)
    return np.array([[c, 0, -s], [s*v, -h, c*v], [s*h, v, c*h]], dtype=np.float32)


def framing(scene, width, height, elevation):
    # Maximise over azimuth once. A fixed orthographic scale avoids orbit jitter.
    xyz, axes, _ = scene
    radius = np.hypot(xyz[:, 0], xyz[:, 2])
    rise = radius * math.sin(elevation) + np.abs(xyz[:, 1]) * math.cos(elevation)
    margin = 3 * np.linalg.norm(axes, axis=1).max(axis=1)
    return 0.47 * min(width / max((radius + margin).max(), 1e-6),
                      height / max((rise + margin).max(), 1e-6))


@njit
def composite(points, projected, colours, order, width, height):
    """Alpha blend elliptical Gaussian footprints from far to near."""
    image = np.full((height, width, 3), 24, dtype=np.float32)
    for i in order:
        u = width / 2 + points[i, 0]
        v = height / 2 + points[i, 1]
        # Screen covariance = projected axes times their transpose.
        # A half-pixel low pass keeps subpixel splats visible.
        a, b, c = 0.25, 0.0, 0.25
        for k in range(3):
            x, y = projected[i, 0, k], projected[i, 1, k]
            a += x * x
            b += x * y
            c += y * y
        det = a*c - b*b
        if det <= 0:
            continue
        rx, ry = 3 * math.sqrt(a), 3 * math.sqrt(c)
        for row in range(max(0, math.ceil(v - ry)), min(height, int(v + ry) + 1)):
            dy = row - v
            for col in range(max(0, math.ceil(u - rx)), min(width, int(u + rx) + 1)):
                dx = col - u
                d2 = (c*dx*dx - 2*b*dx*dy + a*dy*dy) / det
                if d2 <= 9:
                    alpha = colours[i, 3] * math.exp(-0.5 * d2)
                    for channel in range(3):
                        old = image[row, col, channel]
                        image[row, col, channel] = old + alpha * (colours[i, channel] - old)
    return image.astype(np.uint8)


def project(scene, view, zoom):
    xyz, axes, _ = scene
    return (np.einsum("ij,nj->ni", view, xyz) * zoom,
            np.einsum("ij,njk->nik", view[:2] * zoom, axes))


def render(scene, width, height, elevation):
    zoom = framing(scene, width, height, elevation)

    def frame(azimuth):
        points, projected = project(scene, camera(azimuth, elevation), zoom)
        order = np.argsort(points[:, 2], kind="stable")
        return composite(points, projected, scene[2], order, width, height)

    return frame


def orbit(scene, path):
    width, height = 1280, 720
    frame = render(scene, width, height, math.radians(35))
    # Stream one frame at a time. No PNG sequence or full video in memory.
    cmd = [
        "ffmpeg", "-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24",
        "-s", f"{width}x{height}", "-framerate", str(FPS), "-i", "pipe:0",
        "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "23",
        "-movflags", "+faststart", str(path),
    ]
    with subprocess.Popen(cmd, stdin=subprocess.PIPE) as encoder:
        for i in range(FRAMES):
            encoder.stdin.write(frame(math.tau * i / FRAMES).tobytes())
        encoder.stdin.close()
        if encoder.wait() != 0:
            raise RuntimeError("ffmpeg failed to encode orbit")


def previews(source, output):
    scene = load_scene(source)

    def still(path, azimuth, elevation):
        frame = render(scene, 1024, 1024, elevation)
        if not cv2.imwrite(str(path), frame(azimuth)):
            raise OSError("JPEG encoding failed")

    for name, write in (
        ("preview_top.jpg", lambda path: still(path, 0, math.pi / 2)),
        ("preview_angle.jpg", lambda path: still(path, math.pi / 4, math.pi / 4)),
        ("preview.mp4", lambda path: orbit(scene, path)),
    ):
        try:
            write(output / name)
            (output / name).replace(source.parent / name)
        except Exception as exc:
            print(f"warning: skipping {name}: {exc}", file=sys.stderr, flush=True)


if __name__ == "__main__":
    previews(Path(sys.argv[1]), Path(sys.argv[2]))
