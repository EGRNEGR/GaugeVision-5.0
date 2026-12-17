"""
GaugeVision 5.0 (T-09) — Unit-тесты конфигурации go2rtc, PTTManager, TTS ffmpeg и WebRTC URL.
"""
from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path

import yaml

GO2RTC_DIR = Path(__file__).resolve().parent.parent
if str(GO2RTC_DIR) not in sys.path:
    sys.path.insert(0, str(GO2RTC_DIR))

from ptt_manager import (  # noqa: E402
    DEFAULT_PTT_TTL_S,
    PTTManager,
    build_go2rtc_backchannel_post_url,
    build_stream_urls,
    build_tts_ffmpeg_command,
)


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class TestGo2RtcConfigAndPTT(unittest.TestCase):
    def test_go2rtc_yaml_valid_and_complete(self) -> None:
        cfg_path = GO2RTC_DIR / "go2rtc.yaml"
        data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        self.assertIsInstance(data, dict)
        self.assertEqual(data["api"]["listen"], ":1984")
        self.assertEqual(data["rtsp"]["listen"], ":8554")
        self.assertEqual(data["webrtc"]["listen"], ":8555")

        streams = data["streams"]
        self.assertIn("cam-01", streams)
        self.assertIn("cam-onvif-01", streams)
        self.assertIn("demo_phone", streams)

        cam01_joined = " ".join(streams["cam-01"])
        onvif_joined = " ".join(streams["cam-onvif-01"])
        self.assertIn("#backchannel=1", cam01_joined)
        self.assertIn("#backchannel=1", onvif_joined)
        self.assertIn("onvif://", onvif_joined)

        exec_sources = [
            src
            for entries in streams.values()
            if isinstance(entries, list)
            for src in entries
            if isinstance(src, str) and src.startswith("exec:ffmpeg")
        ]
        self.assertTrue(exec_sources, "Должен быть пример exec:ffmpeg-источника для аудио-предупреждения")

    def test_ptt_exclusive_lock_release_and_ttl_expiry(self) -> None:
        clock = _FakeClock(1000.0)
        ptt = PTTManager(default_ttl_s=DEFAULT_PTT_TTL_S, clock=clock)

        r1 = ptt.acquire("cam-01", "shift-lead-1")
        self.assertTrue(r1.granted)
        self.assertEqual(r1.holder_id, "shift-lead-1")
        self.assertAlmostEqual(r1.remaining_s, 30.0)

        # Второй пользователь на ту же камеру получает отказ
        r2 = ptt.acquire("cam-01", "shift-lead-2")
        self.assertFalse(r2.granted)
        self.assertEqual(r2.reason, "camera_busy")
        self.assertEqual(r2.holder_id, "shift-lead-1")

        # Другая камера доступна независимо
        r_other = ptt.acquire("cam-02", "shift-lead-2")
        self.assertTrue(r_other.granted)

        # Чужой пользователь не может снять блокировку
        self.assertFalse(ptt.release("cam-01", "shift-lead-2"))
        self.assertIsNotNone(ptt.status("cam-01"))

        # Владелец снимает блокировку -> второй пользователь может занять канал
        self.assertTrue(ptt.release("cam-01", "shift-lead-1"))
        r3 = ptt.acquire("cam-01", "shift-lead-2")
        self.assertTrue(r3.granted)

        # Истечение TTL (30 с) автоматически освобождает камеру
        clock.advance(30.1)
        self.assertIsNone(ptt.status("cam-01"))
        r4 = ptt.acquire("cam-01", "shift-lead-1")
        self.assertTrue(r4.granted)

    def test_ptt_thread_safety_concurrent_acquire(self) -> None:
        ptt = PTTManager(default_ttl_s=30.0)
        barrier = threading.Barrier(10)
        results: list[bool] = []
        res_lock = threading.Lock()

        def worker(uid: str) -> None:
            barrier.wait()
            res = ptt.acquire("cam-race", uid)
            with res_lock:
                results.append(res.granted)

        threads = [threading.Thread(target=worker, args=(f"user-{i}",)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

        self.assertEqual(len(results), 10)
        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count(False), 9)

    def test_tts_ffmpeg_command_and_backchannel_url(self) -> None:
        cmd = build_tts_ffmpeg_command("cam-01", "no_helmet", codec="opus")
        self.assertEqual(cmd[0], "ffmpeg")
        self.assertIn("/config/alerts/no_helmet.wav", cmd)
        self.assertIn("libopus", cmd)
        self.assertEqual(cmd[-1], "rtsp://127.0.0.1:8554/cam-01")

        cmd_pcmu = build_tts_ffmpeg_command("demo_phone", "custom_warn.mp3", codec="pcmu")
        self.assertIn("/config/alerts/custom_warn.mp3", cmd_pcmu)
        self.assertIn("pcm_mulaw", cmd_pcmu)
        self.assertEqual(cmd_pcmu[-1], "rtsp://127.0.0.1:8554/demo_phone")

        post_url = build_go2rtc_backchannel_post_url("cam-01", "zone_intrusion")
        self.assertIn("/api/streams?dst=cam-01&src=", post_url)
        self.assertIn("zone_intrusion.mp3", post_url)

        with self.assertRaises(ValueError):
            build_tts_ffmpeg_command("../bad", "no_helmet")
        with self.assertRaises(ValueError):
            build_tts_ffmpeg_command("cam-01", "../../etc/passwd.wav")

    def test_build_stream_urls_matches_contracts(self) -> None:
        urls = build_stream_urls("demo_phone", go2rtc_base="https://demo.local:1984", enable_backchannel=True)
        self.assertEqual(urls["gateway_offer"], "/api/v1/webrtc/demo_phone/offer")
        self.assertEqual(urls["gateway_streams"], "/api/v1/webrtc/streams")
        self.assertEqual(urls["go2rtc_webrtc"], "https://demo.local:1984/api/webrtc?src=demo_phone")
        self.assertEqual(urls["go2rtc_ws"], "wss://demo.local:1984/api/ws?src=demo_phone")
        self.assertEqual(urls["go2rtc_mse"], "https://demo.local:1984/api/stream.mp4?src=demo_phone")
        self.assertIn("media=video+audio+microphone", urls["browser_ingest"])
        self.assertEqual(urls["rtsp_backchannel"], "rtsp://demo.local:8555/demo_phone?backchannel=1".replace("8555", "8554"))

        urls_ro = build_stream_urls("cam-01", enable_backchannel=False)
        self.assertTrue(urls_ro["go2rtc_ws"].startswith("ws://"))
        self.assertTrue(urls_ro["browser_ingest"].endswith("media=video+audio"))

        with self.assertRaises(ValueError):
            build_stream_urls("bad cam!")


if __name__ == "__main__":
    unittest.main()
