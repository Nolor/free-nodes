#!/usr/bin/env python3
"""P2 回归：公开名重命名必须断根——URI 里的原名、vmess ps 里的原名、
地区判定用的原名，都不能漏。

覆盖 A4（URI fragment / vmess ps 换公开名）、A14（地区用清洗前原名算）、
A15（两字母地区代码按词边界匹配）。
"""
import base64
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import collector  # noqa: E402
import nodes_parse  # noqa: E402


def _vmess_uri(ps):
    j = {"v": "2", "ps": ps, "add": "1.2.3.4", "port": "443",
         "id": "11111111-2222-3333-4444-555555555555", "aid": "0",
         "scy": "auto", "net": "tcp", "type": "none", "host": "",
         "path": "", "tls": ""}
    return "vmess://" + base64.b64encode(
        json.dumps(j, ensure_ascii=False).encode()).decode()


class PublicNamesTest(unittest.TestCase):
    def test_public_uri_replaces_fragment(self):
        uri = ("vless://11111111-2222-3333-4444-555555555555@1.2.3.4:443"
               "#香港商家推广节点")
        out = nodes_parse.public_uri(uri, "香港-VLESS-0001")
        self.assertNotIn("香港商家推广节点", out)
        import urllib.parse
        frag = urllib.parse.unquote(out.split("#", 1)[1])
        self.assertEqual(frag, "香港-VLESS-0001")
        self.assertTrue(out.startswith(
            "vless://11111111-2222-3333-4444-555555555555@1.2.3.4:443#"))

    def test_public_uri_rewrites_vmess_ps(self):
        out = nodes_parse.public_uri(_vmess_uri("香港商家推广节点"),
                                     "香港-VMess-0001")
        decoded = json.loads(nodes_parse._b64d(out[len("vmess://"):]))
        self.assertEqual(decoded["ps"], "香港-VMess-0001")
        self.assertEqual(decoded["add"], "1.2.3.4")
        self.assertNotIn("香港商家推广节点", out)

    def test_public_uri_empty_passthrough(self):
        self.assertEqual(nodes_parse.public_uri("", "香港-VLESS-0001"), "")

    def test_region_uses_raw_name_before_cleaning(self):
        # “香港 password=abc” 清洗后是“vless节点”，地区会丢成“其他”；
        # _finalize 暂存的 _raw_name 保留了“香港”。
        nodes, _raw = nodes_parse.parse_any(
            "vless://11111111-2222-3333-4444-555555555555@1.2.3.4:443"
            "#香港 password=abc\n")
        self.assertTrue(nodes)
        n = nodes[0]
        self.assertEqual(n.get("name"), "vless节点")
        self.assertEqual(collector.region_of(n.get("_raw_name") or n["name"]),
                         "香港")
        self.assertEqual(collector.region_of(n["name"]), "其他")

    def test_region_two_letter_code_word_boundary(self):
        self.assertEqual(collector.region_of("MUS-01"), "其他")
        self.assertEqual(collector.region_of("MAIN node"), "其他")
        self.assertEqual(collector.region_of("WITH node"), "其他")
        self.assertEqual(collector.region_of("BRUSSELS"), "其他")
        self.assertEqual(collector.region_of("US-01"), "美国")
        self.assertEqual(collector.region_of("US01"), "美国")
        self.assertEqual(collector.region_of("US_01"), "美国")
        self.assertEqual(collector.region_of("IN-02"), "印度")
        self.assertEqual(collector.region_of("日本节点"), "日本")
        self.assertEqual(collector.region_of("香港-HK-01"), "香港")


if __name__ == "__main__":
    unittest.main(verbosity=2)
