# P2 候选来源审核报告

> 自动生成于 `screen.py`。比对基准：现有节点库 **10219** 条。

> 判定口径：HTTP 必须 200；解析 ≥20 条；独立新增 ≥10%（低于 30% 记 watch）；
> 抽样可连 ≥30%（低于 55% 记 watch）；仓库未归档、30 天内有过提交。
> 重叠率用「协议+地址」近似计算（库内已脱敏、无 uri），真实全参数指纹去重只会更低。
> **本报告不改变线上订阅，通过审核的源也需人工在 `sources.yaml` 里置 `enabled: true`。**

## 结论表

| 判定 | 仓库 | 解析 | 独立新增 | 新增占比 | 抽样可连 | 预计可用 | HTTP | 说明 |
|---|---|---|---|---|---|---|---|---|
| ✅ 通过 | `chenzhihan1751-cyber/node-sub-zixf` | 863 | 536 | 67% | — | — | 200 | 独立新增 536 条（67%）；仓库未声明许可证（合规风险，需人工确认）；TCP 抽样沙箱无区分度，未测，以流水线 mihomo 真握手为准；数据文件最近提交 2026-12-01 |
| ✅ 通过 | `Danialsamadi/v2go` | 755 | 513 | 83% | — | — | 200 | 独立新增 513 条（83%）；TCP 抽样沙箱无区分度，未测，以流水线 mihomo 真握手为准；数据文件最近提交 2026-12-01，更新频率符合每天更新 |
| ✅ 通过 | `Au1rxx/free-vpn-subscriptions` | 1885 | 451 | 74% | — | — | 200 | 独立新增 451 条（74%）；TCP 抽样沙箱无区分度，未测，以流水线 mihomo 真握手为准；数据文件最近提交 2026-12-02，更新频率符合每天更新 |
| ✅ 通过 | `Leechuihui/FreeHarbor` | 313 | 181 | 60% | — | — | 200 | 独立新增 181 条（60%）；TCP 抽样沙箱无区分度，未测，以流水线 mihomo 真握手为准；数据文件最近提交 2026-12-02，更新频率符合每天更新 |
| ✅ 通过 | `LeilaoMi/AutoMergePublicNodes-Optimized` | 38 | 14 | 37% | — | — | 200 | 独立新增 14 条（37%）；TCP 抽样沙箱无区分度，未测，以流水线 mihomo 真握手为准；数据文件最近提交 2026-12-01，更新频率符合每天更新 |

## 逐个说明

### `chenzhihan1751-cyber/node-sub-zixf` — pass

- 数据文件：`https://raw.githubusercontent.com/chenzhihan1751-cyber/node-sub-zixf/main/sub/base64.txt`
- 体积：222 KB
- 解析 863 条 / 唯一指纹 802 / 与现有库重合 327 条
- 协议分布：{'hysteria2': 10, 'ss': 335, 'trojan': 15, 'vless': 379, 'vmess': 124}
- 判定理由：独立新增 536 条（67%）；仓库未声明许可证（合规风险，需人工确认）；TCP 抽样沙箱无区分度，未测，以流水线 mihomo 真握手为准；数据文件最近提交 2026-12-01，更新频率符合每天更新
- 备注：约每天 1-2 次更新（11-28/29/30、12-01 均有提交）；12-01 清单误记为 11-18，已纠正

### `Danialsamadi/v2go` — pass

- 数据文件：`https://raw.githubusercontent.com/Danialsamadi/v2go/main/AllConfigsSub.txt`
- 体积：186 KB
- 解析 755 条 / 唯一指纹 755 / 与现有库重合 242 条
- 协议分布：{'ss': 277, 'trojan': 10, 'vless': 407, 'vmess': 61}
- 判定理由：独立新增 513 条（83%）；TCP 抽样沙箱无区分度，未测，以流水线 mihomo 真握手为准；数据文件最近提交 2026-12-01，更新频率符合每天更新
- 备注：每小时更新；Xray 真测

### `Au1rxx/free-vpn-subscriptions` — pass

- 数据文件：`https://raw.githubusercontent.com/Au1rxx/free-vpn-subscriptions/main/output/clash.yaml`
- 体积：663 KB
- 解析 1885 条 / 唯一指纹 1074 / 与现有库重合 1434 条
- 协议分布：{'hysteria2': 255, 'ss': 156, 'vless': 1050, 'vmess': 424}
- 判定理由：独立新增 451 条（74%）；TCP 抽样沙箱无区分度，未测，以流水线 mihomo 真握手为准；数据文件最近提交 2026-12-02，更新频率符合每天更新
- 备注：每小时更新；上游五级验证

### `Leechuihui/FreeHarbor` — pass

- 数据文件：`https://raw.githubusercontent.com/Leechuihui/FreeHarbor/main/sub/verified.txt`
- 体积：83 KB
- 解析 313 条 / 唯一指纹 313 / 与现有库重合 132 条
- 协议分布：{'trojan': 3, 'vless': 256, 'vmess': 54}
- 判定理由：独立新增 181 条（60%）；TCP 抽样沙箱无区分度，未测，以流水线 mihomo 真握手为准；数据文件最近提交 2026-12-02，更新频率符合每天更新
- 备注：每 3 小时更新；真实出口验证

### `LeilaoMi/AutoMergePublicNodes-Optimized` — pass

- 数据文件：`https://raw.githubusercontent.com/LeilaoMi/***/main/output/verified.yaml`
- 体积：27 KB
- 解析 38 条 / 唯一指纹 38 / 与现有库重合 24 条
- 协议分布：{'hysteria2': 1, 'ss': 1, 'vless': 36}
- 判定理由：独立新增 14 条（37%）；TCP 抽样沙箱无区分度，未测，以流水线 mihomo 真握手为准；数据文件最近提交 2026-12-01，更新频率符合每天更新
- 备注：约每天 1-2 次更新；sing-box 真测 + 海内探针精选
