"""GitHub Pages 静态新闻阅读站点构建器单元测试。"""
from __future__ import annotations

import json
from pathlib import Path

from scripts import build_pages


SAMPLE_DIGEST = """## 今日重点

### 1. [Anthropic 发布新进展 <script>alert(1)</script>](https://example.com/a1)
*TechCrunch · 科技 · 11-30 06:44*

核心事实与影响分析。

### 2. [无链接或非法链接测试](javascript:alert(1))
*Solidot · 科学 · 11-30 05:10 · 来源摘要*

来源摘要内容。

## 趋势观察

跨新闻趋势归纳。

## 信号与风险

- **信号**：算力需求持续攀升。
- **风险**：监管细则尚待落地。

## 其他值得一读

- [快讯标题一](https://example.com/b1) — Reuters
- [非法协议快讯](javascript:void(0)) — BadSource

---
*个人智能工作台 · 2026-11-30 08:05 生成 · 本期 4 条（重点 2 条，快讯 2 条）*
*LLM 失败原因：不应该暴露到公开站点*
"""


def test_parse_digest_markdown_extracts_sections_and_sanitizes_urls():
    parsed = build_pages.parse_digest_markdown("2026-11-30", SAMPLE_DIGEST)
    assert parsed["date"] == "2026-11-30"
    assert parsed["highlight_count"] == 2
    assert parsed["brief_count"] == 2
    assert parsed["highlights"][0]["url"] == "https://example.com/a1"
    assert parsed["highlights"][0]["source"] == "TechCrunch"
    assert parsed["highlights"][0]["category"] == "科技"
    assert parsed["highlights"][0]["time"] == "11-30 06:44"
    assert parsed["highlights"][0]["from_source"] is False
    # 非 http(s) 协议链接被清空
    assert parsed["highlights"][1]["url"] == ""
    assert parsed["highlights"][1]["from_source"] is True
    assert parsed["briefs"][0] == {"title": "快讯标题一", "url": "https://example.com/b1", "source": "Reuters"}
    assert parsed["briefs"][1]["url"] == ""
    assert parsed["trend"] == ["跨新闻趋势归纳。"]
    assert len(parsed["signals"]) == 2
    # 不暴露 LLM 内部失败原因
    assert "LLM 失败原因" not in parsed["footer"]


def test_build_site_outputs_static_bundle_without_private_urls(tmp_path: Path):
    digests_dir = tmp_path / "output"
    digests_dir.mkdir()
    (digests_dir / "digest-2026-11-30.md").write_text(SAMPLE_DIGEST, encoding="utf-8")
    (digests_dir / "news-latest.json").write_text('{"secret":"must-not-copy"}', encoding="utf-8")

    feeds_path = tmp_path / "feeds.yaml"
    feeds_path.write_text(
        "sources:\n"
        "  - id: priv\n"
        "    name: 私有源\n"
        "    url: https://secret.example.com/feed?token=TOPSECRET\n"
        "    lang: zh\n"
        "    category: ai\n"
        "    enabled: true\n"
        "  - id: off\n"
        "    name: 停用源\n"
        "    url: https://off.example.com/rss\n"
        "    enabled: false\n",
        encoding="utf-8",
    )
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "news_digest:\n"
        "  highlight_count: 15\n"
        "  appendix_limit: 30\n"
        "  interest_keywords: [AI, 大模型]\n",
        encoding="utf-8",
    )

    out_dir = tmp_path / "site"
    summary = build_pages.build_site(
        output_dir=out_dir,
        digests_dir=digests_dir,
        feeds_path=feeds_path,
        config_path=cfg_path,
    )
    assert summary["total_issues"] == 1
    assert (out_dir / "index.html").exists()
    assert (out_dir / ".nojekyll").exists()
    raw_json = (out_dir / "data" / "digests.json").read_text(encoding="utf-8")
    assert "TOPSECRET" not in raw_json
    assert "must-not-copy" not in raw_json
    assert "停用源" not in raw_json
    data = json.loads(raw_json)
    assert data["sources"] == [{"name": "私有源", "lang": "中文", "category": "AI"}]
    assert data["topics"]["interest_keywords"] == ["AI", "大模型"]


def test_parse_legacy_bullet_and_numbered_digests_and_ignore_diagnostics():
    legacy_md = """## 今日重点（本地兜底模式 · LLM 未参与）
1. **旧版编号重点标题**（华尔街见闻）
   - 摘要：旧版重点摘要内容。
   - 原文：https://wallstreetcn.com/articles/3780399?token=SECRET123&layout=clean
- **旧版无序重点标题**（TechCrunch）
  第二条正文说明。
  原文：https://user:pass@example.com/private

> ⚠️ 失败原因：402 Client Error
"""
    parsed = build_pages.parse_digest_markdown("2026-08-27", legacy_md)
    assert parsed["highlight_count"] == 2
    assert parsed["highlights"][0]["title"] == "旧版编号重点标题"
    assert parsed["highlights"][0]["source"] == "华尔街见闻"
    assert "SECRET123" not in parsed["highlights"][0]["url"]
    assert "layout=clean" in parsed["highlights"][0]["url"]
    assert parsed["highlights"][1]["title"] == "旧版无序重点标题"
    # 内嵌 user:pass@ 凭据的链接被剔除
    assert parsed["highlights"][1]["url"] == ""
    assert "402 Client Error" not in parsed["highlights"][1]["analysis"]


def test_multiline_llm_error_in_footer_cannot_reenter_sections():
    md = (
        "## 今日重点\n\n"
        "### 1. [正常标题](https://example.com/1)\n"
        "*TechCrunch · 科技 · 11-30 06:00*\n\n"
        "正常分析。\n\n"
        "---\n"
        "*个人智能工作台 · 2026-11-30 08:00 生成*\n"
        "*LLM 失败原因：bad response\n"
        "## 趋势观察\n"
        "不应泄露的内部诊断文本*\n"
    )
    parsed = build_pages.parse_digest_markdown("2026-11-30", md)
    assert parsed["trend"] == []
    assert "不应泄露的内部诊断文本" not in json.dumps(parsed, ensure_ascii=False)


def test_body_hr_preserves_following_sections_and_keeps_legacy_data_bullets():
    md = (
        "## 今日重点\n\n"
        "### 1. [标题一](https://example.com/news?x_sig=SECRET#frag)\n"
        "*TechCrunch · 科技 · 11-30 06:00*\n\n"
        "正文含链接 https://example.com/doc?custom_auth=TOPSECRET#hash 。\n\n"
        "## 趋势观察\n\n"
        "第一段趋势。\n\n"
        "---\n\n"
        "第二段趋势。\n\n"
        "## 数据与图表\n\n"
        "- 台积电 8 月营收创历史新高。\n\n"
        "## 其他值得一读\n\n"
        "- [快讯一](https://example.com/b1) — Reuters\n\n"
        "---\n"
        "*个人智能工作台 · 2026-11-30 08:00 生成*\n"
    )
    parsed = build_pages.parse_digest_markdown("2026-11-30", md)
    assert parsed["highlights"][0]["url"] == "https://example.com/news"
    assert "TOPSECRET" not in parsed["highlights"][0]["analysis"]
    assert "#hash" not in parsed["highlights"][0]["analysis"]
    assert parsed["trend"] == ["第一段趋势。", "第二段趋势。"]
    assert parsed["signals"] == ["台积电 8 月营收创历史新高。"]
    assert len(parsed["briefs"]) == 1
    assert "个人智能工作台" in parsed["footer"]


