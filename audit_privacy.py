#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P22：公开产物脱敏审计——检查入库/发布文件里有没有泄漏凭据。

要防的事故：某个脚本改了输出字段，把带 uuid/password 的完整 URI 或明文
token 写进了会进公开仓库的 data/*.json 或 index.html。人工很难逐文件看，
所以做成门禁：发布前扫一遍，命中就拦下。

审计范围（发布给用户的数据产物，即"公开数据"）：
  - data/*.json   入库数据
  - index.html    发布页面（含内嵌 DATA）

为什么不扫源码/文档：
  - netsafe.py / nodes_parse.py / governance.py 的 selftest 里故意写了假
    URI、假 token、假凭据来验证脱敏与解析逻辑，它们是测试样本不是真泄
    漏；P13 等文档里的 u:p@ 是讲 SSRF 时的语法示例。把这些纳入扫描会
    产生大量误报，反而让真泄漏淹没在噪声里。真凭据若被写进源码，Code
    inspect / 人工 review 才是合适手段，不属于"公开数据"审计范畴。
  - export/ 不扫：它含完整凭据但已 gitignore，只作为 CI artifact 保留
    1 天，不进公开仓库。

P27 增强：
  - Base64 解码：长 base64 片段解码后再扫，防止凭据被编码后塞进产物
  - URL query：扫 ?token= / ?sub= 等参数值
  - git 历史：--git 显式开启，扫全历史真令牌（离线，需 .git）
  - Actions 日志：--log <路径> 显式指定；日志不在仓库里，不默认扫也不冒充已扫

用法：
    python3 audit_privacy.py            # 扫公开产物，命中退出码 1
    python3 audit_privacy.py --git      # 加扫 git 全历史
    python3 audit_privacy.py --log X    # 加扫指定日志（CI 落盘后传入）
    python3 audit_privacy.py --selftest # 自测
    python3 audit_privacy.py --report data/audit_report.json  # 命中清单落盘（只含
        # 文件与类型，已隐藏内容），供下一步隔离脚本剔除坏节点；退出码不变
"""
import json
import math
import os
import re
import stat
import sys
from collections import Counter

BASE = os.path.dirname(os.path.abspath(__file__))

# 完整节点 URI：scheme 后跟 base64/hex 片段，长度足够才判，避免误伤文档示例。
# 下限 8：短 base64（ss://YWJjZA== 这种）同样是凭据，之前只遮 ≥20 的。
URI_RE = re.compile(r"\b(vmess|vless|ssr|ss|trojan|hysteria2?|tuic|anytls)://[A-Za-z0-9+/=_\-.]{8,}")
# 带 userinfo 的节点 URI（ss://method:pass@host、trojan://user:pass@host）：
# 明文短凭据在 @ 前就断开了，URI_RE 的长度门槛拦不住，单独立一条。
URI_USERINFO_RE = re.compile(
    r"\b(vmess|vless|ssr|ss|trojan|hysteria2?|tuic|anytls)://[^\s\"'<>]+@")
# 裸 UUID（无键名时 CRED_KEY_RE 拦不住）。但 UUID 形的主机名是公开路由信息
# （如 56e4e417-….oneplus.pub），前后紧贴域名成份的不算；RFC 示例 UUID 也不算。
UUID_RE = re.compile(
    r"(?<![A-Za-z0-9.])[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}(?![A-Za-z0-9.])")
EXAMPLE_UUIDS = {"123e4567-e89b-12d3-a456-426614174000"}
# 凭据字段名（作为 JSON key 或赋值出现）
CRED_KEY_RE = re.compile(
    r'["\']?(?:cred|password|passwd|uuid|private[_-]?key|auth|api[_-]?key|access[_-]?key|client[_-]?secret)'
    r'["\']?\s*[:=]\s*["\']?(?P<value>[^"\'\n,;}\]]{6,})',
    re.I,
)
PLACEHOLDER_VALUE_RE = re.compile(
    r'^(?:none|null|empty|unset|not[\s_-]+(?:set|configured|provided|available)|'
    r'replace[\s_-]+me|your[\s_-]+(?:api[\s_-]?key|access[\s_-]?key|client[\s_-]?secret)|'
    r'example|sample|dummy|placeholder|redacted|change[\s_-]?me|<[^>]+>)$',
    re.I,
)
# 真 token：36+ 位。测试假值用固定前缀豁免
TOKEN_RE = re.compile(r"\b(ghp_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}|sk-[A-Za-z0-9]{30,})")
TEST_TOKEN_PREFIX = ("ghp_1234", "ghp_abcdef", "ghp_B1qkHAL8TEST")
# 明确 Bearer 上下文中的较短高熵令牌，以及匿名 URL-safe 高熵令牌
BEARER_RE = re.compile(r"\bBearer\s+([A-Za-z0-9._~+/\-]{20,}={0,2})", re.I)
# 高熵字符集含 +：标准 base64 长串会被切成 <32 的片段而漏报。
# 注意不能含 /：/ 会把 URL 路径段拼成长串（raw.githubusercontent.com/…
# 这种公开源地址会被误报成令牌，实测已确认）。
HIGH_ENTROPY_RE = re.compile(r"(?<![A-Za-z0-9_+\-])[A-Za-z0-9_+\-]{32,}={0,2}(?![A-Za-z0-9_+\-])")
# URL 内嵌凭据
URL_CRED_RE = re.compile(r"https?://[^/\s:@]+:[^/\s@]+@")
# URL query 里放 token / 凭据的参数（P27：订阅地址常把 token 塞在 query）
QUERY_SECRET_RE = re.compile(
    r"[?&](token|access_token|api[_-]?key|access[_-]?key|client[_-]?secret|key|secret|passwd|password|auth|sub)=([^&#\s]{8,})",
    re.I,
)
# 长 base64 片段：解码后可能藏着节点 URI（P27）
B64_BLOB_RE = re.compile(r"(?<![A-Za-z0-9_+/\-])[A-Za-z0-9_+/\-]{40,}={0,2}(?![A-Za-z0-9_+/\-])")
REDACTED = "[已隐藏]"


def _entropy(value):
    """返回字符串的 Shannon 熵，用于过滤低复杂度普通标识符。"""
    value = value.rstrip("=")
    if not value:
        return 0.0
    counts = Counter(value)
    length = len(value)
    return -sum((count / length) * math.log2(count / length) for count in counts.values())


def _is_placeholder(value):
    return bool(PLACEHOLDER_VALUE_RE.fullmatch(value.strip()))


def _is_obvious_sequence(value):
    normalized = re.sub(r"[^a-z0-9]", "", value.lower())
    examples = (
        "abcdefghijklmnopqrstuvwxyz" * 3,
        "0123456789" * 8,
        "abcdefghijklmnopqrstuvwxyz0123456789",
        "abcdefghijklmnopqrstuvwxyzabcdefghijklmnopqrstuvwxyz0123456789",
    )
    return any(normalized in example for example in examples)


def _is_high_entropy(value, minimum_length=32, minimum_entropy=4.6):
    value = value.rstrip("=")
    return (
        len(value) >= minimum_length
        and not _is_obvious_sequence(value)
        and _entropy(value) >= minimum_entropy
    )


def public_files():
    """只返回发布给用户的数据产物。"""
    out = []
    for f in sorted(os.listdir(os.path.join(BASE, "data"))):
        if f.endswith(".json"):
            out.append(os.path.join("data", f))
    out.append("index.html")
    # M6：提交清单里的 README/health_report 与治理文档也在审计之后才
    # 生成，之前不在审计范围内——凭据经 short_source 之类路径进来后
    # 会直接提交。存在才纳入（本地/旧仓库可能没有这些文件）。
    for rel in ("README.md", "health_report.md",
                "docs/P4-source-quality.md", "docs/P19-governance.md",
                "docs/P20-subscriptions.md"):
        if os.path.isfile(os.path.join(BASE, rel)):
            out.append(rel)
    return out


def _in_url(text, pos):
    """pos 是否落在同一行的 URL 里：往回找最近空白，片段里含 :// 即算。"""
    parts = text[max(0, pos - 300):pos].rsplit(None, 1)
    seg = parts[-1] if parts else ""
    return "://" in seg


def _in_hostname(text, start, end):
    """该片段是否是主机名的一部分：前面紧贴 .（中间标签），或后面紧跟 .域名
    （首标签，如 <uuid>.oneplus.pub、<随机串>.soft421.ir）。主机名是公开路由
    信息，不是凭据。"""
    if start > 0 and text[start - 1] == ".":
        return True
    return (end < len(text) and text[end] == "."
            and end + 1 < len(text) and text[end + 1].isalnum())


def _is_hex(blob):
    """纯十六进制长串是哈希（sha256 之类），不是 base64 令牌。"""
    return re.fullmatch(r"[0-9a-fA-F]+", blob) is not None


def _decode_b64(s):
    """尝试标准或 URL-safe base64 解码；只看可打印文本，失败返回空。"""
    import base64
    try:
        pad = s + "=" * (-len(s) % 4)
        raw = base64.b64decode(pad, altchars=b"-_", validate=True)
        text = raw.decode("utf-8")
        # 只接受可打印占比高的结果，避免二进制噪声
        if sum(1 for c in text if c.isprintable()) / max(1, len(text)) < 0.9:
            return ""
        return text
    except Exception:
        return ""


def audit_text(text, rel):
    """返回命中项列表 [(类型, 已隐藏)]，绝不把秘密片段带出扫描器。"""
    # 内嵌图片（客户端官方图标）是公开图片数据,base64 段会被高熵规则
    # 误报成令牌（2026-12-24 图标内嵌后 367 处命中拦下发布）。
    # 只剥 data:image 的载荷,其余文本照常全扫,不放宽任何规则。
    text = re.sub(r"data:image/[A-Za-z0-9.+-]+;base64,[A-Za-z0-9+/=]+",
                  "data:image", text)
    hits = []
    for m in URI_RE.finditer(text):
        hits.append(("节点URI", REDACTED))
    for m in URI_USERINFO_RE.finditer(text):
        hits.append(("节点URI", REDACTED))
    for m in UUID_RE.finditer(text):
        if m.group(0).lower() not in EXAMPLE_UUIDS:
            hits.append(("裸UUID", REDACTED))
    for m in CRED_KEY_RE.finditer(text):
        if not _is_placeholder(m.group("value")):
            hits.append(("凭据字段", REDACTED))
    for m in TOKEN_RE.finditer(text):
        v = m.group(0)
        if not v.startswith(TEST_TOKEN_PREFIX):
            hits.append(("令牌", REDACTED))
    for m in BEARER_RE.finditer(text):
        if _is_high_entropy(m.group(1), minimum_length=20, minimum_entropy=4.0):
            hits.append(("高熵Bearer令牌", REDACTED))
    for m in HIGH_ENTROPY_RE.finditer(text):
        if _in_hostname(text, m.start(), m.end()):
            continue
        if _is_high_entropy(m.group(0)):
            hits.append(("高熵URL-safe令牌", REDACTED))
    for m in URL_CRED_RE.finditer(text):
        hits.append(("URL内嵌凭据", REDACTED))
    # P27：URL query 里的 token 类参数值
    for m in QUERY_SECRET_RE.finditer(text):
        val = m.group(2)
        if not val.startswith(TEST_TOKEN_PREFIX) and not _is_placeholder(val):
            hits.append(("URL参数凭据", REDACTED))
    # 长标准或 URL-safe base64 片段解码后再扫一次。
    for m in B64_BLOB_RE.finditer(text):
        decoded = _decode_b64(m.group(0))
        if not decoded:
            # 解不出可打印文本的长 base64：随机令牌的典型形态（H2 残余漏报）。
            # 但 URL 路径段也会拼成长串（raw.githubusercontent.com/…），
            # 同行前面带 :// 的算 URL 一部分，跳过（灰区：URL 路径里的真令牌
            # 不在此拦截，见报告）；纯十六进制是哈希，不是令牌；主机名标签
            # 是公开路由信息；全同字符的测试假值熵太低，也不算。
            blob = m.group(0)
            if (not _in_url(text, m.start())
                    and not _in_hostname(text, m.start(), m.end())
                    and not _is_hex(blob) and _is_high_entropy(blob)):
                hits.append(("Base64长串", REDACTED))
            continue
        if URI_RE.search(decoded):
            hits.append(("Base64内节点URI", REDACTED))
        if any(not _is_placeholder(cm.group("value")) for cm in CRED_KEY_RE.finditer(decoded)):
            hits.append(("Base64内凭据", REDACTED))
        for tm in TOKEN_RE.finditer(decoded):
            if not tm.group(0).startswith(TEST_TOKEN_PREFIX):
                hits.append(("Base64内令牌", REDACTED))
        if any(_is_high_entropy(hm.group(0)) for hm in HIGH_ENTROPY_RE.finditer(decoded)):
            hits.append(("Base64内高熵令牌", REDACTED))
    return hits


def audit_git_history():
    """P27：审计 git 全历史里的真令牌。返回 (命中列表, 状态)。

    状态：ok（已检查）、no_git（无 .git，本地模式）、failed（有 .git 但
    git 命令失败/超时——M8：此时不能当成干净，必须拦下发布）。
    """
    import subprocess
    if not os.path.isdir(os.path.join(BASE, ".git")):
        return [], "no_git"
    try:
        r = subprocess.run(
            ["git", "-C", BASE, "log", "--all", "-p"],
            capture_output=True, text=True, timeout=120,
        )
    except Exception:
        return [], "failed"
    if r.returncode != 0:
        return [], "failed"
    hits = []
    for m in TOKEN_RE.finditer(r.stdout):
        if not m.group(0).startswith(TEST_TOKEN_PREFIX):
            hits.append(("git历史令牌", REDACTED))
    return hits, "ok"


def _drop_stale_report(report_path):
    """审计拒绝通过（退出 2）时删掉旧报告：否则下游 sanitize 会读到
    上轮提交的旧报告、把它当成“本轮干净”继续发布（M8 连带漏洞）。
    报告是每轮现写的产物，删旧的不丢任何信息。"""
    if report_path and os.path.isfile(report_path):
        try:
            os.remove(report_path)
            print(f"  已删除过期审计报告 {report_path}（本轮未证明干净）")
        except OSError:
            pass


def write_report(path, hits):
    """把命中清单落盘成 JSON，供隔离脚本按文件/类型剔除。

    只写文件路径与命中类型，不写任何秘密片段（audit_text 本来就只返回
    "[已隐藏]"）。报告本身即使进公开仓库也同样安全。
    """
    import datetime
    doc = {
        "updated": datetime.datetime.now(
            datetime.timezone(datetime.timedelta(hours=8))
        ).strftime("%Y-%m-%d %H:%M"),
        "hits": [{"file": rel, "type": typ} for rel, typ, _ in hits],
        "total": len(hits),
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=1)
    return doc


def selftest():
    ok = True
    def chk(cond, msg):
        nonlocal ok
        print(("  ✔ " if cond else "  ✘ ") + msg)
        ok = ok and bool(cond)

    # 应命中
    chk(len(audit_text('"cred": "secret-value-123"', "t.json")) >= 1, "命中明文 cred")
    chk(len(audit_text('vmess://eyJ2IjoxMjM0NTY3ODkwYWJjZGVmZ2hpamts', "t.json")) >= 1, "命中节点 URI")
    chk(len(audit_text("token=ghp_" + "A" * 36, "t.py")) >= 1, "命中真 token")
    chk(len(audit_text("http://user:pw123456@host/x", "t.json")) >= 1, "命中 URL 内嵌凭据")
    # H2：三类曾漏报的凭据形态
    chk(len(audit_text("ss://aes-256-gcm:MyPass1234@1.2.3.4:8388", "t.json")) >= 1,
        "命中短明文 ss URI（@ 前凭据 <20 字符）")
    chk(len(audit_text("vmess://YWJjZA==", "t.json")) >= 1,
        "命中短 vmess 裸 base64")
    chk(len(audit_text("11111111-2222-3333-4444-555555555555", "t.json")) >= 1,
        "命中裸 UUID")
    import random
    random.seed(7)
    b64_plus = "".join(random.choice(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/")
        for _ in range(64))
    chk(len(audit_text(b64_plus, "t.json")) >= 1,
        "命中含 +/ 的标准 base64 长串")
    # 应豁免：UUID 形主机名是公开路由信息，不是凭据
    chk(len(audit_text('"addr": "56e4e417-d752-7f4e-9441-f8ff3fa01faf.oneplus.pub:80"',
                       "t.json")) == 0, "豁免 UUID 形主机名")
    chk(len(audit_text("123e4567-e89b-12d3-a456-426614174000", "t.json")) == 0,
        "豁免 RFC 示例 UUID")
    # P27 新增规则
    chk(len(audit_text("https://x.com/sub?token=abcdefgh12345678", "t.json")) >= 1, "命中 URL query 里的 token")
    import base64
    encoded = base64.b64encode(b"vmess://eyJ2IjoxMjM0NTY3ODkwYWJjZGVmZ2hpamts").decode()
    chk(len(audit_text(encoded, "t.json")) >= 1, "命中 Base64 解码后的节点 URI")
    # 应豁免
    chk(len(audit_text("token=ghp_123456789012345678901234567890123456", "governance.py")) == 0, "豁免测试假 token")
    chk(len(audit_text('"reason": "凭据不是合法 UUID（vmess/vless 无法握手）"', "q.json")) == 0, "豁免中文原因说明里的词")
    chk(len(audit_text('"name": "示例 ss 节点"', "t.json")) == 0, "豁免无 scheme 的说明文字")
    # --report：只写文件与类型，不带秘密内容
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        rp = os.path.join(td, "audit_report.json")
        doc = write_report(rp, [("data/nodes.json", "凭据字段", REDACTED)])
        back = json.load(open(rp, encoding="utf-8"))
        chk(back["total"] == 1 and back["hits"] == [{"file": "data/nodes.json", "type": "凭据字段"}],
            "--report 落盘只含文件与类型")
        chk("secret-value-123" not in open(rp, encoding="utf-8").read(),
            "--report 不含秘密片段")
    # M8：--git 三态。无 .git → no_git（本地跳过）；有 .git 但 git 命令
    # 失败 → failed（必须拦，不当成干净）；正常仓库 → ok。
    import subprocess as _sp
    _base = globals()["BASE"]
    try:
        with tempfile.TemporaryDirectory() as td:
            globals()["BASE"] = td
            chk(audit_git_history() == ([], "no_git"), "--git 无 .git 时状态 no_git")
            os.makedirs(os.path.join(td, ".git"))
            chk(audit_git_history()[1] == "failed", "--git 有 .git 但 git 失败时状态 failed")
        with tempfile.TemporaryDirectory() as td:
            _sp.run(["git", "init", "-q", td], check=True)
            _sp.run(["git", "-C", td, "config", "user.email", "t@t.t"], check=True)
            _sp.run(["git", "-C", td, "config", "user.name", "t"], check=True)
            with open(os.path.join(td, "f.txt"), "w") as f:
                f.write("hello\n")
            _sp.run(["git", "-C", td, "add", "."], check=True)
            _sp.run(["git", "-C", td, "commit", "-qm", "c"], check=True)
            globals()["BASE"] = td
            chk(audit_git_history() == ([], "ok"), "--git 正常仓库状态 ok 且干净")
    finally:
        globals()["BASE"] = _base
    print("  selftest:", "通过" if ok else "失败")
    return ok


def main():
    args = sys.argv[1:]
    log_paths = []
    report_path = None
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--report":
            if i + 1 >= len(args) or args[i + 1].startswith("--"):
                print("审计报告失败：--report 缺少路径，拒绝通过")
                return 2
            report_path = args[i + 1]
            i += 2
            continue
        if arg.startswith("--report="):
            report_path = arg.partition("=")[2]
            if not report_path:
                print("审计报告失败：--report 缺少路径，拒绝通过")
                return 2
        if arg == "--log":
            if i + 1 >= len(args) or args[i + 1].startswith("--"):
                print("日志扫描失败：--log 缺少路径，拒绝通过")
                return 2
            log_paths.append(args[i + 1])
            i += 2
            continue
        if arg.startswith("--log="):
            path = arg.partition("=")[2]
            if not path:
                print("日志扫描失败：--log 缺少路径，拒绝通过")
                return 2
            log_paths.append(path)
        i += 1
    if "--selftest" in args:
        return 0 if selftest() else 1
    all_hits = []
    log_scan_failed = False
    public_scan_failed = 0
    scanned = 0
    try:
        files = public_files()
    except Exception:
        print("公开产物清单检查失败，拒绝通过")
        return 2
    for rel in files:
        path = os.path.join(BASE, rel)
        try:
            if not stat.S_ISREG(os.stat(path).st_mode):
                raise OSError
            with open(path, encoding="utf-8") as f:
                text = f.read()
        except Exception:
            public_scan_failed += 1
            continue
        scanned += 1
        for typ, frag in audit_text(text, rel):
            all_hits.append((rel, typ, frag))
    print(f"脱敏审计：扫描 {scanned} 个公开产物（含 Base64 解码 / URL 参数）")
    git_failed = False
    if "--git" in args:
        ghits, gstatus = audit_git_history()
        if gstatus == "ok":
            print("  git 全历史令牌检查：" + ("干净" if not ghits else f"命中 {len(ghits)} 处"))
            all_hits += [("git历史", typ, frag) for typ, frag in ghits]
        elif gstatus == "no_git":
            print("  git 全历史令牌检查：无 .git（本地），跳过")
        else:
            # M8：有 .git 但 git 命令失败/超时，不能静默跳过当成干净。
            print("  git 全历史令牌检查失败（git 命令失败或超时），拒绝通过")
            git_failed = True
    # 指定日志必须全部成功扫描；任何读取失败都不能被误报成通过。
    for lp in log_paths:
        try:
            with open(lp, encoding="utf-8", errors="ignore") as f:
                text = f.read()
            for typ, frag in audit_text(text, lp):
                all_hits.append(("Actions日志", typ, frag))
            print("  日志扫描：完成")
        except Exception as e:
            print(f"  日志扫描失败（{type(e).__name__}），拒绝通过")
            log_scan_failed = True
    if git_failed:
        print("结论：git 历史检查不完整 → 拒绝通过")
        _drop_stale_report(report_path)
        return 2
    if all_hits:
        for rel, typ, frag in all_hits[:20]:
            print(f"  ✘ {rel}: {typ} → 内容已隐藏")
        print(f"结论：命中 {len(all_hits)} 处疑似凭据 → 拦下发布")
        if report_path:
            write_report(report_path, all_hits)
            print(f"  命中清单已写入 {report_path}（只含文件与类型）")
        return 1
    if public_scan_failed:
        print(f"  公开产物检查失败：{public_scan_failed} 个目标无法检查（错误详情已隐藏）")
        print("结论：公开产物扫描不完整 → 拒绝通过")
        _drop_stale_report(report_path)
        return 2
    if log_scan_failed:
        print("结论：日志扫描不完整 → 拒绝通过")
        _drop_stale_report(report_path)
        return 2
    if report_path:
        write_report(report_path, all_hits)
    print("结论：未发现凭据/令牌泄漏 → 允许发布")
    return 0


if __name__ == "__main__":
    sys.exit(main())
