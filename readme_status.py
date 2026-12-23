#!/usr/bin/env python3
"""P5：用 data/*.json 的数字刷新 README 顶部状态表，并写 health_report.md。

数字来源（只读，不改 data/）：
- data/health.json：每源一条，字段 rate（可用率 0-100）、ok / total（抽样
  通过 / 抽样总数）、seen（最近抓取）。
- sources.yaml：启用源清单（enabled: true 的 url）。源总数按启用源算，
  不按 health.json 的键数算——health.json 会保留已停用源的历史记录
  （本地实测：health.json 有 18 个键，其中 3 个是已停用源），按它算
  会把死源也算进“总数”。读不到 sources.yaml 时退回 health.json 键数，
  并在报告里注明。
- data/nodes.json：stats.dedup（去重后入库节点数）作“节点总数”，
  raw（上游声明条数）只写进 health_report.md 备查——页面实际发布的是
  去重后的数，拿 raw 当总数会虚高（本地实测 raw 15,745 / dedup 10,219）。
- data/nodecheck.json：summary.ok / summary.tested / summary.ok_pct
  （mihomo 真握手通过数 / 实测总数 / 通过率）。

幂等：算出的新内容与现文件逐字节相同就不写回；连续跑两次，第二次
不碰 README.md 与 health_report.md。

用法：
    python3 readme_status.py [--health PATH] [--nodes PATH]
                             [--nodecheck PATH] [--readme PATH]
                             [--report PATH]
默认路径均为仓库根目录下的相对位置。health_report.md 放仓库根目录
（与 README 并列，给人看的报告；data/ 只放机器消费的 JSON）。
"""

import argparse
import json
import os
import sys
from urllib.parse import urlparse

ROOT = os.path.dirname(os.path.abspath(__file__))
START = "<!-- STATUS:START -->"
END = "<!-- STATUS:END -->"


def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def short_source(url):
    """来源展示名：域名（路径太长不进表，详情见 health_report.md）。

    先走 netsafe.mask_url 再剥 userinfo（M6）：某源 URL 带 user:pass@
    或 ?token= 时，凭据不能经 netloc 进 README/health_report 再提交。
    """
    try:
        import netsafe
        netloc = urlparse(netsafe.mask_url(url)).netloc or url
    except Exception:
        return url
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[1]
    return netloc


def load_enabled_urls(path):
    """sources.yaml 里 enabled 的源 URL 列表。读不到返回 None（调用方退回）。"""
    try:
        import yaml
        with open(path, encoding="utf-8") as f:
            doc = yaml.safe_load(f)
        return [s["url"] for s in (doc or {}).get("sources") or []
                if s.get("enabled") and s.get("url")]
    except Exception:
        return None


def load_source_names(path):
    """sources.yaml 里 url -> 源 id（展示名，域名分不清谁是谁）。"""
    try:
        import yaml
        with open(path, encoding="utf-8") as f:
            doc = yaml.safe_load(f)
        return {s["url"]: s.get("id") or s.get("name")
                for s in (doc or {}).get("sources") or [] if s.get("url")}
    except Exception:
        return {}


def build_numbers(health, nodes, nodecheck, enabled_urls=None, source_names=None):
    """从三份 JSON 算出状态表要用的数字；缺失字段时报缺不编数。"""
    if not isinstance(health, dict) or not health:
        raise ValueError("health.json 为空或不是对象")
    if enabled_urls is None:
        # 退回口径：health.json 键数（含已停用源的历史记录），调用方注明。
        fallback = True
        enabled_urls = [k for k in health if not str(k).startswith("_")]
    else:
        fallback = False
    health_urls = set(enabled_urls)
    total = len(enabled_urls)
    up = sum(
        1
        for u in enabled_urls
        if isinstance(health.get(u), dict) and (health[u].get("rate") or 0) > 0
    )
    excluded = sum(1 for k in health
                   if not str(k).startswith("_") and k not in health_urls)
    stats = nodes.get("stats") if isinstance(nodes, dict) else None
    dedup = (stats or {}).get("dedup")
    raw = nodes.get("raw") if isinstance(nodes, dict) else None
    if not isinstance(dedup, int):
        # 缺 dedup 时不拿 raw 顶替：raw 是上游声明数，顶上去会让“去重后”
        # 的总数虚高（实测 raw 15,745 / dedup 10,219），与标签自相矛盾。
        # 缺字段就报缺，不编数。
        raise ValueError("nodes.json 缺 stats.dedup（节点总数）")
    updated = (nodes.get("updated") or "").strip() if isinstance(nodes, dict) else ""
    summary = nodecheck.get("summary") if isinstance(nodecheck, dict) else None
    if not isinstance(summary, dict) or "ok" not in summary or "tested" not in summary:
        raise ValueError("nodecheck.json 缺 summary.ok/tested")
    tested = summary["tested"]
    ok = summary["ok"]
    pct = summary.get("ok_pct")
    if pct is None and tested:
        pct = round(ok / tested * 100, 1)
    ranked = sorted(
        ((u, health[u]) for u in enabled_urls if isinstance(health.get(u), dict)),
        key=lambda kv: (
            (kv[1] or {}).get("ok", 0) if isinstance(kv[1], dict) else 0,
            (kv[1] or {}).get("rate", 0) if isinstance(kv[1], dict) else 0,
        ),
        reverse=True,
    )
    if not ranked:
        # health.json 与启用源无交集（源 URL 改了、或只剩已停用源历史）。
        # 报 ValueError 进 main 的 except 分支，有明确信息、不抛 traceback。
        raise ValueError("health.json 与启用源无交集，无法确定 Top 来源")
    top_url, top = ranked[0]
    top = top if isinstance(top, dict) else {}
    return {
        "updated": updated or "未知",
        "sources_up": up,
        "sources_total": total,
        "sources_excluded": excluded,
        "sources_fallback": fallback,
        "node_total": dedup,
        "node_raw": raw,
        "check_ok": ok,
        "check_tested": tested,
        "check_pct": pct,
        "top_name": (source_names or {}).get(top_url) or short_source(top_url),
        "top_ok": top.get("ok", 0),
        "top_total": top.get("total", 0),
        "top_rate": top.get("rate", 0),
        "ranked": ranked,
        "source_names": source_names or {},
    }


def build_table(n):
    # 真测 0 条时 pct 为 None：不拼“None%”，写“样本不足”。
    pct_txt = f"{n['check_pct']}%" if n["check_pct"] is not None else "样本不足"
    lines = [
        "## 状态（每轮自动刷新）",
        "",
        "| 项目 | 数值 |",
        "| --- | --- |",
        f"| 数据更新时间 | {n['updated']} |",
        f"| 源可用 / 总数 | {n['sources_up']} / {n['sources_total']} |",
        f"| 节点总数（去重后） | {n['node_total']:,} |",
        f"| 真测通过（mihomo 真握手） | {n['check_ok']} / {n['check_tested']}（{pct_txt}） |",
        f"| Top 来源 | {n['top_name']}（{n['top_ok']}/{n['top_total']}，{n['top_rate']}%） |",
    ]
    return "\n".join(lines)


def build_report(n, health):
    # 不写墙钟“生成时间”：报告必须完全由 data/*.json 决定，否则每轮
    # 时间戳一变文件就变，daily.yml 的 git diff 永远有变化，失去幂等意义。
    # 数据时间见下一行的“数据更新时间”。
    # 真测 0 条时 pct 为 None：不拼“None%”，写“样本不足”（与 build_table 同款）。
    pct_txt = f"{n['check_pct']}%" if n["check_pct"] is not None else "样本不足"
    lines = [
        "# 健康报告",
        "",
        f"- 数据更新时间：{n['updated']}",
        f"- 源可用 / 总数：{n['sources_up']} / {n['sources_total']}"
        + (f"（另有 {n['sources_excluded']} 条已停用源历史记录未计入）"
           if n['sources_excluded'] else "")
        + ("（sources.yaml 不可读，退回 health.json 键数口径）"
           if n['sources_fallback'] else ""),
        f"- 节点总数（去重后）：{n['node_total']:,}"
        + (f"（上游声明 {n['node_raw']:,} 条）" if n['node_raw'] else ""),
        f"- 真测通过（mihomo 真握手）：{n['check_ok']} / {n['check_tested']}（{pct_txt}）",
        f"- Top 来源：{n['top_name']}（{n['top_ok']}/{n['top_total']}，{n['top_rate']}%）",
        "",
        "## 各源",
        "",
        "| 来源 | 可用率 | 通过 / 抽样 | 最近抓取 |",
        "| --- | --- | --- | --- |",
    ]
    for url, v in n["ranked"]:
        v = v if isinstance(v, dict) else {}
        lines.append(
            f"| {n['source_names'].get(url) or short_source(url)} | {v.get('rate', 0)}% "
            f"| {v.get('ok', 0)}/{v.get('total', 0)} | {v.get('seen', '')} |"
        )
    lines.append("")
    return "\n".join(lines)


def update_readme(readme_path, table):
    """只改 STATUS 标记之间的内容；数字不变就不写回。返回 True=写了文件。"""
    with open(readme_path, encoding="utf-8") as f:
        text = f.read()
    block = f"{START}\n{table}\n{END}"
    if (START in text) != (END in text):
        # 只有一个标记：旧标记残缺，直接插入会留下两个 START，下次运行
        # 两个块并存。报缺不静默修——残缺标记要人看一眼再定。
        raise ValueError("README.md 状态标记残缺（只有 START 或只有 END）")
    if START in text and END in text:
        before, rest = text.split(START, 1)
        _old, after = rest.split(END, 1)
        new_text = before + block + after
    else:
        # 首次接入：插到一级标题之后
        lines = text.split("\n")
        idx = next((i for i, ln in enumerate(lines) if ln.startswith("# ")), None)
        if idx is None:
            raise ValueError("README.md 里找不到一级标题，无法插入状态表")
        lines.insert(idx + 1, "\n" + block)
        new_text = "\n".join(lines)
    if new_text == text:
        return False
    with open(readme_path, "w", encoding="utf-8") as f:
        f.write(new_text)
    return True


def write_if_changed(path, content):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            if f.read() == content:
                return False
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return True


def main(argv=None):
    ap = argparse.ArgumentParser(description="刷新 README 状态表与 health_report.md")
    ap.add_argument("--health", default=os.path.join(ROOT, "data", "health.json"))
    ap.add_argument("--nodes", default=os.path.join(ROOT, "data", "nodes.json"))
    ap.add_argument("--nodecheck", default=os.path.join(ROOT, "data", "nodecheck.json"))
    ap.add_argument("--sources", default=os.path.join(ROOT, "sources.yaml"))
    ap.add_argument("--readme", default=os.path.join(ROOT, "README.md"))
    ap.add_argument("--report", default=os.path.join(ROOT, "health_report.md"))
    args = ap.parse_args(argv)

    try:
        health = load_json(args.health)
        nodes = load_json(args.nodes)
        nodecheck = load_json(args.nodecheck)
        n = build_numbers(health, nodes, nodecheck,
                          load_enabled_urls(args.sources),
                          load_source_names(args.sources))
        table = build_table(n)
        report = build_report(n, health)
        readme_changed = update_readme(args.readme, table)
        report_changed = write_if_changed(args.report, report)
    except (OSError, ValueError, json.JSONDecodeError) as e:
        print(f"readme_status: 读数失败：{e}", file=sys.stderr)
        return 1
    print(
        "readme_status: "
        f"更新时间={n['updated']} 源={n['sources_up']}/{n['sources_total']} "
        f"节点={n['node_total']:,} 真测={n['check_ok']}/{n['check_tested']} "
        f"Top={n['top_name']} "
        f"README={'已写' if readme_changed else '未变'} "
        f"health_report.md={'已写' if report_changed else '未变'}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
