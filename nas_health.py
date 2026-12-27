#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞牛 NAS 健康巡检 —— 采集温度/SMART/磁盘/容器状态，输出 JSON 供工作台展示。"""
import os, subprocess, json, time, pathlib, shutil

BASE = pathlib.Path(os.environ.get("NAS_HEALTH_DIR", "/vol1/1000/personal-secretary/data"))
OUT = BASE / "nas-health.json"
HIST = BASE / "nas-health-history.jsonl"

def sh(cmd, timeout=10):
    try:
        r = subprocess.run(cmd, shell=True, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, text=True, timeout=timeout)
        return r.stdout.strip()
    except Exception as e:
        return ""

def num(s):
    try:
        return float(s)
    except Exception:
        return None

alerts = []
data = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "alerts": alerts}

# ---- CPU 温度 ----
cpu_t = None
for zone in pathlib.Path("/sys/class/thermal").glob("thermal_zone*/temp"):
    t = num(zone.read_text().strip())
    if t is not None:
        t = t / 1000.0
        if cpu_t is None or t > cpu_t:
            cpu_t = t
# 用 sensors 的 package 温度更准
sensors = sh("sensors 2>/dev/null")
import re
m = re.search(r"Package id 0:\s*\+([\d.]+)", sensors)
if m:
    cpu_t = num(m.group(1))
data["cpu_temp"] = round(cpu_t, 1) if cpu_t else None
if cpu_t and cpu_t >= 80:
    alerts.append({"level": "critical", "msg": f"CPU 温度过高 {cpu_t:.0f}°C"})
elif cpu_t and cpu_t >= 70:
    alerts.append({"level": "warning", "msg": f"CPU 温度偏高 {cpu_t:.0f}°C"})

# ---- 磁盘温度 + SMART ----
disks = []
for dev in ["nvme0n1", "sda"]:
    d = {"dev": dev}
    t = None
    sm = sh(f"smartctl -H /dev/{dev} 2>/dev/null")
    d["smart"] = "PASSED" if "PASSED" in sm else ("FAILED" if "FAILED" in sm else "UNKNOWN")
    if d["smart"] == "FAILED":
        alerts.append({"level": "critical", "msg": f"磁盘 {dev} SMART 失败"})
    # 温度
    tm = re.search(r"Temperature(?:_Celcius)?(?:_Current)?\s+(\d+)", sh(f"smartctl -A /dev/{dev} 2>/dev/null"))
    if not tm:
        tm = re.search(r"temp1:\s*\+([\d.]+)", sensors)
    if tm:
        t = num(tm.group(1))
        d["temp"] = t
        if t and t >= 60:
            alerts.append({"level": "warning", "msg": f"磁盘 {dev} 温度 {t:.0f}°C"})
    disks.append(d)
data["disks"] = disks

# ---- 磁盘占用 ----
# ---- 所有卷的容量明细（不只 /vol1）----
vols = []
try:
    for line in sh("df -h 2>/dev/null").splitlines()[1:]:
        f = line.split()
        if len(f) < 6 or not f[0].startswith("/dev"):
            continue
        mp = f[-1]
        if mp in ("/boot/efi",):
            continue
        name = {"/": "系统盘", "/vol1": "存储1", "/vol2": "存储2"}.get(mp, mp)
        vols.append({"name": name, "mount": mp, "size": f[1],
                     "used": f[2], "avail": f[3], "pct": num(f[4].rstrip("%"))})
    data["volumes"] = vols
except Exception:
    pass

df = sh("df -h /vol1 2>/dev/null | tail -1").split()
pct = None
if len(df) >= 5:
    pct = num(df[4].rstrip("%"))
    data["disk_used_pct"] = pct
    data["disk_total"] = df[1]
    data["disk_used"] = df[2]
    data["disk_avail"] = df[3]
    if pct and pct >= 90:
        alerts.append({"level": "critical", "msg": f"存储占用 {pct:.0f}%，接近满"})
    elif pct and pct >= 80:
        alerts.append({"level": "warning", "msg": f"存储占用 {pct:.0f}%"})

# ---- 内存 & 负载 ----
mem = sh("free -m 2>/dev/null | awk 'NR==2{print $2,$3}'").split()
if len(mem) >= 2:
    mt, mu = num(mem[0]), num(mem[1])
    if mt and mu:
        data["mem_total_mb"] = int(mt)
        data["mem_used_mb"] = int(mu)
        data["mem_used_pct"] = round(mu / mt * 100)
load = sh("cat /proc/loadavg 2>/dev/null").split()
if load:
    data["load1"] = num(load[0])

# ---- CPU 真实占用率：/proc/stat 两次采样求差（负载不是占用率，别混用）----
try:
    import time as _t
    def _cpu_snap():
        f = sh("head -1 /proc/stat 2>/dev/null").split()
        v = [int(x) for x in f[1:8]]
        idle = v[3] + (v[4] if len(v) > 4 else 0)
        return sum(v), idle
    t1, i1 = _cpu_snap()
    _t.sleep(0.25)
    t2, i2 = _cpu_snap()
    dt, di = t2 - t1, i2 - i1
    if dt > 0:
        data["cpu_pct"] = round((dt - di) / dt * 100, 1)
except Exception:
    pass

# ---- 容器健康 ----
try:
    total = int(sh("docker ps -q 2>/dev/null | wc -l"))
    exited = int(sh("docker ps -a --filter status=exited -q 2>/dev/null | wc -l"))
    data["containers_running"] = total
    data["containers_exited"] = exited
    if exited > 0:
        alerts.append({"level": "info", "msg": f"{exited} 个容器已停止"})
except Exception:
    pass

# ---- uptime ----
up = sh("uptime -p 2>/dev/null")
data["uptime"] = up.replace("up ", "")
# 中文开机时长：3 weeks, 2 days, 3 hours -> 3周2天3小时
try:
    import re as _re
    _u = data["uptime"]
    _unit = {"year": "年", "week": "周", "day": "天", "hour": "小时", "minute": "分钟"}
    _zh = ""
    for _n, _k in _re.findall(r"(\d+)\s*(year|week|day|hour|minute)s?", _u):
        _zh += _n + _unit[_k]
    if _zh:
        data["uptime_zh"] = _zh
    # 只算天数，前端显示"23天"这种
    _secs = num(sh("cut -d. -f1 /proc/uptime 2>/dev/null"))
    if _secs:
        data["uptime_days"] = int(_secs // 86400)
except Exception:
    pass

if not alerts:
    alerts.append({"level": "ok", "msg": "一切正常"})

OUT.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
try:
    OUT.chmod(0o644)
except Exception:
    pass
with HIST.open("a", encoding="utf-8") as f:
    f.write(json.dumps({"ts": data["ts"], "cpu_temp": data.get("cpu_temp"),
                        "disk_used_pct": data.get("disk_used_pct"),
                        "load1": data.get("load1")}, ensure_ascii=False) + "\n")
# 历史只保留最近 500 条
try:
    lines = HIST.read_text(encoding="utf-8").splitlines()
    if len(lines) > 500:
        HIST.write_text("\n".join(lines[-500:]) + "\n", encoding="utf-8")
    HIST.chmod(0o644)
except Exception:
    pass
print(json.dumps(data, ensure_ascii=False))
