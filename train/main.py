"""Train a pose-type classifier (downdog, goddess, plank, tree, warrior, ...)
from body pose landmarks.

Input:  the 33 pose landmarks (nose, leftEyeInner, leftEye, ...) found under
        ``pose_landmarks`` in the JSON files the app's image inference writes.
        ``hand_landmarks`` / ``hand_gestures`` are never read.
Output: one class per pose type. The classes are the sub-folder names of the
        data directory:

            data/poses_data/
                downdog/*.json
                goddess/*.json
                plank/*.json
                ...

Example:
    python main.py --iterations 3000 --eval-period 100 --checkpoint-period 500
"""

import argparse
import json
import math
import random
from pathlib import Path

import numpy as np
import torch
from torch import nn

HERE = Path(__file__).resolve().parent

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


# -------------------------------------------------------------------- model


class PoseClassifier(nn.Module):
    """Small MLP: flattened landmarks in, one logit per pose type out."""

    def __init__(self, in_features: int, num_classes: int, hidden: list[int], dropout: float):
        super().__init__()
        layers, width = [], in_features
        for size in hidden:
            layers += [nn.Linear(width, size), nn.LayerNorm(size), nn.ReLU(), nn.Dropout(dropout)]
            width = size
        layers.append(nn.Linear(width, num_classes))
        self.net = nn.Sequential(*layers)

    def forward(self, x):
        return self.net(x)


@torch.no_grad()
def evaluate(model, points, labels, num_classes: int, use_visibility: bool):
    """Return ``(loss, accuracy, confusion)``; ``confusion[t, p]`` counts
    samples of true class ``t`` predicted as ``p``."""
    model.eval()
    logits = model(to_features(points, use_visibility))
    loss = nn.functional.cross_entropy(logits, labels).item()
    predicted = logits.argmax(1)
    confusion = torch.zeros(num_classes, num_classes, dtype=torch.long)
    for t, p in zip(labels.tolist(), predicted.tolist()):
        confusion[t, p] += 1
    accuracy = (predicted == labels).float().mean().item()
    model.train()
    return loss, accuracy, confusion


def print_report(confusion: torch.Tensor, classes: list[str]):
    width = max(len(c) for c in classes) + 2
    print("  per-class accuracy:")
    for i, name in enumerate(classes):
        total = confusion[i].sum().item()
        correct = confusion[i, i].item()
        share = correct / total if total else float("nan")
        print(f"    {name:<{width}}{share:6.1%}  ({correct}/{total})")
    print("  confusion matrix (rows: true, columns: predicted):")
    print("    " + " " * width + "".join(f"{c[:8]:>9}" for c in classes))
    for i, name in enumerate(classes):
        print(f"    {name:<{width}}" + "".join(f"{n:>9}" for n in confusion[i].tolist()))


# --------------------------------------------------------------------- main


def parse_args():
    p = argparse.ArgumentParser(
        description="Train a pose-type classifier from pose landmarks.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    g = p.add_argument_group("schedule")
    g.add_argument("--iterations", type=int, default=3000,
                   help="number of training iterations (batches)")
    g.add_argument("--eval-period", type=int, default=100,
                   help="evaluate on the validation set every N iterations")
    g.add_argument("--checkpoint-period", "--save-checkpoint-period", type=int, default=500,
                   help="save a checkpoint every N iterations (0: only best/last)")
    g.add_argument("--log-period", type=int, default=50,
                   help="print the training loss every N iterations")

    g = p.add_argument_group("data")
    g.add_argument("--data-dir", type=Path, default=HERE / "data" / "poses_data",
                   help="folder with one sub-folder of landmark .json files per pose type")
    g.add_argument("--eval-data-dir", type=Path, default=None,
                   help="separate folder (same layout) to evaluate on; "
                        "without it, --val-split of --data-dir is held out")
    g.add_argument("--val-split", type=float, default=0.2,
                   help="fraction of each class held out for evaluation")
    g.add_argument("--use-visibility", action="store_true",
                   help="also feed each landmark's visibility score to the model")
    g.add_argument("--no-augment", action="store_true",
                   help="disable mirror/rotation/jitter augmentation")
    g.add_argument("--augment-rotate", type=float, default=15.0,
                   help="maximum random rotation, in degrees")
    g.add_argument("--augment-noise", type=float, default=0.02,
                   help="landmark jitter, in torso lengths")

    g = p.add_argument_group("model and optimizer")
    g.add_argument("--hidden", type=int, nargs="+", default=[256, 128],
                   help="hidden layer sizes")
    g.add_argument("--dropout", type=float, default=0.2)
    g.add_argument("--batch-size", type=int, default=64)
    g.add_argument("--lr", type=float, default=1e-3, help="peak learning rate")
    g.add_argument("--weight-decay", type=float, default=1e-2)

    g = p.add_argument_group("run")
    g.add_argument("--output-dir", type=Path, default=HERE / "runs" / "pose_classifier",
                   help="where checkpoints are written")
    g.add_argument("--resume", type=Path, default=None,
                   help="checkpoint to continue training from")
    g.add_argument("--seed", type=int, default=0)
    g.add_argument("--device", default="auto",
                   help="auto, cpu, cuda or mps")
    args = p.parse_args()
    if args.iterations < 1 or args.eval_period < 1:
        p.error("--iterations and --eval-period must be at least 1")
    if not 0 < args.val_split < 1:
        p.error("--val-split must be between 0 and 1")
    return args


def pick_device(name: str) -> torch.device:
    if name != "auto":
        return torch.device(name)
    if torch.cuda.is_available():
        return torch.device("cuda")
    # The model is tiny; on Apple silicon the CPU is faster than MPS for it.
    return torch.device("cpu")


def main():
    args = parse_args()
    random.seed(args.seed)
    np.random.seed(args.seed)
    torch.manual_seed(args.seed)
    device = pick_device(args.device)

    # A resumed run must keep the model shape and class order of its checkpoint
    resumed = None
    if args.resume:
        resumed = torch.load(args.resume, map_location="cpu", weights_only=False)
        args.hidden = resumed["config"]["hidden"]
        args.dropout = resumed["config"]["dropout"]
        args.use_visibility = resumed["config"]["use_visibility"]

    print(f"Loading training data from {args.data_dir}")
    points, labels, classes = load_dataset(
        args.data_dir, resumed["classes"] if resumed else None
    )
    if args.eval_data_dir:
        print(f"Loading evaluation data from {args.eval_data_dir}")
        val_points, val_labels, _ = load_dataset(args.eval_data_dir, classes)
        train_points, train_labels = points, labels
    else:
        train_idx, val_idx = stratified_split(labels, args.val_split, args.seed)
        train_points, train_labels = points[train_idx], labels[train_idx]
        val_points, val_labels = points[val_idx], labels[val_idx]
    print(
        f"{len(classes)} classes: {', '.join(classes)}\n"
        f"{len(train_labels)} training / {len(val_labels)} evaluation samples, device: {device}"
    )

    def prepare(pts, lbl):
        pts = torch.from_numpy(pts).to(device)
        pts = torch.cat([normalize(pts[..., :3]), pts[..., 3:]], dim=-1)
        return pts, torch.from_numpy(lbl).to(device)

    train_points, train_labels = prepare(train_points, train_labels)
    val_points, val_labels = prepare(val_points, val_labels)

    in_features = NUM_LANDMARKS * (4 if args.use_visibility else 3)
    model = PoseClassifier(in_features, len(classes), args.hidden, args.dropout).to(device)
    optimizer = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=args.weight_decay)
    scheduler = torch.optim.lr_scheduler.OneCycleLR(
        optimizer, max_lr=args.lr, total_steps=args.iterations, pct_start=0.1
    )
    # Classes are not equally common; weight the loss so each counts the same
    counts = torch.bincount(train_labels, minlength=len(classes)).float()
    criterion = nn.CrossEntropyLoss(weight=(counts.sum() / (len(classes) * counts.clamp_min(1))))

    start_iteration, best_accuracy = 0, -1.0
    if resumed:
        model.load_state_dict(resumed["model"])
        start_iteration = resumed["iteration"]
        best_accuracy = resumed.get("best_accuracy", -1.0)
        if start_iteration < args.iterations and resumed.get("iterations") == args.iterations:
            optimizer.load_state_dict(resumed["optimizer"])
            scheduler.load_state_dict(resumed["scheduler"])
        else:
            # Different length of run: keep the weights, restart the schedule
            scheduler = torch.optim.lr_scheduler.OneCycleLR(
                optimizer, max_lr=args.lr,
                total_steps=max(1, args.iterations - start_iteration), pct_start=0.1,
            )
        print(f"Resumed from {args.resume} at iteration {start_iteration}")
        if start_iteration >= args.iterations:
            print(f"Nothing to do: checkpoint is already at --iterations {args.iterations}")

    args.output_dir.mkdir(parents=True, exist_ok=True)

    def save(name: str, iteration: int):
        path = args.output_dir / name
        torch.save(
            {
                "model": model.state_dict(),
                "optimizer": optimizer.state_dict(),
                "scheduler": scheduler.state_dict(),
                "iteration": iteration,
                "iterations": args.iterations,
                "best_accuracy": best_accuracy,
                "classes": classes,
                "landmark_names": LANDMARK_NAMES,
                "config": {
                    "in_features": in_features,
                    "hidden": args.hidden,
                    "dropout": args.dropout,
                    "use_visibility": args.use_visibility,
                },
            },
            path,
        )
        return path

    model.train()
    generator = torch.Generator(device="cpu").manual_seed(args.seed + start_iteration)
    order, cursor = torch.randperm(len(train_labels), generator=generator), 0
    running_loss, running_count = 0.0, 0
    iteration = start_iteration
    for iteration in range(start_iteration + 1, args.iterations + 1):
        # Next batch; reshuffle whenever the data set is used up
        if cursor + args.batch_size > len(order) and cursor > 0:
            order, cursor = torch.randperm(len(train_labels), generator=generator), 0
        batch = order[cursor : cursor + args.batch_size].to(device)
        cursor += args.batch_size

        batch_points = train_points[batch]
        if not args.no_augment:
            batch_points = augment(batch_points, args.augment_rotate, args.augment_noise)
        loss = criterion(model(to_features(batch_points, args.use_visibility)), train_labels[batch])
        optimizer.zero_grad()
        loss.backward()
        optimizer.step()
        scheduler.step()

        running_loss += loss.item()
        running_count += 1
        if args.log_period and iteration % args.log_period == 0:
            print(
                f"iter {iteration:>6}/{args.iterations}  "
                f"train loss {running_loss / running_count:.4f}  "
                f"lr {scheduler.get_last_lr()[0]:.2e}"
            )
            running_loss, running_count = 0.0, 0

        if iteration % args.eval_period == 0 or iteration == args.iterations:
            val_loss, accuracy, _ = evaluate(
                model, val_points, val_labels, len(classes), args.use_visibility
            )
            marker = ""
            if accuracy > best_accuracy:
                best_accuracy = accuracy
                save("best.pt", iteration)
                marker = "  (best, saved best.pt)"
            print(
                f"iter {iteration:>6}/{args.iterations}  "
                f"eval loss {val_loss:.4f}  eval accuracy {accuracy:.1%}{marker}"
            )

        if args.checkpoint_period and iteration % args.checkpoint_period == 0:
            path = save(f"checkpoint_{iteration:07d}.pt", iteration)
            print(f"iter {iteration:>6}/{args.iterations}  saved {path}")

    save("last.pt", iteration)

    # Final report, on the best weights seen during training
    best_path = args.output_dir / "best.pt"
    best = torch.load(best_path, map_location=device, weights_only=False)
    model.load_state_dict(best["model"])
    val_loss, accuracy, confusion = evaluate(
        model, val_points, val_labels, len(classes), args.use_visibility
    )
    print(
        f"\nBest model: iteration {best['iteration']}, "
        f"eval loss {val_loss:.4f}, eval accuracy {accuracy:.1%}"
    )
    print_report(confusion, classes)
    print(f"Checkpoints are in {args.output_dir}")


if __name__ == "__main__":
    main()
