# -*- coding: utf-8 -*-
"""问答型语料采集器。

数据来源分为两类：
1. Stack Exchange 官方 API，直接返回结构化问答，自带采纳标记、投票数与内容许可。
2. 中文技术问答站，经列表页发现详情页后解析问题与最佳答案。

输出统一的 QA 卡片：YAML frontmatter 承载结构化字段，正文为问题与答案的 Markdown。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
import time
from datetime import datetime, timezone
from html import unescape
from pathlib import Path
from urllib.parse import urljoin

import httpx
import yaml
from bs4 import BeautifulSoup, NavigableString, Tag

BASE_DIR = Path(__file__).resolve().parent
RAW_DIR = BASE_DIR / "raw"
MANIFEST = RAW_DIR / "manifest.jsonl"
SEEN_URLS = BASE_DIR / "_seen_urls.txt"
SEEN_HASHES = BASE_DIR / "_seen_hashes.txt"
SE_API = "https://api.stackexchange.com/2.3"

sys.path.insert(0, str(BASE_DIR.parent))
from image_utils import ImageStore, localize_images  # noqa: E402

BLOCK_TAGS = {
    "p", "div", "section", "article", "blockquote",
    "ul", "ol", "table", "figure", "figcaption", "dl", "dd", "dt",
}

# 中文问答社区存在代理商软文，命中下列特征的内容不纳入语料
SPAM_PATTERN = re.compile(r"代理商|返佣|折扣码|优惠券|加微信|点击领取|联系客服|限时优惠|扫码")


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def fmt_date(ts) -> str | None:
    """把秒级时间戳转成日期字符串。"""
    if not ts:
        return None
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d")
    except (ValueError, OSError, TypeError):
        return None


def yaml_value(value) -> str:
    """把 Python 值渲染成 YAML 标量，字符串统一用 JSON 双引号形式转义。"""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(yaml_value(v) for v in value) + "]"
    return json.dumps(str(value), ensure_ascii=False)


def chunks(items: list, size: int):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def load_set(path: Path) -> set[str]:
    if path.exists():
        return set(line for line in path.read_text(encoding="utf-8").splitlines() if line)
    return set()


def append_line(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(text + "\n")


def html_to_md(root) -> str:
    """把 HTML 片段转成保留代码块的 Markdown 文本。"""
    parts: list[str] = []

    def walk(node) -> None:
        if isinstance(node, NavigableString):
            parts.append(str(node).replace("\xa0", " "))
            return
        if not isinstance(node, Tag):
            return
        name = node.name
        if name in ("script", "style", "noscript"):
            return
        if name == "pre":
            code = node.get_text().strip("\n")
            if code:
                parts.append("\n```\n" + code + "\n```\n")
            return
        if name == "code":
            parts.append("`" + node.get_text() + "`")
            return
        if name == "br":
            parts.append("\n")
            return
        if name == "img":
            src = (node.get("src") or node.get("data-src") or "").strip()
            if src:
                alt = node.get("alt") or ""
                parts.append(f"\n![{alt}]({src})\n")
            return
        if name == "hr":
            parts.append("\n")
            return
        if name == "a":
            text = node.get_text(" ", strip=True)
            href = (node.get("href") or "").strip()
            if text and href.startswith("http"):
                parts.append(f"[{text}]({href})")
            elif text:
                parts.append(text)
            return
        if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
            parts.append("\n" + "#" * int(name[1]) + " " + node.get_text(" ", strip=True) + "\n")
            return
        if name == "li":
            parts.append("\n- ")
            for child in node.children:
                walk(child)
            return
        if name == "tr":
            cells = [c.get_text(" ", strip=True) for c in node.find_all(["td", "th"])]
            if cells:
                parts.append("\n| " + " | ".join(cells) + " |")
            return
        is_block = name in BLOCK_TAGS
        if is_block:
            parts.append("\n")
        for child in node.children:
            walk(child)
        if is_block:
            parts.append("\n")

    walk(root)
    text = "".join(parts)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def render_card(meta: dict, question_md: str, answer_md: str) -> str:
    frontmatter = "\n".join(f"{key}: {yaml_value(val)}" for key, val in meta.items())
    return (
        "---\n"
        f"{frontmatter}\n"
        "---\n\n"
        "## 问题\n\n"
        f"{question_md}\n\n"
        "## 答案\n\n"
        f"{answer_md}\n"
    )


class Store:
    """负责去重、写盘与清单维护。"""

    def __init__(self, image_store=None):
        self.seen_urls = load_set(SEEN_URLS)
        self.seen_hashes = load_set(SEEN_HASHES)
        self.image_store = image_store
        RAW_DIR.mkdir(parents=True, exist_ok=True)

    def save(self, source_name: str, qid: str, meta: dict,
             question_md: str, answer_md: str) -> bool:
        url = meta.get("source_url")
        if url and url in self.seen_urls:
            return False
        path = RAW_DIR / source_name / f"{qid}.md"
        if path.exists():
            return False
        if self.image_store is not None:
            question_md, a1 = localize_images(
                question_md, self.image_store, referer=url, card_path=path)
            answer_md, a2 = localize_images(
                answer_md, self.image_store, referer=url, card_path=path)
            assets = sorted(set(a1 + a2))
            if assets:
                meta["assets"] = assets
        content = render_card(meta, question_md, answer_md)
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        if digest in self.seen_hashes:
            return False

        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

        if url:
            self.seen_urls.add(url)
            append_line(SEEN_URLS, url)
        self.seen_hashes.add(digest)
        append_line(SEEN_HASHES, digest)

        record = {"file": str(path.relative_to(BASE_DIR)), "content_hash": digest}
        record.update(meta)
        append_line(MANIFEST, json.dumps(record, ensure_ascii=False))
        return True


# ---------------------------------------------------------------------------
# Stack Exchange
# ---------------------------------------------------------------------------

class StackExchangeCollector:
    def __init__(self, client: httpx.Client, cfg: dict, global_cfg: dict, store: Store):
        self.client = client
        self.cfg = cfg
        self.global_cfg = global_cfg
        self.store = store
        self.interval = float(global_cfg["request_interval"])
        self.quota_left = None
        self._label_pools: dict[str, dict[str, float]] = {}

    def request(self, path: str, params: dict) -> dict:
        for _ in range(4):
            resp = self.client.get(SE_API + path, params=params)
            resp.raise_for_status()
            data = resp.json()
            if "quota_remaining" in data:
                self.quota_left = data["quota_remaining"]
            if data.get("backoff"):
                wait = float(data["backoff"]) + 1
                print(f"  [限流] 等待 {wait:.0f} 秒")
                time.sleep(wait)
                continue
            if data.get("error_id"):
                raise RuntimeError(f"Stack Exchange API 报错：{data.get('error_message')}")
            return data
        raise RuntimeError("Stack Exchange API 连续限流，放弃本次请求")

    def collect_site(self, site_cfg: dict, limit: int | None, dry_run: bool = False) -> int:
        site = site_cfg["site"]
        lang = site_cfg.get("lang", "en")
        mode = site_cfg.get("filter", "none")
        pages = int(site_cfg.get("pages", 10))
        print(f"[SE] {site} 开始采集，模式={mode}，拉取页数={pages}")

        # 第一轮：按站点模式拉取候选问题元数据，暂不取正文
        questions: dict[int, dict] = {}
        if mode == "title":
            queries = site_cfg.get("title_queries", [])
            page_size = int(site_cfg.get("title_page_size", 40))
            for query in queries:
                data = self.request("/search/advanced", {
                    "site": site,
                    "title": query,
                    "sort": "votes",
                    "order": "desc",
                    "pagesize": min(page_size, 100),
                    "filter": "default",
                })
                added = 0
                for item in data.get("items", []):
                    if not item.get("is_answered"):
                        continue
                    questions[item["question_id"]] = item
                    added += 1
                print(f"  概念 {query}：新增 {added} 条，累计候选 {len(questions)}")
                time.sleep(self.interval)
        else:
            for page in range(1, pages + 1):
                data = self.request("/questions", {
                    "site": site,
                    "sort": "votes",
                    "order": "desc",
                    "pagesize": 100,
                    "page": page,
                    "filter": "default",
                })
                items = data.get("items", [])
                if not items:
                    break
                for item in items:
                    if item.get("score", 0) < int(self.cfg["min_question_score"]):
                        continue
                    if not item.get("is_answered"):
                        continue
                    questions[item["question_id"]] = item
                print(f"  第 {page} 页：累计候选问题 {len(questions)}")
                if not data.get("has_more"):
                    break
                time.sleep(self.interval)

        if not questions:
            return 0

        # 第二轮：按站点模式筛选
        score_map: dict[int, float] = {}
        if mode == "soft":
            weights = self.get_label_pool(site)
            threshold = float(self.cfg["soft_filter"]["threshold"])
            scored = [(self.soft_score(item.get("tags", []), weights), qid)
                      for qid, item in questions.items()]
            if dry_run:
                self.report_distribution(scored, threshold, questions)
                return 0
            score_map = {qid: score for score, qid in scored}
            keep_ids = [qid for score, qid in scored if score >= threshold]
            print(f"  软标签筛选：{len(questions)} -> {len(keep_ids)} 条（阈值 {threshold}）")
        elif mode == "title":
            if dry_run:
                print(f"  标题匹配模式，候选 {len(questions)} 条，示例：")
                for qid in list(questions)[:30]:
                    item = questions[qid]
                    tags = ",".join(item.get("tags", [])[:3])
                    print(f"    [{tags}] {item.get('title', '')}")
                return 0
            keep_ids = list(questions.keys())
            print(f"  标题匹配模式，候选 {len(keep_ids)} 条全部保留")
        else:
            if dry_run:
                print(f"  不筛选模式，候选 {len(questions)} 条")
                return 0
            keep_ids = list(questions.keys())

        if not keep_ids:
            return 0

        # 第三轮：批量取问题正文
        bodies = self.fetch_bodies(site, keep_ids)

        # 第四轮：批量取答案
        answers_by_question: dict[int, list] = {}
        for chunk in chunks(keep_ids, 50):
            joined = ";".join(str(qid) for qid in chunk)
            page = 1
            while page <= 2:
                data = self.request(f"/questions/{joined}/answers", {
                    "site": site,
                    "filter": "withbody",
                    "pagesize": 100,
                    "page": page,
                    "sort": "votes",
                    "order": "desc",
                })
                for ans in data.get("items", []):
                    answers_by_question.setdefault(ans["question_id"], []).append(ans)
                if not data.get("has_more"):
                    break
                page += 1
            time.sleep(self.interval)

        written = 0
        for qid in keep_ids:
            if limit is not None and written >= limit:
                break
            question = questions[qid]
            answer = self.pick_answer(answers_by_question.get(qid, []))
            if not answer:
                continue

            question_md = html_to_md(BeautifulSoup(bodies.get(qid, ""), "lxml"))
            answer_md = html_to_md(BeautifulSoup(answer.get("body", ""), "lxml"))
            if len(question_md) < int(self.global_cfg["min_question_chars"]):
                continue
            if len(answer_md) < int(self.global_cfg["min_answer_chars"]):
                continue
            answer_md = self.truncate(answer_md)

            meta = {
                "source_type": "qa",
                "source_name": f"stackexchange:{site}",
                "source_url": question.get("link"),
                "question_id": str(qid),
                "question": question.get("title", ""),
                "lang": lang,
                "accepted": bool(answer.get("is_accepted")),
                "answer_score": answer.get("score"),
                "question_score": question.get("score"),
                "answer_count": question.get("answer_count"),
                "tags": question.get("tags", []),
                "author": (answer.get("owner") or {}).get("display_name"),
                "license": answer.get("content_license") or question.get("content_license"),
                "published_at": fmt_date(question.get("creation_date")),
                "fetched_at": now_iso(),
            }
            if mode == "soft":
                meta["soft_score"] = round(score_map.get(qid, 0.0), 3)
            if self.store.save(f"stackexchange/{site}", str(qid), meta, question_md, answer_md):
                written += 1

        print(f"[SE] {site} 写入 {written} 条，配额剩余 {self.quota_left}")
        return written

    def fetch_bodies(self, site: str, ids: list[int]) -> dict[int, str]:
        """批量拉取问题正文，每次最多 100 个问题。"""
        bodies: dict[int, str] = {}
        for chunk in chunks(ids, 100):
            joined = ";".join(str(qid) for qid in chunk)
            data = self.request(f"/questions/{joined}", {
                "site": site,
                "filter": "withbody",
                "pagesize": 100,
            })
            for item in data.get("items", []):
                bodies[item["question_id"]] = item.get("body", "")
            time.sleep(self.interval)
        return bodies

    def get_label_pool(self, site: str) -> dict[str, float]:
        """通过 related 与 tags 端点自动扩展标签池，按问题数量对数归一化为权重。"""
        if site in self._label_pools:
            return self._label_pools[site]

        soft = self.cfg["soft_filter"]
        seeds = soft["seed_tags"]
        exclude = set(soft.get("exclude_tags") or [])
        counts: dict[str, int] = {}
        seed_hits: dict[str, int] = {}

        for seed in seeds:
            data = self.request(f"/tags/{seed}/related", {"site": site, "pagesize": 100})
            for item in data.get("items", []):
                name = item["name"]
                if name in exclude:
                    continue
                counts[name] = max(counts.get(name, 0), int(item.get("count", 0)))
                seed_hits[name] = seed_hits.get(name, 0) + 1
            time.sleep(self.interval)

        try:
            data = self.request("/tags/" + ";".join(seeds) + "/info",
                                {"site": site, "pagesize": 100})
            for item in data.get("items", []):
                name = item["name"]
                if name in exclude:
                    continue
                counts[name] = max(counts.get(name, 0), int(item.get("count", 0)))
                seed_hits[name] = max(seed_hits.get(name, 0), len(seeds))
        except httpx.HTTPStatusError as exc:
            print(f"  种子标签信息查询失败，按已有结果继续：{exc.response.status_code}")

        # 只保留被多个种子共同关联的标签，剔除仅与单一标签共现的泛化标签
        counts = {name: cnt for name, cnt in counts.items() if seed_hits.get(name, 0) >= 2}

        # related 未必包含全部种子，缺失的种子按最高权重补入
        max_existing = max(counts.values()) if counts else 1
        for seed in seeds:
            if seed not in counts and seed not in exclude:
                counts[seed] = max_existing

        max_count = max(counts.values()) if counts else 1
        weights = {name: math.log1p(cnt) / math.log1p(max_count)
                   for name, cnt in counts.items()}
        self._label_pools[site] = weights
        top = sorted(weights.items(), key=lambda kv: kv[1], reverse=True)[:25]
        print(f"  标签池构建完成：{len(weights)} 个标签，最高权重标签问题数 {max_count}")
        print("  标签池前 25：" + ", ".join(name for name, _ in top))
        return weights

    @staticmethod
    def soft_score(tags: list[str], weights: dict[str, float]) -> float:
        """命中标签的权重和除以标签数量的平方根，避免标签堆砌拉高得分。"""
        if not tags:
            return 0.0
        hits = [weights[name] for name in tags if name in weights]
        if not hits:
            return 0.0
        return sum(hits) / math.sqrt(len(tags))

    @staticmethod
    def report_distribution(scored: list[tuple[float, int]], threshold: float,
                            questions: dict[int, dict]) -> None:
        values = sorted(score for score, _ in scored)
        total = len(values)
        print(f"  分数分布：样本 {total} 条，最小 {values[0]:.2f}，"
              f"中位 {values[total // 2]:.2f}，最大 {values[-1]:.2f}")
        for cut in (0.20, 0.25, 0.30, 0.35, 0.40, 0.50):
            passed = sum(1 for value in values if value >= cut)
            print(f"    阈值 {cut:.2f} 通过 {passed} 条（{passed / total * 100:.1f}%）")

        passed_pairs = sorted([(score, qid) for score, qid in scored if score >= threshold],
                              reverse=True)
        print(f"  当前阈值 {threshold} 通过 {len(passed_pairs)} 条，前 30 条示例：")
        for score, qid in passed_pairs[:30]:
            item = questions.get(qid, {})
            tags = ",".join(item.get("tags", [])[:3])
            print(f"    {score:.2f} [{tags}] {item.get('title', '')}")

    def pick_answer(self, answers: list) -> dict | None:
        """优先返回被采纳且正文合格的首个答案，否则返回最高分合格答案。"""
        min_chars = int(self.global_cfg["min_answer_chars"])
        min_score = int(self.cfg["min_answer_score"])
        for ans in answers:
            if ans.get("is_accepted"):
                body = html_to_md(BeautifulSoup(ans.get("body", ""), "lxml"))
                if len(body) >= min_chars:
                    return ans
        for ans in answers:
            if ans.get("score", 0) < min_score:
                continue
            body = html_to_md(BeautifulSoup(ans.get("body", ""), "lxml"))
            if len(body) >= min_chars:
                return ans
        return None

    def truncate(self, text: str) -> str:
        limit = int(self.global_cfg["max_answer_chars"])
        if len(text) <= limit:
            return text
        return text[:limit].rstrip() + "\n\n（原文超过长度上限，已截断）"


# ---------------------------------------------------------------------------
# 中文问答站
# ---------------------------------------------------------------------------

class ChineseQACollector:
    def __init__(self, client: httpx.Client, cfg: dict, global_cfg: dict, store: Store):
        self.client = client
        self.cfg = cfg
        self.global_cfg = global_cfg
        self.store = store
        self.interval = float(global_cfg["request_interval"])

    def collect_site(self, site_cfg: dict, limit: int | None) -> int:
        name = site_cfg["name"]
        pattern = re.compile(site_cfg["item_pattern"])
        base_url = site_cfg["base_url"]
        print(f"[CN] {name} 开始采集")

        detail_urls: list[str] = []
        for url_template in site_cfg["list_urls"]:
            has_paging = "{page}" in url_template
            page = 1
            while True:
                list_url = url_template.format(page=page)
                html = self.fetch(list_url)
                if not html:
                    break
                found = 0
                if site_cfg.get("list_type") == "rss":
                    for link in re.findall(r"<link>\s*([^<]+?)\s*</link>", html):
                        link = unescape(link)
                        if pattern.search(link):
                            detail_urls.append(link)
                            found += 1
                else:
                    soup = BeautifulSoup(html, "lxml")
                    for anchor in soup.find_all("a", href=True):
                        href = anchor["href"].split("?")[0]
                        if pattern.match(href):
                            detail_urls.append(urljoin(base_url, href))
                            found += 1
                detail_urls = list(dict.fromkeys(detail_urls))
                print(f"  列表 {list_url}：新增 {found} 个链接，累计 {len(detail_urls)}")
                if found == 0 or not has_paging or page >= int(site_cfg["pages"]):
                    break
                page += 1
                time.sleep(self.interval)
            time.sleep(self.interval)

        written = 0
        for url in detail_urls:
            if limit is not None and written >= limit:
                break
            if url in self.store.seen_urls:
                continue
            html = self.fetch(url)
            if not html:
                continue
            card = self.parse_detail(name, url, html)
            time.sleep(self.interval)
            if not card:
                continue
            meta, question_md, answer_md = card
            if self.is_spam(f"{question_md}\n{answer_md}"):
                print(f"  跳过疑似推广内容：{url}")
                continue
            qid = meta["question_id"]
            if self.store.save(name, qid, meta, question_md, answer_md):
                written += 1

        print(f"[CN] {name} 写入 {written} 条")
        return written

    def fetch(self, url: str) -> str | None:
        try:
            resp = self.client.get(url)
            resp.raise_for_status()
            return resp.text
        except httpx.HTTPError as exc:
            print(f"  请求失败 {url}: {exc}")
            return None

    def parse_detail(self, name: str, url: str, html: str):
        soup = BeautifulSoup(html, "lxml")
        if name == "cnblogs_qa":
            return self.parse_cnblogs(url, soup)
        if name == "aliyun_ask":
            return self.parse_aliyun(url, soup)
        if name == "oschina_qa":
            return self.parse_oschina(url, soup)
        return None

    def base_meta(self, source_name: str, url: str) -> dict:
        return {
            "source_type": "qa",
            "source_name": source_name,
            "source_url": url,
            "lang": "zh",
            "fetched_at": now_iso(),
        }

    def parse_cnblogs(self, url: str, soup: BeautifulSoup):
        title_node = soup.select_one("#q_title a") or soup.select_one("#q_title")
        question_node = soup.select_one("#qes_content")
        if not title_node or not question_node:
            return None

        question_md = html_to_md(question_node)
        if len(question_md) < int(self.global_cfg["min_question_chars"]):
            return None

        accepted = False
        answer_md = ""
        answer_author = None
        answer_score = None

        best = soup.select_one("#panelBestAnswer .qitem_best_answer_inner")
        if best:
            body = best.select_one(".q_content")
            if body:
                answer_md = html_to_md(body)
                accepted = True
                author_node = best.select_one(".answer_author a.bluelink")
                answer_author = author_node.get_text(strip=True) if author_node else None
                score_node = best.select_one(".q_diggbury_count")
                answer_score = self.parse_int(score_node.get_text(strip=True) if score_node else None)

        if len(answer_md) < int(self.global_cfg["min_answer_chars"]):
            answer_md = ""
            for item in soup.select("#panelAnswerList .q_answeritem"):
                body = item.select_one(".q_content")
                if not body:
                    continue
                candidate = html_to_md(body)
                if len(candidate) < int(self.global_cfg["min_answer_chars"]):
                    continue
                answer_md = candidate
                author_node = item.select_one(".answer_author a.bluelink")
                answer_author = author_node.get_text(strip=True) if author_node else None
                score_node = item.select_one(".q_diggbury_count")
                answer_score = self.parse_int(score_node.get_text(strip=True) if score_node else None)
                accepted = False
                break

        if not answer_md:
            return None

        meta = self.base_meta("cnblogs_qa", url)
        meta.update({
            "question_id": self.extract_id(url, r"/q/(\d+)"),
            "question": title_node.get_text(" ", strip=True),
            "accepted": accepted,
            "answer_score": answer_score,
            "tags": [a.get_text(strip=True) for a in soup.select("#d_tag a")],
            "author": answer_author,
            "license": "博客园博问用户原创",
            "published_at": None,
        })
        return meta, question_md, self.truncate(answer_md)

    def parse_aliyun(self, url: str, soup: BeautifulSoup):
        title_node = soup.select_one(".question-title h1")
        question_node = soup.select_one(".question-description")
        if not title_node or not question_node:
            return None

        question_md = html_to_md(question_node)
        if len(question_md) < int(self.global_cfg["min_question_chars"]):
            return None

        answer_md = ""
        answer_author = None
        published_at = None
        for item in soup.select("#question-detail .answer-list li.answer-item"):
            body = item.select_one(".respond-content")
            if not body:
                continue
            candidate = html_to_md(body)
            if len(candidate) < int(self.global_cfg["min_answer_chars"]):
                continue
            answer_md = candidate
            author_node = item.select_one(".respondent-nickname a") or item.select_one(".respondent-nickname")
            answer_author = author_node.get_text(strip=True) if author_node else None
            published_at = (item.get("data-time") or "")[:10] or None
            break

        if not answer_md:
            return None

        meta = self.base_meta("aliyun_ask", url)
        meta.update({
            "question_id": self.extract_id(url, r"/ask/(\d+)"),
            "question": title_node.get_text(" ", strip=True),
            "accepted": False,
            "answer_score": None,
            "tags": [],
            "author": answer_author,
            "license": "阿里云开发者社区用户原创",
            "published_at": published_at,
        })
        return meta, question_md, self.truncate(answer_md)

    def parse_oschina(self, url: str, soup: BeautifulSoup):
        title_node = soup.select_one(".article-title") or soup.select_one("h1")
        body_node = soup.select_one("#articleContent")
        if not title_node or not body_node:
            return None

        question_md = html_to_md(body_node)
        if len(question_md) < int(self.global_cfg["min_question_chars"]):
            return None

        answer_md = ""
        answer_author = None
        answer_score = None
        accepted = False
        for item in soup.select('div[id^="answer_"]'):
            body = item.select_one(".answer-content-wrap")
            if not body:
                continue
            candidate = html_to_md(body)
            if len(candidate) < int(self.global_cfg["min_answer_chars"]):
                continue
            answer_md = candidate
            score_node = item.select_one(".vote-count")
            answer_score = self.parse_int(score_node.get_text(strip=True) if score_node else None)
            best_node = item.select_one(".best-answer")
            accepted = bool(best_node and best_node.get_text(strip=True))
            author_node = item.select_one(".answer-author, .user-name, a[href*='/u/']")
            answer_author = author_node.get_text(strip=True) if author_node else None
            break

        if not answer_md:
            return None

        meta = self.base_meta("oschina_qa", url)
        meta.update({
            "question_id": self.extract_id(url, r"/question/\d+_(\d+)"),
            "question": title_node.get_text(" ", strip=True),
            "accepted": accepted,
            "answer_score": answer_score,
            "tags": [],
            "author": answer_author,
            "license": "开源中国用户原创",
            "published_at": None,
        })
        return meta, question_md, self.truncate(answer_md)

    def truncate(self, text: str) -> str:
        limit = int(self.global_cfg["max_answer_chars"])
        if len(text) <= limit:
            return text
        return text[:limit].rstrip() + "\n\n（原文超过长度上限，已截断）"

    @staticmethod
    def extract_id(url: str, pattern: str) -> str:
        match = re.search(pattern, url)
        return match.group(1) if match else hashlib.md5(url.encode()).hexdigest()[:12]

    @staticmethod
    def is_spam(text: str) -> bool:
        if SPAM_PATTERN.search(text):
            return True
        if text.count("](") > 10:
            return True
        return False

    @staticmethod
    def parse_int(text: str | None) -> int | None:
        if not text:
            return None
        try:
            return int(text.strip())
        except ValueError:
            return None


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Discourse 论坛
# ---------------------------------------------------------------------------

class DiscourseCollector:
    """采集 Discourse 论坛中已标记采纳答案的主题。

    Discourse 的采纳标记位于帖子级别，即某个帖子的 accepted_answer 为 true，
    主题级别只提供 has_accepted_answer 布尔值。因此列表接口用于筛选已解决主题，
    详情接口用于定位具体被采纳的回复。
    """

    def __init__(self, client: httpx.Client, cfg: dict, global_cfg: dict, store: Store):
        self.client = client
        self.cfg = cfg
        self.global_cfg = global_cfg
        self.store = store
        self.interval = float(cfg.get("request_interval", 1.5))

    def fetch_json(self, url: str):
        for attempt in range(3):
            try:
                resp = self.client.get(url)
            except httpx.HTTPError:
                time.sleep(self.interval * 2)
                continue
            time.sleep(self.interval)
            if resp.status_code == 429:
                time.sleep(10 * (attempt + 1))
                continue
            if resp.status_code != 200:
                return None
            try:
                return resp.json()
            except ValueError:
                return None
        return None

    def collect_site(self, site_cfg: dict, limit: int | None) -> int:
        name = site_cfg["name"]
        base = site_cfg["base_url"].rstrip("/")
        max_topics = int(site_cfg.get("max_topics", 100))
        pages = int(site_cfg.get("pages", 8))
        print(f"[{name}] 开始采集 {base}")

        solved: list[dict] = []
        for page in range(pages):
            data = self.fetch_json(f"{base}/latest.json?page={page}")
            if not data:
                break
            topics = data.get("topic_list", {}).get("topics", [])
            if not topics:
                break
            for topic in topics:
                if topic.get("has_accepted_answer"):
                    solved.append(topic)
            if len(solved) >= max_topics:
                break

        print(f"[{name}] 已解决主题 {len(solved)} 个")
        written = 0
        for topic in solved:
            if limit is not None and written >= limit:
                break
            tid = topic["id"]
            data = self.fetch_json(f"{base}/t/{tid}.json")
            if not data:
                continue
            posts = data.get("post_stream", {}).get("posts", [])
            op = next((p for p in posts if p.get("post_number") == 1), None)
            answer = next((p for p in posts if p.get("accepted_answer")), None)
            if not op or not answer:
                continue

            locale = (data.get("locale") or "").lower()
            if locale and not (locale.startswith("en") or locale.startswith("zh")):
                continue
            title = data.get("title") or topic.get("title", "")
            if not re.search(r"[\u4e00-\u9fa5]", title) and re.search(
                r"[àâäéèêëîïôöùûüçñãõáíóú]", title, re.I
            ):
                continue

            question_md = html_to_md(BeautifulSoup(op.get("cooked", ""), "html.parser"))
            answer_md = html_to_md(BeautifulSoup(answer.get("cooked", ""), "html.parser"))
            if len(question_md) < 20 or len(answer_md) < 40:
                continue

            raw_tags = data.get("tags") or topic.get("tags") or []
            tags = [t["name"] if isinstance(t, dict) and t.get("name") else str(t) for t in raw_tags]
            meta = {
                "source_type": "qa",
                "source_name": site_cfg["source_name"],
                "source_url": f"{base}/t/{tid}",
                "question_id": str(tid),
                "question": data.get("title") or topic.get("title", ""),
                "accepted": True,
                "answer_score": answer.get("reaction_users_count") or answer.get("like_count"),
                "question_score": op.get("reaction_users_count") or op.get("like_count"),
                "answer_count": len(data.get("post_stream", {}).get("stream", [])),
                "tags": list(tags),
                "author": answer.get("username") or op.get("username"),
                "license": site_cfg.get("license", "社区用户原创，版权归原作者所有"),
                "published_at": (data.get("created_at") or "")[:10] or None,
                "fetched_at": now_iso(),
            }
            if self.store.save(site_cfg["name"], str(tid), meta, question_md, answer_md):
                written += 1

        print(f"[{name}] 写入 {written} 条问答卡片")
        return written


def load_config() -> dict:
    path = BASE_DIR / "sources.yaml"
    with path.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def main() -> int:
    parser = argparse.ArgumentParser(description="问答型语料采集器")
    parser.add_argument("target", nargs="?", default="all", choices=["all", "se", "cn", "discourse"])
    parser.add_argument("--limit", type=int, default=None, help="每个来源最多写入条数，用于试运行")
    parser.add_argument("--dry-run", action="store_true", help="只统计筛选结果，不写入文件")
    parser.add_argument("--pages", type=int, default=None, help="覆盖配置中每站拉取的页数")
    parser.add_argument("--site", default=None, help="只采集指定站点，例如 stackoverflow")
    parser.add_argument("--cn-site", default=None, help="只采集指定中文站，例如 oschina_qa")
    args = parser.parse_args()

    config = load_config()
    global_cfg = config["global"]
    headers = {
        "User-Agent": global_cfg["user_agent"],
        "Accept-Language": global_cfg["accept_language"],
    }
    total = 0
    with httpx.Client(
        headers=headers,
        timeout=float(global_cfg["timeout"]),
        follow_redirects=True,
    ) as client:
        store = Store(ImageStore(client, BASE_DIR))
        if args.target in ("all", "se") and config["stackexchange"]["enabled"]:
            collector = StackExchangeCollector(client, config["stackexchange"], global_cfg, store)
            for site_cfg in config["stackexchange"]["sites"]:
                if args.site and site_cfg["site"] != args.site:
                    continue
                if args.pages:
                    site_cfg = dict(site_cfg, pages=args.pages)
                total += collector.collect_site(site_cfg, args.limit, args.dry_run)

        if args.target in ("all", "cn") and config["cn_sites"]["enabled"]:
            collector = ChineseQACollector(client, config["cn_sites"], global_cfg, store)
            for site_cfg in config["cn_sites"]["sites"]:
                if args.cn_site and site_cfg["name"] != args.cn_site:
                    continue
                total += collector.collect_site(site_cfg, args.limit)

        discourse_cfg = config.get("discourse_sites") or {}
        if args.target in ("all", "discourse") and discourse_cfg.get("enabled"):
            collector = DiscourseCollector(client, discourse_cfg, global_cfg, store)
            for site_cfg in discourse_cfg["sites"]:
                if args.site and site_cfg["name"] != args.site:
                    continue
                total += collector.collect_site(site_cfg, args.limit)

    print(f"完成，本次新增 {total} 条问答卡片，输出目录 {RAW_DIR}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
