import hashlib
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from app import vision


class YoloWeightIntegrityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.weights = self.root / "detector.pt"
        with ZipFile(self.weights, "w") as archive:
            archive.writestr("fixture/data.pkl", b"opaque test bytes")
            archive.writestr("fixture/version", b"3\n")
        self.payload = self.weights.read_bytes()
        self.hash = hashlib.sha256(self.payload).hexdigest()
        self.registry = Mock(models_dir=self.root)
        self.registry.get.return_value = None
        self.loader = Mock(side_effect=self.load_snapshot)
        self.model = Mock()
        self.start_patch(patch.object(vision, "_YOLO", None))
        self.start_patch(patch.object(vision.config, "YOLO_WEIGHTS", self.weights))
        self.start_patch(patch.dict(os.environ, {"YOLO_CONFIG_DIR": temp.name, "GAUGEVISION_YOLO_SHA256": ""}))
        self.start_patch(patch("app.vision_engine.registry.get_registry", return_value=self.registry))
        self.start_patch(patch.dict("sys.modules", {"ultralytics": SimpleNamespace(YOLO=self.loader)}))
        self.start_patch(patch.object(vision, "_resolve_device", return_value=("cpu", False, "CPU")))

    def start_patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def load_snapshot(self, path):
        snapshot = Path(path)
        self.assertNotEqual(snapshot, self.weights)
        self.assertEqual(snapshot.read_bytes(), self.payload)
        return self.model

    def test_rejects_unpinned_and_mismatched_custom_weights(self):
        for expected in ("", "not-a-digest", "f" * 64):
            with self.subTest(expected=expected), patch.object(vision, "_YOLO", None):
                os.environ["GAUGEVISION_YOLO_SHA256"] = expected
                self.assertIsNone(vision._load_yolo())
                self.assertFalse(vision.yolo_available())
        self.loader.assert_not_called()

    def test_uses_pinned_snapshot_once_and_cleans_it(self):
        os.environ["GAUGEVISION_YOLO_SHA256"] = self.hash.upper()
        self.assertIs(vision._load_yolo(), self.model)
        self.assertIs(vision._load_yolo(), self.model)
        self.model.predict.assert_called_once()
        self.loader.assert_called_once()
        self.assertFalse(Path(self.loader.call_args.args[0]).exists())

    def test_registry_digest_takes_precedence_over_environment(self):
        os.environ["GAUGEVISION_YOLO_SHA256"] = self.hash
        self.registry.get.return_value = SimpleNamespace(
            resolved_path=lambda models_dir: self.weights, sha256="f" * 64,
        )
        self.assertIsNone(vision._load_yolo())
        self.loader.assert_not_called()

    def test_rejects_pinned_file_without_checkpoint_metadata(self):
        with ZipFile(self.weights, "w") as archive:
            archive.writestr("fixture/data.pkl", b"opaque test bytes")
        os.environ["GAUGEVISION_YOLO_SHA256"] = hashlib.sha256(self.weights.read_bytes()).hexdigest()
        self.assertIsNone(vision._load_yolo())
        self.loader.assert_not_called()

    def test_rejects_pinned_file_that_is_not_a_zip(self):
        self.weights.write_bytes(b"not a checkpoint")
        os.environ["GAUGEVISION_YOLO_SHA256"] = hashlib.sha256(self.weights.read_bytes()).hexdigest()
        self.assertIsNone(vision._load_yolo())
        self.loader.assert_not_called()

    def test_loads_registered_weights_without_environment_digest(self):
        self.registry.get.return_value = SimpleNamespace(
            resolved_path=lambda models_dir: self.weights, sha256=self.hash,
        )
        self.assertIs(vision._load_yolo(), self.model)
        self.loader.assert_called_once()
