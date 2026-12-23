#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""来源治理（P19）：重复源识别、接入依据、逐源指标、异常与观察期。

本模块**不联网**：每轮 CI 里从已有的 sources.yaml / sources_stats.json /
node_scores.json / candidates.json / screening.json 汇总出一份可复核的
`data/source_governance.json`。这样重复源识别用的是当轮真实结果，
不会因为治理步骤自己又去抓一遍而制造第二个口径。

任务书 §P19 的落点：
  · 重复仓库 / 镜像 / 转载 / 高度重合来源 → link_dups() + overlap_pairs()
  · 发现依据                            → discovery()，URL 经 mask_url 脱敏
  · 抓取成功率 / 有效节点率 / 重复率 /
    最近成功时间 / 连续失败次数          → per_source()
  · 异常隔离或降权、单次失败不永久删除  → 状态沿用 score.py 的三级状态机，
    这里只记录迁移，不做删除
  · 新源观察期                          → baseline 之外的源前 3 轮等级封顶 B

接入审核仍在 screen.py；出网仍只走 netsafe.py。本模块额外提供
content_type_ok() / read_limited() / open_source()，供审核路径复用：
"HTTP 200 但返回登录页 HTML" 这种源以前会被当成订阅解析失败，
现在能在拉取阶段就有明确原因。

P7 质量分：每源一个 0-1 的 EWMA（本轮分 = 解析成功率 × 真测通过率，
新分 = 0.7×旧分 + 0.3×本轮分，首轮直接取本轮分），落盘进
source_governance.json 与 data/health.json 的 sources 段；连续 10 轮
解析为 0 的源自动标记停用（只标不删，见 sources.yaml governance 配置）。

用法：
    python3 governance.py --selftest
    python3 governance.py            # 汇总；CI 或 NODES_FORCE_WRITE=1 才落盘
"""
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import netsafe
import score
import sources_io

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
GOV_PATH = os.path.join(DATA, "source_governance.json")
MD_PATH = os.path.join(BASE, "docs", "P19-governance.md")
STATS_PATH = os.path.join(DATA, "sources_stats.json")
SCORES_PATH = os.path.join(DATA, "node_scores.json")
NODES_PATH = os.path.join(DATA, "nodes.json")
CAND_PATH = os.path.join(DATA, "candidates.json")
SCREEN_PATH = os.path.join(DATA, "screening.json")
KEYS_PATH = os.path.join(DATA, "source_keys.json")

SCHEMA = 1
WINDOW = 30            # 逐源保留最近 30 轮
OBS_ROUNDS = 3         # 新增源观察轮数
MIN_KEYS = 20          # 重合度计算的最小样本，低于此数不判重合
OVERLAP_WARN = 0.5     # 部分重合
OVERLAP_HIGH = 0.8     # 高度重合
EWMA_ALPHA = 0.3       # P7：质量分 EWMA 平滑系数（新分 = 0.7×旧分 + 0.3×本轮分）
ZERO_PARSE_DISABLE_ROUNDS = 10  # P7 默认阈值，可被 sources.yaml governance 覆盖
HEALTH_PATH = os.path.join(DATA, "health.json")
UA = "Mozilla/5.0 (compatible; nodes-governance/1.0)"


class BadContent(Exception):
    """内容类型校验失败。和「请求失败」分开记，避免误判成源挂了。"""


# ── 地址识别 ─────────────────────────────────────────────────────────────────
_GH_PATTERNS = (
    re.compile(r"^https?://raw\.githubusercontent\.com/([^/]+)/([^/]+)/", re.I),
    re.compile(r"^https?://github\.com/([^/]+)/([^/]+)(?:/|$)", re.I),
    re.compile(r"^https?://(?:cdn|gcore)\.jsdelivr\.net/gh/([^/]+)/([^/@]+)[@/]", re.I),
    re.compile(r"^https?://fastly\.jsdelivr\.net/gh/([^/]+)/([^/@]+)[@/]", re.I),
)


def canonical_repo(url):
    """把 GitHub 主站 / raw / 三种 jsdelivr 通道归一成 `gh:owner/repo`。

    同一个仓库经 CDN 换个域名就当成新源，是重复接入最常见的来源。
    不认识的地址返回 None——blog.ermao.net 这类自有域名只能按完整地址比。
    """
    if not isinstance(url, str):
        return None
    for pat in _GH_PATTERNS:
        m = pat.match(url)
        if m:
            return "gh:" + (m.group(1) + "/" + m.group(2)).lower()
    return None


def canonical_file(url):
    """仓库内文件身份。分支名不进身份：main/master 互切还是同一份数据。"""
    repo = canonical_repo(url)
    if not repo:
        return None
    p = urllib.parse.urlsplit(url).path
    seg = [x for x in p.split("/") if x]
    # raw: owner/repo/branch/rest...  jsdelivr: gh/owner/repo@branch/rest...
    for i, s in enumerate(seg):
        if "@" in s:
            seg = seg[i + 1:]
            break
    else:
        if len(seg) >= 3:
            seg = seg[3:]
    path = "/".join(seg).lower()
    return repo + ":" + path if path else repo


def norm_url(url):
    """用于判等的地址：小写 host、去 www、去 query/fragment（token 常在 query）。"""
    try:
        p = urllib.parse.urlsplit(url or "")
    except ValueError:
        return ""
    host = (p.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    # scheme 也不进身份：http 与 https 指向同一仓库同一文件仍是重复
    return f"{host}{p.path.rstrip('/') or '/'}"


def link_dups(sources):
    """同源地址识别。返回 (kind, a, b, evidence, severity) 列表。

    kind 三档：
      same-url    两个启用源指向同一地址 —— 明确重复，应合并
      mirror      同一文件走不同通道 —— 合法镜像，但只应有一个卡片
      same-repo   同一仓库不同文件 —— 信息项，可能是「全量 vs 可连」的定位差异
    """
    rows = []
    for s in sources:
        if not s.get("enabled"):
            continue
        u = s.get("url") or ""
        rows.append({
            "id": s.get("id"), "name": s.get("name"),
            "urls": [u] + [m for m in (s.get("mirrors") or []) if m],
            "repo": canonical_repo(u),
            "repos": {canonical_repo(m) for m in [u] + list(s.get("mirrors") or [])
                      if canonical_repo(m)},
        })
    out = []
    for i in range(len(rows)):
        for j in range(i + 1, len(rows)):
            a, b = rows[i], rows[j]
            au = {norm_url(u): u for u in a["urls"]}
            bu = {norm_url(u): u for u in b["urls"]}
            hit = sorted(set(au) & set(bu))
            if hit:
                kind, sev = "same-url", "warning"
                ev = "地址相同：" + netsafe.mask_url(au[hit[0]])
            else:
                af = {canonical_file(u) for u in a["urls"]} - {None}
                bf = {canonical_file(u) for u in b["urls"]} - {None}
                same_file = af & bf
                if same_file:
                    kind, sev = "mirror", "warning"
                    ev = "同一文件：" + next(iter(same_file))
                elif a["repos"] & b["repos"]:
                    kind, sev = "same-repo", "info"
                    ev = "同一仓库：" + sorted(a["repos"] & b["repos"])[0]
                else:
                    continue
            out.append(dict(kind=kind, a=a["name"], b=b["name"],
                            evidence=ev, severity=sev))
    return out


def node_keys(nodes):
    """按源归集「协议+地址」键。nodes.json 已脱敏没有 uri 和 fp，
    这里只能近似（screen.py 也用同一口径）；真实全参数指纹只会更不重合。"""
    out = {}
    for n in nodes or []:
        key = f'{str(n.get("proto") or "").lower()}|{n.get("addr")}'
        source_ids = n.get("src_ids")
        sources = source_ids if isinstance(source_ids, list) and source_ids else [n.get("src")]
        if n.get("addr"):
            for source in dict.fromkeys(sources):
                if source:
                    out.setdefault(source, set()).add(key)
    return out


def overlap_pairs(keys, names=None):
    """高度重合来源。names 限定只看启用源，避免候选源干扰当轮结论。"""
    items = [(k, v) for k, v in (keys or {}).items()
             if (names is None or k in names) and len(v) >= MIN_KEYS]
    out = []
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            (na, a), (nb, b) = items[i], items[j]
            inter = len(a & b)
            union = len(a | b)
            ratio = round(inter / union, 3) if union else 0.0
            if ratio < OVERLAP_WARN:
                continue
            out.append(dict(a=na, b=nb, jaccard=ratio, shared=inter,
                            size_a=len(a), size_b=len(b),
                            kind="高度重合" if ratio >= OVERLAP_HIGH else "部分重合"))
    return sorted(out, key=lambda x: -x["jaccard"])


# ── 接入拉取的辅助校验 ───────────────────────────────────────────────────────
_ALLOWED_CT = {
    "text/plain", "text/yaml", "text/x-yaml", "application/yaml",
    "application/x-yaml", "application/json", "application/ndjson",
    "application/octet-stream", "application/xml", "text/xml", "text/csv",
    "application/zip", "application/gzip",
}
_HTML = (b"<!doctype html", b"<html", b"<head", b"<meta")


def content_type_ok(ctype, head=b""):
    """→ (bool, 原因)。校验内容类型，顺便嗅探"200 但返回登录页"的假订阅。"""
    sniff = (head or b"").lstrip()[:256].lower()
    if sniff.startswith(_HTML):
        return False, "内容是 HTML 页面，不是订阅数据"
    ct = (ctype or "").split(";")[0].strip().lower()
    if not ct:
        return True, "未声明 Content-Type，按内容判断"
    if ct in _ALLOWED_CT:
        return True, ct
    if ct == "text/html":
        return False, "Content-Type=text/html，疑似错误页或登录页"
    return False, f"不接受的内容类型 {ct}"


def read_limited(fp, max_bytes=netsafe.MAX_BYTES,
                 total_timeout=netsafe.TOTAL_TIMEOUT, prefix=b"", chunk=65536):
    """带字节上限和墙钟预算的流式读取。prefix 是已嗅探过的前 512 字节。"""
    t0 = time.monotonic()
    parts = [prefix] if prefix else []
    total = len(prefix)
    while True:
        if time.monotonic() - t0 > total_timeout:
            raise netsafe.TooSlow(f"读取超过 {total_timeout}s")
        b = fp.read(chunk)
        if not b:
            break
        total += len(b)
        if total > max_bytes:
            raise netsafe.TooLarge(max_bytes)
        parts.append(b)
    return b"".join(parts)


def guard_url(url):
    """接入前的 SSRF 防护入口。错误信息也过脱敏，token 不进日志。"""
    try:
        netsafe.check_url(url)
    except (netsafe.Blocked, netsafe.Unresolvable) as e:
        raise type(e)(netsafe.mask_text(str(e)))
    return True


def open_source(url, max_bytes=netsafe.MAX_BYTES):
    """审核 / 复测用的安全拉取。异常类型区分「不该访问」「太大」「太慢」「内容不对」，
    不把四种情况都压成「HTTP 000」。"""
    t0 = time.monotonic()
    try:
        with netsafe.open_response(
                url, timeout=netsafe.CONNECT_TIMEOUT,
                headers={"User-Agent": UA, "Accept": "*/*"}) as r:
            peek = r.read(512)
            ok, why = content_type_ok(r.headers.get("Content-Type"), peek)
            if not ok:
                raise BadContent(why)
            data = read_limited(r, max_bytes=max_bytes, prefix=peek)
            return {"code": r.status, "data": data, "size": len(data),
                    "ctype": r.headers.get("Content-Type", ""),
                    "ms": int((time.monotonic() - t0) * 1000)}
    except (netsafe.Blocked, netsafe.Unresolvable) as e:
        raise type(e)(netsafe.mask_text(str(e))) from e


# ── 逐源指标 ────────────────────────────────────────────────────────────────
def _load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _stamp():
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")


def _pct(a, b):
    return round(a / b * 100, 1) if b else None


def _gov_config(doc=None):
    """sources.yaml 顶层 governance 配置 → {ewma_alpha, zero_parse_disable_rounds}。

    缺失或非法时回退默认值，不中断当轮。治理层只读这份配置，不改 sources.yaml。
    """
    cfg = (doc or {}).get("governance") if isinstance(doc, dict) else None
    if not isinstance(cfg, dict):
        cfg = {}
    try:
        alpha = float(cfg.get("ewma_alpha", EWMA_ALPHA))
    except (TypeError, ValueError):
        alpha = EWMA_ALPHA
    if not 0 < alpha <= 1:
        alpha = EWMA_ALPHA
    try:
        threshold = int(cfg.get("zero_parse_disable_rounds", ZERO_PARSE_DISABLE_ROUNDS))
    except (TypeError, ValueError):
        threshold = ZERO_PARSE_DISABLE_ROUNDS
    if threshold < 1:
        threshold = ZERO_PARSE_DISABLE_ROUNDS
    return {"ewma_alpha": alpha, "zero_parse_disable_rounds": threshold}


def _safe_int(v, default=0):
    """L1：非整数的 tested/ok（如字符串）不能让 int() 崩掉整步治理；
    非法值按缺失处理（回 default），不静默当成别的数。"""
    if isinstance(v, bool):
        return default
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _round_quality(r, t):
    """本轮质量分口径（P7）→ (parse_rate, real_rate, round_score)，均为 0-1 或 None。

    解析成功率 = parsed / declared（源文件有声明条数时）；无声明时解析出
    条数即 1，否则 0。kept 不进这个口径：kept 是去重后归属该源的条数，
    共享节点只算给一个源，用它算解析成功率会把重合度高的源系统性压低。
    真测通过率 = node_scores.json 当轮抽样握手通过率（valid_ok / valid_tested）。
    本轮分 = 解析成功率 × 真测通过率；解析为 0 时本轮分 0；
    有解析但无真测样本时本轮分 None（本轮不更新 EWMA，不拿缺数当 0 惩罚）。
    """
    parsed = r.get("parsed")
    declared = r.get("declared")
    if isinstance(parsed, int) and parsed > 0 and isinstance(declared, int) and declared > 0:
        parse_rate = min(1.0, max(0.0, parsed / declared))
    elif isinstance(parsed, int) and parsed > 0:
        parse_rate = 1.0
    else:
        parse_rate = 0.0
    ntest, nok = _safe_int(t.get("tested")), _safe_int(t.get("ok"))
    real_rate = (nok / ntest) if ntest > 0 else None
    if real_rate is not None:
        real_rate = min(1.0, max(0.0, real_rate))
    if parse_rate == 0.0:
        round_score = 0.0
    elif real_rate is None:
        round_score = None
    else:
        round_score = round(parse_rate * real_rate, 4)
    return round(parse_rate, 4), (round(real_rate, 4) if real_rate is not None else None), round_score


def discovery(sources, screening):
    """来源发现依据：每条都在 candidates.json / screening.json / sources.yaml
    三处之一有可追溯记录，URL 一律脱敏（可能带订阅 token）。"""
    cands = {c.get("url"): c for c in (_load(CAND_PATH, {}).get("candidates") or [])}
    verdicts = {}
    for r in (screening.get("results") or []):
        if r.get("url"):
            verdicts[norm_url(r["url"])] = r
        elif r.get("repo"):
            verdicts[r["repo"].lower()] = r
    out = []
    for s in sources:
        u = s.get("url") or ""
        c = cands.get(u) or {}
        v = verdicts.get(norm_url(u)) or verdicts.get(str(c.get("repo") or "").lower()) or {}
        repo = canonical_repo(u) or c.get("repo")
        if c:
            basis = "discover.py 自动发现"
        elif s.get("enabled"):
            basis = "sources.yaml 人工登记（上线前四关见 P2 审核报告）"
        else:
            basis = "screen.py 内置候选（人工核验）"
        out.append({
            "id": s.get("id"), "name": s.get("name"), "enabled": bool(s.get("enabled")),
            "repo": repo, "url": netsafe.mask_url(u),
            "basis": basis,
            "first_seen": c.get("first_seen") or v.get("pushed") or None,
            "stars": c.get("stars") or v.get("stars"),
            "license": s.get("license") or c.get("license") or v.get("license"),
            "screening": v.get("verdict"),
            "screen_reason": (v.get("reasons") or [None])[0],
            "note": s.get("note"),
        })
    return out


def _current_run_id():
    """CI 重跑共享同一个 run ID；本地可用 NODES_RUN_ID 显式指定逻辑轮次。"""
    return os.environ.get("GITHUB_RUN_ID") or os.environ.get("NODES_RUN_ID")


def per_source(sources, stats, scores, prev=None, run_id=None, gov_cfg=None):
    """逐源指标 + 30 轮滚动历史 + 观察期判定 + P7 质量分 EWMA 与自动标记停用。

    状态直接取 score.py 当轮结果：治理层再跑一遍状态机会把 watch 推成
    degraded，一个单轮失败就变成降级，和评分口径打架。

    轮次身份是逻辑 workflow run（GITHUB_RUN_ID），而不是分钟精度的
    checked_at。旧 round 没有 run_id 时不按时间戳回配，避免追溯合并。

    P7：每轮观测记 parse_rate / real_rate / round_score；EWMA 在每轮按
    保留的 rounds 重放算出（同一 run 重跑替换旧观测后重算，不重复计入；
    窗口滑出旧轮时用 ewma_base 承接滑出轮次之后的 EWMA 值）。连续零解析
    轮数取 rounds 末尾 parsed 为 0/缺失的连续段；达到 sources.yaml
    governance.zero_parse_disable_rounds 即标 auto_disabled，只写进治理
    输出文件，不改 sources.yaml、不删源、不改源列表顺序。
    """
    run_id = run_id or _current_run_id()
    cfg = _gov_config({"governance": gov_cfg})
    alpha = cfg["ewma_alpha"]
    threshold = cfg["zero_parse_disable_rounds"]
    prev_doc = prev or {}
    prev_src = prev_doc.get("sources") or {}
    baseline = set(prev_doc.get("baseline") or [])
    if not baseline:
        # 首次启用治理：现有源已有 P2 审核和多轮实测，作为存量不追溯观察期。
        # 之后新增的源才走 3 轮观察。这个决定写进文档，不悄悄改口径。
        baseline = {s["name"] for s in sources if s.get("enabled")}
    by_name = {r.get("name"): r for r in stats.get("sources") or []}
    by_id = {r.get("id"): r for r in stats.get("sources") or [] if r.get("id")}
    tested_by_id = scores.get("by_source_id") or {}
    tested_by_name = scores.get("by_source") or {}
    now = _stamp()
    out = {}
    for s in sources:
        name = s.get("name")
        source_id = s.get("id")
        if not s.get("enabled"):
            continue
        r = by_id.get(source_id) or by_name.get(name) or {}
        prev_r = prev_src.get(source_id) or prev_src.get(name) or {}
        rounds = list(prev_r.get("rounds") or [])
        stored_ids = prev_r.get("round_ids")
        round_ids = list(dict.fromkeys(
            item for item in stored_ids
            if isinstance(item, str) and item
        )) if isinstance(stored_ids, list) else []
        known_ids = set(round_ids)
        for item in rounds:
            item_id = item.get("run_id") if isinstance(item, dict) else None
            if isinstance(item_id, str) and item_id and item_id not in known_ids:
                round_ids.append(item_id)
                known_ids.add(item_id)
        ok_http = r.get("http") == 200 and isinstance(r.get("parsed"), int)
        t = (tested_by_id.get(source_id) or tested_by_name.get(name)
             or tested_by_name.get(source_id) or {})
        parse_rate, real_rate, round_score = _round_quality(r, t)
        observation = {"ts": r.get("checked_at") or now, "ok": bool(ok_http),
                       "http": r.get("http"), "parsed": r.get("parsed"),
                       "kept": r.get("kept"), "dup_pct": r.get("dup_rate"),
                       "parse_rate": parse_rate, "real_rate": real_rate,
                       "round_score": round_score}
        if run_id:
            observation["run_id"] = str(run_id)
            already_counted = str(run_id) in known_ids
            matches = [item for item in rounds
                       if isinstance(item, dict) and item.get("run_id") == str(run_id)]
            if matches:
                # 同一逻辑 run 即使非相邻重跑，也只保留最新一次结果，
                # 且保留原位置：删了再 append 到末尾会打乱 EWMA 重放顺序，
                # 同一轮重跑就把质量分算错（M2）。
                idx = next(i for i, item in enumerate(rounds)
                           if isinstance(item, dict)
                           and item.get("run_id") == str(run_id))
                rounds = [item for item in rounds
                          if not (isinstance(item, dict)
                                  and item.get("run_id") == str(run_id))]
                rounds.insert(idx, observation)
            elif not already_counted:
                # 若该 run 已超出 30 轮窗口，只保留它的已处理标记，不重新塞回窗口。
                rounds.append(observation)
            if not already_counted:
                round_ids.append(str(run_id))
                known_ids.add(str(run_id))
        else:
            # 无显式 run 身份的本地调用保持原有“每次调用一轮”行为。
            rounds.append(observation)
        rounds_pre = rounds
        rounds = rounds[-WINDOW:]
        # P7 EWMA 重放：round_score 为 None 的轮次（有解析、无真测样本）不更新；
        # 旧数据里的观测没有 round_score，同样跳过，EWMA 从首个有分轮次开始算。
        ewma = prev_r.get("ewma_base")
        ewma_after = []
        for _item in rounds_pre:
            _sc = _item.get("round_score") if isinstance(_item, dict) else None
            if isinstance(_sc, (int, float)):
                ewma = round(_sc, 4) if ewma is None else round((1 - alpha) * ewma + alpha * _sc, 4)
            ewma_after.append(ewma)
        dropped = len(rounds_pre) - len(rounds)
        ewma_base = ewma_after[dropped - 1] if dropped > 0 else prev_r.get("ewma_base")
        # P7 连续零解析：rounds 末尾 parsed 为 0 或缺失的连续段（与 http 码无关，
        # 200 但空文件同样是解析为 0）。
        zero_streak = 0
        for _item in reversed(rounds):
            _p = _item.get("parsed") if isinstance(_item, dict) else None
            if _p is None or _p == 0:
                zero_streak += 1
            else:
                break
        auto_disabled = zero_streak >= threshold
        if auto_disabled:
            auto_reason = (f"连续 {zero_streak} 轮解析为 0（阈值 {threshold} 轮），"
                           "自动标记停用；源配置未删除、顺序未改，恢复：修好源后"
                           "标记随轮数自动清除，或在 sources.yaml 里把该源 enabled 改回 true")
            auto_at = prev_r.get("auto_disabled_at") if prev_r.get("auto_disabled") else now
        else:
            auto_reason, auto_at = None, None
        ntest, nok = _safe_int(t.get("tested")), _safe_int(t.get("ok"))
        state = r.get("state") or "ok"
        old_state = prev_r.get("state")
        trans = list(prev_r.get("transitions") or [])
        if old_state and old_state != state:
            trans.append({"from": old_state, "to": state, "ts": now})
        trans = trans[-10:]
        seen = int(prev_r.get("rounds_seen") or 0) + (
            0 if run_id and already_counted else 1)
        under_obs = name not in baseline and seen <= OBS_ROUNDS
        out[name] = {
            "id": s.get("id"), "enabled": True,
            "first_seen": prev_r.get("first_seen") or now,
            "rounds_seen": seen,
            "round_ids": round_ids,
            # 存量源标记为 legacy，新增源标记 new，观察期只压后者
            "intake": "legacy" if name in baseline else "new",
            "state": state, "state_label": score.STATE_LABEL.get(state, state),
            "transitions": trans,
            "fetch_success_pct": _pct(sum(1 for x in rounds if x.get("ok")), len(rounds)),
            "last_success": next((x["ts"] for x in reversed(rounds) if x.get("ok")), None),
            "fails_streak": int(r.get("fails_streak") or 0),
            "fails_total": int(r.get("fails_total") or 0),
            "last_error": r.get("last_error"),
            "parsed": r.get("parsed"), "kept": r.get("kept"),
            "dup_pct": r.get("dup_rate"),
            "valid_ok": nok if ntest else None,
            "valid_tested": ntest or None,
            "valid_pct": _pct(nok, ntest) if ntest else None,
            # P7：ewma_base 是重放锚点（保留窗口外最末轮之后的 EWMA 值），
            # 没有它窗口滑动后重算会丢历史；round_score 是本轮分，None=本轮未更新。
            "ewma": ewma, "ewma_base": ewma_base, "ewma_alpha": alpha,
            "parse_rate": parse_rate, "real_rate": real_rate,
            "round_score": round_score,
            "zero_parse_streak": zero_streak,
            "auto_disabled": auto_disabled,
            "auto_disabled_reason": auto_reason,
            "auto_disabled_rounds": zero_streak if auto_disabled else None,
            "auto_disabled_at": auto_at,
            "grade_cap": "B" if under_obs else None,
            "under_observation": under_obs,
            "rounds": rounds,
        }
    return {"baseline": sorted(baseline), "sources": out}


def build(prev=None):
    _, sources, _ = sources_io.load()
    try:
        gov_cfg = _gov_config(sources_io.load_doc())
    except Exception:
        gov_cfg = _gov_config()
    stats = _load(STATS_PATH, {"sources": []})
    scores = _load(SCORES_PATH, {"by_source": {}})
    nodes = _load(NODES_PATH, {"nodes": []}).get("nodes") or []
    screening = _load(SCREEN_PATH, {"results": []})
    enabled_names = {s["name"] for s in sources if s.get("enabled")}
    enabled_ids = {s["id"] for s in sources if s.get("enabled") and s.get("id")}
    # source_keys.json 是 collector 在**去重前**写的地址哈希；nodes.json 是
    # 去重后的结果，拿后者算源间重合永远是 0。旧数据没有前者时退回后者，
    # 但它只能当「暂无重合数据」，不能当「源不重合」。
    sk = _load(KEYS_PATH, {})
    if sk.get("sources"):
        keys = {k: set(v) for k, v in sk["sources"].items()}
        key_src = f"source_keys.json（{sk.get('updated')}）"
    else:
        keys = node_keys(nodes)
        key_src = "nodes.json（去重后，仅兜底）"
    id_by_name = {s["name"]: s["id"] for s in sources if s.get("name") and s.get("id")}
    stable_keys = {}
    for source_key, values in keys.items():
        stable_key = id_by_name.get(source_key, source_key)
        stable_keys.setdefault(stable_key, set()).update(values)
    keys = stable_keys
    overlaps = overlap_pairs(keys, enabled_ids or enabled_names)
    name_by_id = {s["id"]: s["name"] for s in sources if s.get("id") and s.get("name")}
    for row in overlaps:
        row["a_id"], row["b_id"] = row["a"], row["b"]
        row["a"] = name_by_id.get(row["a"], row["a"])
        row["b"] = name_by_id.get(row["b"], row["b"])
    m = per_source(sources, stats, scores, prev, gov_cfg=gov_cfg)
    by_source_id = {s["id"]: m["sources"][s["name"]]
                    for s in sources if s.get("enabled") and s.get("id")
                    and s.get("name") in m["sources"]}
    auto_disabled = [
        {"id": r.get("id"), "name": name, "reason": r.get("auto_disabled_reason"),
         "rounds": r.get("auto_disabled_rounds"),
         "streak": r.get("zero_parse_streak")}
        for name, r in m["sources"].items() if r.get("auto_disabled")
    ]
    d = {
        "schema": SCHEMA, "updated": _stamp(),
        "window": WINDOW, "obs_rounds": OBS_ROUNDS,
        "quality": {"ewma_alpha": gov_cfg["ewma_alpha"],
                    "zero_parse_disable_rounds": gov_cfg["zero_parse_disable_rounds"],
                    "auto_disabled": auto_disabled},
        "whitelist": {
            "file": "sources.yaml",
            "registered": len(sources), "enabled": len(enabled_names),
            "audit": "screen.py 四关 + 人工置 enabled；治理层不会自行启用任何源",
        },
        "discovery": discovery(sources, screening),
        "duplicates": link_dups(sources),
        "overlap": overlaps,
        "overlap_source": key_src,
        "overlap_note": "地址以 sha256 前 16 位存储（明文不落盘）。"
                        "旧轮次无 source_keys.json 时用去重后的 nodes.json 兜底，"
                        "那种口径下重合恒为 0，不能当成「没有重合」。样本 <20 条不判。",
        "sources": m["sources"], "by_source_id": by_source_id,
        "baseline": m["baseline"],
    }
    # 发现依据表也带上质量分与停用标记：它是「有哪些源」的全量表（含未启用源），
    # 审计时不用再去逐源行里对名字。
    for x in d["discovery"]:
        row = m["sources"].get(x["name"])
        if row:
            x["ewma"] = row.get("ewma")
            x["auto_disabled"] = bool(row.get("auto_disabled"))
            x["auto_disabled_reason"] = row.get("auto_disabled_reason")
    return d


def health_sources_section(d):
    """从治理结果拼 data/health.json 的 sources 段。

    health.json 原有键是 URL（每源的连通/指纹记录），这里只新增一个
    sources 键，不动任何 URL 键；collector.update_health() 透传旧键，
    下轮也不会把这个段当成 URL 记录处理。
    """
    items = {}
    for name, r in (d.get("sources") or {}).items():
        key = r.get("id") or name
        items[key] = {
            "id": r.get("id"), "name": name,
            "ewma": r.get("ewma"),
            "parse_rate": r.get("parse_rate"),
            "real_rate": r.get("real_rate"),
            "zero_parse_streak": r.get("zero_parse_streak", 0),
            "auto_disabled": bool(r.get("auto_disabled")),
            "auto_disabled_reason": r.get("auto_disabled_reason"),
            "auto_disabled_rounds": r.get("auto_disabled_rounds"),
        }
    q = d.get("quality") or {}
    return {"updated": d.get("updated"),
            "ewma_alpha": q.get("ewma_alpha"),
            "zero_parse_disable_rounds": q.get("zero_parse_disable_rounds"),
            "items": items}


def write_health_sources(d, path=HEALTH_PATH):
    """把 sources 段合并进 data/health.json：保留原有 URL 键，只写/覆盖 sources 键。"""
    health = _load(path, {})
    if not isinstance(health, dict):
        health = {}
    health["sources"] = health_sources_section(d)
    netsafe.write_atomic(path, json.dumps(health, ensure_ascii=False, indent=1))
    return health


def render_md(d):
    L = ["# P19 来源治理报告\n",
         f"> 由 `governance.py` 生成于 {d['updated']}。不联网、不改 sources.yaml；"
         "所有结论取自当轮采集与审核产物。\n",
         f"白名单：`sources.yaml` 登记 {d['whitelist']['registered']} 个，"
         f"启用 {d['whitelist']['enabled']} 个。"
         "新源必须过 `screen.py` 四关并人工置 enabled；治理层无权自行接入。\n"]
    rounds = [len(r.get("rounds") or []) for r in d["sources"].values()]
    if rounds and min(rounds) <= 1:
        L.append("> **注意**：治理刚启用，每源只有 1 轮记录，抓取成功率当前恒为 100%；"
                 "这个数字要跑满几轮才有区分度，不能当成「这些源从没出过问题」。\n")

    L.append("## 1. 重复与重合\n")
    dups = d["duplicates"]
    if dups:
        L.append("| 类型 | 源 A | 源 B | 证据 | 处置 |")
        L.append("|---|---|---|---|---|")
        for x in dups:
            act = "应合并，避免重复计数" if x["severity"] == "warning" else "定位差异，保留但看重合度"
            L.append(f"| {x['kind']} | {x['a']} | {x['b']} | {x['evidence']} | {act} |")
    else:
        L.append("未发现同一地址或同一文件的启用源。\n")
    ov = d["overlap"]
    if ov:
        L.append("\n内容重合（近似口径，见注）：\n")
        L.append("| 源 A | 源 B | 共有 | Jaccard | 判定 |")
        L.append("|---|---|---:|---:|---|")
        for x in ov:
            L.append(f"| {x['a']} | {x['b']} | {x['shared']} | {x['jaccard']:.0%} | {x['kind']} |")
        L.append(f"\n> 数据来自 {d.get('overlap_source')}。" + d["overlap_note"] + "\n")

    L.append("\n## 2. 逐源指标\n")
    L.append("| 源 | 状态 | 质量分 EWMA | 抓取成功率 | 最近成功 | 连败 | 零解析 | 真实可用 | 重复率 | 观察期 |")
    L.append("|---|---|---:|---:|---|---:|---:|---:|---:|---|")
    for n, r in d["sources"].items():
        vp = f"{r['valid_ok']}/{r['valid_tested']}（{r['valid_pct']}%）" if r.get("valid_pct") is not None else "—"
        dp = f"{r['dup_pct']}%" if r.get("dup_pct") is not None else "—"
        ew = f"{r['ewma']:.0%}" if r.get("ewma") is not None else "—"
        zp = f"{r.get('zero_parse_streak', 0)} 轮"
        if r.get("auto_disabled"):
            zp += "（已自动标记停用）"
        L.append(f"| {n} | {r['state_label']} | {ew} | {r.get('fetch_success_pct') or '—'}% | "
                 f"{r.get('last_success') or '—'} | {r['fails_streak']} | {zp} | {vp} | {dp} | "
                 f"{'是（上限 B）' if r['under_observation'] else '否'} |")
    q = d.get("quality") or {}
    L.append(f"\n> 质量分 EWMA：本轮分 = 解析成功率 × 真测通过率，"
             f"新分 = {1 - q.get('ewma_alpha', EWMA_ALPHA):.1f}×旧分 + "
             f"{q.get('ewma_alpha', EWMA_ALPHA):.1f}×本轮分，首轮直接取本轮分；"
             f"连续 {q.get('zero_parse_disable_rounds', ZERO_PARSE_DISABLE_ROUNDS)} 轮解析为 0 "
             "自动标记停用，只标记、不删源（恢复见 sources.yaml governance 注释）。\n")

    L.append("\n## 3. 发现依据\n")
    L.append("| 源 | 依据 | 仓库 | 首次出现 | 审核结论 | 星数 | 备注 |")
    L.append("|---|---|---|---|---|---:|---|")
    for x in d["discovery"]:
        note = (x.get("screen_reason") or x.get("note") or "").replace("|", "／")[:64]
        L.append(f"| {x['name']} | {x['basis']} | {x.get('repo') or '—'} | "
                 f"{x.get('first_seen') or '—'} | {x.get('screening') or '—'} | "
                 f"{x.get('stars') or '—'} | {note or '—'} |")
    L.append("\n> 地址经过脱敏（query 中的订阅 token 不写进公开报告）。"
             "审核结论来自 `data/screening.json`，`skip` 表示已在册不重复审核。\n")
    return "\n".join(L) + "\n"


def selftest():
    ok = True

    def chk(cond, label):
        nonlocal ok
        if not cond:
            ok = False
            print("  ✘", label)

    # 1) 重复仓库 / 镜像 / 高度重合识别
    raw = "https://raw.githubusercontent.com/Owner/Repo/main/clash.yaml"
    cdn = "https://cdn.jsdelivr.net/gh/Owner/Repo@main/clash.yaml"
    gcore = "https://gcore.jsdelivr.net/gh/Owner/Repo@master/clash.yaml"
    chk(canonical_repo(raw) == canonical_repo(cdn) == canonical_repo(gcore) == "gh:owner/repo",
        "三种 GitHub 通道归一为同一仓库")
    chk(canonical_file(raw) == canonical_file(cdn) == canonical_file(gcore),
        "分支名不进文件身份")
    chk(canonical_repo("https://blog.ermao.net/sub/clash") is None, "非 GitHub 地址不猜仓库")
    chk(norm_url("https://A.com/x?token=SECRET") == norm_url("http://a.com/x"),
        "判等忽略协议/host 大小写与 token")
    s = [
        {"id": "a", "name": "A", "enabled": True, "url": raw, "mirrors": []},
        {"id": "b", "name": "B", "enabled": True, "url": cdn, "mirrors": []},
        {"id": "c", "name": "C", "enabled": True,
         "url": "https://raw.githubusercontent.com/Owner/Repo/main/v2ray.txt", "mirrors": []},
        {"id": "d", "name": "D", "enabled": True,
         "url": "https://other.example.com/sub", "mirrors": []},
    ]
    kinds = {(x["kind"], x["a"], x["b"]) for x in link_dups(s)}
    chk(("mirror", "A", "B") in kinds, "镜像源被识别")
    chk(("same-repo", "A", "C") in kinds, "同仓库不同文件被识别")
    chk(not any("D" in (x[1], x[2]) for x in kinds), "无关源不误判")
    keys = {"甲": {f"ss|a{i}:443" for i in range(40)},
            "乙": {f"ss|a{i}:443" for i in range(38)} | {"ss|z:443", "ss|y:443"},
            "丙": {f"vmess|b{i}:443" for i in range(40)}}
    ov = overlap_pairs(keys)
    chk(len(ov) == 1 and ov[0]["a"] in ("甲", "乙") and ov[0]["kind"] == "高度重合",
        f"高度重合被识别（{ov}）")
    chk(not overlap_pairs({"小源": {"ss|a:443"}}), "样本不足不判重合")

    # 2) 恶意 URL / SSRF
    bad = ["http://127.0.0.1/sub", "http://169.254.169.254/latest/meta-data",
           "file:///etc/passwd", "http://user:pass@example.com/x",
           "https://[::1]/x", "http://example.com:22/x", "not-a-url", ""]
    for u in bad:
        try:
            guard_url(u)
        except (netsafe.Blocked, netsafe.Unresolvable):
            continue
        chk(False, f"恶意地址未被拦截：{u}")
    chk(guard_url("https://1.1.1.1/clash.yaml") is True, "公网地址放行")
    try:
        guard_url("https://secret.example.com/x?token=ghp_123456789012345678901234567890123456")
    except (netsafe.Blocked, netsafe.Unresolvable) as e:
        # 两种都算「解析失败」：Unresolvable 是 DNS 不通；Blocked 是本机 DNS
        # 把它解析到了非公网地址（如沙箱 198.18.x.x）。不断言具体哪一种，
        # 只断言失败信息不泄漏 token。
        chk("ghp_" not in str(e), "解析失败信息不泄漏 token")

    # 3) 超大响应 / 超时 / 内容类型
    class Stream:
        def __init__(self, chunks, delay=0):
            self.chunks, self.delay, self.i = chunks, delay, 0

        def read(self, n):
            if self.delay:
                time.sleep(self.delay)
            if self.i >= len(self.chunks):
                return b""
            b = self.chunks[self.i]
            self.i += 1
            return b

    try:
        read_limited(Stream([b"x" * 64, b"y" * 64]), max_bytes=100)
    except netsafe.TooLarge:
        pass
    else:
        chk(False, "超过字节上限未拦截")
    try:
        read_limited(Stream([b"x" * 10], delay=0.12), max_bytes=1000, total_timeout=0.05)
    except netsafe.TooSlow:
        pass
    else:
        chk(False, "超过墙钟预算未拦截")
    chk(content_type_ok("text/html; charset=utf-8", b"<!DOCTYPE html><html>")[0] is False,
        "HTML 登录页被拒绝")
    chk(content_type_ok("application/octet-stream", b"proxies:\n")[0] is True,
        "正常二进制订阅放行")
    chk(content_type_ok("", b"ss://")[0] is True, "缺 Content-Type 不误杀")

    # 4) 暂时故障恢复：不删除、按三级状态迁移
    st = "ok"
    for _ in range(1):
        st = score.next_state(st, True, 1)
    chk(st == "watch", "单轮失败 → 观察")
    st = score.next_state(st, True, 2)
    chk(st == "degraded", "两轮失败 → 降级")
    st = score.next_state(st, True, 3)
    chk(st == "isolated", "三轮失败 → 隔离（不是删除）")
    st = score.next_state(st, False, 0)
    chk(st == "recovering", "恢复一轮 → 恢复观察")
    st = score.next_state(st, False, 0)
    chk(st == "ok", "恢复两轮 → 正常")
    chk(score.downgrade("D", 1) == "D", "等级下限不会被降穿")

    # 观察期只压新增源，存量源不受影响
    prev = {"baseline": ["老源"], "sources": {}}
    fake_src = [{"id": "n", "name": "新源", "enabled": True},
                {"id": "o", "name": "老源", "enabled": True}]
    fake_stats = {"sources": [{"name": n, "http": 200, "parsed": 100, "kept": 100,
                               "fails_streak": 0, "checked_at": _stamp()}
                              for n in ("新源", "老源")]}
    mm = per_source(fake_src, fake_stats, {"by_source": {}}, prev,
                     run_id="governance-selftest-1")
    chk(mm["sources"]["新源"]["under_observation"] and
        mm["sources"]["新源"]["grade_cap"] == "B", "新源首轮观察期封顶 B")
    chk(not mm["sources"]["老源"]["under_observation"], "存量源不追溯观察期")
    mm2 = per_source(fake_src, fake_stats, {"by_source": {}}, mm,
                      run_id="governance-selftest-2")
    mm3 = per_source(fake_src, fake_stats, {"by_source": {}}, mm2,
                      run_id="governance-selftest-3")
    # M1：seen 含本轮，第 3 轮仍在观察期（前 3 轮封顶），第 4 轮才解除。
    chk(mm3["sources"]["新源"]["under_observation"], "第 3 轮仍在观察期（前 3 轮封顶）")
    mm4 = per_source(fake_src, fake_stats, {"by_source": {}}, mm3,
                     run_id="governance-selftest-4")
    chk(not mm4["sources"]["新源"]["under_observation"], "第 4 轮解除观察期")

    # 观察期必须真的压到评分上：治理文件写了 cap，score 要读得到
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump({"sources": {"新源": {"under_observation": True, "grade_cap": "B"}}}, f)
        capfile = f.name
    old_path = score.GOV_PATH
    score.GOV_PATH = capfile
    try:
        chk(score.observation_caps().get("新源") == "B" and
            score.min_grade("S", score.observation_caps()["新源"]) == "B",
            "观察期封顶接进评分")
    finally:
        score.GOV_PATH = old_path
        os.remove(capfile)

    # 5) P7：EWMA 质量分 + 连续零解析自动标记停用
    def qsrc(names):
        return [{"id": n, "name": n, "enabled": True} for n in names]

    def qstats(specs):
        return {"sources": [{"name": n, "http": 200, "parsed": p, "declared": d,
                             "kept": k, "fails_streak": 0, "checked_at": _stamp()}
                            for n, (p, d, k) in specs.items()]}

    def qscores(specs):
        return {"by_source": {n: {"tested": t, "ok": o} for n, (t, o) in specs.items()}}

    # 正常源：解析 90/100、真测 80/100 → 首轮 EWMA 直接取本轮分 0.72
    m7 = per_source(qsrc(["好源"]), qstats({"好源": (90, 100, 90)}),
                    qscores({"好源": (100, 80)}),
                    {"baseline": ["好源"], "sources": {}}, run_id="p7-good-1")
    g7 = m7["sources"]["好源"]
    chk(g7["ewma"] == 0.72 and g7["parse_rate"] == 0.9 and g7["real_rate"] == 0.8,
        f"首轮 EWMA 直接取本轮分 0.72（得 {g7.get('ewma')}）")
    chk(0 <= g7["ewma"] <= 1, "EWMA 在 0-1 之间")
    # 同分再跑一轮 → 0.7×0.72+0.3×0.72=0.72；同一 run 重跑不重复计入
    m7b = per_source(qsrc(["好源"]), qstats({"好源": (90, 100, 90)}),
                     qscores({"好源": (100, 80)}), m7, run_id="p7-good-2")
    chk(m7b["sources"]["好源"]["ewma"] == 0.72, "同分一轮后 EWMA 不变")
    m7c = per_source(qsrc(["好源"]), qstats({"好源": (90, 100, 90)}),
                     qscores({"好源": (100, 80)}), m7b, run_id="p7-good-2")
    chk(m7c["sources"]["好源"]["ewma"] == 0.72, "同一 run 重跑不重复计入 EWMA")
    # 真测掉到 50/100 → 本轮 0.45，EWMA=0.7×0.72+0.3×0.45=0.639
    m7d = per_source(qsrc(["好源"]), qstats({"好源": (90, 100, 90)}),
                     qscores({"好源": (100, 50)}), m7c, run_id="p7-good-3")
    chk(m7d["sources"]["好源"]["ewma"] == 0.639,
        f"EWMA 按 0.7/0.3 滚动（得 {m7d['sources']['好源'].get('ewma')}）")
    # 解析成功但真测为 0 → 本轮 0，EWMA 向 0 衰减：0.7×0.639=0.4473
    m7e = per_source(qsrc(["好源"]), qstats({"好源": (90, 100, 90)}),
                     qscores({"好源": (100, 0)}), m7d, run_id="p7-good-4")
    chk(m7e["sources"]["好源"]["ewma"] == 0.4473,
        f"真测为 0 时 EWMA 衰减（得 {m7e['sources']['好源'].get('ewma')}）")
    # 无真测样本的轮次不更新 EWMA
    m7f = per_source(qsrc(["好源"]), qstats({"好源": (90, 100, 90)}),
                     qscores({}), m7e, run_id="p7-good-5")
    chk(m7f["sources"]["好源"]["ewma"] == 0.4473, "无真测样本时 EWMA 不动")
    # M2：同一 run 非相邻重跑只换结果、不换位置，EWMA 按时间顺序重放。
    # r1=0.81、r2=0 → 0.567；把 r1 重跑成 0.5 后应为 0.7×0.5+0.3×0=0.35。
    m2a = per_source(qsrc(["好源"]), qstats({"好源": (100, 100, 100)}),
                     qscores({"好源": (100, 81)}),
                     {"baseline": ["好源"], "sources": {}}, run_id="m2-r1")
    m2b = per_source(qsrc(["好源"]), qstats({"好源": (100, 100, 100)}),
                     qscores({"好源": (100, 0)}), m2a, run_id="m2-r2")
    chk(m2b["sources"]["好源"]["ewma"] == 0.567, "r1=0.81、r2=0 时 EWMA=0.567")
    m2c = per_source(qsrc(["好源"]), qstats({"好源": (100, 100, 100)}),
                     qscores({"好源": (100, 50)}), m2b, run_id="m2-r1")
    chk(m2c["sources"]["好源"]["ewma"] == 0.35,
        f"r1 重跑为 0.5 后 EWMA=0.35（得 {m2c['sources']['好源'].get('ewma')}）")
    chk([r.get("run_id") for r in m2c["sources"]["好源"]["rounds"]] == ["m2-r1", "m2-r2"],
        "重跑后轮次顺序仍是 r1、r2")
    # L1：tested 非整数不崩整步，按缺失处理
    mL1 = per_source(qsrc(["好源"]), qstats({"好源": (90, 100, 90)}),
                     qscores({"好源": ("abc", 0)}),
                     {"baseline": ["好源"], "sources": {}}, run_id="p7-badtype-1")
    chk(mL1["sources"]["好源"]["ewma"] is None, "tested='abc' 时不崩，本轮不更新 EWMA")
    # 旧字段未被破坏
    chk(m7f["sources"]["好源"]["state"] == "ok"
        and m7f["sources"]["好源"]["fetch_success_pct"] == 100.0
        and len(m7f["sources"]["好源"]["rounds"]) == 5, "旧字段（状态/抓取成功率/轮次）未变")
    # 全零源：连续 10 轮解析为 0，第 9 轮不标、第 10 轮标 disabled
    prev0 = {"baseline": ["零源"], "sources": {}}
    for i in range(1, 11):
        m0 = per_source(qsrc(["零源"]), qstats({"零源": (0, 100, 0)}),
                        qscores({"零源": (0, 0)}), prev0, run_id=f"p7-zero-{i}")
        z0 = m0["sources"]["零源"]
        if i == 9:
            chk(not z0["auto_disabled"] and z0["zero_parse_streak"] == 9,
                "第 9 轮零解析不标停用")
        if i == 10:
            chk(z0["auto_disabled"] and z0["zero_parse_streak"] == 10
                and z0["auto_disabled_rounds"] == 10
                and "10" in (z0["auto_disabled_reason"] or ""),
                "第 10 轮零解析标停用且写清轮数")
            chk(z0["ewma"] == 0.0 and 0 <= z0["ewma"] <= 1, "全零源 EWMA 为 0")
        prev0 = m0
    # 配置阈值可覆盖：阈值 3 时 3 轮即标；非法配置回退默认值
    m3 = {"baseline": ["零源"], "sources": {}}
    for i in range(1, 4):
        m3 = per_source(qsrc(["零源"]), qstats({"零源": (0, 100, 0)}),
                        qscores({"零源": (0, 0)}), m3, run_id=f"p7-zero3-{i}",
                        gov_cfg={"zero_parse_disable_rounds": 3})
    chk(m3["sources"]["零源"]["auto_disabled"], "阈值 3 时 3 轮即标停用")
    chk(_gov_config({"governance": {"ewma_alpha": 9, "zero_parse_disable_rounds": 0}}) ==
        {"ewma_alpha": 0.3, "zero_parse_disable_rounds": 10}, "非法治理配置回退默认值")
    # health.json 合并：URL 键保留，只新增 sources 段
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump({"https://example.com/sub": {"streak_bad": 0, "rate": 100}}, f)
        hpath = f.name
    try:
        doc7 = {"updated": "2026-12-01 23:00",
                "quality": {"ewma_alpha": 0.3, "zero_parse_disable_rounds": 10},
                "sources": {"好源": dict(m7d["sources"]["好源"])}}
        merged = write_health_sources(doc7, hpath)
        chk(merged["https://example.com/sub"]["rate"] == 100, "health.json 原有 URL 记录保留")
        row7 = merged["sources"]["items"]["好源"]
        chk(row7["ewma"] == 0.639 and row7["parse_rate"] == 0.9
            and row7["real_rate"] == 0.5 and row7["zero_parse_streak"] == 0
            and row7["auto_disabled"] is False,
            "health.json sources 段含 EWMA/解析/真测/零解析轮数")
    finally:
        os.remove(hpath)

    print("\n" + ("全部通过" if ok else "有失败项"))
    return 0 if ok else 1


def _print_summary(d):
    print(f"来源治理：{d['whitelist']['enabled']} 个启用源，"
          f"{len(d['duplicates'])} 组同源地址，{len(d['overlap'])} 组内容重合，"
          f"{sum(1 for r in d['sources'].values() if r['under_observation'])} 个观察期，"
          f"{len((d.get('quality') or {}).get('auto_disabled') or [])} 个自动标记停用")
    for n, r in d["sources"].items():
        vp = f"{r['valid_pct']:.0f}%" if r.get("valid_pct") is not None else "—"
        ew = f"{r['ewma']:.0%}" if r.get("ewma") is not None else "—"
        print(f"  {n:<18} {r['state_label']:<6} 抓取 {str(r.get('fetch_success_pct')):>5}%  "
              f"有效 {vp:>5}  重复 {str(r.get('dup_pct')):>5}%  连败 {r['fails_streak']}  "
              f"质量 {ew:>5}  零解析 {r.get('zero_parse_streak', 0)} 轮")
    for x in (d.get("quality") or {}).get("auto_disabled") or []:
        print(f"  自动停用：{x['name']}——{x['reason']}")


def main():
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    prev = _load(GOV_PATH, None)
    d = build(prev)
    _print_summary(d)
    force = os.environ.get("NODES_FORCE_WRITE") == "1"
    in_ci = os.environ.get("GITHUB_ACTIONS") == "true" or force
    if not in_ci:
        print("  （本地运行，不写入 source_governance.json / health.json）")
        return
    netsafe.write_atomic(GOV_PATH, json.dumps(d, ensure_ascii=False, indent=1))
    netsafe.write_atomic(MD_PATH, render_md(d))
    write_health_sources(d)
    print(f"  已写 {os.path.relpath(GOV_PATH, BASE)}、{os.path.relpath(MD_PATH, BASE)}"
          f" 与 {os.path.relpath(HEALTH_PATH, BASE)}（sources 段）")


if __name__ == "__main__":
    main()
