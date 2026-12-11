"""Training-time augmentation of pose landmarks."""

import math

import torch

from Dataloader import LANDMARK_NAMES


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
