#!/usr/bin/env python3
"""小雅 · USB 摄像头实时流服务（宿主机）

- 用 ffmpeg 把 /dev/video0 转成 MJPEG 帧，常驻内存里的「最新一帧」
- 对 docker 网桥 172.17.0.1:18900 提供 /stream（MJPEG 实时流）/ /snapshot（单帧）/ /status
- 摄像头掉线会自动重试，不影响其他服务
"""
import json
import os
import re
import signal
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEVICE = os.environ.get("CAMERA_DEVICE", "/dev/video0")
BIND = os.environ.get("CAMERA_BIND", "172.17.0.1")
PORT = int(os.environ.get("CAMERA_PORT", "18900"))
FFMPEG = os.environ.get("FFMPEG_BIN", "ffmpeg")
W, H, FPS = 640, 480, 15
DATA_DIR = os.environ.get("CAMERA_DATA", "/vol1/1000/personal-secretary/data/camera")
MAX_REC_SECONDS = int(os.environ.get("CAMERA_MAX_REC", "120"))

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

# ---- 录像状态 ----
_rec_lock = threading.Lock()
_rec = {"proc": None, "name": None, "started": 0.0, "last": None}


def _record_start():
    """从自己的 MJPEG 流录一段 mp4（同一台设备不能被第二个 ffmpeg 打开，所以录流不录设备）"""
    with _rec_lock:
        if _rec["proc"] is not None and _rec["proc"].poll() is None:
            return {"ok": False, "error": "正在录制中", "name": _rec["name"]}
        os.makedirs(DATA_DIR, exist_ok=True)
        name = time.strftime("rec_%Y%m%d-%H%M%S") + ".mp4"
        out = os.path.join(DATA_DIR, name)
        cmd = [
            FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "mpjpeg", "-i", f"http://{BIND}:{PORT}/stream",
            "-t", str(MAX_REC_SECONDS),
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart", out,
        ]
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        except Exception as e:
            return {"ok": False, "error": f"录制启动失败: {e}"}
        _rec["proc"] = p
        _rec["name"] = name
        _rec["started"] = time.time()
        return {"ok": True, "name": name, "file": f"camera/{name}"}


def _record_stop():
    """停止录制并收尾 mp4（发 SIGINT 让 ffmpeg 正常写完 moov）"""
    with _rec_lock:
        p = _rec["proc"]
        name = _rec["name"]
        started = _rec["started"]
        if p is None:
            last = _rec["last"]
            return {"ok": False, "error": "当前没有在录制", "last": last}
        if p.poll() is None:
            try:
                p.send_signal(signal.SIGINT)
                p.wait(timeout=10)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
        elapsed = round(time.time() - started, 1)
        _rec["proc"] = None
        _rec["name"] = None
        path = os.path.join(DATA_DIR, name)
        size = os.path.getsize(path) if os.path.exists(path) else 0
        # 用 ffprobe 取真实时长（墙钟含建流延迟），拿不到就退回墙钟
        dur = elapsed
        try:
            r = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                                "format=duration", "-of", "default=nw=1:nk=1", path],
                               capture_output=True, timeout=8)
            if r.returncode == 0 and r.stdout.strip():
                dur = round(float(r.stdout.strip()), 1)
        except Exception:
            pass
        last = {"name": name, "file": f"camera/{name}", "size": size,
                "duration": dur, "path": path}
        _rec["last"] = last
        return {"ok": True, **last}


def _record_status():
    p = _rec["proc"]
    active = p is not None and p.poll() is None
    return {
        "recording": active,
        "elapsed": round(time.time() - _rec["started"], 1) if active else 0,
        "name": _rec["name"] if active else None,
        "last": _rec["last"],
        "max": MAX_REC_SECONDS,
    }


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

        if path == "/record/status":
            body = json.dumps(_record_status(), ensure_ascii=False).encode()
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

    def do_POST(self):
        path = self.path.split("?")[0]
        try:
            ln = int(self.headers.get("Content-Length", "0") or 0)
            if ln > 0:
                self.rfile.read(min(ln, 65536))
        except Exception:
            pass
        if path == "/record/start":
            res = _record_start()
        elif path == "/record/stop":
            res = _record_stop()
        else:
            self.send_response(404)
            self.end_headers()
            return
        body = json.dumps(res, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    threading.Thread(target=_reader, daemon=True).start()
    ThreadingHTTPServer((BIND, PORT), Handler).serve_forever()
