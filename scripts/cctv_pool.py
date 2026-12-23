"""CCTV1-5 核心频道动态候选池：自动换届、硬失败剔除、国内实测补位。

设计要点：
- 候选池不再是免检固化名单，每轮都会做宽松存活探测（只剔明确死链，宽容海外超时）。
- 每轮从本轮全部上游候选中补位，保持每频道 max_urls_per_channel 条新鲜线路。
- 国内开机实测（by="cn"）结果写入 state，作为高优先级线路；连续国内超时则真正淘汰。
- state/cctv_pool.txt 供 crawl 读取；state/cctv_state.json 记录每条线路的验证状态。
"""
import json
import os
import re
import time
from datetime import datetime

from utils import LOGGER

TARGET_CHANNELS = ("CCTV-1", "CCTV-2", "CCTV-3", "CCTV-4", "CCTV-5")
DEFAULT_POOL = "state/cctv_pool.txt"
DEFAULT_STATE = "state/cctv_state.json"


def now_str():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:  # pragma: no cover
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def canon_channel(name):
    """把 CCTV1 / CCTV-1 / 央视一套 统一成 CCTV-1..5，其余返回 None。"""
    n = (name or "").strip().upper()
    n = re.sub(r"\s+", "", n)
    m = re.match(r"^CCTV-?0?([1-5])(?![0-9+])$", n)
    if m:
        return "CCTV-" + m.group(1)
    return None


def load_state(path):
    if not os.path.exists(path):
        return {"updated_at": "", "updated_by": "", "channels": {}}
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        d.setdefault("channels", {})
        return d
    except Exception as e:  # noqa: BLE001
        LOGGER.warning("候选池状态读取失败，按空状态处理: %s", e)
        return {"updated_at": "", "updated_by": "", "channels": {}}


def save_state(path, state):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _parse_pool(path):
    """读取当前候选池，返回 {channel: [url, ...]}。"""
    out = {ch: [] for ch in TARGET_CHANNELS}
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "," not in line:
                continue
            name, url = line.split(",", 1)
            ch = canon_channel(name)
            url = url.strip()
            if ch and url.startswith(("http://", "https://")) and url not in out[ch]:
                out[ch].append(url)
    return out


def write_pool(path, pool, state, by):
    """写回候选池文件（保持 TVBox txt 格式，注释行记录新鲜度）。"""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    cn_ok = sum(
        1 for ch in state["channels"].values() for v in ch.get("urls", {}).values()
        if v.get("verified_by") == "cn" and v.get("status") == "alive"
    )
    lines = [
        "# CCTV1-5 核心频道动态候选池：每轮自动剔除明确死链并从上游补位",
        "# 更新时间：%s | 最近校验：%s | 国内实测存活：%d 条" % (state.get("updated_at"), by, cn_ok),
        "#genre#央视频道",
    ]
    for ch in TARGET_CHANNELS:
        for u in pool.get(ch, []):
            lines.append("%s,%s" % (ch, u))
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, path)


def refresh(cfg, candidates, probes, dead, by="gh", strict=False,
            pool_path=None, state_path=None):
    """换届刷新候选池。

    candidates: {channel: [url, ...]}，本轮全部上游候选（含当前池）
    probes:     {url: "alive" | "timeout"}，本轮探测结果
    dead:       set(url)，本轮明确失效（404/410/403/DNS/连接拒绝等）
    by:         "gh"（GitHub 宽松校验）或 "cn"（国内本地实测）
    strict:     True 时 timeout 也视为失败（国内网络连不上通常就是不可用）
    """
    pool_path = pool_path or DEFAULT_POOL
    state_path = state_path or DEFAULT_STATE
    target = max(1, int((cfg.get("check") or {}).get("max_urls_per_channel", 8)))
    now = now_str()
    epoch = time.time()
    state = load_state(state_path)
    old_pool = _parse_pool(pool_path)
    stats = {"hard_dead": 0, "timeout_dropped": 0, "added": 0, "kept": 0}

    # 1) 汇总全部候选（池内 + 本轮上游），按频道归一
    all_urls = {ch: [] for ch in TARGET_CHANNELS}
    for ch in TARGET_CHANNELS:
        for u in list(old_pool.get(ch, [])) + list((candidates or {}).get(ch, [])):
            if u.startswith(("http://", "https://")) and u not in all_urls[ch]:
                all_urls[ch].append(u)
        for u in (state.get("channels", {}).get(ch, {}).get("urls", {}) or {}):
            if u.startswith(("http://", "https://")) and u not in all_urls[ch]:
                all_urls[ch].append(u)

    # 2) 明确死链：立即从 state 与候选集剔除
    dead = set(dead or [])
    for ch in TARGET_CHANNELS:
        all_urls[ch] = [u for u in all_urls[ch] if u not in dead]
    for ch_data in state["channels"].values():
        for u in list(ch_data.get("urls", {})):
            if u in dead:
                del ch_data["urls"][u]
                stats["hard_dead"] += 1

    # 3) 更新每条 URL 的验证状态
    for ch in TARGET_CHANNELS:
        rec = state["channels"].setdefault(ch, {"urls": {}})
        url_map = rec.setdefault("urls", {})
        for u in all_urls[ch]:
            item = url_map.get(u, {
                "status": "unverified", "verified_by": "",
                "last_ok": "", "last_ok_ts": 0,
                "last_check": "", "timeout_streak": 0,
            })
            item["last_check"] = now
            st = probes.get(u)
            if st == "alive":
                item["status"] = "alive"
                # 国内实测的存活标记不被 GitHub 海外轮次降级覆盖
                if by == "cn" or item.get("verified_by") != "cn":
                    item["verified_by"] = by
                item["last_ok"] = now
                item["last_ok_ts"] = int(epoch)
                item["timeout_streak"] = 0
            elif st == "timeout":
                item["timeout_streak"] = int(item.get("timeout_streak", 0)) + 1
                # 海外超时只累计不淘汰；国内实测连续 2 次超时才真正剔除
                if strict and item["timeout_streak"] >= 2:
                    del url_map[u]
                    all_urls[ch] = [x for x in all_urls[ch] if x != u]
                    stats["timeout_dropped"] += 1
                    continue
                item["status"] = "timeout"
            url_map[u] = item

    # 4) 按「国内实测可用 > 本轮可用 > 超时观察」排序，每频道取 target 条
    pool = {ch: [] for ch in TARGET_CHANNELS}
    for ch in TARGET_CHANNELS:
        url_map = state["channels"].setdefault(ch, {"urls": {}}).setdefault("urls", {})
        scored = []
        for u in all_urls[ch]:
            item = url_map.get(u, {})
            status = item.get("status", "unverified")
            vby = item.get("verified_by", "")
            if status == "alive" and vby == "cn":
                rank = 3
            elif status == "alive":
                rank = 2
            elif status == "timeout":
                rank = 1
            else:
                rank = 0
            scored.append((rank, int(item.get("last_ok_ts", 0)), u))
        scored.sort(key=lambda x: (-x[0], -x[1]))
        keep = [u for _, _, u in scored[:target]]
        pool[ch] = keep
        stats["kept"] += len(keep)
        stats["added"] += len(set(keep) - set(old_pool.get(ch, [])))
        # state 只保留本频道最终入选的线路，避免状态无限膨胀
        state["channels"][ch]["urls"] = {
            u: v for u, v in url_map.items() if u in keep
        }

    state["updated_at"] = now
    state["updated_by"] = by
    state["stats"] = stats
    save_state(state_path, state)
    write_pool(pool_path, pool, state, by)
    LOGGER.info("候选池换届(by=%s)：保留 %d 条，新增 %d 条，剔除明确死链 %d 条，超时淘汰 %d 条",
                by, stats["kept"], stats["added"], stats["hard_dead"], stats["timeout_dropped"])
    return stats, state
