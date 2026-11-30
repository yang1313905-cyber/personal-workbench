#!/usr/bin/env python3
"""构建 GitHub Pages 静态新闻阅读站点（只读公开展示版）。

从 data/output/digest-*.md 与公开配置生成纯静态站点（site/index.html +
site/data/digests.json + site/.nojekyll）：
- 不包含任何 .env、API Key、SMTP 凭据、news-latest.json 或原始抓取报错 URL
- 支持今日简报阅读、按来源筛选、全部历史期数切换、跨期全文检索与深浅色模式
- 每次 daily-digest 工作流跑完后由 GitHub Actions 自动重建并发布到 GitHub Pages
"""
from __future__ import annotations

import argparse
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import yaml

ROOT = Path(__file__).resolve().parents[1]

_DIGEST_FILE_RE = re.compile(r"^digest-(\d{4}-\d{2}-\d{2})\.md$")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_ITEM_RE = re.compile(r"^(\d+)\.\s+(.*)$")
_LEGACY_ITEM_RE = re.compile(
    r"^(?:[-*•]|(\d+)\.)\s+\*\*(.+?)\*\*(?:[（(]([^）)]+)[）)])?(?:\s*[:：]\s*(.*))?\s*$"
)
_LEGACY_URL_RE = re.compile(r"^(?:[-*•]\s*)?原文[:：]\s*(https?://\S+)\s*$")
_LEGACY_SUMMARY_RE = re.compile(r"^(?:[-*•]\s*)?摘要[:：]\s*(.+)$")
_BULLET_RE = re.compile(r"^[-*•]\s+(.*)$")
_META_RE = re.compile(r"^\*(.+?)\*$")
_LINK_RE = re.compile(r"\[(.+?)\]\((https?://[^\s)]+)\)")
_HR_RE = re.compile(r"^\s*-{3,}\s*$")
_TIME_RE = re.compile(r"^\d{2}-\d{2}\s+\d{2}:\d{2}$")
_SAFE_QUERY_KEYS = frozenset({
    "sid", "oc", "id", "p", "article", "layout", "v", "hl", "gl", "ceid",
})
_INLINE_URL_RE = re.compile(r"https?://[^\s<>)\"']+")

_CATEGORY_ZH = {
    "tech": "科技", "ai": "AI", "world": "国际", "finance": "财经",
    "business": "商业", "china": "国内", "science": "科学", "security": "安全",
    "politics": "国际", "social": "社交",
}


def _safe_http_url(url: str) -> str:
    """仅放行 http(s) URL，拒绝内嵌凭据、丢弃 fragment，并仅保留白名单公开查询参数。"""
    u = (url or "").strip()
    if not u.startswith(("http://", "https://")):
        return ""
    try:
        parts = urlsplit(u)
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return ""
    if parts.username or parts.password:
        return ""
    clean_query = urlencode(
        [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
         if k.lower() in _SAFE_QUERY_KEYS],
        doseq=True,
    )
    return urlunsplit((parts.scheme, parts.netloc, parts.path, clean_query, ""))


def _sanitize_inline_urls(text: str) -> str:
    return _INLINE_URL_RE.sub(lambda m: _safe_http_url(m.group(0)) or "[link]", text or "")


def _parse_meta(meta_line: str) -> Dict[str, object]:
    parts = [p.strip() for p in (meta_line or "").split("·") if p.strip()]
    source = parts[0] if parts else "未知来源"
    category = ""
    published = ""
    from_source = False
    for p in parts[1:]:
        if _TIME_RE.match(p):
            published = p
        elif "来源摘要" in p:
            from_source = True
        elif not category:
            category = p
    return {
        "source": source,
        "category": category,
        "time": published,
        "from_source": from_source,
    }


def parse_digest_markdown(date_str: str, md_text: str) -> Dict[str, object]:
    """将单日简报 Markdown 解析为结构化 JSON 数据。"""
    highlights: List[Dict[str, object]] = []
    trend: List[str] = []
    signals: List[str] = []
    briefs: List[Dict[str, str]] = []
    footer_lines: List[str] = []

    section = ""
    in_footer = False
    current: Optional[Dict[str, object]] = None

    def flush_current() -> None:
        nonlocal current
        if current is not None:
            current["analysis"] = _sanitize_inline_urls("\n".join(current.pop("_body")).strip())
            highlights.append(current)
            current = None

    raw_lines = (md_text or "").splitlines()
    for idx, raw in enumerate(raw_lines):
        line = raw.strip()
        if not line:
            continue
        if _HR_RE.match(line):
            # 仅当分隔线后紧跟正式页脚元数据（*个人智能工作台...*）时才进入页脚，
            # 避免正文内的 Markdown 分隔线误截断后续章节。
            next_non_empty = next((ln.strip() for ln in raw_lines[idx + 1:] if ln.strip()), "")
            next_meta = _META_RE.match(next_non_empty)
            if next_meta and "个人智能工作台" in next_meta.group(1):
                flush_current()
                section = "footer"
                in_footer = True
            continue

        # 进入页脚分隔线后，绝不再切换回正文板块，防止多行 LLM 报错诊断泄露为正文
        if in_footer:
            meta = _META_RE.match(line)
            if meta:
                inner = meta.group(1).strip()
                if "个人智能工作台" in inner and "LLM 失败原因" not in inner and not footer_lines:
                    footer_lines.append(inner)
            continue

        # 跳过旧版兜底简报末尾的 blockquote 告警与诊断行（> 提示 / > 失败原因）
        if line.startswith(">"):
            flush_current()
            continue

        heading = _HEADING_RE.match(line)
        if heading:
            flush_current()
            level, text = len(heading.group(1)), heading.group(2).strip()
            if level <= 2:
                if "重点" in text or "头条" in text:
                    section = "highlights"
                elif "趋势" in text or "观察" in text:
                    section = "trend"
                elif "信号" in text or "风险" in text or "数据" in text or "图表" in text:
                    section = "signals"
                elif "其他" in text or "快讯" in text or "一读" in text:
                    section = "briefs"
                else:
                    section = "other"
            else:
                item = _ITEM_RE.match(text)
                if item:
                    num, rest = item.group(1), item.group(2).strip()
                    link = _LINK_RE.search(rest)
                    title = link.group(1).strip() if link else rest
                    url = _safe_http_url(link.group(2)) if link else ""
                    current = {
                        "num": num,
                        "title": title,
                        "url": url,
                        "source": "",
                        "category": "",
                        "time": "",
                        "from_source": False,
                        "_body": [],
                    }
            continue

        # 兼容早期简报格式：`- **标题**（来源）` 或 `1. **标题**（来源）`
        if section == "highlights":
            legacy = _LEGACY_ITEM_RE.match(line)
            if legacy:
                flush_current()
                num = legacy.group(1) or str(len(highlights) + 1)
                inline_body = (legacy.group(4) or "").strip()
                current = {
                    "num": num,
                    "title": legacy.group(2).strip(),
                    "url": "",
                    "source": (legacy.group(3) or "").strip(),
                    "category": "",
                    "time": "",
                    "from_source": not bool(inline_body),
                    "_body": [inline_body] if inline_body else [],
                }
                continue
            if current is not None:
                legacy_url = _LEGACY_URL_RE.match(line)
                if legacy_url:
                    current["url"] = _safe_http_url(legacy_url.group(1))
                    continue
                legacy_sum = _LEGACY_SUMMARY_RE.match(line)
                if legacy_sum:
                    current["_body"].append(legacy_sum.group(1).strip())
                    continue

        meta = _META_RE.match(line)
        if meta:
            inner = meta.group(1).strip()
            if current is not None and not current["source"] and "个人智能工作台" not in inner:
                current.update(_parse_meta(inner))
            elif "个人智能工作台" in inner and "LLM 失败原因" not in inner and not footer_lines:
                footer_lines.append(inner)
            continue

        bullet = _BULLET_RE.match(line)
        if bullet:
            content = bullet.group(1).strip()
            if section == "briefs":
                m = re.match(r"^(.*?)\s+—\s+(.+)$", content)
                if m:
                    link = _LINK_RE.search(m.group(1))
                    title = link.group(1).strip() if link else m.group(1).strip()
                    url = _safe_http_url(link.group(2)) if link else ""
                    source = m.group(2).strip()
                else:
                    link = _LINK_RE.search(content)
                    title = link.group(1).strip() if link else content
                    url = _safe_http_url(link.group(2)) if link else ""
                    source = ""
                briefs.append({"title": title, "url": url, "source": source})
            elif section == "signals":
                signals.append(_sanitize_inline_urls(content))
            elif section == "trend":
                trend.append(_sanitize_inline_urls(content))
            continue

        if current is not None:
            current["_body"].append(line)
        elif section == "trend":
            trend.append(_sanitize_inline_urls(line))
        elif section == "signals":
            signals.append(_sanitize_inline_urls(line))

    flush_current()

    sources_seen = sorted({
        str(x.get("source") or "").strip()
        for x in [*highlights, *briefs]
        if str(x.get("source") or "").strip()
    })
    headline = str(highlights[0]["title"]) if highlights else f"{date_str} 每日新闻简报"

    return {
        "date": date_str,
        "headline": headline,
        "highlight_count": len(highlights),
        "brief_count": len(briefs),
        "source_count": len(sources_seen),
        "sources": sources_seen,
        "highlights": highlights,
        "trend": trend,
        "signals": signals,
        "briefs": briefs,
        "footer": footer_lines[0] if footer_lines else "",
    }


def _load_public_sources(feeds_path: Path) -> List[Dict[str, object]]:
    """只提取公开展示字段（名称、语言、分类、启用状态），绝不导出订阅 URL。"""
    if not feeds_path.exists():
        return []
    raw = yaml.safe_load(feeds_path.read_text(encoding="utf-8")) or {}
    out: List[Dict[str, object]] = []
    for src in raw.get("sources") or []:
        if not src.get("enabled", True):
            continue
        cat_key = str(src.get("category") or "tech").strip().lower()
        out.append({
            "name": str(src.get("name") or src.get("id") or "未知来源"),
            "lang": "中文" if str(src.get("lang") or "").lower() == "zh" else "国际",
            "category": _CATEGORY_ZH.get(cat_key, "综合"),
        })
    return out


def _load_public_topics(config_path: Path) -> Dict[str, object]:
    if not config_path.exists():
        return {"highlight_count": 15, "appendix_limit": 30, "interest_keywords": []}
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    nd = raw.get("news_digest") or {}
    return {
        "highlight_count": int(nd.get("highlight_count", 15)),
        "appendix_limit": int(nd.get("appendix_limit", 30)),
        "interest_keywords": [str(k) for k in (nd.get("interest_keywords") or [])[:24]],
    }


def build_site(
    *,
    output_dir: Path,
    digests_dir: Path = ROOT / "data" / "output",
    feeds_path: Path = ROOT / "config" / "feeds.yaml",
    config_path: Path = ROOT / "config" / "config.yaml",
) -> Dict[str, object]:
    """构建完整静态站点到 output_dir。"""
    digests: List[Dict[str, object]] = []
    if digests_dir.exists():
        for md_file in sorted(digests_dir.glob("digest-*.md"), reverse=True):
            m = _DIGEST_FILE_RE.match(md_file.name)
            if not m:
                continue
            parsed = parse_digest_markdown(m.group(1), md_file.read_text(encoding="utf-8"))
            if parsed["highlights"] or parsed["briefs"]:
                digests.append(parsed)

    sources = _load_public_sources(feeds_path)
    topics = _load_public_topics(config_path)
    tz = ZoneInfo("Asia/Shanghai")
    payload = {
        "generated_at": datetime.now(tz).strftime("%Y-%m-%d %H:%M"),
        "timezone": "Asia/Shanghai",
        "total_issues": len(digests),
        "latest_date": digests[0]["date"] if digests else "",
        "sources": sources,
        "topics": topics,
        "digests": digests,
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    data_dir = output_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "digests.json").write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    (output_dir / "index.html").write_text(_INDEX_HTML, encoding="utf-8")
    (output_dir / ".nojekyll").write_text("", encoding="utf-8")
    return {
        "output_dir": str(output_dir),
        "total_issues": len(digests),
        "latest_date": payload["latest_date"],
        "sources_count": len(sources),
    }


_INDEX_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>个人智能新闻工作台 · 每日精选晨报</title>
<meta name="description" content="多源精选抓取、单条隔离核验蒸馏与每日云端晨报归档。">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Crect width='64' height='64' rx='16' fill='%230f172a'/%3E%3Crect y='0' width='64' height='6' fill='%23d49b3a'/%3E%3Ctext x='50%25' y='58%25' text-anchor='middle' dominant-baseline='middle' font-family='system-ui,sans-serif' font-size='28' font-weight='700' fill='%23f6d38b'%3EN%3C/text%3E%3C/svg%3E">
<style>
:root {
  --bg: #f3f5f9;
  --surface: #ffffff;
  --surface-subtle: #fbfcfe;
  --surface-hover: #f8fafd;
  --ink: #0f172a;
  --ink-body: #334155;
  --ink-muted: #64748b;
  --ink-faint: #94a3b8;
  --border: rgba(15, 23, 42, 0.08);
  --border-strong: rgba(15, 23, 42, 0.14);
  --accent: #0f4c81;
  --accent-hover: #0071e3;
  --accent-soft: #eaf2fb;
  --accent-ink: #124a84;
  --gold: #d49b3a;
  --gold-soft: #fcf9f2;
  --gold-border: #efe4ce;
  --gold-ink: #8a5512;
  --signal-bg: #f8fafc;
  --badge-bg: #0f172a;
  --badge-ink: #ffffff;
  --shadow-sm: 0 2px 10px rgba(15, 23, 42, 0.04);
  --shadow-md: 0 10px 28px rgba(15, 23, 42, 0.08);
  --radius-lg: 18px;
  --radius-md: 14px;
}

[data-theme="dark"] {
  --bg: #0b1120;
  --surface: #111827;
  --surface-subtle: #151f32;
  --surface-hover: #1b2740;
  --ink: #f1f5f9;
  --ink-body: #cbd5e1;
  --ink-muted: #94a3b8;
  --ink-faint: #64748b;
  --border: rgba(148, 163, 184, 0.14);
  --border-strong: rgba(148, 163, 184, 0.24);
  --accent: #60a5fa;
  --accent-hover: #93c5fd;
  --accent-soft: rgba(59, 130, 246, 0.16);
  --accent-ink: #93c5fd;
  --gold: #e2aa4a;
  --gold-soft: rgba(212, 155, 58, 0.11);
  --gold-border: rgba(212, 155, 58, 0.28);
  --gold-ink: #f6d38b;
  --signal-bg: #151f32;
  --badge-bg: #e2aa4a;
  --badge-ink: #0f172a;
  --shadow-sm: 0 2px 12px rgba(0, 0, 0, 0.25);
  --shadow-md: 0 12px 32px rgba(0, 0, 0, 0.35);
}

* { box-sizing: border-box; }
html, body {
  margin: 0;
  padding: 0;
  background: var(--bg);
  color: var(--ink);
  font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "SF Pro Display",
               "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
  -webkit-font-smoothing: antialiased;
  line-height: 1.6;
}

.wrap {
  max-width: 960px;
  margin: 0 auto;
  padding: 20px 18px 64px;
}

/* Masthead */
.masthead {
  position: relative;
  background: linear-gradient(135deg, #0f172a 0%, #1e293b 58%, #1b3a5c 100%);
  color: #ffffff;
  border-radius: 22px;
  border-top: 4px solid var(--gold);
  padding: 28px 30px 24px;
  box-shadow: 0 14px 36px rgba(15, 23, 42, 0.18);
  overflow: hidden;
}
.masthead-top {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
}
.eyebrow {
  font-size: 11px;
  letter-spacing: 2.4px;
  text-transform: uppercase;
  color: #94a3b8;
  font-weight: 600;
}
.masthead h1 {
  margin: 8px 0 0;
  font-size: 28px;
  font-weight: 700;
  letter-spacing: -0.02em;
  line-height: 1.25;
}
.masthead-sub {
  margin: 6px 0 0;
  font-size: 14px;
  color: #cbd5e1;
}
.theme-btn {
  flex-shrink: 0;
  appearance: none;
  border: 1px solid rgba(255, 255, 255, 0.2);
  background: rgba(255, 255, 255, 0.1);
  color: #f8fafc;
  border-radius: 999px;
  padding: 7px 14px;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  transition: background 0.18s ease, transform 0.18s ease;
}
.theme-btn:hover {
  background: rgba(255, 255, 255, 0.18);
  transform: translateY(-1px);
}
.hero-pills {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 16px;
}
.hero-pill {
  display: inline-flex;
  align-items: center;
  padding: 4px 12px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 500;
  background: rgba(255, 255, 255, 0.12);
  color: #e2e8f0;
}
.hero-pill.gold {
  background: rgba(212, 155, 58, 0.24);
  color: #f6d38b;
  font-weight: 600;
}

/* Navigation */
.nav-bar {
  position: sticky;
  top: 10px;
  z-index: 20;
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
  margin: 18px 0 20px;
  padding: 8px 10px;
  background: color-mix(in srgb, var(--surface) 88%, transparent);
  backdrop-filter: blur(16px);
  -webkit-backdrop-filter: blur(16px);
  border: 1px solid var(--border);
  border-radius: 16px;
  box-shadow: var(--shadow-sm);
}
.tabs {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}
.tab-btn {
  appearance: none;
  border: none;
  background: transparent;
  color: var(--ink-muted);
  font-size: 14px;
  font-weight: 600;
  padding: 8px 15px;
  border-radius: 11px;
  cursor: pointer;
  transition: all 0.18s ease;
}
.tab-btn:hover {
  color: var(--ink);
  background: var(--surface-hover);
}
.tab-btn.active {
  background: var(--badge-bg);
  color: var(--badge-ink);
}
.issue-switcher {
  display: flex;
  align-items: center;
  gap: 6px;
}
.icon-btn {
  appearance: none;
  border: 1px solid var(--border-strong);
  background: var(--surface);
  color: var(--ink);
  border-radius: 10px;
  padding: 6px 11px;
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
  transition: border-color 0.15s ease, background 0.15s ease;
}
.icon-btn:hover:not(:disabled) {
  border-color: var(--accent);
  background: var(--surface-hover);
}
.icon-btn:disabled {
  opacity: 0.38;
  cursor: not-allowed;
}
.date-select {
  appearance: none;
  border: 1px solid var(--border-strong);
  background: var(--surface);
  color: var(--ink);
  border-radius: 10px;
  padding: 6px 12px;
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
}

/* Panels */
.panel { display: none; }
.panel.active { display: block; }

/* Issue meta & source filter */
.issue-meta-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 14px;
}
.stat-group {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.stat-chip {
  font-size: 12px;
  color: var(--ink-muted);
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 999px;
  padding: 4px 11px;
  font-weight: 600;
}
.filter-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 18px;
}
.filter-chip {
  appearance: none;
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--ink-muted);
  border-radius: 999px;
  padding: 4px 11px;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  transition: all 0.15s ease;
}
.filter-chip:hover {
  border-color: var(--accent);
  color: var(--accent-ink);
}
.filter-chip.active {
  background: var(--accent-soft);
  border-color: transparent;
  color: var(--accent-ink);
}

/* Section heading */
.sec-title {
  margin: 26px 0 14px;
  padding-left: 12px;
  border-left: 4px solid var(--gold);
  font-size: 16px;
  font-weight: 700;
  color: var(--ink);
  letter-spacing: 0.2px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}
.sec-title:first-child { margin-top: 6px; }
.sec-count {
  font-size: 12px;
  font-weight: 600;
  color: var(--ink-faint);
}

/* Highlight cards */
.card-list {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.story-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 17px 20px 18px;
  box-shadow: var(--shadow-sm);
  transition: transform 0.18s ease, box-shadow 0.2s ease, border-color 0.2s ease;
}
.story-card:hover {
  transform: translateY(-1px);
  box-shadow: var(--shadow-md);
  border-color: color-mix(in srgb, var(--accent) 30%, var(--border));
}
.story-top {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 7px;
  margin-bottom: 9px;
}
.num-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 24px;
  height: 22px;
  padding: 0 6px;
  border-radius: 6px;
  background: var(--badge-bg);
  color: var(--badge-ink);
  font-size: 12px;
  font-weight: 700;
}
.pill-source {
  display: inline-block;
  background: var(--accent-soft);
  color: var(--accent-ink);
  border-radius: 999px;
  padding: 2px 9px;
  font-size: 12px;
  font-weight: 600;
}
.pill-cat {
  display: inline-block;
  background: var(--surface-subtle);
  border: 1px solid var(--border);
  color: var(--ink-muted);
  border-radius: 999px;
  padding: 1px 8px;
  font-size: 12px;
}
.pill-warn {
  display: inline-block;
  background: var(--gold-soft);
  border: 1px solid var(--gold-border);
  color: var(--gold-ink);
  border-radius: 999px;
  padding: 1px 8px;
  font-size: 12px;
}
.story-time {
  font-size: 12px;
  color: var(--ink-faint);
}
.story-title {
  margin: 0;
  font-size: 17px;
  font-weight: 700;
  line-height: 1.45;
  letter-spacing: -0.01em;
}
.story-title a {
  color: var(--ink);
  text-decoration: none;
}
.story-title a:hover {
  color: var(--accent-hover);
}
.story-body {
  margin: 10px 0 0;
  font-size: 14.5px;
  line-height: 1.8;
  color: var(--ink-body);
}

/* Trend & Signals */
.trend-box {
  background: var(--gold-soft);
  border: 1px solid var(--gold-border);
  border-left: 3px solid var(--gold);
  border-radius: 12px;
  padding: 16px 20px;
  color: var(--ink-body);
  font-size: 14.5px;
  line-height: 1.85;
}
.trend-box p { margin: 0 0 10px; }
.trend-box p:last-child { margin-bottom: 0; }

.signal-box {
  background: var(--signal-bg);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 14px 20px;
}
.signal-box ul {
  margin: 0;
  padding-left: 18px;
}
.signal-box li {
  margin: 0 0 9px;
  font-size: 14.5px;
  line-height: 1.75;
  color: var(--ink-body);
}
.signal-box li:last-child { margin-bottom: 0; }
.signal-box li::marker { color: var(--gold); }

/* Quick Briefs */
.brief-search {
  width: 100%;
  border: 1px solid var(--border-strong);
  background: var(--surface);
  color: var(--ink);
  border-radius: 12px;
  padding: 10px 14px;
  font-size: 14px;
  margin-bottom: 12px;
  outline: none;
}
.brief-search:focus {
  border-color: var(--accent);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--accent) 18%, transparent);
}
.brief-box {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 4px 18px;
  box-shadow: var(--shadow-sm);
}
.brief-row {
  display: flex;
  align-items: baseline;
  gap: 8px;
  padding: 11px 0;
  border-bottom: 1px solid var(--border);
  font-size: 14px;
  line-height: 1.58;
}
.brief-row:last-child { border-bottom: none; }
.brief-arrow {
  color: var(--gold);
  font-weight: 700;
  flex-shrink: 0;
}
.brief-content {
  min-width: 0;
  word-break: break-word;
}
.brief-content a {
  color: var(--ink);
  text-decoration: none;
  font-weight: 500;
}
.brief-content a:hover { color: var(--accent-hover); }
.brief-src {
  display: inline-block;
  margin-left: 7px;
  padding: 1px 8px;
  border-radius: 999px;
  background: var(--surface-subtle);
  border: 1px solid var(--border);
  color: var(--ink-muted);
  font-size: 12px;
  white-space: nowrap;
}

/* Archive & Search */
.archive-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  gap: 12px;
}
.archive-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 15px 17px;
  cursor: pointer;
  text-align: left;
  transition: transform 0.16s ease, box-shadow 0.18s ease, border-color 0.18s ease;
  display: flex;
  flex-direction: column;
  gap: 8px;
  width: 100%;
  color: inherit;
  font-family: inherit;
}
.archive-card:hover {
  transform: translateY(-2px);
  box-shadow: var(--shadow-md);
  border-color: var(--accent);
}
.archive-date {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 13px;
  font-weight: 700;
  color: var(--accent-ink);
}
.archive-counts {
  font-size: 12px;
  font-weight: 500;
  color: var(--ink-faint);
}
.archive-headline {
  font-size: 14.5px;
  font-weight: 600;
  line-height: 1.48;
  color: var(--ink);
}
.archive-snippet {
  font-size: 12.5px;
  color: var(--ink-muted);
  line-height: 1.55;
  background: var(--surface-subtle);
  border-radius: 8px;
  padding: 6px 9px;
}

/* Architecture & Sources */
.pipeline-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
  gap: 12px;
  margin-bottom: 22px;
}
.pipe-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 16px;
  box-shadow: var(--shadow-sm);
}
.pipe-step {
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 1px;
  color: var(--gold);
  text-transform: uppercase;
}
.pipe-title {
  margin: 6px 0 6px;
  font-size: 15px;
  font-weight: 700;
  color: var(--ink);
}
.pipe-desc {
  margin: 0;
  font-size: 13px;
  color: var(--ink-muted);
  line-height: 1.65;
}
.source-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(185px, 1fr));
  gap: 10px;
}
.source-tile {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 12px 14px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.source-name {
  font-size: 14px;
  font-weight: 700;
  color: var(--ink);
}
.source-tags {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}
.topic-list {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.topic-pill {
  background: var(--gold-soft);
  border: 1px solid var(--gold-border);
  color: var(--gold-ink);
  border-radius: 999px;
  padding: 4px 12px;
  font-size: 12.5px;
  font-weight: 600;
}

.issue-footer {
  margin-top: 26px;
  padding-top: 14px;
  border-top: 1px solid var(--border);
  font-size: 12.5px;
  color: var(--ink-faint);
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 8px;
}
.empty-state {
  padding: 32px 18px;
  text-align: center;
  color: var(--ink-muted);
  background: var(--surface);
  border: 1px dashed var(--border-strong);
  border-radius: var(--radius-md);
  font-size: 14px;
}

@media (max-width: 640px) {
  .wrap { padding: 12px 12px 48px; }
  .masthead { padding: 20px 18px 18px; border-radius: 18px; }
  .masthead h1 { font-size: 22px; }
  .story-card { padding: 14px 15px 15px; }
  .story-title { font-size: 16px; }
  .nav-bar { position: static; }
  .issue-switcher { width: 100%; justify-content: space-between; }
  .date-select { flex: 1; }
}
</style>
</head>
<body>
<div class="wrap">
  <header class="masthead">
    <div class="masthead-top">
      <div>
        <div class="eyebrow">Personal Workbench · Daily AI Newsroom</div>
        <h1>个人智能新闻工作台</h1>
        <p class="masthead-sub">多源精选抓取 · 单条隔离核验蒸馏 · 每日云端定时晨报</p>
      </div>
      <button class="theme-btn" id="themeBtn" type="button" aria-label="切换深浅色主题">🌙 深色</button>
    </div>
    <div class="hero-pills" id="heroPills"></div>
  </header>

  <nav class="nav-bar" aria-label="工作台视图切换">
    <div class="tabs" role="tablist">
      <button class="tab-btn active" data-tab="reader" type="button" role="tab" aria-selected="true">📰 每日简报</button>
      <button class="tab-btn" data-tab="archive" type="button" role="tab" aria-selected="false">🗂️ 历史归档</button>
      <button class="tab-btn" data-tab="about" type="button" role="tab" aria-selected="false">🌐 订阅源与架构</button>
    </div>
    <div class="issue-switcher" id="issueSwitcher">
      <button class="icon-btn" id="prevBtn" type="button" title="上一期（更早）">‹ 上一期</button>
      <select class="date-select" id="dateSelect" aria-label="选择简报日期"></select>
      <button class="icon-btn" id="nextBtn" type="button" title="下一期（更新）">下一期 ›</button>
    </div>
  </nav>

  <main>
    <section class="panel active" id="panel-reader">
      <div id="readerRoot"><div class="empty-state">正在加载最新简报…</div></div>
    </section>

    <section class="panel" id="panel-archive">
      <input class="brief-search" id="archiveSearch" type="search" placeholder="搜索全部历史简报（例如：DeepSeek、Nvidia、OpenAI、关税、芯片…）">
      <div id="archiveCount" style="font-size:13px;color:var(--ink-muted);margin:0 0 12px;"></div>
      <div class="archive-grid" id="archiveRoot"></div>
    </section>

    <section class="panel" id="panel-about">
      <div class="sec-title">⚙️ 自动蒸馏流水线</div>
      <div class="pipeline-grid">
        <div class="pipe-card">
          <div class="pipe-step">STEP 01</div>
          <div class="pipe-title">多源并发抓取</div>
          <p class="pipe-desc">覆盖国际与中文科技、商业、AI 与科学媒体，单源失败自动隔离不影响全局。</p>
        </div>
        <div class="pipe-card">
          <div class="pipe-step">STEP 02</div>
          <div class="pipe-title">实体防误合并去重</div>
          <p class="pipe-desc">结合时间窗口、兴趣权重、跨源同事件去重与来源轮转，避免重复刷屏与单一媒体霸榜。</p>
        </div>
        <div class="pipe-card">
          <div class="pipe-step">STEP 03</div>
          <div class="pipe-title">单条隔离核验蒸馏</div>
          <p class="pipe-desc">采用非顺序四字符 ID 选题与单条隔离分析，标题与原文链接由程序确定性回填，杜绝串稿。</p>
        </div>
        <div class="pipe-card">
          <div class="pipe-step">STEP 04</div>
          <div class="pipe-title">邮件 + 云端同步发布</div>
          <p class="pipe-desc">每天定时推送排版精美的 HTML 邮件晨报，并自动归档重建本云端阅读站点。</p>
        </div>
      </div>

      <div class="sec-title">📡 已接入公开订阅源 <span class="sec-count" id="sourcesCountLabel"></span></div>
      <div class="source-grid" id="sourcesRoot"></div>

      <div class="sec-title">🎯 优先关注主题</div>
      <div class="topic-list" id="topicsRoot"></div>
    </section>
  </main>

  <footer class="issue-footer">
    <span id="footerMeta">Personal Workbench · 只读云端展示版</span>
    <span id="footerUpdated"></span>
  </footer>
</div>

<script>
(function () {
  "use strict";

  const state = {
    payload: null,
    currentIdx: 0,
    activeTab: "reader",
    sourceFilter: "",
    briefQuery: "",
    archiveQuery: ""
  };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function safeLink(url, label) {
    if (typeof url === "string" && /^https?:\\/\\//i.test(url)) {
      const a = document.createElement("a");
      a.href = url;
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      a.textContent = label;
      return a;
    }
    return el("span", "", label);
  }

  function renderRichText(container, text) {
    const parts = String(text || "").split(/(\\*\\*[^*]+\\*\\*)/g);
    for (const part of parts) {
      if (part.startsWith("**") && part.endsWith("**") && part.length > 4) {
        const strong = document.createElement("strong");
        strong.textContent = part.slice(2, -2);
        container.appendChild(strong);
      } else if (part) {
        container.appendChild(document.createTextNode(part));
      }
    }
  }

  // Theme handling (graceful when localStorage is unavailable)
  const themeBtn = document.getElementById("themeBtn");
  function readStorage(key) {
    try { return window.localStorage.getItem(key); } catch (_) { return null; }
  }
  function writeStorage(key, val) {
    try { window.localStorage.setItem(key, val); } catch (_) {}
  }
  function applyTheme(mode) {
    document.documentElement.setAttribute("data-theme", mode);
    themeBtn.textContent = mode === "dark" ? "☀️ 浅色" : "🌙 深色";
  }
  const savedTheme = readStorage("wb_theme");
  const initialTheme = savedTheme || (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
  applyTheme(initialTheme);
  themeBtn.addEventListener("click", function () {
    const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
    writeStorage("wb_theme", next);
    applyTheme(next);
  });

  // Tabs
  const tabBtns = document.querySelectorAll(".tab-btn");
  function switchTab(tab) {
    state.activeTab = tab;
    tabBtns.forEach(function (btn) {
      const on = btn.getAttribute("data-tab") === tab;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-selected", on ? "true" : "false");
    });
    document.querySelectorAll(".panel").forEach(function (p) {
      p.classList.toggle("active", p.id === "panel-" + tab);
    });
    document.getElementById("issueSwitcher").style.display = tab === "reader" ? "flex" : "none";
  }
  tabBtns.forEach(function (btn) {
    btn.addEventListener("click", function () {
      switchTab(btn.getAttribute("data-tab"));
    });
  });

  function setIssueIndex(idx, updateHash) {
    const digests = state.payload ? state.payload.digests : [];
    if (!digests.length) {
      document.getElementById("prevBtn").disabled = true;
      document.getElementById("nextBtn").disabled = true;
      renderReader();
      return;
    }
    state.currentIdx = Math.max(0, Math.min(idx, digests.length - 1));
    state.sourceFilter = "";
    state.briefQuery = "";
    const current = digests[state.currentIdx];
    document.getElementById("dateSelect").value = current.date;
    document.getElementById("prevBtn").disabled = state.currentIdx >= digests.length - 1;
    document.getElementById("nextBtn").disabled = state.currentIdx <= 0;
    if (updateHash) {
      history.replaceState(null, "", "#date=" + encodeURIComponent(current.date));
    }
    renderReader();
  }

  function renderHero() {
    const p = state.payload;
    const pills = document.getElementById("heroPills");
    pills.textContent = "";
    if (p.latest_date) pills.appendChild(el("span", "hero-pill gold", "最新一期 " + p.latest_date));
    pills.appendChild(el("span", "hero-pill", "已归档 " + p.total_issues + " 期晨报"));
    pills.appendChild(el("span", "hero-pill", "接入 " + p.sources.length + " 个活跃新闻源"));
    if (p.topics && p.topics.highlight_count) {
      pills.appendChild(el("span", "hero-pill", "每日 " + p.topics.highlight_count + " 重点 + " + p.topics.appendix_limit + " 快讯"));
    }
    document.getElementById("footerUpdated").textContent = "站点构建于 " + p.generated_at + " (" + p.timezone + ")";
  }

  function renderReader() {
    const root = document.getElementById("readerRoot");
    root.textContent = "";
    const digests = state.payload ? state.payload.digests : [];
    if (!digests.length) {
      root.appendChild(el("div", "empty-state", "暂无已归档简报。"));
      return;
    }
    const d = digests[state.currentIdx];

    // Issue summary chips
    const metaBar = el("div", "issue-meta-bar");
    const statGroup = el("div", "stat-group");
    statGroup.appendChild(el("span", "stat-chip", "📅 " + d.date));
    statGroup.appendChild(el("span", "stat-chip", "重点 " + d.highlight_count + " 条"));
    statGroup.appendChild(el("span", "stat-chip", "快讯 " + d.brief_count + " 条"));
    statGroup.appendChild(el("span", "stat-chip", "覆盖 " + d.source_count + " 个来源"));
    metaBar.appendChild(statGroup);
    root.appendChild(metaBar);

    // Source filter chips
    if (d.sources && d.sources.length > 1) {
      const filters = el("div", "filter-chips");
      const allBtn = el("button", "filter-chip" + (state.sourceFilter === "" ? " active" : ""), "全部来源");
      allBtn.type = "button";
      allBtn.addEventListener("click", function () {
        state.sourceFilter = "";
        renderReader();
      });
      filters.appendChild(allBtn);
      d.sources.forEach(function (src) {
        const b = el("button", "filter-chip" + (state.sourceFilter === src ? " active" : ""), src);
        b.type = "button";
        b.addEventListener("click", function () {
          state.sourceFilter = state.sourceFilter === src ? "" : src;
          renderReader();
        });
        filters.appendChild(b);
      });
      root.appendChild(filters);
    }

    // Highlights
    const filteredHighlights = state.sourceFilter
      ? d.highlights.filter(function (h) { return h.source === state.sourceFilter; })
      : d.highlights;

    const hlHeading = el("div", "sec-title");
    hlHeading.appendChild(el("span", "", "今日重点"));
    hlHeading.appendChild(el("span", "sec-count", filteredHighlights.length + " 条"));
    root.appendChild(hlHeading);

    if (!filteredHighlights.length) {
      root.appendChild(el("div", "empty-state", "该来源在本期「今日重点」暂无条目，可查看下方「其他值得一读」。"));
    } else {
      const list = el("div", "card-list");
      filteredHighlights.forEach(function (h) {
        const card = el("article", "story-card");
        const top = el("div", "story-top");
        top.appendChild(el("span", "num-badge", h.num));
        if (h.source) top.appendChild(el("span", "pill-source", h.source));
        if (h.category) top.appendChild(el("span", "pill-cat", h.category));
        if (h.time) top.appendChild(el("span", "story-time", h.time));
        if (h.from_source) top.appendChild(el("span", "pill-warn", "来源摘要"));
        card.appendChild(top);

        const h3 = el("h3", "story-title");
        h3.appendChild(safeLink(h.url, h.title));
        card.appendChild(h3);

        if (h.analysis) {
          const p = el("p", "story-body");
          renderRichText(p, h.analysis);
          card.appendChild(p);
        }
        list.appendChild(card);
      });
      root.appendChild(list);
    }

    // Trend observation
    if (!state.sourceFilter && d.trend && d.trend.length) {
      const tHead = el("div", "sec-title");
      tHead.appendChild(el("span", "", "趋势观察"));
      root.appendChild(tHead);
      const tBox = el("div", "trend-box");
      d.trend.forEach(function (para) {
        const p = document.createElement("p");
        renderRichText(p, para);
        tBox.appendChild(p);
      });
      root.appendChild(tBox);
    }

    // Signals & Risks
    if (!state.sourceFilter && d.signals && d.signals.length) {
      const sHead = el("div", "sec-title");
      sHead.appendChild(el("span", "", "信号与风险"));
      root.appendChild(sHead);
      const sBox = el("div", "signal-box");
      const ul = document.createElement("ul");
      d.signals.forEach(function (sig) {
        const li = document.createElement("li");
        renderRichText(li, sig);
        ul.appendChild(li);
      });
      sBox.appendChild(ul);
      root.appendChild(sBox);
    }

    // Briefs
    if (d.briefs && d.briefs.length) {
      const bHead = el("div", "sec-title");
      bHead.appendChild(el("span", "", "其他值得一读"));
      const bCount = el("span", "sec-count", "");
      bHead.appendChild(bCount);
      root.appendChild(bHead);

      const searchInput = el("input", "brief-search");
      searchInput.type = "search";
      searchInput.placeholder = "筛选本期快讯标题或来源…";
      searchInput.value = state.briefQuery;
      root.appendChild(searchInput);

      const briefContainer = el("div", "");
      root.appendChild(briefContainer);

      function drawBriefs() {
        briefContainer.textContent = "";
        const q = state.briefQuery.trim().toLowerCase();
        const rows = d.briefs.filter(function (b) {
          if (state.sourceFilter && b.source !== state.sourceFilter) return false;
          if (!q) return true;
          return (b.title + " " + b.source).toLowerCase().includes(q);
        });
        bCount.textContent = rows.length + " 条";
        if (!rows.length) {
          briefContainer.appendChild(el("div", "empty-state", "没有匹配的快讯条目。"));
          return;
        }
        const box = el("div", "brief-box");
        rows.forEach(function (b) {
          const row = el("div", "brief-row");
          row.appendChild(el("span", "brief-arrow", "›"));
          const content = el("div", "brief-content");
          content.appendChild(safeLink(b.url, b.title));
          if (b.source) content.appendChild(el("span", "brief-src", b.source));
          row.appendChild(content);
          box.appendChild(row);
        });
        briefContainer.appendChild(box);
      }

      searchInput.addEventListener("input", function (e) {
        state.briefQuery = e.target.value;
        drawBriefs();
      });
      drawBriefs();
    }

    if (d.footer) {
      document.getElementById("footerMeta").textContent = d.footer;
    }
  }

  function renderArchive() {
    const root = document.getElementById("archiveRoot");
    const countEl = document.getElementById("archiveCount");
    root.textContent = "";
    const digests = state.payload ? state.payload.digests : [];
    const q = state.archiveQuery.trim().toLowerCase();

    const matched = [];
    digests.forEach(function (d, idx) {
      if (!q) {
        matched.push({ d: d, idx: idx, snippet: "" });
        return;
      }
      const chunks = [];
      d.highlights.forEach(function (h) { chunks.push(h.title + " " + h.analysis); });
      d.trend.forEach(function (t) { chunks.push(t); });
      d.signals.forEach(function (s) { chunks.push(s); });
      d.briefs.forEach(function (b) { chunks.push(b.title); });
      const hit = chunks.find(function (c) { return c.toLowerCase().includes(q); });
      if (hit || d.date.includes(q)) {
        const snippet = hit ? (hit.length > 96 ? hit.slice(0, 96) + "…" : hit) : "";
        matched.push({ d: d, idx: idx, snippet: snippet });
      }
    });

    countEl.textContent = q
      ? "找到 " + matched.length + " 期包含「" + state.archiveQuery.trim() + "」的简报"
      : "共归档 " + matched.length + " 期每日简报（点击任意一期立即阅读）";

    if (!matched.length) {
      root.appendChild(el("div", "empty-state", "没有找到匹配的历史简报，换个关键词试试。"));
      return;
    }

    matched.forEach(function (entry) {
      const btn = el("button", "archive-card");
      btn.type = "button";
      const top = el("div", "archive-date");
      top.appendChild(el("span", "", entry.d.date));
      top.appendChild(el("span", "archive-counts", entry.d.highlight_count + " 重点 · " + entry.d.brief_count + " 快讯"));
      btn.appendChild(top);
      btn.appendChild(el("div", "archive-headline", entry.d.headline));
      if (entry.snippet) {
        btn.appendChild(el("div", "archive-snippet", entry.snippet));
      }
      btn.addEventListener("click", function () {
        setIssueIndex(entry.idx, true);
        switchTab("reader");
        window.scrollTo({ top: 0, behavior: "smooth" });
      });
      root.appendChild(btn);
    });
  }

  function renderAbout() {
    const p = state.payload;
    const sourcesRoot = document.getElementById("sourcesRoot");
    const topicsRoot = document.getElementById("topicsRoot");
    sourcesRoot.textContent = "";
    topicsRoot.textContent = "";

    document.getElementById("sourcesCountLabel").textContent = p.sources.length + " 个来源";
    p.sources.forEach(function (s) {
      const tile = el("div", "source-tile");
      tile.appendChild(el("div", "source-name", s.name));
      const tags = el("div", "source-tags");
      tags.appendChild(el("span", "pill-source", s.lang));
      tags.appendChild(el("span", "pill-cat", s.category));
      tile.appendChild(tags);
      sourcesRoot.appendChild(tile);
    });

    const kws = (p.topics && p.topics.interest_keywords) || [];
    kws.forEach(function (kw) {
      topicsRoot.appendChild(el("span", "topic-pill", "#" + kw));
    });
  }

  function initFromData(payload) {
    state.payload = payload;
    renderHero();

    const select = document.getElementById("dateSelect");
    select.textContent = "";
    payload.digests.forEach(function (d) {
      const opt = document.createElement("option");
      opt.value = d.date;
      opt.textContent = d.date + "（" + d.highlight_count + " 重点）";
      select.appendChild(opt);
    });

    select.addEventListener("change", function () {
      const idx = payload.digests.findIndex(function (d) { return d.date === select.value; });
      if (idx >= 0) setIssueIndex(idx, true);
    });
    document.getElementById("prevBtn").addEventListener("click", function () {
      setIssueIndex(state.currentIdx + 1, true);
    });
    document.getElementById("nextBtn").addEventListener("click", function () {
      setIssueIndex(state.currentIdx - 1, true);
    });
    document.getElementById("archiveSearch").addEventListener("input", function (e) {
      state.archiveQuery = e.target.value;
      renderArchive();
    });

    // Honor #date=YYYY-MM-DD deep link
    let startIdx = 0;
    const match = /date=(\\d{4}-\\d{2}-\\d{2})/.exec(window.location.hash || "");
    if (match) {
      const found = payload.digests.findIndex(function (d) { return d.date === match[1]; });
      if (found >= 0) startIdx = found;
    }

    setIssueIndex(startIdx, false);
    renderArchive();
    renderAbout();
  }

  fetch("data/digests.json", { cache: "no-cache" })
    .then(function (r) {
      if (!r.ok) throw new Error("HTTP " + r.status);
      return r.json();
    })
    .then(initFromData)
    .catch(function (err) {
      const root = document.getElementById("readerRoot");
      root.textContent = "";
      root.appendChild(el("div", "empty-state", "加载简报数据失败：" + err.message));
    });
})();
</script>
</body>
</html>
"""


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="构建 GitHub Pages 静态新闻阅读站点")
    parser.add_argument("--output", default=str(ROOT / "site"), help="输出目录（默认 site/）")
    args = parser.parse_args(argv)
    summary = build_site(output_dir=Path(args.output))
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
