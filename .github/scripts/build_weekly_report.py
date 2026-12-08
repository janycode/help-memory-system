#!/usr/bin/env python3
"""生成开源周报：GitHub Trending(weekly) + Agent Skills 本周热榜 + HelloGitHub 最新一期，输出企业微信纯文本 payload。

用法：
    python build_weekly_report.py                 # 打印周报正文，便于本地查看
    python build_weekly_report.py --payload a.json # 同时写出企微 payload JSON
    python build_weekly_report.py --translate      # 调用 GitHub Models 把英文简介翻译为中文

退出码：0 正常（含单来源失败、翻译失败回退英文）；2 所有来源均失败。
"""
import argparse
import json
import os
import re
import sys
from datetime import date, timedelta

import requests
from bs4 import BeautifulSoup

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
TRENDING_URL = "https://github.com/trending?since=weekly"
HG_README_URL = "https://raw.githubusercontent.com/521xueweihan/HelloGitHub/master/README.md"
HG_CONTENT_URL = "https://raw.githubusercontent.com/521xueweihan/HelloGitHub/master/content/HelloGitHub{}.md"
MODELS_URL = "https://models.github.ai/inference/chat/completions"
# GitHub 没有官方的 Skills 热榜，用 Search API 按最近 7 天更新取 topic:agent-skills
SKILL_SEARCH_URL = "https://api.github.com/search/repositories"
SKILL_QUERY = "topic:agent-skills"
SKILL_WINDOW_DAYS = 7
SKILL_MIN_STARS = 100

MAX_TRENDING = 10
MAX_SKILLS = 5
MAX_HELLOGITHUB = 10
# 企业微信 text 消息 content 上限 2048 字节
BYTE_BUDGET = 2048


def fetch(url, params=None):
    resp = requests.get(url, headers={"User-Agent": UA}, params=params, timeout=30)
    resp.raise_for_status()
    return resp


def parse_trending(html):
    """解析 GitHub Trending weekly 页面，返回仓库条目列表。"""
    soup = BeautifulSoup(html, "html.parser")
    articles = soup.select("article.Box-row") or soup.select("article")
    items = []
    for art in articles:
        link = art.select_one("h2 a") or art.select_one("a[href^='/']")
        if not link:
            continue
        repo = (link.get("href") or "").strip("/")
        if not repo or "/" not in repo:
            continue
        desc_tag = art.select_one("p.color-fg-muted") or art.find("p")
        desc = desc_tag.get_text(" ", strip=True) if desc_tag else ""

        stars = ""
        m = re.search(r"([\d,\.]+)\s*(k?)\s*stars?\s*this\s*week",
                      art.get_text(" ", strip=True), re.I)
        if m:
            num = m.group(1).replace(",", "")
            if m.group(2).lower() == "k":
                num = f"{float(num):.1f}".rstrip("0").rstrip(".")
            else:
                num = str(int(float(num)))
            stars = f"⭐+{num} 本周"

        items.append({
            "repo": repo,
            "desc": desc,
            "stars": stars,
        })
        if len(items) >= MAX_TRENDING:
            break
    return items


def fetch_skills():
    """按最近 7 天有更新、star 数降序取 Agent Skills 仓库。"""
    since = (date.today() - timedelta(days=SKILL_WINDOW_DAYS)).isoformat()
    items = []
    for page in (1, 2):
        resp = fetch(SKILL_SEARCH_URL, params={
            "q": SKILL_QUERY,
            "sort": "stars",
            "order": "desc",
            "per_page": 100,
            "page": page,
        })
        data = resp.json()
        batch = data.get("items", [])
        if not batch:
            break
        for repo in batch:
            if repo.get("pushed_at", "")[:10] < since:
                continue
            if repo.get("stargazers_count", 0) < SKILL_MIN_STARS:
                continue
            items.append({
                "repo": repo["full_name"],
                "desc": (repo.get("description") or "").strip(),
                "stars": f"⭐{repo['stargazers_count']:,}",
            })
            if len(items) >= MAX_SKILLS:
                return items
        if len(batch) < 100:
            break
    return items


def latest_hello_github_volume(readme_md):
    """从 HelloGitHub README 的期刊表格中找出最大期号。"""
    volumes = [int(n) for n in re.findall(r"HelloGitHub(\d+)\.md", readme_md)]
    return max(volumes) if volumes else None


def clean_text(text):
    """去掉 Markdown 链接、图片与 HTML 标签，压成一行纯文本。"""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"<[^>]+>", "", text)
    return re.sub(r"\s+", " ", text).strip()


def core_summary(desc):
    """取第一个完整句子作为核心简介，不做字符硬截断。"""
    if not desc:
        return ""
    for sep in ["。", "！", "；", ";", "."]:
        idx = desc.find(sep)
        if idx > 0:
            return desc[:idx].strip(" .;；")
    return desc.strip()


def parse_hello_github(content_md):
    """解析 HelloGitHub 某期正文，返回项目条目列表（项目名 + 一句话简介）。"""
    body = content_md.split("## 内容", 1)[-1]
    items = []
    for line in body.splitlines():
        if line.startswith("### "):
            continue
        m = re.match(r"^\d+、\[([^\]]+)\]\([^)]*\)[：:]?(.*)$", line.strip())
        if not m:
            continue
        name = clean_text(m.group(1))
        desc = core_summary(clean_text(m.group(2)))
        items.append({"name": name, "desc": desc})
        if len(items) >= MAX_HELLOGITHUB:
            break
    return items


def translate_texts(texts, token, model="gpt-4o-mini"):
    """调用 GitHub Models 把英文简介批量翻译成简洁中文，返回 {下标: 译文}。失败返回空字典。"""
    if not texts or not token:
        return {}
    try:
        resp = requests.post(
            MODELS_URL,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json={
                "model": model,
                "messages": [
                    {"role": "system", "content": "你是翻译助手。把用户给的 JSON 数组中每条英文项目简介翻译成简洁中文，"
                                                  "每条一个完整短句、不超过 30 个汉字，保留原意，不要添加任何解释。"
                                                  "直接返回同长度的 JSON 字符串数组。"},
                    {"role": "user", "content": json.dumps(texts, ensure_ascii=False)},
                ],
                "temperature": 0.2,
                "max_tokens": 2048,
            },
            timeout=60,
        )
        raw = resp.text
        print(f"GitHub Models HTTP {resp.status_code}", file=sys.stderr)
        try:
            data = resp.json()
        except ValueError:
            raise RuntimeError(f"HTTP {resp.status_code} 非 JSON 响应：{raw[:300]}")
        if "error" in data:
            raise RuntimeError(f"HTTP {resp.status_code} 接口错误：{json.dumps(data['error'], ensure_ascii=False)[:300]}")
        content = (data["choices"][0]["message"]["content"] or "").strip()
        print(f"GitHub Models 原始返回（前 200 字）：{content[:200]}", file=sys.stderr)
        # 容错：模型可能用代码围栏或前后散文包裹 JSON 数组
        candidate = re.sub(r"^```(?:json)?\s*|\s*```$", "", content)
        m = re.search(r"\[[\s\S]*\]", candidate)
        arr = json.loads(m.group(0) if m else candidate)
        return {i: str(s).strip() for i, s in enumerate(arr) if str(s).strip()}
    except Exception as e:  # noqa: BLE001 - 翻译失败只回退英文，不阻断周报
        print(f"翻译失败，回退英文原文：{e}", file=sys.stderr)
        return {}


def render(trending, skills, hg_volume, hg_items, today, trans, t_count, s_count, h_count):
    lines = [f"🔥 开源周报 | {today}", ""]
    t_base = 0

    if trending:
        lines.append(f"【GitHub Trending · 本周热门 Top {t_count}】")
        for i, it in enumerate(trending[:t_count], 1):
            line = f"{i}. {it['repo']}"
            if it["stars"]:
                line += f"（{it['stars']}）"
            lines.append(line)
            desc = trans.get(t_base + i - 1, it["desc"])
            if desc:
                lines.append(f"   {desc}")
    else:
        lines.append("⚠️ GitHub Trending 本板块抓取失败")

    lines.append("")
    s_base = len(trending)
    if skills:
        lines.append(f"【Agent Skills · 近 7 天热门 Top {s_count}】")
        for j, it in enumerate(skills[:s_count], 1):
            line = f"{j}. {it['repo']}"
            if it["stars"]:
                line += f"（{it['stars']}）"
            lines.append(line)
            desc = trans.get(s_base + j - 1, it["desc"])
            if desc:
                lines.append(f"   {desc}")
    else:
        lines.append("⚠️ Agent Skills 本板块抓取失败")

    lines.append("")
    h_base = s_base + len(skills)
    if hg_items:
        title = f"【HelloGitHub 第 {hg_volume} 期精选】" if hg_volume else "【HelloGitHub 最新刊精选】"
        lines.append(title)
        for j, it in enumerate(hg_items[:h_count], 1):
            lines.append(f"{j}. {it['name']}")
            desc = trans.get(h_base + j - 1, it["desc"])
            if desc:
                lines.append(f"   {desc}")
    else:
        lines.append("⚠️ HelloGitHub 本板块抓取失败")

    return "\n".join(lines)


def build_message(trending, skills, hg_volume, hg_items, today, trans):
    """描述保持完整不截断，只按字节预算递减条目数量。"""
    for t_count, s_count, h_count in [(10, 5, 10), (8, 5, 8), (6, 5, 6), (5, 4, 5),
                                      (4, 4, 4), (3, 3, 3), (2, 2, 2)]:
        msg = render(trending, skills, hg_volume, hg_items, today, trans,
                     t_count, s_count, h_count)
        if len(msg.encode("utf-8")) <= BYTE_BUDGET:
            return msg
    return render(trending, skills, hg_volume, hg_items, today, trans, 1, 1, 1)


def main():
    parser = argparse.ArgumentParser(description="生成开源周报企微 payload")
    parser.add_argument("--payload", help="将企微 payload JSON 写入指定文件")
    parser.add_argument("--translate", action="store_true", help="调用 GitHub Models 把英文简介翻译为中文")
    parser.add_argument("--token", help="GitHub Models 访问令牌，缺省读环境变量 GH_MODELS_TOKEN")
    args = parser.parse_args()

    today = date.today().isoformat()
    trending, skills, hg_volume, hg_items = [], [], None, []
    errors = []

    try:
        trending = parse_trending(fetch(TRENDING_URL).text)
    except Exception as e:  # noqa: BLE001 - 单来源失败不阻断整体
        errors.append(f"GitHub Trending: {e}")

    try:
        skills = fetch_skills()
    except Exception as e:  # noqa: BLE001
        errors.append(f"Agent Skills: {e}")

    try:
        readme = fetch(HG_README_URL).text
        volume = latest_hello_github_volume(readme)
        if volume:
            hg_volume = volume
            hg_items = parse_hello_github(fetch(HG_CONTENT_URL.format(volume)).text)
    except Exception as e:  # noqa: BLE001
        errors.append(f"HelloGitHub: {e}")

    if not trending and not skills and hg_volume is None:
        print("开源周报抓取失败，所有来源均不可用：" + "; ".join(errors), file=sys.stderr)
        return 2

    trans = {}
    if args.translate:
        descs = ([it["desc"] for it in trending]
                 + [it["desc"] for it in skills]
                 + [it["desc"] for it in hg_items])
        pending_index = [i for i, d in enumerate(descs) if d]
        raw = translate_texts([descs[i] for i in pending_index],
                              args.token or os.environ.get("GH_MODELS_TOKEN"))
        for pos, i in enumerate(pending_index):
            if pos in raw:
                trans[i] = raw[pos]

    message = build_message(trending, skills, hg_volume, hg_items, today, trans)
    print(message)

    if args.payload:
        payload = {"msgtype": "text", "text": {"content": message}}
        with open(args.payload, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        print(f"\npayload 已写入 {args.payload}", file=sys.stderr)

    return 0


if __name__ == "__main__":
    sys.exit(main())
