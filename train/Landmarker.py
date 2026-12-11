"""Pose landmark extraction from images, for data folders that hold pictures
instead of the app's inference JSON files.

Runs the same MediaPipe pose landmarker the app uses and produces documents
in the same shape as its ``/api/model/inference_image`` results (pose only:
hands are never detected here). Results are cached, one JSON file per image,
in a separate cache folder so the image folders themselves are left untouched.
"""

import hashlib
import json
import urllib.request
from pathlib import Path

from Dataloader import LANDMARK_NAMES

HERE = Path(__file__).resolve().parent
MODEL_NAME = "pose_landmarker_full.task"
MODEL_URL = (
    "https://storage.googleapis.com/mediapipe-models/pose_landmarker/"
    "pose_landmarker_full/float16/latest/pose_landmarker_full.task"
)
# The app keeps its copy of the model here; reuse it when it is around
APP_MODEL = HERE.parent / "app" / "src" / "pose" / MODEL_NAME


def find_model(model_path: Path | None = None) -> Path:
    """Path of the pose landmarker model, downloading it if there is none."""
    if model_path is not None:
        if not model_path.is_file():
            raise SystemExit(f"Pose landmarker model not found: {model_path}")
        return model_path
    local = HERE / MODEL_NAME
    for candidate in (APP_MODEL, local):
        if candidate.is_file():
            return candidate
    print(f"Downloading the pose landmarker model to {local}...")
    urllib.request.urlretrieve(MODEL_URL, local)
    return local


class Landmarker:
    """Turns images into pose landmark documents, with an on-disk cache."""

    def __init__(self, cache_dir: Path, model_path: Path | None = None):
        self.cache_dir = cache_dir
        self.model_path = model_path
        self._recognizer = None

    def _get_recognizer(self):
        # Loaded on first use, so runs that only read JSON (or only hit the
        # cache) never need mediapipe at all
        if self._recognizer is None:
            try:
                from mediapipe.tasks import python
                from mediapipe.tasks.python import vision
            except ImportError:
                raise SystemExit(
                    "Reading landmarks from images needs mediapipe: "
                    "pip install -r requirements.txt"
                )
            options = vision.PoseLandmarkerOptions(
                base_options=python.BaseOptions(
                    model_asset_path=str(find_model(self.model_path))
                ),
            )
            self._recognizer = vision.PoseLandmarker.create_from_options(options)
        return self._recognizer

    def _cache_path(self, image_path: Path) -> Path:
        # Keyed by the image's folder so two data sets never share entries
        folder = image_path.resolve().parent
        digest = hashlib.sha1(str(folder).encode()).hexdigest()[:10]
        return self.cache_dir / f"{folder.name}-{digest}" / f"{image_path.name}.json"

    def infer(self, image_path: Path) -> dict | None:
        """Run the model on one image. ``None`` if it cannot be decoded."""
        import cv2
        import mediapipe as mp
        import numpy as np

        # imdecode instead of imread: same decoding as the app, and it copes
        # with non-ASCII paths
        frame = cv2.imdecode(np.fromfile(image_path, dtype=np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            return None
        height, width = frame.shape[:2]
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        result = self._get_recognizer().detect(
            mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)
        )
        landmarks = []
        if result.pose_landmarks:
            landmarks = [
                {
                    "index": i,
                    "name": LANDMARK_NAMES[i],
                    "x": lm.x,
                    "y": lm.y,
                    "z": lm.z,
                    "visibility": lm.visibility,
                }
                for i, lm in enumerate(result.pose_landmarks[0])
            ]
        return {
            "image": {"filename": image_path.name, "width": width, "height": height},
            "pose_landmarks": landmarks,
        }

    def get(self, image_path: Path) -> dict | None:
        """Landmark document for an image, from the cache when the image has
        not changed since it was computed."""
        cache_path = self._cache_path(image_path)
        stat = image_path.stat()
        source = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
        if cache_path.is_file():
            try:
                with open(cache_path) as f:
                    doc = json.load(f)
                if doc.get("source") == source:
                    return doc
            except (OSError, ValueError):
                pass  # unreadable cache entry: recompute it
        doc = self.infer(image_path)
        if doc is None:
            return None
        doc["source"] = source
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_suffix(".tmp")
        with open(tmp, "w") as f:
            json.dump(doc, f)
        tmp.replace(cache_path)
        return doc
