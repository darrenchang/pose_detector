"""Train a pose-type classifier (downdog, goddess, plank, tree, warrior, ...)
from body pose landmarks.

Input:  the 33 pose landmarks (nose, leftEyeInner, leftEye, ...) found under
        ``pose_landmarks`` in the JSON files the app's image inference writes.
        ``hand_landmarks`` / ``hand_gestures`` are never read.
Output: one class per pose type. The classes are the sub-folder names of the
        training data directory:

            data/poses_data/
                downdog/*.json
                goddess/*.json
                plank/*.json
                ...

Everything in --data-dir is used for training. Validation uses a separate
folder, --val-data-dir, with the same layout. Either folder may hold images
instead of .json files; their pose landmarks are then extracted with the
MediaPipe pose landmarker and cached.

Example:
    python main.py --iterations 3000 --eval-period 100 --checkpoint-period 500
"""

import argparse
from pathlib import Path

from Train import train

HERE = Path(__file__).resolve().parent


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
                   help="training data: one sub-folder per pose type, holding "
                        "landmark .json files or images; all of it is trained on")
    g.add_argument("--val-data-dir", type=Path,
                   default=HERE / "data" / "poses_img" / "TEST",
                   help="validation data, same layout as --data-dir; "
                        "only ever used for evaluation")
    g.add_argument("--landmark-cache-dir", type=Path,
                   default=HERE / "data" / "landmarks_cache",
                   help="where pose landmarks extracted from images are cached")
    g.add_argument("--pose-landmarker", type=Path, default=None,
                   help="MediaPipe pose landmarker .task file used for images "
                        "(default: the app's copy, downloaded if missing)")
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
    g.add_argument("--tensorboard-dir", type=Path, default=None,
                   help="where TensorBoard logs are written "
                        "(default: <output-dir>/tensorboard)")
    g.add_argument("--no-tensorboard", action="store_true",
                   help="do not write TensorBoard logs")
    g.add_argument("--resume", type=Path, default=None,
                   help="checkpoint to continue training from")
    g.add_argument("--seed", type=int, default=0)
    g.add_argument("--device", default="auto",
                   help="auto, cpu, cuda or mps")
    args = p.parse_args()
    if args.iterations < 1 or args.eval_period < 1:
        p.error("--iterations and --eval-period must be at least 1")
    return args


def main():
    train(parse_args())


if __name__ == "__main__":
    main()
