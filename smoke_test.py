#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""小雅全能助手 — 自动化冒烟测试

把「验收清单」变成可执行的脚本：每次改完跑一遍，不用再靠临时 curl。

用法:
    python3 smoke_test.py                 # 默认打本机 18765
    python3 smoke_test.py http://host:port

退出码 0 = 全过，1 = 有失败项。
"""
import json
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:18765"
TOKEN_FILE = "data/auth_token.txt"

PASS, FAIL = [], []


def token():
    try:
        return open(TOKEN_FILE, encoding="utf-8").read().strip()
    except Exception:
        return ""


def req(path, method="GET", body=None, auth=True, headers=None):
    """返回 (status, headers, body_bytes)。"""
    url = BASE + path
    data = None
    h = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    if auth:
        h["Authorization"] = "Bearer " + token()
    r = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()
    except Exception as e:
        return 0, {}, str(e).encode()


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(("  ✅ " if ok else "  ❌ ") + name + ((" — " + detail) if detail else ""))


def main():
    print("=" * 56)
    print("小雅全能助手 · 冒烟测试")
    print("目标:", BASE)
    print("=" * 56)

    # ---------- 1. 服务存活 ----------
    print("\n[1] 服务与版本")
    st, hd, bd = req("/api/health", auth=False)
    ok = st == 200
    ver = ""
    try:
        ver = json.loads(bd).get("version", "")
    except Exception:
        pass
    check("健康检查 200", ok, f"version={ver}")
    check("版本号可读", bool(ver))

    # ---------- 2. 认证 ----------
    print("\n[2] 认证")
    st, _, _ = req("/api/briefing", auth=False)
    check("无 token 被拒 (401)", st == 401, f"HTTP {st}")
    st, _, _ = req("/api/briefing", auth=True)
    check("有效 token 可用", st == 200, f"HTTP {st}")

    # ---------- 3. 安全响应头 ----------
    print("\n[3] 安全响应头")
    st, hd, _ = req("/api/health", auth=False)
    low = {k.lower(): v for k, v in hd.items()}
    check("X-Content-Type-Options", low.get("x-content-type-options") == "nosniff")
    check("X-Frame-Options", bool(low.get("x-frame-options")))
    check("Content-Security-Policy", bool(low.get("content-security-policy")))
    check("Referrer-Policy", bool(low.get("referrer-policy")))

    # ---------- 4. gzip ----------
    print("\n[4] gzip 压缩")
    st, hd, bd = req("/", auth=False, headers={"Accept-Encoding": "gzip"})
    low = {k.lower(): v for k, v in hd.items()}
    check("首页返回 gzip", low.get("content-encoding") == "gzip", f"{len(bd)} 字节")
    check("首页体积 < 200KB", len(bd) < 200 * 1024, f"{len(bd)//1024} KB")

    # ---------- 5. 静态资源 ----------
    print("\n[5] 静态资源")
    st, _, bd = req("/", auth=False)
    check("首页 200", st == 200, f"{len(bd)//1024} KB")
    check("首页含关键元素", "今日日报" in bd.decode("utf-8", "ignore") or "jarvisBar" in bd.decode("utf-8", "ignore"))

    # ---------- 6. 核心接口 ----------
    print("\n[6] 核心接口")
    for name, path in [("briefing 简报", "/api/briefing"),
                       ("reminders 待办", "/api/reminders"),
                       ("recent 记录", "/api/recent?limit=3"),
                       ("projects 项目", "/api/projects"),
                       ("config 配置", "/api/config")]:
        st, _, bd = req(path)
        ok = st == 200
        try:
            ok = ok and json.loads(bd).get("ok", True)
        except Exception:
            pass
        check(name + " 200/ok", ok, f"HTTP {st}")

    # ---------- 7. 待办闭环（增→改→删） ----------
    print("\n[7] 待办增删改闭环")
    payload = {"action": "add", "content": "__smoke_test__", "due_time": "2026-01-01T09:00",
               "priority": "high", "repeat": "none"}
    st, _, bd = req("/api/reminders", "POST", payload)
    rid = ""
    try:
        rid = (json.loads(bd).get("reminder") or {}).get("id", "")
    except Exception:
        pass
    check("新建待办", st == 201 and bool(rid), f"HTTP {st}")
    if rid:
        st, _, bd = req("/api/reminders", "POST", {"action": "toggle", "id": rid})
        ok = st == 200
        try:
            ok = ok and any(x.get("id") == rid and x.get("done") for x in json.loads(bd).get("reminders", []))
        except Exception:
            pass
        check("标记完成", ok, f"HTTP {st}")
        st, _, _ = req("/api/reminders", "POST", {"action": "delete", "id": rid})
        check("删除待办", st == 200, f"HTTP {st}")

    # ---------- 8. 简报数据 ----------
    print("\n[8] 简报数据完整性")
    st, _, bd = req("/api/briefing")
    if st == 200:
        d = json.loads(bd)
        w = d.get("weather") or {}
        check("天气有城市", bool(w.get("city")), str(w.get("city")))
        check("天气有温度", w.get("temp") not in (None, ""), str(w.get("temp")))
        check("天气有温度区间", w.get("max") not in (None, "") and w.get("min") not in (None, ""),
              f"{w.get('min')}~{w.get('max')}")
        n = d.get("news") or {}
        check("新闻有内容", len(n.get("items") or []) > 0, f"{len(n.get('items') or [])} 条")
        q = d.get("quotes") or []
        check("行情有数据", len(q) > 0, f"{len(q)} 项")
        lu = d.get("lunar") or {}
        check("农历/节气字段存在", "term_today" in lu and "festival_today" in lu)
    else:
        check("简报可读", False, f"HTTP {st}")

    # ---------- 9. 首页关键区块 ----------
    print("\n[9] 首页区块")
    st, _, bd = req("/")
    html = bd.decode("utf-8", "ignore")
    for name, key in [("日报卡", 'id="dailyBriefingCard"'),
                      ("NAS 状态卡", 'id="wbNasStatusCard"'),
                      ("项目进度卡", 'id="dashProjectProgress"'),
                      ("AI 洞察卡", 'id="dashInsightCard"'),
                      ("底部输入栏", 'id="jarvisBar"')]:
        check(name + " 存在", key in html)

    # ---------- 汇总 ----------
    print("\n" + "=" * 56)
    print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项:")
        for f in FAIL:
            print("  -", f)
    print("=" * 56)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
