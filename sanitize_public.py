#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P1：脱敏审计从“整轮熔断”改成“隔离坏节点 + 降级发布”。

背景（#53–#59 七连败）：audit_privacy.py 命中即退出码 1，整轮中断，
远端数据停在上一版。坏的只是上游名字里混进的 2 条凭据，整轮 1 万条
节点却 0 产出——熔断粒度错了。

新流程（daily.yml 第 19 步之后）：
    python3 audit_privacy.py --git --report data/audit_report.json || true
    python3 sanitize_public.py --from-audit data/audit_report.json
    python3 build_manifest.py --write        # 隔离改了产物，清单要重钉
    python3 check_consistency.py

本脚本做的事：
  1. 读审计报告。命中为 0 → 写 degraded=false，退出 0。
  2. 命中在 data/nodes.json → 逐条审计每个节点，只剔除命中的条目，
     其余照常发布；剔除清单只记协议/地区/地址（地址本来就公开在
     nodes.json 里），绝不把命中内容写进任何文件。
  3. 缩水保护：剔除后条数 < 上一版 × min_retain_ratio（默认 0.5，
     环境变量 MIN_RETAIN_RATIO / NODES_MIN_RETAIN_RATIO 可覆盖，
     workflow_dispatch 输入 min_retain_ratio 经环境变量传入）→
     恢复上一版 nodes.json（git HEAD），标记 degraded，继续发布旧数据。
     恢复时 picks.json 与 subscriptions.json 也一并从 HEAD 恢复——
     只恢复 nodes.json 是半套：榜单指纹可能根本不在恢复后的库里。
  3b. 隔离后重建榜单与订阅（H1）：剔除节点后，先按保留指纹过滤
     export/nodes_full.json，再重跑 picks.py 与 export_subs.py。
     只写 nodes.json 不重建，榜单/订阅里仍留着已剔除的节点、计数也
     还是剔除前的旧数，一致性检查还比不出来（它拿旧数比旧数）。
  4. 写 data/degraded.json 与 data/health.json 的 "_degraded" 键，
     再重渲染页面（collector.py --render），最后重新审计：
     仍有命中 → 退出 1（硬底线：洗不干净的绝不发布）。
  5. 台账重标：隔离改了 render 阶段的产物（nodes.json / index.html）。
     run_ledger.py 会把“标记后又被覆盖”当成篡改拦下——隔离是登记过的
     覆写，不是篡改。重审计通过后重标 render（记新哈希），台账校验与
     build_manifest 才能继续；台账不存在（本地/干净 clone）时跳过此步。

硬底线：
  - 命中在 nodes.json 之外的公开产物（且重渲染消除不了的）→ 无法隔离，
    退出 1，不发布。
  - 剔除后条数为 0 且无上一版可恢复 → 退出 1。
  - 本脚本改 data/nodes.json、index.html（经 --render）、
    data/degraded.json、data/health.json 的 "_degraded" 键；
    隔离时还会重建 data/picks.json、data/subscriptions.json 与
    export/ 订阅文件（3b），缩水恢复时从 HEAD 恢复前两者；
    不动 export/nodes_full.json 之外的源码与配置。

用法：
    python3 sanitize_public.py [--from-audit data/audit_report.json]
                               [--min-retain-ratio 0.5] [--dry-run]
    python3 sanitize_public.py --selftest
"""
import json
import os
import subprocess
import sys

import audit_privacy
import netsafe

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
NODES_JSON = os.path.join(DATA, "nodes.json")
DEGRADED_JSON = os.path.join(DATA, "degraded.json")
HEALTH_JSON = os.path.join(DATA, "health.json")
INDEX_HTML = os.path.join(BASE, "index.html")

DEFAULT_MIN_RETAIN_RATIO = 0.5


def load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _node_offenders(nodes):
    """→ (kept, removed)。逐条审计节点 dict 的 JSON 文本；命中即剔除。

    只审 name / src_names / src / addr 这些公开字段所在的整条记录——
    命中内容本身绝不输出，只记协议/地区/地址作为剔除凭证。
    """
    kept, removed = [], []
    for n in nodes:
        if not isinstance(n, dict):
            removed.append({"proto": "?", "region": "?", "addr": "?", "reason": "非对象"})
            continue
        hits = audit_privacy.audit_text(json.dumps(n, ensure_ascii=False), "data/nodes.json")
        if hits:
            removed.append({
                "proto": n.get("proto") or "?",
                "region": n.get("region") or "?",
                "addr": (n.get("addr") or "?")[:60],
                "reason": sorted({t for t, _ in hits}),
            })
        else:
            kept.append(n)
    return kept, removed


def prev_nodes(base=None):
    """上一版已提交的 nodes.json（git HEAD）。取不到返回 None。"""
    base = base or BASE
    override = os.environ.get("NODES_PREV_COUNT")
    if override is not None:
        try:
            n = max(0, int(override))
            return {"count": n, "nodes": None}
        except ValueError:
            return None
    try:
        out = subprocess.run(
            ["git", "-C", base, "show", "HEAD:data/nodes.json"],
            capture_output=True, text=True, timeout=20,
        )
        if out.returncode != 0:
            return None
        d = json.loads(out.stdout)
        return {"count": len(d.get("nodes") or []), "nodes": d.get("nodes") or []}
    except Exception:
        return None


def write_degraded(doc, base=None):
    """落盘降级状态：data/degraded.json（主记录）+ health.json 的 _degraded 键。"""
    base = base or BASE
    data_dir = os.path.join(base, "data")
    netsafe.write_atomic(os.path.join(data_dir, "degraded.json"),
                         json.dumps(doc, ensure_ascii=False, indent=1))
    health = load_json(os.path.join(data_dir, "health.json"), {}) or {}
    health["_degraded"] = doc
    netsafe.write_atomic(os.path.join(data_dir, "health.json"),
                         json.dumps(health, ensure_ascii=False, indent=1))
    return doc


def re_audit(base=None):
    """对公开产物重新审计。返回命中列表（空 = 干净）。"""
    base = base or BASE
    hits = []
    for rel in audit_privacy.public_files():
        path = os.path.join(base, rel)
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read()
        except Exception:
            continue
        for typ, frag in audit_privacy.audit_text(text, rel):
            hits.append((rel, typ, frag))
    return hits


def remark_render(base=None):
    """隔离改了 render 阶段产物后重标 render，记新哈希。

    返回 True=已重标，None=无台账可标（跳过，不算失败），False=重标失败。
    只在台账文件与 run_ledger.py 都存在时尝试；台账不存在的本地环境
    不拦路（与 check_consistency.py 的降级口径一致）。
    """
    base = base or BASE
    ledger = os.path.join(base, "data", "run_ledger.json")
    script = os.path.join(base, "run_ledger.py")
    if not (os.path.isfile(ledger) and os.path.isfile(script)):
        return None
    r = subprocess.run([sys.executable, script, "mark", "render"],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        print(f"台账重标 render 失败（退出码 {r.returncode}），拦下发布")
        print((r.stdout or "")[-500:] + (r.stderr or "")[-500:])
        return False
    print("  台账已重标 render（隔离是登记过的覆写，不是篡改）")
    return True


def _restore_prev_public(base, rels):
    """缩水恢复时从 git HEAD 恢复指定的公开产物（H1）。返回 {rel: bool}。

    export/nodes_full.json 不在仓库里（gitignore），恢复不了——
    恢复后 export/ 订阅文件仍是本轮的，只作 1 天 CI 产物，不进公开仓库。
    """
    out = {}
    for rel in rels:
        r = subprocess.run(
            ["git", "-C", base, "show", f"HEAD:{rel}"],
            capture_output=True, text=True, timeout=20)
        if r.returncode != 0:
            out[rel] = False
            continue
        netsafe.write_atomic(os.path.join(base, rel), r.stdout)
        out[rel] = True
    return out


def _rebuild_derived(base, kept):
    """隔离后重建榜单与订阅（H1）。kept 是保留下来的 nodes.json 条目。
    返回 (ok, reason)。

    先按 (addr, 公开名) 过滤 export/nodes_full.json（nodes.json 行里没有
    fp，只能用地址+公开名对上；P2 后公开名唯一，同地址不同凭据的孪生
    节点靠名字区分），再依次跑 picks.py、export_subs.py（后者读
    picks.json，顺序不能反）。
    """
    full_path = os.path.join(base, "export", "nodes_full.json")
    full = load_json(full_path)
    if not isinstance(full, list):
        return False, "export/nodes_full.json 缺失，无法重建榜单/订阅"
    keep_keys = {(n.get("addr"), n.get("name")) for n in kept}
    kept_full = [r for r in full if (r.get("addr"), r.get("name")) in keep_keys]
    netsafe.write_atomic(full_path, json.dumps(kept_full, ensure_ascii=False))
    for script in ("picks.py", "export_subs.py"):
        p = os.path.join(base, script)
        if not os.path.isfile(p):
            return False, f"{script} 不存在，无法重建"
        r = subprocess.run([sys.executable, p],
                           capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            return False, (f"{script} 重建失败（退出码 {r.returncode}）: "
                           + (r.stdout or "")[-300:] + (r.stderr or "")[-300:])
    return True, ""


def sanitize(base=None, report_path=None, min_retain_ratio=None, dry_run=False,
             render=True):
    """执行一次隔离。返回 (exit_code, degraded_doc)。"""
    base = base or BASE
    data_dir = os.path.join(base, "data")
    nodes_path = os.path.join(data_dir, "nodes.json")
    if min_retain_ratio is None:
        env = (os.environ.get("MIN_RETAIN_RATIO")
               or os.environ.get("NODES_MIN_RETAIN_RATIO") or "")
        try:
            min_retain_ratio = float(env) if env else DEFAULT_MIN_RETAIN_RATIO
        except ValueError:
            min_retain_ratio = DEFAULT_MIN_RETAIN_RATIO
    if not (0 < min_retain_ratio <= 1):
        print(f"min_retain_ratio 非法：{min_retain_ratio}，拒绝执行")
        return 2, None

    import datetime
    stamp = datetime.datetime.now(
        datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    report_path = report_path or os.path.join(data_dir, "audit_report.json")
    report = load_json(report_path)
    if report is None:
        print(f"审计报告读不到：{report_path}（审计步必须先写 --report），拒绝执行")
        return 2, None
    # M3：报告格式错时直接抛 traceback 是 Bug——先校验再用。
    if (not isinstance(report, dict) or not isinstance(report.get("hits"), list)
            or any(not isinstance(h, dict) for h in report["hits"])):
        print("审计报告格式错误（应为对象且 hits 为对象列表），拒绝执行")
        return 2, None
    hits = report.get("hits") or []
    doc = load_json(nodes_path)
    if doc is None or not isinstance(doc.get("nodes"), list):
        print("data/nodes.json 读不出来，拒绝执行")
        return 2, None
    nodes = doc["nodes"]

    def degraded_doc(degraded, removed, reason, restored=False, prev_count=None):
        return {"degraded": degraded, "removed": removed, "reason": reason,
                "restored_from_prev": restored, "prev_count": prev_count,
                "kept_count": None, "updated": stamp}

    if not hits:
        d = degraded_doc(False, 0, "clean")
        d["kept_count"] = len(nodes)
        if not dry_run:
            write_degraded(d, base)
        print(f"审计干净：{len(nodes)} 条全部保留，不降级")
        return 0, d

    hit_files = sorted({h.get("file") for h in hits if isinstance(h, dict)})
    unfixable = [f for f in hit_files if f not in ("data/nodes.json", "index.html")]
    if unfixable:
        print("命中在无法隔离的公开产物里（只能剔除 nodes.json 条目）："
              + "、".join(unfixable) + " → 拦下发布")
        return 1, None

    kept, removed = _node_offenders(nodes)
    prev = prev_nodes(base)
    prev_count = (prev or {}).get("count")
    restored = False
    if prev_count and len(kept) < min_retain_ratio * prev_count:
        if (prev or {}).get("nodes") is None:
            print(f"缩水保护：剔除后 {len(kept)} 条 < 上一版 {prev_count} 条的 "
                  f"{min_retain_ratio:.0%}，但取不到上一版完整数据，无法恢复 → 拦下发布")
            return 1, None
        kept = prev["nodes"]
        restored = True
        d = degraded_doc(True, len(removed), "shrink_protection", restored=True,
                         prev_count=prev_count)
        d["kept_count"] = len(kept)
        print(f"缩水保护：剔除后仅剩 {len(nodes) - len(removed)} 条，低于上一版 "
              f"{prev_count} 条的 {min_retain_ratio:.0%} → 恢复上一版 {len(kept)} 条，"
              f"标记降级发布")
    else:
        # M4：命中非空却一条没剔除，是“未解决”不是“未降级”。
        d = degraded_doc(bool(removed) or bool(hits), len(removed),
                         "quarantined" if removed else "unresolved",
                         prev_count=prev_count)
        d["kept_count"] = len(kept)
        if not removed:
            print("审计命中但逐条检查未定位到坏节点（可能在页面模板或统计字段里）"
                  "→ 重审计复核，洗不干净就拦下")
        print(f"隔离：命中 {len(hits)} 处，剔除 {len(removed)} 条，保留 {len(kept)} 条"
              + (f"（上一版 {prev_count} 条）" if prev_count else ""))

    if not kept:
        print("隔离后剩余 0 条且无上一版可恢复 → 拦下发布")
        return 1, d

    if dry_run:
        print("  （dry-run，不写文件）")
        return 0, d

    doc["nodes"] = kept
    netsafe.write_atomic(nodes_path, json.dumps(doc, ensure_ascii=False, indent=1))
    write_degraded(d, base)
    if render:
        # H1：隔离/恢复后榜单与订阅必须与最终节点集同版，否则页面与订阅
        # 条数和 nodes.json 脱节。render=False 是测试/本地模式，跳过。
        if restored:
            res = _restore_prev_public(base, ["data/picks.json",
                                              "data/subscriptions.json"])
            failed = [rel for rel, ok in res.items() if not ok]
            if failed:
                print("缩水恢复：上一版榜单/订阅取不到："
                      + "、".join(failed) + " → 半套恢复，拦下发布")
                return 1, d
            print("  缩水恢复：picks.json 与 subscriptions.json 已从上一版恢复")
        elif removed:
            ok, why = _rebuild_derived(base, kept)
            if not ok:
                print(f"榜单/订阅重建失败：{why} → 拦下发布")
                return 1, d
            print("  榜单与订阅已按剔除后节点重建")
    if render:
        r = subprocess.run([sys.executable, os.path.join(base, "collector.py"),
                            "--render"], capture_output=True, text=True, timeout=300)
        print(r.stdout[-1500:] if r.stdout else "")
        if r.returncode != 0:
            print(f"重渲染失败（退出码 {r.returncode}），拦下发布")
            print((r.stderr or "")[-1000:])
            return 1, d
    rest = re_audit(base)
    if rest:
        for rel, typ, _ in rest[:20]:
            print(f"  ✘ 重审计仍命中 {rel}: {typ}")
        print(f"重审计仍命中 {len(rest)} 处，洗不干净 → 拦下发布")
        return 1, d
    print("重审计干净 → 降级发布（其余节点照常发布）")
    if render:
        # 台账重标（见 remark_render 说明）。重标失败 = 台账完整性存疑，拦下。
        if remark_render(base) is False:
            return 1, d
    return 0, d


def selftest():
    ok = True

    def chk(c, m):
        nonlocal ok
        print(("  ✔ " if c else "  ✘ ") + m)
        ok = ok and bool(cond(c))

    def cond(c):
        return bool(c)

    import tempfile
    bad_name = "xxx obfs-password=RealPass123 #干净片段"
    bad_uuid = "node uuid=11111111-2222-3333-4444-555555555555"
    good = {"name": "日本节点 01", "proto": "VLESS", "region": "日本",
            "addr": "1.2.3.4:443", "src": "s", "src_ids": [], "src_names": []}

    def fixture(tmp, nodes, hits):
        os.makedirs(os.path.join(tmp, "data"), exist_ok=True)
        with open(os.path.join(tmp, "data", "nodes.json"), "w", encoding="utf-8") as f:
            json.dump({"nodes": nodes, "stats": {"dedup": len(nodes)}},
                      f, ensure_ascii=False)
        with open(os.path.join(tmp, "data", "audit_report.json"), "w", encoding="utf-8") as f:
            json.dump({"hits": hits, "total": len(hits)}, f, ensure_ascii=False)
        with open(os.path.join(tmp, "data", "health.json"), "w", encoding="utf-8") as f:
            json.dump({}, f)
        with open(os.path.join(tmp, "index.html"), "w", encoding="utf-8") as f:
            f.write("<html></html>")

    # 1. 干净报告 → 全保留，不降级
    with tempfile.TemporaryDirectory() as td:
        fixture(td, [dict(good), dict(good, addr="5.6.7.8:443")], [])
        rc, d = sanitize(base=td, render=False)
        chk(rc == 0 and d["degraded"] is False and d["kept_count"] == 2,
            "干净报告：2 条全保留，不降级")
        chk(load_json(os.path.join(td, "data", "degraded.json"))["degraded"] is False,
            "干净报告：degraded.json 落盘")

    # 2. 2 条坏名字 / 10 条 → 只剔 2 条，其余 8 条发布
    with tempfile.TemporaryDirectory() as td:
        nodes = [dict(good, addr=f"10.0.0.{i}:443") for i in range(8)]
        nodes.append(dict(good, name=bad_name, addr="9.9.9.9:443"))
        nodes.append(dict(good, name=bad_uuid, addr="8.8.8.8:443"))
        fixture(td, nodes, [{"file": "data/nodes.json", "type": "凭据字段"}])
        rc, d = sanitize(base=td, render=False)
        kept = load_json(os.path.join(td, "data", "nodes.json"))["nodes"]
        chk(rc == 0 and len(kept) == 8 and d["removed"] == 2 and d["degraded"] is True,
            f"坏名字隔离：10 条剔 2 保 8（rc={rc}，removed={d['removed']}）")
        chk(all("obfs-password" not in json.dumps(k, ensure_ascii=False) for k in kept),
            "剔除后文件里无坏名字残留")
        chk(all("11111111-2222" not in json.dumps(k, ensure_ascii=False) for k in kept),
            "剔除后文件里无坏 UUID 残留")

    # 3. 缩水保护：上一版 100 条，剔后剩 40 条（<50%）→ 恢复上一版
    with tempfile.TemporaryDirectory() as td:
        nodes = [dict(good, addr=f"10.0.0.{i}:443") for i in range(40)]
        nodes += [dict(good, name=bad_name, addr=f"9.9.9.{i}:443") for i in range(60)]
        fixture(td, nodes, [{"file": "data/nodes.json", "type": "凭据字段"}])
        os.environ["NODES_PREV_COUNT"] = "100"
        try:
            # 用 monkeypatch 伪造上一版完整数据（100 条干净节点）
            prev_nodes_data = [dict(good, addr=f"7.7.7.{i}:443") for i in range(100)]
            real_prev = globals()["prev_nodes"]
            globals()["prev_nodes"] = lambda base=None: {"count": 100, "nodes": prev_nodes_data}
            rc, d = sanitize(base=td, render=False)
            globals()["prev_nodes"] = real_prev
        finally:
            os.environ.pop("NODES_PREV_COUNT", None)
        kept = load_json(os.path.join(td, "data", "nodes.json"))["nodes"]
        chk(rc == 0 and len(kept) == 100 and d["reason"] == "shrink_protection"
            and d["restored_from_prev"] is True,
            f"缩水保护：40/100 低于 50% → 恢复上一版 100 条（kept={len(kept)}）")

    # 4. 命中在无法隔离的文件 → 拦下（退出 1）
    with tempfile.TemporaryDirectory() as td:
        fixture(td, [dict(good)], [{"file": "data/quarantine.json", "type": "凭据字段"}])
        rc, d = sanitize(base=td, render=False)
        chk(rc == 1, f"不可隔离的命中：退出码 1（rc={rc}）")

    # 5. 无审计报告 → 拒绝执行（退出 2，不静默放行）
    with tempfile.TemporaryDirectory() as td:
        os.makedirs(os.path.join(td, "data"), exist_ok=True)
        with open(os.path.join(td, "data", "nodes.json"), "w", encoding="utf-8") as f:
            json.dump({"nodes": [dict(good)]}, f)
        rc, d = sanitize(base=td, render=False)
        chk(rc == 2, f"缺审计报告：拒绝执行退出码 2（rc={rc}）")

    # 6. 边界：剔后 0 条且无上一版 → 拦下
    with tempfile.TemporaryDirectory() as td:
        fixture(td, [dict(good, name=bad_name)], [{"file": "data/nodes.json", "type": "凭据字段"}])
        real_prev = globals()["prev_nodes"]
        globals()["prev_nodes"] = lambda base=None: None
        rc, d = sanitize(base=td, render=False)
        globals()["prev_nodes"] = real_prev
        chk(rc == 1, f"剔后 0 条且无上一版：退出码 1（rc={rc}）")

    # 7. 台账重标：改了 render 产物后重标，台账校验重新通过；无台账时跳过
    import shutil
    with tempfile.TemporaryDirectory() as td:
        os.makedirs(os.path.join(td, "data"), exist_ok=True)
        shutil.copy(os.path.join(BASE, "run_ledger.py"),
                    os.path.join(td, "run_ledger.py"))
        for rel in ["data/nodes.json", "data/status.json", "data/nodecheck.json",
                    "data/node_scores.json", "data/source_governance.json",
                    "data/picks.json", "data/subscriptions.json"]:
            with open(os.path.join(td, rel), "w", encoding="utf-8") as f:
                json.dump({}, f)
        with open(os.path.join(td, "index.html"), "w", encoding="utf-8") as f:
            f.write("<html></html>")
        rl = os.path.join(td, "run_ledger.py")
        subprocess.run([sys.executable, rl, "start", "--run-id", "selftest-ledger"],
                       capture_output=True, check=True)
        for s in ["collect", "detect", "score", "governance", "picks", "subs", "render"]:
            subprocess.run([sys.executable, rl, "mark", s],
                           capture_output=True, check=True)
        # 篡改 nodes.json（模拟隔离改写），此时 check 应失败
        with open(os.path.join(td, "data", "nodes.json"), "w", encoding="utf-8") as f:
            json.dump({"nodes": [dict(good)]}, f)
        bad = subprocess.run([sys.executable, rl, "check"],
                             capture_output=True, text=True)
        chk(bad.returncode != 0, "改写 render 产物后、重标前，台账校验失败")
        chk(remark_render(td) is True, "remark_render 重标成功")
        good2 = subprocess.run([sys.executable, rl, "check"],
                               capture_output=True, text=True)
        chk(good2.returncode == 0, "重标后台账校验重新通过")
    # 8. 无台账时重标跳过（返回 None），不拦路
    with tempfile.TemporaryDirectory() as td:
        chk(remark_render(td) is None, "无台账时 remark_render 返回 None 跳过")

    # 9. H1：_rebuild_derived 过滤 nodes_full 后重跑 picks/export_subs，
    #    坏节点掉出榜单与订阅，计数与最终节点集一致
    with tempfile.TemporaryDirectory() as td:
        for mod in ("picks.py", "export_subs.py", "history.py", "netsafe.py",
                    "nodes_parse.py", "nodecheck.py"):
            shutil.copy(os.path.join(BASE, mod), os.path.join(td, mod))
        os.makedirs(os.path.join(td, "data"), exist_ok=True)
        os.makedirs(os.path.join(td, "export"), exist_ok=True)
        fp_good1 = "a" * 32
        fp_good2 = "b" * 32
        fp_bad = "c" * 32

        def full_row(fp, addr, name):
            from urllib.parse import quote
            host, port = addr.rsplit(":", 1)
            return {"src": "s", "src_ids": [], "src_names": [], "fp": fp,
                    "uri": f"trojan://pw@{addr}#{quote(name, safe='')}", "type": "trojan",
                    "server": host, "port": int(port), "cred": "pw",
                    "name": name, "orig_name": name, "addr": addr}

        full = [full_row(fp_good1, "1.2.3.4:443", "美国-Trojan-0001"),
                full_row(fp_good2, "5.6.7.8:443", "美国-Trojan-0002"),
                full_row(fp_bad, "9.9.9.9:443", "美国-Trojan-0003")]
        with open(os.path.join(td, "export", "nodes_full.json"), "w", encoding="utf-8") as f:
            json.dump(full, f, ensure_ascii=False)
        for rel, doc in (("data/nodecheck.json", {"nodes": {}}),
                         ("data/node_scores.json", {"nodes": {}}),
                         ("data/node_history.json", {}),
                         ("data/picks.json", {"lists": {}})):
            with open(os.path.join(td, rel), "w", encoding="utf-8") as f:
                json.dump(doc, f, ensure_ascii=False)
        kept = [{"name": "美国-Trojan-0001", "addr": "1.2.3.4:443"},
                {"name": "美国-Trojan-0002", "addr": "5.6.7.8:443"}]
        # export_subs 只在 CI（GITHUB_ACTIONS）或 NODES_FORCE_WRITE=1 时
        # 才写 data/subscriptions.json，本地测试用后者。
        os.environ["NODES_FORCE_WRITE"] = "1"
        try:
            ok_r, why = _rebuild_derived(td, kept)
        finally:
            os.environ.pop("NODES_FORCE_WRITE", None)
        chk(ok_r, f"_rebuild_derived 成功（{why}）")
        full_after = load_json(os.path.join(td, "export", "nodes_full.json"))
        chk(isinstance(full_after, list) and len(full_after) == 2
            and all(r["fp"] != fp_bad for r in full_after),
            "nodes_full 已过滤坏节点（3→2）")
        picks_txt = open(os.path.join(td, "data", "picks.json"),
                         encoding="utf-8").read()
        chk(fp_bad not in picks_txt, "重建后 picks.json 无坏节点指纹")
        subs = load_json(os.path.join(td, "data", "subscriptions.json"))
        all_g = [g for g in (subs or {}).get("groups", []) if g.get("key") == "all"]
        chk(bool(all_g) and all_g[0].get("count") == 2,
            "重建后订阅 all 组计数为 2（不是剔除前的 3）")
        all_yaml = os.path.join(td, "export", "subs", "all.yaml")
        chk(os.path.isfile(all_yaml)
            and "9.9.9.9" not in open(all_yaml, encoding="utf-8").read(),
            "重建后订阅文件无坏节点地址")

    # 10. H1：_restore_prev_public 从 git HEAD 恢复榜单与订阅
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["git", "init", "-q", td], check=True)
        subprocess.run(["git", "-C", td, "config", "user.email", "t@t.t"], check=True)
        subprocess.run(["git", "-C", td, "config", "user.name", "t"], check=True)
        os.makedirs(os.path.join(td, "data"), exist_ok=True)
        for rel, doc in (("data/picks.json", {"lists": {"stable": []}}),
                         ("data/subscriptions.json", {"groups": []})):
            with open(os.path.join(td, rel), "w", encoding="utf-8") as f:
                json.dump(doc, f)
        subprocess.run(["git", "-C", td, "add", "."], check=True)
        subprocess.run(["git", "-C", td, "commit", "-qm", "prev"], check=True)
        with open(os.path.join(td, "data", "picks.json"), "w", encoding="utf-8") as f:
            json.dump({"lists": {"stable": [{"fp": "x"}]}}, f)
        res = _restore_prev_public(td, ["data/picks.json",
                                        "data/subscriptions.json"])
        chk(res == {"data/picks.json": True, "data/subscriptions.json": True},
            "上一版榜单/订阅从 HEAD 恢复")
        chk(load_json(os.path.join(td, "data", "picks.json")) == {"lists": {"stable": []}},
            "恢复后 picks.json 是上一版内容")
        chk(_restore_prev_public(td, ["data/nope.json"]) == {"data/nope.json": False},
            "HEAD 里没有的文件恢复失败返回 False")

    # 11. M3：审计报告是列表而非对象 → 拒绝执行退出码 2，不抛 traceback
    with tempfile.TemporaryDirectory() as td:
        fixture(td, [dict(good)], [])
        with open(os.path.join(td, "data", "audit_report.json"), "w", encoding="utf-8") as f:
            json.dump([{"file": "data/nodes.json"}], f)
        rc, d = sanitize(base=td, render=False)
        chk(rc == 2, f"报告格式错误（列表）：拒绝执行退出码 2（rc={rc}）")

    # 12. M4：命中非空却一条没剔除 → degraded=True（不是“未降级”）
    with tempfile.TemporaryDirectory() as td:
        fixture(td, [dict(good)], [{"file": "index.html", "type": "凭据字段"}])
        rc, d = sanitize(base=td, render=False)
        chk(rc == 0 and d["degraded"] is True and d["reason"] == "unresolved"
            and d["removed"] == 0,
            f"未定位坏节点：degraded=True + unresolved（rc={rc}）")

    print("\n" + ("全部通过" if ok else "有失败项"))
    return 0 if ok else 1


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    args = sys.argv[1:]
    ratio = None
    dry = "--dry-run" in args
    if "--min-retain-ratio" in args:
        try:
            ratio = float(args[args.index("--min-retain-ratio") + 1])
        except (ValueError, IndexError):
            print("min_retain_ratio 参数非法")
            sys.exit(2)
    report = None
    if "--from-audit" in args:
        try:
            report = args[args.index("--from-audit") + 1]
        except IndexError:
            print("--from-audit 缺少路径")
            sys.exit(2)
    rc, _ = sanitize(report_path=report, min_retain_ratio=ratio, dry_run=dry)
    sys.exit(rc)
