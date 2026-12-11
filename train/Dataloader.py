"""Pose landmark data: loading the inference JSON files, splitting them into
train/eval sets, and turning poses into model input.

Only ``pose_landmarks`` is read; ``hand_landmarks`` / ``hand_gestures`` are
never used.
"""

import json
import math
from pathlib import Path

import numpy as np
import torch

# Order of the pose landmarker's output; a landmark's "index" is its position
# here. Only used for documentation and for mirroring left <-> right.
LANDMARK_NAMES = [
    "nose", "leftEyeInner", "leftEye", "leftEyeOuter",
    "rightEyeInner", "rightEye", "rightEyeOuter",
    "leftEar", "rightEar", "mouthLeft", "mouthRight",
    "leftShoulder", "rightShoulder", "leftElbow", "rightElbow",
    "leftWrist", "rightWrist", "leftPinky", "rightPinky",
    "leftIndex", "rightIndex", "leftThumb", "rightThumb",
    "leftHip", "rightHip", "leftKnee", "rightKnee",
    "leftAnkle", "rightAnkle", "leftHeel", "rightHeel",
    "leftFootIndex", "rightFootIndex",
]  # fmt: skip
NUM_LANDMARKS = len(LANDMARK_NAMES)
LEFT_SHOULDER, RIGHT_SHOULDER, LEFT_HIP, RIGHT_HIP = 11, 12, 23, 24


def _mirror_permutation():
    """Index permutation that swaps every left landmark with its right twin."""

    def twin(name: str) -> str:
        if name.startswith("left"):
            return "right" + name[4:]
        if name.startswith("right"):
            return "left" + name[5:]
        if name.endswith("Left"):
            return name[:-4] + "Right"
        if name.endswith("Right"):
            return name[:-5] + "Left"
        return name

    return [LANDMARK_NAMES.index(twin(name)) for name in LANDMARK_NAMES]


MIRROR = _mirror_permutation()


# --------------------------------------------------------------------- data


def load_landmark_file(path: Path):
    """Read one inference JSON and return its pose landmarks as a
    ``(33, 4)`` array of ``x, y, z, visibility`` (pixel-proportional x/y), or
    ``None`` if no pose was detected in that image."""
    with open(path) as f:
        doc = json.load(f)
    landmarks = doc.get("pose_landmarks") or []
    if len(landmarks) != NUM_LANDMARKS:
        return None
    landmarks = sorted(landmarks, key=lambda lm: lm["index"])
    points = np.array(
        [[lm["x"], lm["y"], lm["z"], lm.get("visibility") or 0.0] for lm in landmarks],
        dtype=np.float32,
    )
    # x and y are fractions of the image width and height, so on a non-square
    # image they are stretched differently. Put both (and z, which is on the
    # same scale as x) in units of the image height to keep the body's real
    # proportions.
    image = doc.get("image") or {}
    width, height = image.get("width"), image.get("height")
    if width and height:
        points[:, 0] *= width / height
        points[:, 2] *= width / height
    return points


def load_dataset(data_dir: Path, classes: list[str] | None = None):
    """Load ``<data_dir>/<class>/*.json``.

    Returns ``(points, labels, classes)``: ``points`` is ``(N, 33, 4)``,
    ``labels`` is ``(N,)`` and ``classes`` the class names labels index into.
    """
    if not data_dir.is_dir():
        raise SystemExit(f"Data directory not found: {data_dir}")
    if classes is None:
        classes = sorted(
            d.name for d in data_dir.iterdir() if d.is_dir() and any(d.glob("*.json"))
        )
    if len(classes) < 2:
        raise SystemExit(
            f"Need at least 2 class folders containing .json files in {data_dir}"
        )
    points, labels = [], []
    for label, name in enumerate(classes):
        files = sorted((data_dir / name).glob("*.json"))
        skipped = 0
        for path in files:
            sample = load_landmark_file(path)
            if sample is None:
                skipped += 1
                continue
            points.append(sample)
            labels.append(label)
        note = f" ({skipped} skipped: no pose detected)" if skipped else ""
        print(f"  {name:<12} {len(files) - skipped:>5} samples{note}")
    if not points:
        raise SystemExit(f"No usable samples found in {data_dir}")
    return np.stack(points), np.array(labels, dtype=np.int64), classes


def stratified_split(labels: np.ndarray, val_fraction: float, seed: int):
    """Split sample indices into train/val, keeping each class's share."""
    rng = np.random.default_rng(seed)
    train_idx, val_idx = [], []
    for label in np.unique(labels):
        idx = rng.permutation(np.flatnonzero(labels == label))
        n_val = max(1, round(len(idx) * val_fraction)) if len(idx) > 1 else 0
        val_idx.extend(idx[:n_val])
        train_idx.extend(idx[n_val:])
    return np.array(sorted(train_idx)), np.array(sorted(val_idx))


# ----------------------------------------------------------------- features


def normalize(xyz: torch.Tensor) -> torch.Tensor:
    """Make ``(B, 33, 3)`` poses independent of where the person stands in
    the picture and how large they appear: move the hip centre to the origin
    and divide by the torso length (shoulder centre to hip centre)."""
    hips = (xyz[:, LEFT_HIP] + xyz[:, RIGHT_HIP]) / 2
    shoulders = (xyz[:, LEFT_SHOULDER] + xyz[:, RIGHT_SHOULDER]) / 2
    xyz = xyz - hips[:, None, :]
    torso = (shoulders - hips).norm(dim=1).clamp_min(1e-6)
    return xyz / torso[:, None, None]


def augment(points: torch.Tensor, rotate_deg: float, noise: float) -> torch.Tensor:
    """Random mirror, in-plane rotation and jitter of a ``(B, 33, 4)`` batch
    of already normalized poses."""
    points = points.clone()
    batch = points.shape[0]
    # Mirror: flip x and swap the left/right landmarks
    flip = torch.rand(batch, device=points.device) < 0.5
    mirrored = points[:, MIRROR].clone()
    mirrored[..., 0] = -mirrored[..., 0]
    points = torch.where(flip[:, None, None], mirrored, points)
    # Rotate around the camera axis (a slightly tilted camera)
    angle = (torch.rand(batch, device=points.device) * 2 - 1) * math.radians(rotate_deg)
    cos, sin = angle.cos()[:, None], angle.sin()[:, None]
    x, y = points[..., 0].clone(), points[..., 1].clone()
    points[..., 0] = cos * x - sin * y
    points[..., 1] = sin * x + cos * y
    # Landmark jitter
    points[..., :3] += torch.randn_like(points[..., :3]) * noise
    return points


def to_features(points: torch.Tensor, use_visibility: bool) -> torch.Tensor:
    """Flatten ``(B, 33, 4)`` poses into the model input: x, y, z per landmark
    (99 values), plus visibility (132) with ``use_visibility``."""
    if not use_visibility:
        points = points[..., :3]
    return points.flatten(1)
