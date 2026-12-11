"""Pose landmark data: loading it from inference JSON files (or from images,
through a ``Landmarker``) and turning poses into model input.

Only ``pose_landmarks`` is read; ``hand_landmarks`` / ``hand_gestures`` are
never used.
"""

import json
from pathlib import Path

import numpy as np
import torch

# Order of the pose landmarker's output; a landmark's "index" is its position
# here.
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


# --------------------------------------------------------------------- data


IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}


def list_samples(class_dir: Path):
    """The sample files of one class folder: its landmark ``.json`` files if
    it has any, otherwise its images. Returns ``(files, are_images)``."""
    if not class_dir.is_dir():
        return [], False
    files = sorted(p for p in class_dir.iterdir() if p.is_file())
    json_files = [p for p in files if p.suffix.lower() == ".json"]
    if json_files:
        return json_files, False
    return [p for p in files if p.suffix.lower() in IMAGE_EXTENSIONS], True


def points_from_document(doc: dict | None):
    """Pose landmarks of one inference document as a ``(33, 4)`` array of
    ``x, y, z, visibility`` (pixel-proportional x/y), or ``None`` if no pose
    was detected in that image."""
    if not doc:
        return None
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


def load_landmark_file(path: Path):
    """Read one inference JSON; see ``points_from_document``."""
    with open(path) as f:
        return points_from_document(json.load(f))


def load_dataset(data_dir: Path, classes: list[str] | None = None, landmarker=None):
    """Load ``<data_dir>/<class>/*``: one sub-folder per pose type, holding
    either landmark ``.json`` files or images. Images are run through
    ``landmarker`` (a ``Landmarker.Landmarker``) to get their landmarks.

    Returns ``(points, labels, classes)``: ``points`` is ``(N, 33, 4)``,
    ``labels`` is ``(N,)`` and ``classes`` the class names labels index into.
    """
    if not data_dir.is_dir():
        raise SystemExit(f"Data directory not found: {data_dir}")
    if classes is None:
        classes = sorted(
            d.name for d in data_dir.iterdir() if d.is_dir() and list_samples(d)[0]
        )
        if len(classes) < 2:
            raise SystemExit(
                "Need at least 2 class folders containing .json files or "
                f"images in {data_dir}"
            )
    points, labels = [], []
    for label, name in enumerate(classes):
        files, are_images = list_samples(data_dir / name)
        if are_images and landmarker is None:
            raise SystemExit(f"{data_dir / name} holds images but no landmarker was given")
        skipped = 0
        for path in files:
            if are_images:
                sample = points_from_document(landmarker.get(path))
            else:
                sample = load_landmark_file(path)
            if sample is None:
                skipped += 1
                continue
            points.append(sample)
            labels.append(label)
        note = f" ({skipped} skipped: no pose detected)" if skipped else ""
        kind = "images" if are_images else "samples"
        print(f"  {name:<12} {len(files) - skipped:>5} {kind}{note}")
    if not points:
        raise SystemExit(f"No usable samples found in {data_dir}")
    return np.stack(points), np.array(labels, dtype=np.int64), classes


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


def to_features(points: torch.Tensor, use_visibility: bool) -> torch.Tensor:
    """Flatten ``(B, 33, 4)`` poses into the model input: x, y, z per landmark
    (99 values), plus visibility (132) with ``use_visibility``."""
    if not use_visibility:
        points = points[..., :3]
    return points.flatten(1)
