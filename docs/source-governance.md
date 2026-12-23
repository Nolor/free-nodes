# 源治理记录

启用源 23 个：Clash 6 / V2Ray 12 / Sing-box 5。源清单正本是根目录 `sources.yaml`，页面与采集共用一份。

## 规则

- 源内容超过 5 天（120 小时）没更新：停用并保留记录，上游恢复后核对再启用。
- 停用源每 3 天查一次上游是否恢复；恢复先核对重复率与凭据风险，再启用。
- 补充新源优先 sing-box、更新勤、重复率低（约 80% 以上重复直接拒）、无凭据泄漏、格式可解析。
- 高重复源经站长决定暂留观察：radarhub-clash、pawdroid、radarhub-singbox。
- ermao-v2ray 不删。

## 近期变动（2026-12）

- Barabama（Clash）2026-12-17 恢复启用：1,547 条，真实可用抽样 12.3%（Clash 组最低），观察几轮再定去留。
- NiREvil 主订阅（clash-meta / singbox）因地址重复率 95.1% 拒绝；其 `sub/cf-for-pattng.txt` 以 nirevil-pattng 入 V2Ray 组，重复率 46.7%，新增地址 72 个。
- SSTime 因重复率 85.2% 拒绝。WireGuard 文件格式不兼容，不收。
- NiREvil 干净 IP 表实测：9 个节点在国内 6 个不可用，伊朗干净 IP 国内不可用，不再重试。
- 停用中：v2rayfree（未恢复）、bzfq21（配置被 sing-box 1.14.9 因不安全 uTLS 指纹拒绝）。
- OpenRay（sing-box）与 Morpheus lite（V2Ray）2026-12-24 screen 实测后接入（用户批准）：OpenRay 独立新增 1,342、TCP 可连抽样 84%；morpheus lite 300 trojan、重叠 0.7%、可连 77%。
- 观察中：free18 上游缩水至 4 条且多日未更新，按 5 天线处理；Pawdroid 缩至个位数；FreeHarbor 条数波动大（902 ↔ 38）。

## 补充候选池

`0xRadikal/Free-v2ray-Configs`（2026-12-24 核：重叠 89.3% 拒绝）、`patterniha/Free-Configs`（仅 45 条太小拒绝）、`Mahdi0024/ProxyCollector`（重叠 94.9% 拒绝）。`sakha1370/OpenRay` 已于 2026-12-24 接入 sing-box 组。
