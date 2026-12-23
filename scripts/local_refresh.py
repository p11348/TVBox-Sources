"""本地开机补位：用国内网络实测 CCTV1-5 候选池并回写 GitHub。

由 Windows 计划任务在工作日登录时触发，不参与主更新链路
（主链路是 GitHub 内部 4 小时自持闭环，电脑不开照常运行）。

职责：
1. 拉取仓库最新状态，收集全部上游的 CCTV1-5 候选；
2. 在国内网络逐条探测，明确死链立即剔除，连续 2 次超时才淘汰；
3. 更新 state/cctv_pool.txt 与 state/cctv_state.json（标记 verified_by=cn）；
4. 推送回 GitHub，并触发一次「直播源自动更新」让新池子立刻生效。
"""
import datetime
import os
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import yaml  # noqa: E402
from utils import setup_logging, LOGGER  # noqa: E402
from crawl import crawl_sources  # noqa: E402
from check import soft_probe  # noqa: E402
from alias import resolve as resolve_alias  # noqa: E402
import cctv_pool  # noqa: E402

REPO = "p11348/TVBox-Sources"
TOKEN_FILE = r"D:\workbuddy\自动换源\.research_tvbox\.gh_token"
LOG_FILE = r"D:\workbuddy\自动换源\.research_tvbox\local_refresh.log"


def load_token():
    tok = os.environ.get("GH_TOKEN", "").strip()
    if tok:
        return tok
    if os.path.exists(TOKEN_FILE):
        with open(TOKEN_FILE, encoding="utf-8") as f:
            return f.read().strip()
    return ""


def git(*args, check=True):
    r = subprocess.run(["git"] + list(args), capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if check and r.returncode:
        raise RuntimeError("git %s 失败: %s" % (" ".join(args), r.stderr.strip()[:300]))
    return r.stdout.strip()


def dispatch_update(token):
    body = b'{"ref":"main"}'
    req = urllib.request.Request(
        "https://api.github.com/repos/%s/actions/workflows/update.yml/dispatches" % REPO,
        data=body, method="POST",
        headers={"Authorization": "Bearer " + token,
                 "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json",
                 "User-Agent": "tvbox-local-refresh"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status


def main():
    setup_logging()
    token = load_token()
    if not token:
        raise RuntimeError("未找到 GitHub 令牌（环境变量 GH_TOKEN 或 %s）" % TOKEN_FILE)
    started = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    LOGGER.info("==> 本地国内网络补位开始 %s", started)

    # 1) 同步远端（本地克隆是专用目录，不允许存在未提交改动）
    dirty = git("status", "--porcelain")
    if dirty:
        raise RuntimeError("本地克隆有未提交改动，为避免覆盖已中止：%s" % dirty[:200])
    git("fetch", "origin", "main")
    git("reset", "--hard", "origin/main")

    cfg = yaml.safe_load(open("config/config.yaml", encoding="utf-8"))
    pool_cfg = cfg.get("core_pool") or {}
    pool_path = pool_cfg.get("pool_file") or cctv_pool.DEFAULT_POOL
    state_path = pool_cfg.get("state_file") or cctv_pool.DEFAULT_STATE
    target = max(1, int(cfg.get("check", {}).get("max_urls_per_channel", 8)))

    # 2) 汇集全部上游候选 + 现有池内线路
    raw = crawl_sources(cfg)
    candidates = {ch: [] for ch in cctv_pool.TARGET_CHANNELS}
    for c in raw:
        ch = cctv_pool.canon_channel(resolve_alias(c.name))
        if ch and (c.url or "").startswith(("http://", "https://")) \
                and c.url not in candidates[ch]:
            candidates[ch].append(c.url)
    old_pool = cctv_pool._parse_pool(pool_path)
    for ch in cctv_pool.TARGET_CHANNELS:
        for u in old_pool.get(ch, []):
            if u not in candidates[ch]:
                candidates[ch].append(u)
    LOGGER.info("汇集候选 %d 条：%s",
                sum(len(v) for v in candidates.values()),
                ", ".join("%s=%d" % (ch, len(candidates[ch])) for ch in cctv_pool.TARGET_CHANNELS))

    # 3) 国内网络逐条实测（strict：只有 alive 才算可用，明确死链剔除，连续超时才淘汰）
    ua = (cfg.get("crawl", {}).get("request") or {}).get("user_agent") or "Mozilla/5.0"
    ctimeout = float(cfg.get("check", {}).get("soft_connect_timeout", 6))
    rtimeout = float(cfg.get("check", {}).get("soft_read_timeout", 8))
    pairs = [(ch, u) for ch in cctv_pool.TARGET_CHANNELS for u in candidates[ch]]

    def _one(pair):
        ch, u = pair
        st, ms, detail = soft_probe(u, ctimeout, rtimeout, ua)
        return ch, u, st, ms, detail

    with ThreadPoolExecutor(max_workers=30) as ex:
        results = list(ex.map(_one, pairs))
    probes, dead = {}, set()
    alive_by_ch = {ch: 0 for ch in cctv_pool.TARGET_CHANNELS}
    for ch, u, st, ms, detail in results:
        if st == "alive":
            probes[u] = "alive"
            alive_by_ch[ch] += 1
        elif st == "timeout":
            probes[u] = "timeout"
        else:
            dead.add(u)
    LOGGER.info("国内实测：可达 %d，超时 %d，明确死链 %d | %s",
                len(probes) - sum(1 for v in probes.values() if v == "timeout"),
                sum(1 for v in probes.values() if v == "timeout"), len(dead),
                ", ".join("%s=%d" % (ch, alive_by_ch[ch]) for ch in cctv_pool.TARGET_CHANNELS))

    # 4) 刷新候选池与状态
    stats, _ = cctv_pool.refresh(cfg, candidates, probes, dead, by="cn", strict=True,
                                 pool_path=pool_path, state_path=state_path)

    # 5) 有变化才推送并触发 GitHub 更新
    if not git("status", "--porcelain", "--", pool_path, state_path):
        LOGGER.info("候选池无变化，无需推送")
        return
    git("add", pool_path, state_path)
    git("-c", "user.name=workbuddy", "-c", "user.email=workbuddy@local",
        "commit", "-m", "chore: 国内网络开机实测刷新 CCTV 候选池 %s" %
        datetime.datetime.now().strftime("%Y-%m-%d %H:%M"))
    for i in range(1, 6):
        try:
            git("push", "origin", "HEAD:main")
            LOGGER.info("候选池推送完成")
            break
        except RuntimeError as e:
            msg = str(e).lower()
            if "rejected" in msg or "non-fast-forward" in msg:
                LOGGER.warning("远端有新提交，rebase 后重试（%d/5）", i)
                git("fetch", "origin", "main")
                git("-c", "user.name=workbuddy", "-c", "user.email=workbuddy@local",
                    "rebase", "origin/main")
            else:
                # GitHub 节点偶发 502/超时：稍候重试，不丢弃本地实测结果
                LOGGER.warning("网络异常，稍候重试推送（%d/5）: %s", i, str(e)[:160])
                time.sleep(8)
    else:
        raise RuntimeError("候选池推送失败，重试已耗尽（本地实测结果已提交，下次开机可重试）")
    try:
        code = dispatch_update(token)
        LOGGER.info("已触发 GitHub 直播源自动更新（HTTP %s）", code)
    except Exception as e:  # noqa: BLE001
        LOGGER.warning("触发更新失败（候选池已推送，下一轮 4h 定时会生效）: %s", e)

    LOGGER.info("==> 本地补位完成：%s", stats)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        LOGGER.error("本地补位异常: %s", exc)
        try:
            os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write("[%s] ERROR %s\n" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), exc))
        except Exception:
            pass
        sys.exit(1)
