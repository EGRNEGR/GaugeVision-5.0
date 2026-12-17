"""
Отрицательные тесты обходов проверки весов YOLO (ревью IND-REQ-03, цикл интеграции 2).

Проверяется то, что можно доказать тестом: нечётный формат/тип источника, предел размера, подмена файла после
проверки (TOCTOU: загрузчику отдаётся проверенная копия), нормализация SHA, повреждённые и двусмысленные архивы,
отсутствие других путей загрузки YOLO и небезопасной десериализации в коде приложения. Исправлены F-1 (только `.pt`),
F-2 (предел размера), F-3 (Needle загружаются из сверенных байт), F-4 смягчён (закрепление штатных SHA в коде,
необязательный SHA манифеста). Остаточные риски (манифест не подписан; SHA подтверждает только совпадение с эталоном;
проверка ZIP — не безопасная десериализация) описаны в MODEL_SECURITY_REVIEW.md и тестами не снимаются.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zipfile import ZIP_DEFLATED, ZipFile

import numpy as np

from app import vision

APP = Path(vision.__file__).resolve().parent


def make_zip(path: Path, names=("fixture/data.pkl", "fixture/version")) -> bytes:
    with ZipFile(path, "w") as archive:
        for n in names:
            archive.writestr(n, b"opaque test bytes")
    return path.read_bytes()


class YoloBypassTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.weights = self.root / "detector.pt"
        self.payload = make_zip(self.weights)
        self.hash = hashlib.sha256(self.payload).hexdigest()
        self.registry = Mock(models_dir=self.root)
        self.registry.get.return_value = None
        self.loader = Mock(side_effect=self.load_snapshot)
        self.model = Mock()
        self.expected_bytes = self.payload
        for p in (patch.object(vision, "_YOLO", None), patch.object(vision.config, "YOLO_WEIGHTS", self.weights),
                  patch.dict(os.environ, {"YOLO_CONFIG_DIR": temp.name, "GAUGEVISION_YOLO_SHA256": self.hash}),
                  patch("app.vision_engine.registry.get_registry", return_value=self.registry),
                  patch.dict("sys.modules", {"ultralytics": SimpleNamespace(YOLO=self.loader)}),
                  patch.object(vision, "_resolve_device", return_value=("cpu", False, "CPU"))):
            self.addCleanup(p.stop)
            p.start()

    def load_snapshot(self, path):
        self.assertEqual(Path(path).read_bytes(), self.expected_bytes)
        return self.model

    def assert_refused(self):
        self.assertIsNone(vision._load_yolo())
        self.loader.assert_not_called()

    # -- формат и тип источника ------------------------------------------------------------------
    def test_non_pt_format_is_refused_even_with_matching_digest(self):
        """F-1 (исправлено): формат не `.pt` при совпавшем SHA — отказ до копирования и вызова загрузчика."""
        for name in ("detector.onnx", "detector.pt.bak", "detector"):
            with self.subTest(name), patch.object(vision, "_YOLO", None):
                other = self.root / name
                other.write_bytes(self.payload)
                with patch.object(vision.config, "YOLO_WEIGHTS", other):
                    self.assert_refused()

    def test_symlink_named_pt_to_non_pt_target_is_refused(self):
        target = self.root / "detector.onnx"
        target.write_bytes(self.payload)
        link = self.root / "alias.pt"
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError):
            self.skipTest("символические ссылки недоступны без привилегий")
        with patch.object(vision.config, "YOLO_WEIGHTS", link):
            self.assert_refused()          # формат проверяется у разрешённого пути, а не у имени ссылки

    @unittest.skipUnless(os.name == "nt", "альтернативные потоки есть только в NTFS")
    def test_ntfs_alternate_stream_is_refused(self):
        host = self.root / "host.bin"
        host.write_bytes(b"")
        stream = Path(f"{host}:hidden.pt")
        try:
            stream.write_bytes(self.payload)
        except OSError:
            self.skipTest("файловая система без альтернативных потоков")
        for path in (stream, Path(f"{self.weights}:hidden")):
            with self.subTest(str(path)), patch.object(vision, "_YOLO", None), \
                    patch.object(vision.config, "YOLO_WEIGHTS", path):
                self.assert_refused()

    def test_snapshot_name_does_not_depend_on_configured_name(self):
        upper = self.root / "Detector.PT"
        upper.write_bytes(self.payload)
        with patch.object(vision.config, "YOLO_WEIGHTS", upper):
            self.assertIs(vision._load_yolo(), self.model)
        self.assertEqual(Path(self.loader.call_args.args[0]).name, "weights.pt")

    def test_directory_is_refused(self):
        d = self.root / "weights.pt"
        d.mkdir()
        with patch.object(vision.config, "YOLO_WEIGHTS", d):
            self.assert_refused()

    def test_size_limit_refuses_before_copy(self):
        """F-2 (исправлено): файл больше `MODEL_MAX_WEIGHTS_BYTES` отвергается до создания копии."""
        target = self.root / "snapshot.pt"
        with patch.object(vision.config, "MODEL_MAX_WEIGHTS_BYTES", len(self.payload) - 1):
            with self.assertRaisesRegex(ValueError, "предел"):
                vision._copy_verified_yolo_weights(self.weights, target, self.hash)
            self.assertFalse(target.exists())
            self.assert_refused()
        with patch.object(vision.config, "MODEL_MAX_WEIGHTS_BYTES", len(self.payload)), patch.object(vision, "_YOLO", None):
            self.assertIs(vision._load_yolo(), self.model)      # ровно на пределе — допускается

    def test_size_limit_holds_when_file_grows_during_copy(self):
        regular = os.stat(self.weights)
        small = SimpleNamespace(st_mode=regular.st_mode, st_size=0)     # stat показал 0 байт, затем файл «дописали»
        with patch.object(vision.config, "MODEL_MAX_WEIGHTS_BYTES", len(self.payload) - 1), \
                patch.object(vision.os, "fstat", return_value=small):
            with self.assertRaisesRegex(ValueError, "предел"):
                vision._copy_verified_yolo_weights(self.weights, self.root / "snapshot.pt", self.hash)

    def test_zip_bomb_declared_size_is_refused(self):
        with ZipFile(self.weights, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr("fixture/data.pkl", b"\0" * (4 * 1024 * 1024))
            archive.writestr("fixture/version", b"3\n")
        os.environ["GAUGEVISION_YOLO_SHA256"] = hashlib.sha256(self.weights.read_bytes()).hexdigest()
        with patch.object(vision.config, "MODEL_MAX_WEIGHTS_BYTES", 1024 * 1024):
            self.assertLess(self.weights.stat().st_size, 1024 * 1024)
            self.assert_refused()

    def test_relative_path_with_parent_segments_is_resolved_and_still_needs_a_pin(self):
        rel = Path(os.path.relpath(self.weights, Path.cwd().anchor)) if os.name != "nt" else self.weights
        sneaky = self.root / "a" / ".." / self.weights.name
        (self.root / "a").mkdir()
        os.environ["GAUGEVISION_YOLO_SHA256"] = ""
        with patch.object(vision.config, "YOLO_WEIGHTS", sneaky):
            self.assert_refused()                       # нет закрепления — отказ, `..` не даёт обхода
        os.environ["GAUGEVISION_YOLO_SHA256"] = self.hash
        with patch.object(vision.config, "YOLO_WEIGHTS", sneaky), patch.object(vision, "_YOLO", None):
            self.assertIs(vision._load_yolo(), self.model)   # с закреплением — загрузка проверенной копии
        self.assertTrue(rel)

    def test_symlink_to_other_content_does_not_inherit_registry_trust(self):
        other = self.root / "other.pt"
        make_zip(other, names=("fixture/data.pkl", "fixture/version", "extra/blob.bin"))
        link = self.root / "gauge_yolov8.pt"
        try:
            os.symlink(other, link)
        except (OSError, NotImplementedError):
            self.skipTest("символические ссылки недоступны без привилегий")
        self.registry.get.return_value = SimpleNamespace(resolved_path=lambda md: link, sha256=self.hash)
        os.environ["GAUGEVISION_YOLO_SHA256"] = ""
        with patch.object(vision.config, "YOLO_WEIGHTS", link):
            self.assert_refused()          # ссылка разыменована, содержимое другое: SHA реестра не совпал

    # -- хеш и закрепление -----------------------------------------------------------------------------
    def test_pin_is_normalised_but_never_trusted_when_malformed(self):
        os.environ["GAUGEVISION_YOLO_SHA256"] = f"  {self.hash.upper()}\n"
        self.assertIs(vision._load_yolo(), self.model)
        for bad in (self.hash[:-1], self.hash + "0", self.hash.replace(self.hash[0], "g", 1), "0" * 64):
            with patch.object(vision, "_YOLO", None):
                os.environ["GAUGEVISION_YOLO_SHA256"] = bad
                self.assertIsNone(vision._load_yolo())
        self.loader.assert_called_once()

    def test_registry_record_without_valid_digest_fails_closed(self):
        for sha in ("", "xyz", None):
            self.registry.get.return_value = SimpleNamespace(resolved_path=lambda md: self.weights, sha256=sha or "")
            os.environ["GAUGEVISION_YOLO_SHA256"] = ""
            with patch.object(vision, "_YOLO", None):
                self.assertIsNone(vision._load_yolo())
        self.loader.assert_not_called()

    def test_file_replaced_after_verification_does_not_reach_the_loader(self):
        """TOCTOU: после копирования и сверки исходный файл подменяют; загрузчик получает проверенные байты."""
        real = vision._validate_yolo_archive

        def swap_then_validate(snapshot):
            self.weights.write_bytes(b"malicious replacement")
            return real(snapshot)

        with patch.object(vision, "_validate_yolo_archive", side_effect=swap_then_validate):
            self.assertIs(vision._load_yolo(), self.model)
        self.loader.assert_called_once()   # load_snapshot проверил: байты копии = исходному эталону
        self.assertNotEqual(self.weights.read_bytes(), self.payload)

    # -- архивы --------------------------------------------------------------------------------------------
    def test_ambiguous_or_truncated_archives_are_refused(self):
        cases = {
            "two roots": ("a/data.pkl", "a/version", "b/data.pkl", "b/version"),
            "no version": ("a/data.pkl",),
            "version in other root": ("a/data.pkl", "b/version"),
        }
        for label, names in cases.items():
            with self.subTest(label), patch.object(vision, "_YOLO", None):
                payload = make_zip(self.weights, names)
                os.environ["GAUGEVISION_YOLO_SHA256"] = hashlib.sha256(payload).hexdigest()
                self.assertIsNone(vision._load_yolo())
        truncated = self.payload[: len(self.payload) // 2]
        self.weights.write_bytes(truncated)
        os.environ["GAUGEVISION_YOLO_SHA256"] = hashlib.sha256(truncated).hexdigest()
        with patch.object(vision, "_YOLO", None):
            self.assertIsNone(vision._load_yolo())
        self.loader.assert_not_called()

    # -- другие пути загрузки и режим безопасной загрузки --------------------------------------------
    def test_safe_load_flag_is_not_enabled_by_the_application(self):
        os.environ.pop("ULTRALYTICS_SAFE_LOAD", None)
        vision._load_yolo()
        self.assertNotIn("ULTRALYTICS_SAFE_LOAD", os.environ)
        for py in APP.rglob("*.py"):
            self.assertNotIn("ULTRALYTICS_SAFE_LOAD", py.read_text(encoding="utf-8"), py.name)


class RegistryHardeningTests(unittest.TestCase):
    """`ModelRegistry` (модели Needle): формат, размер, TOCTOU, защита манифеста."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.manifest = self.root / "registry.json"

    def registry(self, *entries):
        from app.vision_engine.registry import ModelRegistry

        models = [{"model_id": mid, "architecture": "T", "task": "needle_seg", "version": "1", "filename": fn,
                   "format": fmt, "sha256": sha} for mid, fn, fmt, sha in entries]
        self.manifest.write_text(json.dumps({"schema": "gv.model_registry/1", "models": models}), encoding="utf-8")
        return ModelRegistry(models_dir=self.root, manifest_path=self.manifest)

    def write(self, name, data=b"model bytes"):
        (self.root / name).write_bytes(data)
        return hashlib.sha256(data).hexdigest()

    def test_format_must_match_extension(self):
        sha = self.write("m.pt")
        self.write("m.bin")
        reg = self.registry(("as_onnx", "m.pt", "onnx", sha), ("bin", "m.bin", "pt", sha), ("pkl", "m.pt", "pkl", sha),
                            ("ok", "m.pt", "pt", sha))
        for mid in ("as_onnx", "bin", "pkl"):
            path, err = reg.verify_and_resolve(mid)
            self.assertIsNone(path, mid)
            self.assertIn("model_format_mismatch", err)
        self.assertEqual(reg.verify_and_resolve("ok"), (self.root / "m.pt", None))

    def test_size_limit_and_digest_syntax(self):
        data = b"x" * 4096
        sha = self.write("big.pt", data)
        reg = self.registry(("big", "big.pt", "pt", sha), ("nonhex", "big.pt", "pt", "g" * 64))
        from app import config

        with patch.object(config, "MODEL_MAX_WEIGHTS_BYTES", len(data) - 1):
            self.assertEqual(reg.verify_and_resolve("big"), (None, "model_too_large:big"))
        with patch.object(config, "MODEL_MAX_WEIGHTS_BYTES", len(data)):
            self.assertEqual(reg.verify_and_resolve("big"), (self.root / "big.pt", None))
        self.assertEqual(reg.verify_and_resolve("nonhex"), (None, "model_sha256_missing:nonhex"))

    def test_verify_and_read_returns_the_verified_bytes(self):
        """F-3 (исправлено): загрузчику отдаются сверенные байты; подмена файла после проверки на них не влияет."""
        data = b"genuine weights"
        sha = self.write("m.pt", data)
        reg = self.registry(("m", "m.pt", "pt", sha))
        blob, err = reg.verify_and_read("m")
        self.write("m.pt", b"swapped after verification")
        self.assertEqual((blob, err), (data, None))
        self.assertEqual(reg.verify_and_read("m"), (None, "model_sha256_mismatch:m"))

    def test_needle_estimators_load_only_verified_bytes(self):
        from app.vision_engine import estimators

        for cls in (estimators.NeuralKeypointEstimator, estimators.NeuralSegEstimator):
            with self.subTest(cls.__name__):
                reg = Mock()
                reg.verify_and_resolve.side_effect = AssertionError("путь с окном TOCTOU")
                reg.verify_and_read.return_value = (None, "model_sha256_mismatch:x")
                with patch.object(estimators, "get_registry", return_value=reg):
                    est = cls()
                    self.assertEqual(est.estimate_batch([np.zeros((32, 32, 3), np.uint8)])[0].reject_reason,
                                     est._load_error)
                self.assertIn("model_sha256_mismatch", est._load_error)
                reg.verify_and_resolve.assert_not_called()

    # -- F-4: доверенность манифеста ---------------------------------------------------------------------
    def test_builtin_pins_match_shipped_registry(self):
        from app.vision_engine.registry import BUILTIN_SHA256_PINS, ModelRegistry

        shipped = ModelRegistry()
        for mid, sha in BUILTIN_SHA256_PINS.items():
            self.assertEqual(shipped.get(mid).sha256, sha, mid)

    def test_pinned_model_with_rewritten_digest_is_disabled(self):
        """F-4 (митигация): подмена файла штатной модели вместе с её SHA в манифесте не даёт загрузки."""
        sha = self.write("needle_seg_v31.pt", b"attacker weights")
        reg = self.registry(("needle_seg_v31_pt", "needle_seg_v31.pt", "pt", sha), ("other", "needle_seg_v31.pt", "pt", sha))
        self.assertEqual(reg.verify_and_read("needle_seg_v31_pt"), (None, "model_sha256_missing:needle_seg_v31_pt"))
        self.assertEqual(reg.verify_and_read("other")[1], None)       # незакреплённые id — по SHA манифеста

    def test_yolo_registry_record_with_rewritten_digest_is_refused(self):
        payload = make_zip(self.root / "gauge_yolov8.pt")
        reg = self.registry(("gauge_yolov8_legacy", "gauge_yolov8.pt", "pt", hashlib.sha256(payload).hexdigest()))
        loader = Mock()
        with patch.object(vision, "_YOLO", None), patch.object(vision.config, "YOLO_WEIGHTS", self.root / "gauge_yolov8.pt"), \
                patch.dict(os.environ, {"GAUGEVISION_YOLO_SHA256": hashlib.sha256(payload).hexdigest()}), \
                patch("app.vision_engine.registry.get_registry", return_value=reg), \
                patch.dict("sys.modules", {"ultralytics": SimpleNamespace(YOLO=loader)}):
            self.assertIsNone(vision._load_yolo())    # и переменная окружения не подменяет запись реестра
        loader.assert_not_called()

    def test_corrupted_or_ambiguous_manifest_is_empty(self):
        from app.vision_engine.registry import ModelRegistry

        sha = self.write("m.pt")
        good = {"model_id": "m", "architecture": "T", "task": "t", "version": "1", "filename": "m.pt", "format": "pt",
                "sha256": sha}
        cases = {"broken json": '{"models": [', "duplicate id": json.dumps({"models": [good, good]}),
                 "invalid later entry": json.dumps({"models": [good, {"model_id": "x"}]})}
        for label, text in cases.items():
            with self.subTest(label):
                self.manifest.write_text(text, encoding="utf-8")
                reg = ModelRegistry(models_dir=self.root, manifest_path=self.manifest)
                self.assertEqual(reg.list_models(), [])
                self.assertEqual(reg.verify_and_read("m"), (None, "model_not_registered:m"))

    def test_optional_manifest_digest_pin(self):
        sha = self.write("m.pt")
        self.registry(("m", "m.pt", "pt", sha))
        digest = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        from app.vision_engine.registry import ModelRegistry

        for pin, loaded in ((digest.upper(), True), ("f" * 64, False), ("not-hex", False), ("", True)):
            with self.subTest(pin), patch.dict(os.environ, {"GAUGEVISION_MODEL_REGISTRY_SHA256": pin}):
                reg = ModelRegistry(models_dir=self.root, manifest_path=self.manifest)
                self.assertEqual(reg.get("m") is not None, loaded)


class CodebaseLoadSitesTests(unittest.TestCase):
    """Обход через другой путь загрузки: перечень всех мест, где код приложения создаёт модель или читает pickle."""

    def calls(self, attr_names):
        found = []
        for py in APP.rglob("*.py"):
            tree = ast.parse(py.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    f = node.func
                    name = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else None)
                    if name in attr_names:
                        found.append((py.relative_to(APP).as_posix(), node))
        return found

    def test_yolo_constructor_is_called_only_by_the_verified_loader(self):
        sites = self.calls({"YOLO"})
        self.assertEqual([s[0] for s in sites], ["vision.py"], sites)

    def test_application_does_not_load_through_verify_and_resolve(self):
        """F-3: путь из `verify_and_resolve` перечитывается загрузчиком; в приложении — только `verify_and_read`."""
        self.assertEqual(self.calls({"verify_and_resolve"}), [])
        self.assertEqual(sorted({p for p, _ in self.calls({"verify_and_read"})}), ["vision_engine/estimators.py"])

    def test_every_torch_load_uses_weights_only(self):
        sites = self.calls({"load"})
        torch_loads = [(p, n) for p, n in sites if isinstance(n.func, ast.Attribute)
                       and isinstance(n.func.value, ast.Name) and n.func.value.id == "torch"]
        self.assertTrue(torch_loads)
        for path, node in torch_loads:
            kw = {k.arg: k.value for k in node.keywords}
            self.assertIn("weights_only", kw, path)
            self.assertIsInstance(kw["weights_only"], ast.Constant)
            self.assertIs(kw["weights_only"].value, True, path)

    def test_no_pickle_or_unsafe_deserialisation_in_application_code(self):
        for py in APP.rglob("*.py"):
            tree = ast.parse(py.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    self.assertFalse({a.name for a in node.names} & {"pickle", "dill", "cloudpickle", "marshal"},
                                     py.name)
                if isinstance(node, ast.ImportFrom):
                    self.assertNotIn(node.module, ("pickle", "dill", "cloudpickle", "marshal"), py.name)


if __name__ == "__main__":
    unittest.main()
