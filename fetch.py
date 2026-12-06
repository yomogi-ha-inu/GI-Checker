#!/usr/bin/env python3
"""消化器内視鏡 関連の論文・ニュースを集めて data.json に蓄積するスクリプト。

標準ライブラリだけで動くので、追加のインストールは不要です。
GitHub Actions から毎日実行される想定ですが、手元でも `python fetch.py` で動きます。

▼ 自分好みに変えたいときは、下の「設定」の部分だけ触ればOKです。
"""

import json
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

# ============================================================
# 設定
# ============================================================

# --- PubMed(論文)の検索式 ---
# 括弧の中を足したり消したりして調整できます。
PUBMED_QUERY = (
    '("Endoscopy, Gastrointestinal"[MeSH Terms] '
    'OR "endoscopic submucosal dissection"[Title/Abstract] '
    'OR "endoscopic mucosal resection"[Title/Abstract] '
    'OR "ERCP"[Title/Abstract] '
    'OR "EUS"[Title/Abstract] '
    'OR "endoscopic retrograde"[Title/Abstract] '
    'OR "cholangioscopy"[Title/Abstract] '
    'OR "endoscopic ultrasound"[Title/Abstract] '
    'OR "colonoscopy"[Title/Abstract] '
    'OR "capsule endoscopy"[Title/Abstract] '
    'OR "bronchoscopy"[Title/Abstract] '
    'OR "gastrointestinal endoscopy"[Title/Abstract])'
)
PUBMED_DAYS = 14       # 直近何日分を毎回取りにいくか
PUBMED_MAX = 150       # 1回の最大取得件数

# --- ニュース(Google ニュース検索のRSS) ---
# (表示名, 検索語, 言語) のリスト。検索語は自由に追加できます。
NEWS_QUERIES = [
    ("消化器内視鏡", "消化器内視鏡 OR 内視鏡治療 OR 内視鏡 ESD", "ja"),
    ("内視鏡AI", "内視鏡 AI 診断支援", "ja"),
    ("内視鏡 機器・承認", "内視鏡 承認 OR 保険適用 OR 新製品", "ja"),
    ("GI endoscopy", "gastrointestinal endoscopy", "en"),
    ("Endoscopy AI", "endoscopy artificial intelligence", "en"),
]

# --- 好きなRSSがあればここに追加(学会・雑誌・企業のニュースリリースなど) ---
# 例: ("学会ニュース", "https://example.com/feed.xml")
EXTRA_RSS = [
]

# --- テーマ分類(タイトルにこの語が含まれたらタグが付く) ---
TOPICS = {
    "ESD/EMR": ["ESD", "EMR", "submucosal dissection", "mucosal resection", "粘膜下層剥離", "粘膜切除"],
    "AI・診断支援": ["artificial intelligence", "deep learning", "machine learning", "computer-aided",
                  "AI", "人工知能", "診断支援", "ディープラーニング"],
    "胆膵・ERCP": ["ERCP", "pancrea", "biliary", "bile duct", "胆管", "膵", "胆道"],
    "EUS": ["endoscopic ultrasound", "EUS", "超音波内視鏡"],
    "大腸": ["colonoscopy", "colorectal", "colon", "polyp", "大腸", "ポリープ"],
    "食道・胃": ["esophag", "gastric", "stomach", "Barrett", "食道", "胃", "ピロリ", "H. pylori"],
    "気管支鏡": ["bronchoscop", "airway", "気管支"],
    "カプセル・小腸": ["capsule endoscopy", "small bowel", "enteroscopy", "カプセル", "小腸"],
    "機器・承認": ["承認", "保険適用", "保険収載", "新製品", "発売", "FDA", "clearance", "PMDA", "薬事"],
}

# --- 重点キーワード(ERCP・EUS関連) ---
# タイトルにこの語が含まれる記事に「重点」の印が付き、ダッシュボードの
# 「★ ERCP・EUS重点」ボタンで絞り込めます。(将来の通知の対象もこれ)
FOCUS_WORDS = [
    "ERCP", "EUS", "endoscopic ultrasound", "endoscopic retrograde",
    "cholangioscopy", "cholangiopancreatography", "biliary drainage",
    "pancreatic fluid collection", "walled-off necrosis", "EUS-guided",
    "超音波内視鏡", "逆行性膵胆管造影", "内視鏡的逆行性", "胆道ドレナージ",
    "胆管ドレナージ", "膵嚢胞", "胆道鏡",
]

# --- 保存ルール ---
KEEP_DAYS = 365        # これより古い記事は捨てる
OUTPUT = Path(__file__).with_name("data.json")
USER_AGENT = "endoscopy-dashboard/1.0 (personal use)"

# ============================================================
# ここから下は基本さわらなくてOK
# ============================================================

JST = timezone(timedelta(hours=9))
NOW = datetime.now(JST)


def http_get(url: str, retries: int = 3) -> bytes:
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"取得失敗: {url} ({last})")


def match_any(text: str, words: list[str]) -> bool:
    for w in words:
        # 短い英字(AI, EUSなど)は単語単位で、それ以外は部分一致で判定
        if re.fullmatch(r"[A-Za-z. ]{1,5}", w):
            # 日本語の直後(例: 胃ESDの)でも拾えるよう、前後が英字でないことだけを条件にする
            if re.search(rf"(?<![A-Za-z]){re.escape(w)}(?![A-Za-z])", text):
                return True
        elif w.lower() in text.lower():
            return True
    return False


def tag_topics(text: str) -> list[str]:
    return [name for name, words in TOPICS.items() if match_any(text, words)]


def is_focus(text: str) -> bool:
    return match_any(text, FOCUS_WORDS)


def parse_date(s: str) -> str:
    """いろいろな日付表記を YYYY-MM-DD に揃える。失敗したら今日。"""
    if not s:
        return NOW.strftime("%Y-%m-%d")
    s = s.strip()
    try:
        return parsedate_to_datetime(s).astimezone(JST).strftime("%Y-%m-%d")
    except Exception:  # noqa: BLE001
        pass
    # PubMed形式(例: "2026 Dec 3", "2026 Nov")を先に判定する
    months = {m: i for i, m in enumerate(
        ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
    m = re.match(r"(\d{4})\s+([A-Za-z]{3})[a-z]*\s*(\d{1,2})?", s)
    if m and m.group(2).lower() in months:
        try:
            return datetime(int(m.group(1)), months[m.group(2).lower()], int(m.group(3) or 1)).strftime("%Y-%m-%d")
        except ValueError:
            pass
    # 数字形式(例: "2026/12/03", "2026-12-03 00:00")
    m = re.match(r"(\d{4})[-/ ]?(\d{1,2})?[-/ ]?(\d{1,2})?", s)
    if m:
        y = int(m.group(1))
        mo = int(m.group(2)) if m.group(2) else 1
        d = int(m.group(3)) if m.group(3) else 1
        try:
            return datetime(y, mo, d).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return NOW.strftime("%Y-%m-%d")


def fetch_abstracts(ids: list[str]) -> dict[str, str]:
    """PubMedの抄録を取得する。失敗しても全体は止めない(抄録なしになるだけ)。"""
    try:
        base = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?"
        params = {"db": "pubmed", "id": ",".join(ids), "retmode": "xml"}
        root = ET.fromstring(http_get(base + urllib.parse.urlencode(params)))
    except Exception as e:  # noqa: BLE001
        print(f"[警告] 抄録の取得に失敗: {e}", file=sys.stderr)
        return {}
    out = {}
    for art in root.iter("PubmedArticle"):
        pid = art.findtext("./MedlineCitation/PMID")
        parts = []
        for ab in art.findall("./MedlineCitation/Article/Abstract/AbstractText"):
            text = re.sub(r"\s+", " ", "".join(ab.itertext())).strip()
            if not text:
                continue
            label = ab.get("Label")
            parts.append(f"{label}: {text}" if label else text)
        if pid and parts:
            out[pid.strip()] = " ".join(parts)[:1500]
    return out


def fetch_pubmed() -> list[dict]:
    base = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"
    params = {
        "db": "pubmed", "term": PUBMED_QUERY, "retmode": "json",
        "retmax": PUBMED_MAX, "sort": "date",
        "datetype": "edat", "reldate": PUBMED_DAYS,
    }
    res = json.loads(http_get(base + "esearch.fcgi?" + urllib.parse.urlencode(params)))
    ids = res.get("esearchresult", {}).get("idlist", [])
    if not ids:
        return []
    time.sleep(0.4)
    params = {"db": "pubmed", "id": ",".join(ids), "retmode": "json"}
    summ = json.loads(http_get(base + "esummary.fcgi?" + urllib.parse.urlencode(params)))
    time.sleep(0.4)
    abstracts = fetch_abstracts(ids)
    items = []
    for pid in ids:
        r = summ.get("result", {}).get(pid)
        if not r:
            continue
        title = re.sub(r"\s+", " ", r.get("title", "")).strip()
        authors = [a.get("name", "") for a in r.get("authors", [])]
        author_txt = ", ".join(authors[:3]) + (" ほか" if len(authors) > 3 else "")
        items.append({
            "id": f"pmid:{pid}",
            "kind": "paper",
            "title": title,
            "url": f"https://pubmed.ncbi.nlm.nih.gov/{pid}/",
            "source": r.get("fulljournalname") or r.get("source", "PubMed"),
            "authors": author_txt,
            "date": parse_date(r.get("sortpubdate") or r.get("pubdate", "")),
            "abstract": abstracts.get(pid, ""),
            "topics": tag_topics(title),
        })
    return items


def parse_rss(xml_bytes: bytes, label: str, kind: str) -> list[dict]:
    items = []
    root = ET.fromstring(xml_bytes)
    # RSS 2.0
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        if not title or not link:
            continue
        src = it.find("source")
        source = (src.text.strip() if src is not None and src.text else label)
        # Googleニュースは「タイトル - 媒体名」形式なので媒体名を外す
        if src is not None and title.endswith(" - " + source):
            title = title[: -len(" - " + source)]
        items.append({
            "id": "url:" + link,
            "kind": kind,
            "title": re.sub(r"\s+", " ", title),
            "url": link,
            "source": source,
            "authors": "",
            "date": parse_date(it.findtext("pubDate") or it.findtext("{http://purl.org/dc/elements/1.1/}date") or ""),
            "topics": tag_topics(title),
        })
    # Atom
    ns = "{http://www.w3.org/2005/Atom}"
    for e in root.iter(ns + "entry"):
        title = (e.findtext(ns + "title") or "").strip()
        l = e.find(ns + "link")
        link = l.get("href") if l is not None else ""
        if not title or not link:
            continue
        items.append({
            "id": "url:" + link,
            "kind": kind,
            "title": re.sub(r"\s+", " ", title),
            "url": link,
            "source": label,
            "authors": "",
            "date": parse_date(e.findtext(ns + "updated") or e.findtext(ns + "published") or ""),
            "topics": tag_topics(title),
        })
    return items


def fetch_news() -> list[dict]:
    items = []
    for label, query, lang in NEWS_QUERIES:
        q = urllib.parse.quote(query + " when:7d")
        if lang == "ja":
            url = f"https://news.google.com/rss/search?q={q}&hl=ja&gl=JP&ceid=JP:ja"
        else:
            url = f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"
        try:
            items += parse_rss(http_get(url), label, "news")
        except Exception as e:  # noqa: BLE001
            print(f"[警告] ニュース取得に失敗: {label}: {e}", file=sys.stderr)
        time.sleep(1)
    return items


def fetch_extra() -> list[dict]:
    items = []
    for label, url in EXTRA_RSS:
        try:
            items += parse_rss(http_get(url), label, "news")
        except Exception as e:  # noqa: BLE001
            print(f"[警告] RSS取得に失敗: {label}: {e}", file=sys.stderr)
    return items


def main() -> None:
    old = {}
    if OUTPUT.exists():
        try:
            for it in json.loads(OUTPUT.read_text(encoding="utf-8")).get("items", []):
                old[it["id"]] = it
        except Exception as e:  # noqa: BLE001
            print(f"[警告] 既存のdata.jsonが読めませんでした: {e}", file=sys.stderr)

    new_items = []
    try:
        new_items += fetch_pubmed()
    except Exception as e:  # noqa: BLE001
        print(f"[警告] PubMed取得に失敗: {e}", file=sys.stderr)
    new_items += fetch_news()
    new_items += fetch_extra()

    today = NOW.strftime("%Y-%m-%d")
    added = 0
    for it in new_items:
        if it["id"] in old:
            # 既存は初出日を保ったままタグだけ更新
            it["first_seen"] = old[it["id"]].get("first_seen", today)
        else:
            it["first_seen"] = today
            added += 1
        old[it["id"]] = it

    # 古いものを捨てる
    cutoff = (NOW - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    items = [v for v in old.values() if v.get("date", today) >= cutoff]
    # 設定を変えたときに過去の記事にも反映されるよう、毎回タグと重点印を付け直す
    for v in items:
        v["topics"] = tag_topics(v["title"])
        v["focus"] = is_focus(v["title"])
    items.sort(key=lambda v: (v.get("date", ""), v.get("first_seen", "")), reverse=True)

    out = {"updated": NOW.strftime("%Y-%m-%d %H:%M"), "topics": list(TOPICS.keys()), "items": items}
    OUTPUT.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"完了: 新規 {added} 件 / 合計 {len(items)} 件")

    # 1件も取れず既存データもない場合は失敗扱いにして気づけるようにする
    if not items:
        sys.exit("データが1件も取得できませんでした")


if __name__ == "__main__":
    main()
