"""Render the filtered LichtFeld PLY in the same coordinate system as its cameras."""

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
WIDTH, HEIGHT = 1280, 720
ELEVATION = math.radians(35)
HALF_FOV = math.radians(26)  # vertical


def camera_up(model_dir):
    """COLMAP camera Y points down. Infer up before the product's -90° Z turn."""
    import pycolmap
    from crop_aabb import resolve_colmap_model_dir

    model = pycolmap.Reconstruction(str(resolve_colmap_model_dir(model_dir)))
    vectors = [-im.cam_from_world().rotation.matrix()[1] for im in model.images.values()]
    if vectors:
        up = np.mean(vectors, axis=0)
        if np.linalg.norm(up) > 0.1:
            return up / np.linalg.norm(up)
    # A rolled or empty capture has no useful consensus.
    return np.array([1., 0., 0.])


def orbit(up, frames):
    """World-to-camera rows are right, down, forward. The target is the origin."""
    reference = np.eye(3)[np.argmin(np.abs(up))]
    side = np.cross(up, reference)
    side /= np.linalg.norm(side)
    radial = np.cross(side, up)
    for i in range(frames):
        theta = 2 * math.pi * i / frames
        horizontal = radial * math.cos(theta) + side * math.sin(theta)
        forward = -math.cos(ELEVATION) * horizontal - math.sin(ELEVATION) * up
        right = np.cross(forward, up)
        right /= np.linalg.norm(right)
        yield np.stack((right, np.cross(forward, right), forward))


def load_scene(path):
    """Get centered positions, scaled principal axes, DC color and opacity."""
    vertices = PlyData.read(str(path))["vertex"].data
    if len(vertices) > 400_000:
        # Bound the CPU preview cost without taking a spatially contiguous prefix.
        vertices = vertices[np.linspace(0, len(vertices) - 1, 400_000, dtype=int)]
    fields = ("x", "y", "z", "scale_0", "scale_1", "scale_2",
              "rot_0", "rot_1", "rot_2", "rot_3", "f_dc_0", "f_dc_1", "f_dc_2", "opacity")
    data = np.column_stack([vertices[k] for k in fields]).astype(np.float64)
    data = data[np.isfinite(data).all(axis=1) & (data[:, 13] > -6)]
    if not len(data):
        raise ValueError("no visible Gaussians")
    xyz = data[:, :3]
    lo, hi = np.percentile(xyz, [0.5, 99.5], axis=0)
    xyz -= (lo + hi) / 2
    scales = np.exp(np.clip(data[:, 3:6], -20, 20))
    extent = np.linalg.norm(xyz, axis=1) + 2 * scales.max(axis=1)
    radius = np.percentile(extent, 99.5)
    # Give the bounding sphere a margin in the narrow dimension of the frame.
    distance = 1.14 * radius / math.sin(HALF_FOV)

    q = data[:, 6:10]
    norms = np.linalg.norm(q, axis=1, keepdims=True)
    w, x, y, z = (q / np.maximum(norms, 1e-12)).T
    rotation = np.array([
        [1-2*(y*y+z*z), 2*(x*y-w*z), 2*(x*z+w*y)],
        [2*(x*y+w*z), 1-2*(x*x+z*z), 2*(y*z-w*x)],
        [2*(x*z-w*y), 2*(y*z+w*x), 1-2*(x*x+y*y)],
    ]).transpose(2, 0, 1)
    axes = np.ascontiguousarray(rotation * scales[:, None, :])
    rgb = np.clip(0.5 + 0.2820947918 * data[:, 10:13], 0, 1)
    alpha = 1 / (1 + np.exp(-data[:, 13]))
    return np.ascontiguousarray(xyz), axes, rgb, alpha, distance


@njit
def rasterize(xyz, axes, rgb, alpha, distance, view, width, height, focal):
    """Project anisotropic Gaussians and composite nearest to farthest on CPU."""
    # Keep the JIT kernel independent of SciPy's optional BLAS bindings.
    camera = np.empty_like(xyz)
    for i in range(len(xyz)):
        for k in range(3):
            camera[i, k] = (xyz[i, 0] * view[k, 0] + xyz[i, 1] * view[k, 1]
                            + xyz[i, 2] * view[k, 2])
        camera[i, 2] += distance
    pixels = np.zeros((height, width, 3), dtype=np.float32)
    transmittance = np.ones((height, width), dtype=np.float32)
    for i in np.argsort(camera[:, 2]):
        depth = camera[i, 2]
        if depth <= 0.01 * distance:
            continue
        x, y = camera[i, 0] / depth, camera[i, 1] / depth
        u, v = width * 0.5 + focal * x, height * 0.5 + focal * y
        if u < -width or u > 2 * width or v < -height or v > 2 * height:
            continue
        # Project each world-space axis through the pinhole Jacobian. The
        # sum of their outer products is the 2D screen covariance.
        a, b, c = 0.3, 0., 0.3
        for axis in range(3):
            dx, dy = 0., 0.
            for k in range(3):
                length = axes[i, k, axis] * focal / depth
                dx += (view[0, k] - x * view[2, k]) * length
                dy += (view[1, k] - y * view[2, k]) * length
            a += dx * dx
            b += dx * dy
            c += dy * dy
        det = a * c - b * b
        if det <= 0:
            continue
        # Clamp pathological near-camera footprints in this low-cost preview.
        rx, ry = min(96., 3 * math.sqrt(a)), min(96., 3 * math.sqrt(c))
        left, right = max(0, math.ceil(u - rx)), min(width, math.floor(u + rx) + 1)
        for row in range(max(0, math.ceil(v - ry)), min(height, math.floor(v + ry) + 1)):
            dv = row - v
            for col in range(left, right):
                remaining = transmittance[row, col]
                if remaining < 0.003:
                    continue
                du = col - u
                power = (c * du * du - 2 * b * du * dv + a * dv * dv) / det
                if power > 9:
                    continue
                weight = remaining * alpha[i] * math.exp(-0.5 * power)
                for channel in range(3):
                    pixels[row, col, channel] += weight * rgb[i, channel]
                transmittance[row, col] -= weight
    return (pixels * 255).astype(np.uint8)


def check_video(path, frames, width, height):
    """Reject short or blank encodes even when the encoder exited successfully."""
    video = cv2.VideoCapture(str(path))
    try:
        if not video.isOpened() or abs(video.get(cv2.CAP_PROP_FPS) - FPS) > 0.01:
            raise ValueError("unreadable preview or unexpected frame rate")
        for _ in range(frames):
            ok, image = video.read()
            if not ok or image.shape[:2] != (height, width):
                raise ValueError("incomplete preview")
            grey = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
            if cv2.meanStdDev(grey)[1][0, 0] < 1:
                raise ValueError("blank preview frame")
    finally:
        video.release()


def render(path, up, destination, *, frames=FRAMES, width=WIDTH, height=HEIGHT):
    scene = load_scene(path)
    focal = height / (2 * math.tan(HALF_FOV))
    command = [
        "ffmpeg", "-loglevel", "error", "-nostdin", "-y", "-f", "rawvideo",
        "-pix_fmt", "rgb24", "-s", f"{width}x{height}", "-r", str(FPS), "-i", "pipe:0",
        "-an", "-c:v", "libx264", "-crf", "23", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart", str(destination),
    ]
    with subprocess.Popen(command, stdin=subprocess.PIPE) as encoder:
        with encoder.stdin:
            for view in orbit(up, frames):
                image = rasterize(*scene, view, width, height, focal)
                encoder.stdin.write(image)
        if encoder.wait() != 0:
            raise RuntimeError(f"ffmpeg exited with {encoder.returncode}")
    check_video(destination, frames, width, height)


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit("Usage: splat_preview.py FILTERED_PLY COLMAP_SPARSE OUTPUT_MP4")
    try:
        render(Path(sys.argv[1]), camera_up(Path(sys.argv[2])), Path(sys.argv[3]))
    except (OSError, ValueError, RuntimeError) as error:
        sys.exit(f"Preview unavailable: {error}")
