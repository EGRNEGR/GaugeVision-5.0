"""Loopback RTSP fixture for GaugeVision validation with real H.264 RTP from FFmpeg.

Копия C:/Users/Egoru/Documents/GaugeVision-3.1-Acceptance/tools/rtsp_fixture.py без изменений логики.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import subprocess
import socket
import tempfile
import time
from pathlib import Path

HOST = "127.0.0.1"
SESSION = "gv-rtsp-test"
CONTROL = "trackID=0"

class Stream(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.viewers: dict[asyncio.StreamWriter, int] = {}
        self.offline = False
        self.packets_sent = 0

    def datagram_received(self, packet: bytes, _address: tuple[str, int]) -> None:
        for viewer, channel in list(self.viewers.items()):
            if viewer.is_closing():
                continue
            if viewer.transport.get_write_buffer_size() >= 1_000_000:
                viewer.close()
                continue
            viewer.write(bytes((36, channel)) + len(packet).to_bytes(2, "big") + packet)
            self.packets_sent += 1

    async def outages(self, every: float, duration: float) -> None:
        while True:
            await asyncio.sleep(every)
            self.offline = True
            print(f"{time.time():.3f} RTSP offline; packet deliveries={self.packets_sent}", flush=True)
            for viewer in list(self.viewers):
                viewer.close()
            await asyncio.sleep(duration)
            self.offline = False
            print(f"{time.time():.3f} RTSP online", flush=True)

    async def client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                     sdp: bytes, base: str) -> None:
        channel = None
        try:
            while not writer.is_closing():
                first = await reader.readexactly(1)
                if first == b"$":
                    header = await reader.readexactly(3)
                    await reader.readexactly(int.from_bytes(header[1:], "big"))
                    continue
                line = first + await reader.readline()
                method = line.split(b" ", 1)[0].decode("ascii")
                headers = {}
                while (line := await reader.readline()).strip():
                    key, _, value = line.decode("ascii").partition(":")
                    headers[key.casefold()] = value.strip()
                response = {"CSeq": headers.get("cseq", "0")}
                status = "200 OK"
                body = b""
                if self.offline:
                    status = "503 Service Unavailable"
                elif method == "OPTIONS":
                    response["Public"] = "OPTIONS, DESCRIBE, SETUP, PLAY, GET_PARAMETER, TEARDOWN"
                elif method == "DESCRIBE":
                    response.update({"Content-Base": base + "/", "Content-Type": "application/sdp"})
                    body = sdp
                elif method == "SETUP":
                    transport = headers.get("transport", "")
                    if not transport.startswith("RTP/AVP/TCP"):
                        status = "461 Unsupported Transport"
                    else:
                        channel = 0
                        response.update({"Session": SESSION, "Transport": "RTP/AVP/TCP;unicast;interleaved=0-1"})
                elif method == "PLAY" and channel is not None:
                    response["Session"] = SESSION
                elif method in ("GET_PARAMETER", "TEARDOWN"):
                    response["Session"] = SESSION
                else:
                    status = "455 Method Not Valid in This State"
                response["Content-Length"] = str(len(body))
                lines = "".join(f"{k}: {v}\r\n" for k, v in response.items())
                writer.write(f"RTSP/1.0 {status}\r\n{lines}\r\n".encode("ascii") + body)
                await writer.drain()
                if method == "PLAY" and status == "200 OK":
                    self.viewers[writer] = channel
                    print(f"{time.time():.3f} RTSP client started playback", flush=True)
                if status != "200 OK" or method == "TEARDOWN":
                    break
        except (ValueError, ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            self.viewers.pop(writer, None)
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()

async def main(args: argparse.Namespace) -> None:
    loop = asyncio.get_running_loop()
    stream = Stream()
    rtp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rtp.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2 * 1024 * 1024)
    rtp.bind((HOST, 0))
    transport, _ = await loop.create_datagram_endpoint(lambda: stream, sock=rtp)
    rtp_port = transport.get_extra_info("sockname")[1]
    with tempfile.TemporaryDirectory(prefix="gv-rtsp-") as tmp:
        path = Path(tmp) / "camera.sdp"
        with (args.log.parent / "rtsp-ffmpeg.log").open("w", encoding="utf-8") as ffmpeg_log:
            process = await asyncio.create_subprocess_exec(
                args.ffmpeg, "-hide_banner", "-loglevel", "warning", "-threads", "1",
                "-re", "-stream_loop", "-1", "-i", str(args.video), "-an", "-filter_threads", "1",
                "-c:v", "libx264", "-threads", "1", "-preset", "ultrafast", "-tune", "zerolatency",
                "-g", "10", "-x264-params", "repeat-headers=1", "-pix_fmt", "yuv420p", "-f", "rtp", "-payload_type", "96",
                "-sdp_file", str(path), f"rtp://{HOST}:{rtp_port}",
                stdout=ffmpeg_log, stderr=subprocess.STDOUT,
            )
            timer = None
            try:
                for _ in range(100):
                    if path.is_file() and path.stat().st_size:
                        break
                    if process.returncode is not None:
                        raise RuntimeError("FFmpeg stopped before writing SDP")
                    await asyncio.sleep(0.05)
                else:
                    raise RuntimeError("FFmpeg did not write SDP")
                sdp = "\r\n".join(
                    ("m=video 0 RTP/AVP 96" if line.startswith("m=video ") else line)
                    for line in path.read_text(encoding="ascii").splitlines()
                )
                sdp = (sdp + f"\r\na=control:{CONTROL}\r\n").encode("ascii")
                base = f"rtsp://{HOST}:{args.port}/panel"
                server = await asyncio.start_server(lambda r, w: stream.client(r, w, sdp, base), HOST, args.port)
                async with server:
                    print(f"READY {base}", flush=True)
                    if args.drop_every:
                        timer = asyncio.create_task(stream.outages(args.drop_every, args.drop_for))
                    await server.serve_forever()
            finally:
                transport.close()
                if timer:
                    timer.cancel()
                if process.returncode is None:
                    process.terminate()
                    await process.wait()

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--video", required=True, type=Path)
    parser.add_argument("--ffmpeg", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--drop-every", type=float, default=0)
    parser.add_argument("--drop-for", type=float, default=20)
    asyncio.run(main(parser.parse_args()))



