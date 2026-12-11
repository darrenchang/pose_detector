"""Training loop, evaluation and checkpointing for the pose classifier."""

import random
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import torch
from torch import nn
from torch.utils.tensorboard import SummaryWriter

from Augmentation import augment
from Dataloader import (
    LANDMARK_NAMES,
    NUM_LANDMARKS,
    load_dataset,
    normalize,
    to_features,
)
from Landmarker import Landmarker
from Model import PoseClassifier


def create_run_dir(runs_dir: Path) -> Path:
    """Create and return a new ``<runs_dir>/<yyyy_mm_dd-hh_mm_ss>/`` folder
    (local time, e.g. ``2026_12_12-17_43_12``) with its ``models/``
    sub-folder. Every training gets its own."""
    started = datetime.now()
    while True:
        run_dir = runs_dir / started.strftime("%Y_%m_%d-%H_%M_%S")
        try:
            (run_dir / "models").mkdir(parents=True)
            return run_dir
        except FileExistsError:
            # Another run started in the same second: take the next one
            started += timedelta(seconds=1)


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


def pick_device(name: str) -> torch.device:
    if name != "auto":
        return torch.device(name)
    if torch.cuda.is_available():
        return torch.device("cuda")
    # The model is tiny; on Apple silicon the CPU is faster than MPS for it.
    return torch.device("cpu")


def train(args):
    """Run the whole training described by ``args`` (see ``main.parse_args``):
    load the data, train, evaluate and checkpoint periodically, then report
    on the best weights."""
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

    # Only used for data folders that hold images rather than landmark JSON
    landmarker = Landmarker(args.landmark_cache_dir, args.pose_landmarker)

    # All of --data-dir is trained on; evaluation uses --val-data-dir only
    print(f"Loading training data from {args.data_dir}")
    train_points, train_labels, classes = load_dataset(
        args.data_dir, resumed["classes"] if resumed else None, landmarker
    )
    print(f"Loading validation data from {args.val_data_dir}")
    val_points, val_labels, _ = load_dataset(args.val_data_dir, classes, landmarker)
    print(
        f"{len(classes)} classes: {', '.join(classes)}\n"
        f"{len(train_labels)} training / {len(val_labels)} validation samples, device: {device}"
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

    # Each training writes to its own runs/<yyyy_mm_dd-hh_mm_ss>/ folder:
    #   models/       checkpoints (checkpoint_<iteration>.pt, best.pt, last.pt)
    #   tensorboard/  TensorBoard event files
    # A resumed training is a new run too, so its best.pt is the best of
    # this run only.
    run_dir = create_run_dir(args.runs_dir)
    models_dir = run_dir / "models"
    print(f"Run folder: {run_dir}")

    def save(name: str, iteration: int):
        path = models_dir / name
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

    # TensorBoard: view all runs with `tensorboard --logdir runs`
    writer = None
    if not args.no_tensorboard:
        writer = SummaryWriter(run_dir / "tensorboard")
        writer.add_text(
            "config",
            "\n".join(f"    {k}: {v}" for k, v in sorted(vars(args).items())),
            start_iteration,
        )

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
        if writer:
            writer.add_scalar("train/loss", loss.item(), iteration)
            writer.add_scalar("train/learning_rate", optimizer.param_groups[0]["lr"], iteration)
        if args.log_period and iteration % args.log_period == 0:
            print(
                f"iter {iteration:>6}/{args.iterations}  "
                f"train loss {running_loss / running_count:.4f}  "
                f"lr {scheduler.get_last_lr()[0]:.2e}"
            )
            running_loss, running_count = 0.0, 0

        if iteration % args.eval_period == 0 or iteration == args.iterations:
            val_loss, accuracy, confusion = evaluate(
                model, val_points, val_labels, len(classes), args.use_visibility
            )
            if writer:
                writer.add_scalar("eval/loss", val_loss, iteration)
                writer.add_scalar("eval/accuracy", accuracy, iteration)
                for i, name in enumerate(classes):
                    total = confusion[i].sum().item()
                    if total:
                        writer.add_scalar(
                            f"eval_accuracy_per_class/{name}",
                            confusion[i, i].item() / total,
                            iteration,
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
    if writer:
        writer.close()

    # Final report, on the best weights seen during training
    best_path = models_dir / "best.pt"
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
    print(f"Checkpoints are in {models_dir}")
