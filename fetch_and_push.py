"""
GitHub Actions 免费海外代抓脚本（双阶段省流版）

工作流程：
1. 在海外 GitHub Actions 环境抓取 https://linux.do/c/welfare/36 最新帖子标题（优先 JSON，失败回退 RSS）
2. 将标题列表 POST 到你的腾讯云监控站 /api/ingest/titles
3. 腾讯云执行本地去重 + 本地规则(0 Token) + DeepSeek 批量标题初筛，只返回高价值候选的 topic_id
4. 本脚本仅对这些候选 topic_id 拉取首楼纯 Markdown 正文，回传到 /api/ingest/bodies
5. 腾讯云完成 DeepSeek 正文精筛打分，并自动通过 PushPlus 微信公众号推送到手机
"""
from __future__ import annotations

import html
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from typing import Any, Optional

from curl_cffi import requests as cf_requests

CATEGORY_URL = os.getenv("LINUXDO_CATEGORY_URL", "https://linux.do/c/welfare/36").rstrip("/")
BASE_URL = "https://linux.do"
MONITOR_URL = os.getenv("MONITOR_URL", "").strip().rstrip("/")
INGEST_TOKEN = os.getenv("INGEST_TOKEN", "").strip()
LINUXDO_COOKIE = os.getenv("LINUXDO_COOKIE", "").strip()
MAX_TOPICS = int(os.getenv("MAX_TOPICS", "30"))

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": "https://linux.do/",
}
if LINUXDO_COOKIE:
    HEADERS["Cookie"] = LINUXDO_COOKIE


class _HTMLCleaner(HTMLParser):
    BLOCK_TAGS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "blockquote", "pre"}
    SKIP_TAGS = {"script", "style", "svg"}

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.skip = 0
        self.href: Optional[str] = None
        self.link_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS:
            self.skip += 1
            return
        if self.skip:
            return
        if t in self.BLOCK_TAGS:
            self.parts.append("\n")
        if t == "a":
            href = (dict(attrs).get("href") or "").strip()
            if href and not href.startswith("#") and not href.startswith("javascript:"):
                self.href = href
                self.link_buf = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS and self.skip:
            self.skip -= 1
            return
        if self.skip:
            return
        if t == "a" and self.href is not None:
            txt = "".join(self.link_buf).strip()
            self.parts.append(f"{txt} ({self.href})" if txt and self.href not in txt else self.href)
            self.href = None
            self.link_buf = []

    def handle_data(self, data: str) -> None:
        if self.skip:
            return
        if self.href is not None:
            self.link_buf.append(data)
        else:
            self.parts.append(data)


def clean_text(text: str, max_chars: int = 0) -> str:
    s = html.unescape(text or "")
    s = re.sub(r"data:image/[^;]+;base64,[A-Za-z0-9+/=]+", "[图片]", s)
    s = re.sub(r"!\[[^\]]*\]\(upload://[^)]+\)", "[图片]", s)
    s = re.sub(r"\n{3,}", "\n\n", s).strip()
    if max_chars > 0 and len(s) > max_chars:
        s = s[:max_chars].rstrip() + "\n...(正文过长已截断)"
    return s


def html_to_text(raw_html: str) -> str:
    p = _HTMLCleaner()
    p.feed(raw_html or "")
    p.close()
    return clean_text("".join(p.parts))


def extract_topic_id(url: str) -> Optional[int]:
    m = re.search(r"/t/(?:[^/]+/)?(\d+)", url or "")
    return int(m.group(1)) if m else None


def fetch_topics(session: cf_requests.Session) -> tuple[list[dict[str, Any]], str]:
    errors: list[str] = []

    # 1. 优先尝试 Discourse JSON
    try:
        r = session.get(f"{CATEGORY_URL}.json", headers={**HEADERS, "Accept": "application/json"}, timeout=20)
        if r.status_code == 200 and r.text.lstrip().startswith("{"):
            data = r.json()
            users = {int(u["id"]): u.get("username", "") for u in (data.get("users") or []) if "id" in u}
            topics = []
            for item in ((data.get("topic_list") or {}).get("topics") or [])[:MAX_TOPICS]:
                tid = item.get("id")
                title = (item.get("title") or "").strip()
                if not tid or not title:
                    continue
                slug = item.get("slug") or "topic"
                posters = item.get("posters") or []
                author = users.get(posters[0].get("user_id"), "") if posters and isinstance(posters[0], dict) else ""
                tags = [t.get("name", "") if isinstance(t, dict) else str(t) for t in (item.get("tags") or [])]
                topics.append(
                    {
                        "topic_id": int(tid),
                        "title": html.unescape(title),
                        "url": f"{BASE_URL}/t/{slug}/{tid}",
                        "author": author,
                        "tags": [t for t in tags if t],
                        "created_at": item.get("created_at") or "",
                        "pinned": bool(item.get("pinned") or item.get("pinned_globally")),
                        "closed": bool(item.get("closed") or item.get("archived")),
                        "rss_snippet": "",
                    }
                )
            return topics, "ga_json"
        errors.append(f"json HTTP {r.status_code}")
    except Exception as exc:
        errors.append(f"json err: {exc}")

    # 2. 回退 Discourse RSS
    try:
        r = session.get(f"{CATEGORY_URL}.rss", headers={**HEADERS, "Accept": "application/rss+xml"}, timeout=20)
        if r.status_code == 200 and "<rss" in r.text:
            root = ET.fromstring(r.text[r.text.find("<rss") :])
            dc_ns = "{http://purl.org/dc/elements/1.1/}"
            topics = []
            for item in root.findall(".//item")[:MAX_TOPICS]:
                title = (item.findtext("title") or "").strip()
                link = (item.findtext("link") or "").strip()
                tid = extract_topic_id(link)
                if not tid or not title:
                    continue
                creator = (item.findtext(f"{dc_ns}creator") or "").strip().lstrip("@")
                cats = [(c.text or "").strip() for c in item.findall("category") if (c.text or "").strip() not in ("", "福利羊毛")]
                snippet = html_to_text(item.findtext("description") or "")
                topics.append(
                    {
                        "topic_id": tid,
                        "title": html.unescape(title),
                        "url": link,
                        "author": creator,
                        "tags": cats,
                        "created_at": item.findtext("pubDate") or "",
                        "pinned": False,
                        "closed": False,
                        "rss_snippet": snippet,
                    }
                )
            return topics, "ga_rss"
        errors.append(f"rss HTTP {r.status_code}")
    except Exception as exc:
        errors.append(f"rss err: {exc}")

    raise RuntimeError(f"抓取 linux.do 失败: {' | '.join(errors)}")


def fetch_body(session: cf_requests.Session, topic_id: int, max_chars: int, fallback: str = "") -> dict[str, Any]:
    # 1. 优先 /raw/{id}/1 纯 Markdown
    try:
        r = session.get(f"{BASE_URL}/raw/{topic_id}/1", headers={**HEADERS, "Accept": "text/plain"}, timeout=20)
        if r.status_code == 200 and not r.text.lstrip().startswith("<!DOCTYPE"):
            cleaned = clean_text(r.text, max_chars=max_chars)
            if cleaned:
                return {"topic_id": topic_id, "body": cleaned, "source": "ga_raw_md", "error": ""}
    except Exception:
        pass

    # 2. 回退 /t/{id}.json
    try:
        r = session.get(f"{BASE_URL}/t/{topic_id}.json", headers={**HEADERS, "Accept": "application/json"}, timeout=20)
        if r.status_code == 200 and r.text.lstrip().startswith("{"):
            posts = ((r.json().get("post_stream") or {}).get("posts")) or []
            if posts:
                raw_md = posts[0].get("raw")
                text = clean_text(raw_md, max_chars=max_chars) if raw_md else clean_text(html_to_text(posts[0].get("cooked") or ""), max_chars=max_chars)
                if text:
                    return {"topic_id": topic_id, "body": text, "source": "ga_topic_json", "error": ""}
    except Exception:
        pass

    if fallback:
        return {"topic_id": topic_id, "body": clean_text(fallback, max_chars=max_chars), "source": "ga_rss_snippet", "error": ""}

    return {"topic_id": topic_id, "body": "", "source": "", "error": "无法抓取正文（可能需登录或触发CF）"}


def post_json(url: str, payload: dict[str, Any], timeout: int = 90) -> tuple[int, str]:
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body_bytes,
        headers={
            "X-Ingest-Token": INGEST_TOKEN,
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "linuxdo-ai-fetcher/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        return int(exc.code), err_body


def main() -> None:
    if not MONITOR_URL or not INGEST_TOKEN:
        print("ERROR: 请在 GitHub Repository Secrets 中配置 MONITOR_URL 和 INGEST_TOKEN", file=sys.stderr)
        sys.exit(1)

    with cf_requests.Session(impersonate="chrome") as session:
        topics, method = fetch_topics(session)
        print(f"[阶段1] 通过 {method} 成功抓取 {len(topics)} 条福利羊毛标题", flush=True)

        snippet_map = {t["topic_id"]: t.get("rss_snippet", "") for t in topics}

        # 上报标题列表到腾讯云，由腾讯云执行去重 + 规则 + DeepSeek 批量初筛
        status1, text1 = post_json(
            f"{MONITOR_URL}/api/ingest/titles",
            {"fetch_method": method, "topics": topics},
            timeout=90,
        )
        if status1 != 200:
            print(f"ERROR: 上报标题失败 HTTP {status1}: {text1}", file=sys.stderr)
            sys.exit(1)

        data1 = json.loads(text1).get("data") or {}
        print(f"[阶段1结果] {data1.get('message')}", flush=True)
        need_ids: list[int] = data1.get("need_body_ids") or []
        log_id = data1.get("log_id")
        max_chars = int(data1.get("max_content_chars") or 2200)

        if not need_ids:
            print("[完成] 无高价值候选需读正文，本轮零正文抓取结束。", flush=True)
            return

        print(f"[阶段2] 仅拉取 {len(need_ids)} 条高价值候选正文: {need_ids}", flush=True)
        bodies = []
        for idx, tid in enumerate(need_ids):
            if idx > 0:
                time.sleep(random.uniform(0.8, 1.6))
            bodies.append(fetch_body(session, int(tid), max_chars=max_chars, fallback=snippet_map.get(int(tid), "")))

        status2, text2 = post_json(
            f"{MONITOR_URL}/api/ingest/bodies",
            {"log_id": log_id, "bodies": bodies},
            timeout=120,
        )
        if status2 != 200:
            print(f"ERROR: 上报正文失败 HTTP {status2}: {text2}", file=sys.stderr)
            sys.exit(1)

        data2 = json.loads(text2).get("data") or {}
        print(f"[阶段2结果] {data2.get('message')}", flush=True)


if __name__ == "__main__":
    main()
