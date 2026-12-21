#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""媒体库体检报告 —— 只读扫描 STRM 库，统计命名规范度、海报缺失、重复项。"""
import os, re, json, pathlib, collections

ROOT = pathlib.Path("/vol1/1000/media/strm/litepan/夸克影视")
OUT_DIR = pathlib.Path("/vol1/1000/personal-secretary/data")
OUT = OUT_DIR / "media-audit.json"
MD = OUT_DIR / "media-audit.md"

# WAF 防和谐符号 / 杂乱标签
WAF_CHARS = re.compile(r"[丨丨ㄧ｜|]")

shows = []          # 每个作品目录
if ROOT.exists():
    for category in ["电影", "电视剧", "综艺", "动漫", "纪录片"]:
        cdir = ROOT / category
        if not cdir.exists():
            continue
        for item in cdir.iterdir():
            if not item.is_dir():
                continue
            name = item.name
            strms = list(item.rglob("*.strm"))
            imgs = list(item.rglob("*.jpg")) + list(item.rglob("*.png"))
            nfos = list(item.rglob("*.nfo"))
            waf = bool(WAF_CHARS.search(name))
            messy = bool(re.search(r"[【】\[\]]\s*(国|豆瓣|4K|1080P|全集|全\d+集|\d{4})", name))
            # 剧集命名：纯数字文件名
            pure_num = 0
            std_named = 0
            for s in strms:
                stem = s.stem
                if re.fullmatch(r"\d+", stem):
                    pure_num += 1
                elif re.search(r"S\d{1,2}E\d{1,3}", stem, re.I):
                    std_named += 1
            shows.append({
                "category": category,
                "name": name,
                "strm_count": len(strms),
                "has_poster": len(imgs) > 0,
                "has_nfo": len(nfos) > 0,
                "waf_name": waf,
                "messy_name": messy,
                "pure_num_episodes": pure_num,
                "std_named_episodes": std_named,
            })

# 统计
by_cat = collections.Counter(s["category"] for s in shows)
total_strm = sum(s["strm_count"] for s in shows)
no_poster = [s for s in shows if not s["has_poster"]]
waf_named = [s for s in shows if s["waf_name"] or s["messy_name"]]
pure_num_shows = [s for s in shows if s["pure_num_episodes"] > 0]

# 疑似重复：名称相似度（简单：去括号/符号后小写,前12字符相同）
def norm(n):
    n = re.sub(r"[【】\[\]()（）\s丨|ㄧ｜·\-_.]", "", n)
    return n.lower()[:14]
groups = collections.defaultdict(list)
for s in shows:
    groups[norm(s["name"])].append(s["name"])
dupes = {k: v for k, v in groups.items() if len(v) > 1 and k}

report = {
    "generated": __import__("time").strftime("%Y-%m-%d %H:%M:%S"),
    "root": str(ROOT),
    "summary": {
        "shows": len(shows),
        "total_strm": total_strm,
        "by_category": dict(by_cat),
        "no_poster_count": len(no_poster),
        "waf_named_count": len(waf_named),
        "pure_num_shows": len(pure_num_shows),
        "suspected_dupes": len(dupes),
        "health_score": max(0, 100 - len(waf_named) * 2 - len(no_poster) - len(pure_num_shows) * 3),
    },
    "waf_named": [s["name"] for s in waf_named][:60],
    "pure_num_shows": [{"name": s["name"], "eps": s["pure_num_episodes"]} for s in pure_num_shows][:60],
    "suspected_dupes": list(dupes.values())[:30],
    "no_poster_sample": [s["name"] for s in no_poster][:40],
}

OUT_DIR.mkdir(parents=True, exist_ok=True)
OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
try:
    OUT.chmod(0o644)
except Exception:
    pass

# Markdown 报告
lines = [
    "# 媒体库体检报告",
    "",
    f"生成时间：{report['generated']}",
    "",
    "## 概览",
    f"- 作品目录：**{report['summary']['shows']}** 个",
    f"- STRM 文件：**{report['summary']['total_strm']}** 个",
    f"- 分类：" + "、".join(f"{k} {v}" for k, v in by_cat.items()),
    f"- 健康评分：**{report['summary']['health_score']}/100**",
    "",
    "## 待整理项",
    f"- 名称含防和谐符号/杂乱标签：**{len(waf_named)}** 个（影响刮削匹配）",
    f"- 剧集为纯数字命名（如 14.strm）：**{len(pure_num_shows)}** 部（建议改 S01E14）",
    f"- 缺少海报：**{len(no_poster)}** 个",
    f"- 疑似重复：**{len(dupes)}** 组",
    "",
    "## 名称不规范样例",
]
lines += [f"- {n}" for n in report["waf_named"][:20]]
lines += ["", "## 纯数字命名剧集", ""]
lines += [f"- {s['name']}（{s['eps']} 集）" for s in report["pure_num_shows"][:20]]
lines += ["", "## 说明", "",
          "本报告只读扫描，不改动任何文件。重命名/刮削需有效 TMDB Key，可在提供后统一处理。"]
MD.write_text("\n".join(lines), encoding="utf-8")
try:
    MD.chmod(0o644)
except Exception:
    pass

print(json.dumps(report["summary"], ensure_ascii=False))
