#!/usr/bin/env python3
"""小雅 · USB 摄像头实时流服务（宿主机）

- 用 ffmpeg 把 /dev/video0 转成 MJPEG 帧，常驻内存里的「最新一帧」
- 对 docker 网桥 172.17.0.1:18900 提供 /stream（MJPEG 实时流）/ /snapshot（单帧）/ /status
- 摄像头掉线会自动重试，不影响其他服务
"""
import json
import os
import re
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEVICE = os.environ.get("CAMERA_DEVICE", "/dev/video0")
BIND = os.environ.get("CAMERA_BIND", "172.17.0.1")
PORT = int(os.environ.get("CAMERA_PORT", "18900"))
FFMPEG = os.environ.get("FFMPEG_BIN", "ffmpeg")
W, H, FPS = 640, 480, 15

_state = {"frame": None, "ts": 0.0, "seq": 0, "fps": 0.0, "err": "", "since": time.time()}

# 画质参数（实测：sharpness 60 边缘锐度 7.7 -> 12.3，再高会出过锐光晕；contrast 34 略提对比）
CONTROLS = os.environ.get("CAMERA_CONTROLS", "sharpness=20,contrast=34,brightness=-24").split(",")


def apply_controls():
    """每次 ffmpeg 启动/重连都设一遍（设备重新枚举后控制项会回默认值）"""
    args = ["v4l2-ctl", "-d", DEVICE]
    for kv in CONTROLS:
        if kv.strip():
            args.append(f"--set-ctrl={kv.strip()}")
    try:
        subprocess.run(args, capture_output=True, timeout=8)
    except Exception as e:
        _state["err"] = f"controls: {e}"
_cond = threading.Condition()


def _reader():
    """持续跑 ffmpeg，按 JPEG 标记切帧，更新 _state['frame']"""
    cmd = [
        FFMPEG, "-hide_banner", "-loglevel", "error",
        "-f", "v4l2", "-input_format", "yuyv422",
        "-video_size", f"{W}x{H}", "-framerate", str(FPS),
        "-i", DEVICE,
        "-f", "mjpeg", "-q:v", "6", "-",
    ]
    while True:
        apply_controls()
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        except Exception as e:
            _state["err"] = f"spawn: {e}"
            time.sleep(3)
            continue
        buf = b""
        n = 0
        t0 = time.time()
        try:
            while True:
                chunk = p.stdout.read(4096)
                if not chunk:
                    break
                buf += chunk
                while True:
                    i = buf.find(b"\xff\xd8")
                    j = buf.find(b"\xff\xd9", i + 2) if i >= 0 else -1
                    if i < 0 or j < 0:
                        break
                    frame = buf[i:j + 2]
                    buf = buf[j + 2:]
                    with _cond:
                        _state["frame"] = frame
                        _state["ts"] = time.time()
                        _state["seq"] += 1
                        _state["err"] = ""
                        n += 1
                        el = time.time() - t0
                        _state["fps"] = round(n / el, 1) if el > 0.5 else _state["fps"]
                        _cond.notify_all()
                if len(buf) > 4 * 1024 * 1024:   # 防内存涨
                    buf = b""
        finally:
            try:
                p.kill()
            except Exception:
                pass
            err = (p.stderr.read() or b"").decode("utf-8", "ignore").strip()[:200]
            if err:
                _state["err"] = err
            time.sleep(2)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *a):
        pass

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/snapshot":
            with _cond:
                f = _state["frame"]
            if not f:
                self.send_response(503)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"camera not ready")
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(f)))
            self.end_headers()
            self.wfile.write(f)
            return

        if path == "/status":
            with _cond:
                d = {
                    "ok": bool(_state["frame"]),
                    "seq": _state["seq"],
                    "fps": _state["fps"],
                    "age": round(time.time() - _state["ts"], 2) if _state["ts"] else None,
                    "err": _state["err"],
                    "device": DEVICE,
                }
            body = json.dumps(d, ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/stream":
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            last_seq = -1
            try:
                while True:
                    with _cond:
                        _cond.wait(timeout=2)
                        if _state["seq"] == last_seq or not _state["frame"]:
                            continue
                        f = _state["frame"]
                        last_seq = _state["seq"]
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                     + str(len(f)).encode() + b"\r\n\r\n" + f + b"\r\n")
                    self.wfile.flush()
            except Exception:
                return
            return

        self.send_response(404)
        self.end_headers()


if __name__ == "__main__":
    threading.Thread(target=_reader, daemon=True).start()
    ThreadingHTTPServer((BIND, PORT), Handler).serve_forever()
