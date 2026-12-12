#!/usr/bin/env python3
"""GI Research Network / KOL Mapping 用のデータを作るスクリプト。

公開された学術データ(いまはPubMed)から、研究者どうしの共著関係を集めて network.json を作ります。
画面(network.html)は、この network.json を読んで図を描きます。

▼ しくみ
  1. PubMedから、EUS・ERCP・膵胆道・AI・Endotherapy の論文の著者・所属・ORCIDを取得し、
     月ごとのファイル(network_data/pubmed/YYYY-MM.json)に蓄積します。
     ・過去 BACKFILL_YEARS 年ぶんは、毎回すこしずつ(BACKFILL_BUDGET 件まで)さかのぼって取ります。
       途中で止まっても、次の実行が続きから再開します(数回の実行で全期間が埋まります)。
     ・新着は毎回、直近 RECENT_DAYS 日ぶんを取り直します。
  2. 論文ごとの著者表記を「研究者」にまとめます(同姓同名を誤って同一人物にしないよう、保守的に)。
  3. 研究者・施設・論文の関係を network.json に書き出します。

▼ 研究者の同定(同姓同名を防ぐ工夫)
  ・ORCIDが同じなら同一人物。ORCIDが違えば、名前が同じでも別人。
  ・ORCIDがない場合は、複数の根拠が重なったときだけ同一人物とみなします。
      根拠A: フルネームの名(ForeName)が一致  根拠B: 所属機関が一致
      根拠C: 共著者が2人以上重なる          根拠D: 研究テーマが2つ以上重なる(補助)
    1つの根拠だけでは統合しません。名のフルネームが食い違う場合は、他に何があっても統合しません。
    同じ論文に載っている2人を同一人物にすることもしません。
  ・根拠が足りないものは別の研究者として残し、「同名の別ノードあり」と表示します。
  ・信頼度: 確認済み(ORCID) / 高(根拠3種) / 中(根拠2種) / 単一論文

▼ 他のデータソース(学会プログラム・ClinicalTrials.gov・ORCID)を足すには
  Source クラスを1つ書いて、下の SOURCES に足すだけです。update() で取得・保存し、
  records() で「正規化レコード」(下の説明)を返せば、同定・図の作成は共通の処理が行います。
  ひな形は ClinicalTrialsSource / ConferenceSource にあります。

▼ 認証情報
  NCBI_API_KEY は、あれば環境変数(GitHubではSecrets)から読みます。ファイルには書きません。

使い方: python network.py            ... 取得+書き出し
        python network.py --build   ... 取得せず、保存済みのデータから network.json だけ作り直す
"""

import calendar
import functools
import json
import re
import sys
import time
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import fetch as F   # 共通部品(http_get / eutils / find_terms / warn)を再利用します

# ============================================================
# 設定
# ============================================================
ROOT = Path(__file__).parent
STORE_DIR = ROOT / "network_data"
OUTPUT = ROOT / "network.json"

# --- 技術領域(画面のフィルタ)。query は取得の検索式、keywords は論文にこの領域の印を付ける語 ---
NET_TOPICS = {
    "EUS": {
        "query": '"EUS"[Title/Abstract] OR "endoscopic ultrasound"[Title/Abstract] '
                 'OR "endoscopic ultrasonography"[Title/Abstract] OR endosonography[Title/Abstract]',
        "keywords": ["EUS", "endoscopic ultrasound", "endoscopic ultrasonography", "endosonography", "超音波内視鏡"],
    },
    "ERCP": {
        "query": '"ERCP"[Title/Abstract] OR "endoscopic retrograde"[Title/Abstract] OR cholangioscop*[Title/Abstract] '
                 'OR sphincterotomy[Title/Abstract]',
        "keywords": ["ERCP", "endoscopic retrograde", "cholangioscop*", "sphincterotomy", "papillotomy", "逆行性膵胆管造影"],
    },
    "膵胆道": {
        "query": '(pancrea*[Title/Abstract] OR biliary[Title/Abstract] OR "bile duct"[Title/Abstract] '
                 'OR cholangi*[Title/Abstract] OR gallbladder[Title/Abstract]) AND endoscop*[Title/Abstract]',
        "keywords": ["pancrea*", "biliary", "bile duct", "cholangi*", "choledoch*", "gallbladder", "膵", "胆道", "胆管", "胆嚢"],
    },
    "AI": {
        "query": '("artificial intelligence"[Title/Abstract] OR "deep learning"[Title/Abstract] '
                 'OR "machine learning"[Title/Abstract] OR "computer-aided"[Title/Abstract]) AND endoscop*[Title/Abstract]',
        "keywords": ["artificial intelligence", "deep learning", "machine learning", "computer-aided", "CADe", "CADx",
                     "convolutional", "AI", "人工知能"],
    },
    "Endotherapy": {
        "query": '"endoscopic submucosal dissection"[Title/Abstract] OR "endoscopic mucosal resection"[Title/Abstract] '
                 'OR "endoscopic resection"[Title/Abstract] OR "peroral endoscopic myotomy"[Title/Abstract] '
                 'OR polypectomy[Title/Abstract] OR "endoscopic hemostasis"[Title/Abstract]',
        "keywords": ["ESD", "EMR", "submucosal dissection", "mucosal resection", "endoscopic resection", "POEM",
                     "peroral endoscopic myotomy", "polypectomy", "hemostasis", "endotherapy", "内視鏡治療"],
    },
}

# --- 取得 ---
BACKFILL_YEARS = 5          # さかのぼる年数(画面の「5年」「全期間」はこの範囲)
BACKFILL_BUDGET = 8000      # 1回の実行で、過去ぶんを新しく取る論文数の目安(超えたら次回に続きを取る)
RECENT_DAYS = 14            # 新着として、毎回直近何日ぶんを取り直すか(PubMedの登録日ベース)
RECENT_MAX_DAYS = 60        # 実行が止まっていた場合に、さかのぼる最大日数
ESEARCH_PAGE = 1000
EFETCH_BATCH = 150
MONTH_MAX_IDS = 6000        # 1か月でこれを超えたら、取りこぼしの警告を出す

# --- 出力(画面用) ---
MIN_PAPERS = 3              # 取得期間内でこの本数未満の研究者は、図の対象にしない(ファイルを軽くするため)
MAX_PEOPLE = 15000          # 研究者の最大数(超えたら論文数の多い順に残す)
MAX_AUTHORS_FOR_EDGES = 25  # この人数を超える論文(大規模コンソーシアム等)は、共著の線を引かない
STAGE3_MAX_CLUSTERS = 60    # 同じ名前(姓+名の頭文字)の候補がこれより多い場合は、根拠による統合を行わない(安全側)

# ============================================================
# ここから下は基本さわらなくてOK
# ============================================================
SOURCE_INFO = {
    "pubmed": {"label": "PubMed", "url": "https://pubmed.ncbi.nlm.nih.gov/{id}/",
               "shard": "network_data/pubmed/{ym}.json"},
    "clinicaltrials": {"label": "ClinicalTrials.gov", "url": "https://clinicaltrials.gov/study/{id}",
                       "shard": "network_data/clinicaltrials/{ym}.json"},
}
RECORD_TYPES = ["paper", "trial", "session"]   # 論文(共著) / 臨床試験(同一研究) / 学会セッション(同一セッション)
JST = timezone(timedelta(hours=9))
TOPIC_NAMES = list(NET_TOPICS.keys())


# ------------------------------------------------------------
# 正規化レコード(すべてのデータソースが返す共通の形)
# ------------------------------------------------------------
# {
#   "src": "pubmed",            # データソース名(SOURCE_INFO のキー)
#   "id": "12345678",           # そのデータソースでのID(PMID, NCTナンバー, セッションIDなど)
#   "type": "paper",            # "paper"(共著) / "trial"(同一研究) / "session"(同一セッション)
#   "ym": "2025-03",            # 年月
#   "topics": ["EUS", ...],     # NET_TOPICS のキー
#   (network.json の records は [id, 年月(整数), テーマのビット, [研究者番号...], 種別, ソース, 関係者の総数] の配列です)
#   "people": [                 # 関係者(著者・研究責任者・演者・座長など)
#     {"last": "Kitano", "fore": "Masayuki", "ini": "M", "orcid": "0000-0002-...", "insts": ["Wakayama Medical University"],
#      "role": "author"},       # author / investigator / chair / speaker
#   ],
# }
# ※タイトルなどの根拠表示用の情報は、各ソースが自分の保存ファイルに持ちます(画面が必要なときだけ読みます)。


def fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(c for c in s if not unicodedata.combining(c))


# ------------------------------------------------------------
# 所属(自由記述)から施設名を取り出す
# ------------------------------------------------------------
_UNIV_A = re.compile(r"\b((?:[A-Z][\w'’.\-]*\s+){1,3}(?:University|Universität|Université|Universidad|Universidade|Università|"
                     r"College|Institute of Technology))\b")
_UNIV_B = re.compile(r"\b((?:University|Universität|Université|Universidad|Universidade|Università)\s+"
                     r"(?:of|de|degli|di|du|der)\s+(?:the\s+)?[A-Z][\w'’.\-]*(?:\s+[A-Z][\w'’.\-]*){0,2})\b")
_FACILITY = re.compile(r"\b(Hospital|Hôpital|Klinikum|Clinic|Institute|Cent(?:er|re)|Foundation|Academy)\b|病院|研究所|センター")
_DEPT_START = re.compile(r"^(?:the\s+)?(?:department|dept|division|section|unit|laboratory|lab|graduate school|school|faculty|"
                         r"cent(?:er|re) for|institute for|service|clinic of|chair)\b", re.I)


@functools.lru_cache(maxsize=200_000)
def institutions(aff: str) -> tuple[str, ...]:
    """所属の文字列から、施設名(大学・病院など)を最大2つ取り出す。大学を優先し、見つからなければ病院・研究所など。"""
    aff = re.sub(r"Electronic address:.*$", "", aff or "", flags=re.I)
    aff = re.sub(r"\S+@\S+", " ", aff)
    out: list[str] = []
    for part in aff.split(";"):
        found: list[str] = []
        for rx in (_UNIV_B, _UNIV_A):
            for m in rx.finditer(part):
                name = re.sub(r"\s+", " ", m.group(1)).strip(" .,'")
                name = re.sub(r"^The\s+", "", name)
                if name and name not in found:
                    found.append(name)
        if not found:
            for seg in part.split(","):
                seg = re.sub(r"\s+", " ", seg).strip(" .")
                if seg and _FACILITY.search(seg) and not _DEPT_START.match(seg) and len(seg) <= 80:
                    found.append(re.sub(r"^The\s+", "", seg))
                    break
        for n in found[:1]:
            if n not in out:
                out.append(n)
    return tuple(out[:2])


def inst_key(name: str) -> str:
    return re.sub(r"[^a-z0-9぀-ヿ一-鿿]+", " ", fold(name).lower()).strip()


# ------------------------------------------------------------
# 名前の扱い
# ------------------------------------------------------------
def last_key(last: str) -> str:
    k = re.sub(r"[^a-z0-9]", "", fold(last).lower())
    return k or (last or "").strip().lower()


def fore_parts(fore: str, ini: str = "") -> tuple[str, str, frozenset]:
    """(フルネームの名 or "", 名の頭文字, ミドルイニシャルの集合)。頭文字だけの表記(M, MK)では名は ""。"""
    raw = (fore or "").strip()
    if not raw:
        raw = (ini or "").strip()
        letters = re.sub(r"[^A-Za-z]", "", fold(raw)).lower()
        return "", letters[:1], frozenset(letters[1:])
    folded = fold(raw)
    tokens = [t for t in folded.split() if t]
    letters = re.sub(r"[^A-Za-z]", "", folded)
    if not letters:
        return "", "", frozenset()
    initials_only = all(len(re.sub(r"[^A-Za-z]", "", t)) == 1 for t in tokens) or (
        len(tokens) == 1 and letters.isupper() and len(letters) <= 3)
    if initials_only:
        low = letters.lower()
        return "", low[:1], frozenset(low[1:])
    first = re.sub(r"[^a-z]", "", tokens[0].lower())
    mids = frozenset(m[:1] for m in (re.sub(r"[^a-z]", "", t.lower()) for t in tokens[1:]) if m)
    return first, first[:1], mids


# ------------------------------------------------------------
# 保存(月ごとのファイル)
# ------------------------------------------------------------
class Store:
    """network_data/<source>/YYYY-MM.json に、論文ごとの著者情報を保存する。"""

    def __init__(self, root: Path = STORE_DIR):
        self.root = root
        self.shards: dict[tuple[str, str], dict] = {}     # (source, ym) → {id: record}
        self.index: dict[tuple[str, str], str] = {}       # (source, id) → ym
        self.dirty: set[tuple[str, str]] = set()
        self.state_path = root / "state.json"
        self.state: dict = {}
        self._load()

    def _load(self) -> None:
        if self.state_path.exists():
            try:
                self.state = json.loads(self.state_path.read_text(encoding="utf-8"))
            except Exception as e:  # noqa: BLE001
                F.warn(f"network_data/state.json が読めませんでした(最初からやり直します): {e}")
        for p in sorted(self.root.glob("*/*.json")):
            if not re.fullmatch(r"\d{4}-\d{2}", p.stem):
                continue
            try:
                recs = json.loads(p.read_text(encoding="utf-8")).get("records", {})
            except Exception as e:  # noqa: BLE001
                F.warn(f"{p} が読めませんでした: {e}")
                continue
            src = p.parent.name
            self.shards[(src, p.stem)] = recs
            for rid in recs:
                self.index.setdefault((src, rid), p.stem)

    def has(self, src: str, rid: str) -> bool:
        return (src, rid) in self.index

    def put(self, src: str, rid: str, ym: str, rec: dict) -> None:
        ym = self.index.get((src, rid), ym)   # すでに保存済みなら、同じ月のファイルに入れる(重複を防ぐ)
        self.shards.setdefault((src, ym), {})[rid] = rec
        self.index[(src, rid)] = ym
        self.dirty.add((src, ym))

    def flush(self) -> None:
        for (src, ym) in sorted(self.dirty):
            d = self.root / src
            d.mkdir(parents=True, exist_ok=True)
            data = {"schema": 1, "records": self.shards[(src, ym)]}
            (d / f"{ym}.json").write_text(
                json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True), encoding="utf-8")
        self.dirty.clear()
        self.root.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(self.state, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")


# ------------------------------------------------------------
# データソース
# ------------------------------------------------------------
class Source:
    """データソースの共通の形。新しいソースは、これを継いで update() と records() を書きます。"""
    name = "base"

    def update(self, store: Store, ctx: dict) -> None:
        """外部から取得して store に保存する(保存済みのものだけでよければ何もしなくてよい)。"""

    def records(self, store: Store):
        """保存済みのデータを、正規化レコード(上の説明)にして返す。"""
        return iter(())


# ---- PubMed -------------------------------------------------
def _txt(el) -> str:
    return re.sub(r"\s+", " ", "".join(el.itertext())).strip() if el is not None else ""


_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def _month(s: str | None) -> int | None:
    if not s:
        return None
    s = s.strip().lower()
    if s.isdigit() and 1 <= int(s) <= 12:
        return int(s)
    return _MONTHS.get(s[:3])


def pub_ym(art: ET.Element) -> str | None:
    """出版年月。電子版の日付 → 誌面の日付 → PubMed登録日 の順。年しか分からないときは、登録日の月を借りる(年が同じ場合)。"""
    hist = art.find("./PubmedData/History/PubMedPubDate[@PubStatus='pubmed']")
    h_y = hist.findtext("Year") if hist is not None else None
    h_m = _month(hist.findtext("Month")) if hist is not None else None
    a = art.find("./MedlineCitation/Article")
    d = a.find("ArticleDate") if a is not None else None
    if d is not None:
        y, m = d.findtext("Year"), _month(d.findtext("Month"))
        if y and m:
            return f"{int(y):04d}-{m:02d}"
    pd = a.find("./Journal/JournalIssue/PubDate") if a is not None else None
    if pd is not None:
        y, m = pd.findtext("Year"), _month(pd.findtext("Month"))
        md = pd.findtext("MedlineDate")
        if not y and md:
            mm = re.match(r"(\d{4})(?:\s+([A-Za-z]{3}))?", md)
            if mm:
                y, m = mm.group(1), _month(mm.group(2))
        if y:
            if not m and h_y == y and h_m:
                m = h_m
            return f"{int(y):04d}-{(m or 1):02d}"
    if h_y and h_m:
        return f"{int(h_y):04d}-{h_m:02d}"
    return None


def _orcid(au: ET.Element) -> str:
    for ident in au.findall("Identifier"):
        if (ident.get("Source") or "").upper() == "ORCID":
            m = re.search(r"(\d{4})-?(\d{4})-?(\d{4})-?(\d{3}[\dXx])", ident.text or "")
            if m:
                return "-".join(m.groups()).upper()
    return ""


def classify_topics(title: str, abstract: str) -> list[str]:
    text = f"{title}. {abstract}"
    return [name for name, spec in NET_TOPICS.items() if F.find_terms(text, spec["keywords"])]


def parse_pubmed_xml(xml_bytes: bytes) -> list[dict]:
    """efetchのXMLから、保存用の記録を作る(著者・所属・ORCID・タイトルなど。抄録は保存しない)。"""
    out = []
    root = ET.fromstring(xml_bytes)
    for art in root.iter("PubmedArticle"):
        pmid = (art.findtext("./MedlineCitation/PMID") or "").strip()
        a = art.find("./MedlineCitation/Article")
        if not pmid or a is None:
            continue
        title = _txt(a.find("ArticleTitle"))
        abstract = " ".join(_txt(x) for x in a.findall("./Abstract/AbstractText"))
        ym = pub_ym(art)
        if not ym:
            F.warn(f"PMID {pmid}: 出版年月が分からないため、ネットワークの対象外にしました")
            continue
        inst_names: list[str] = []
        authors = []
        for au in a.findall("./AuthorList/Author"):
            last = (au.findtext("LastName") or "").strip()
            if not last:
                continue   # 団体著者(CollectiveName)は個人として扱わない
            idx = []
            for aff in au.findall("AffiliationInfo/Affiliation"):
                for n in institutions(_txt(aff)):
                    if n not in inst_names:
                        inst_names.append(n)
                    i = inst_names.index(n)
                    if i not in idx:
                        idx.append(i)
            authors.append([last, (au.findtext("ForeName") or "").strip(), (au.findtext("Initials") or "").strip(),
                            _orcid(au), idx])
        doi = next((x.text for x in art.findall("./PubmedData/ArticleIdList/ArticleId") if x.get("IdType") == "doi"), "") or ""
        out.append({"id": pmid, "ym": ym, "rec": {
            "t": title, "j": (a.findtext("./Journal/ISOAbbreviation") or a.findtext("./Journal/Title") or "").strip(),
            "d": doi.strip(), "tp": classify_topics(title, abstract), "in": inst_names, "au": authors}})
    return out


class PubMedSource(Source):
    name = "pubmed"

    def _query(self) -> str:
        return " OR ".join(f"({s['query']})" for s in NET_TOPICS.values())

    def _search(self, **window) -> tuple[list[str], int]:
        ids: list[str] = []
        start, count = 0, 0
        while True:
            params = {"db": "pubmed", "term": self._query(), "retmode": "json", "sort": "date",
                      "retmax": ESEARCH_PAGE, "retstart": start, **window}
            r = json.loads(F.eutils("esearch.fcgi", params)).get("esearchresult", {})
            count = int(r.get("count", 0))
            page = r.get("idlist", [])
            ids += page
            start += len(page)
            if not page or start >= count or len(ids) >= MONTH_MAX_IDS:
                break
            F._pubmed_sleep()
        return ids, count

    def _download(self, store: Store, ids: list[str]) -> int:
        new = [i for i in ids if not store.has(self.name, i)]
        got = 0
        for i in range(0, len(new), EFETCH_BATCH):
            chunk = new[i:i + EFETCH_BATCH]
            try:
                xml = F.eutils("efetch.fcgi", {"db": "pubmed", "id": ",".join(chunk), "retmode": "xml"})
                for item in parse_pubmed_xml(xml):
                    store.put(self.name, item["id"], item["ym"], item["rec"])
                    got += 1
            except Exception as e:  # noqa: BLE001
                F.warn(f"PubMedの著者情報の取得に失敗(次回やり直します): {e}", failed=True)
            F._pubmed_sleep()
        return got

    def update(self, store: Store, ctx: dict) -> None:
        today = ctx["today"]
        st = store.state.setdefault("pubmed", {"covered": [], "last_recent": None})
        # (1) 新着: 直近の登録分を取り直す(止まっていた日数ぶん、さかのぼる)
        gap = 0
        if st.get("last_recent"):
            try:
                gap = (today - datetime.strptime(st["last_recent"], "%Y-%m-%d").date()).days
            except ValueError:
                gap = 0
        days = min(RECENT_MAX_DAYS, max(RECENT_DAYS, gap + 2))
        try:
            ids, count = self._search(datetype="edat", reldate=days)
            got = self._download(store, ids)
            print(f"PubMed新着: 直近{days}日に{count}件 / 新しく保存 {got}件")
            if count > len(ids):
                F.warn(f"PubMed新着が{count}件ありましたが、{len(ids)}件だけ取得しました(次回に残りを取得)", failed=True)
            else:
                st["last_recent"] = today.strftime("%Y-%m-%d")
        except Exception as e:  # noqa: BLE001
            F.warn(f"PubMed新着の取得に失敗: {e}", failed=True)
        store.flush()
        # (2) 過去: 月ごとに新しい方から、予算の範囲でさかのぼる
        spent = 0
        covered = set(st.get("covered", []))
        y, m = today.year, today.month
        for _ in range(BACKFILL_YEARS * 12):
            ym = f"{y:04d}-{m:02d}"
            m -= 1
            if m == 0:
                y, m = y - 1, 12
            if ym in covered:
                continue
            if spent >= BACKFILL_BUDGET:
                break
            yy, mm = int(ym[:4]), int(ym[5:])
            last_day = calendar.monthrange(yy, mm)[1]
            try:
                ids, count = self._search(datetype="pdat", mindate=f"{yy}/{mm:02d}/01", maxdate=f"{yy}/{mm:02d}/{last_day:02d}")
                if count > len(ids):
                    F.warn(f"PubMed {ym} は{count}件ありましたが{len(ids)}件だけ取得しました(取りこぼしの可能性)")
                got = self._download(store, ids)
            except Exception as e:  # noqa: BLE001
                F.warn(f"PubMed {ym} の取得に失敗(次回やり直します): {e}", failed=True)
                break
            spent += max(got, 1)
            covered.add(ym)
            st["covered"] = sorted(covered)
            store.flush()                      # 1か月ごとに保存(途中で止まっても進捗が残る)
            print(f"PubMed過去分 {ym}: {len(ids)}件中 新規 {got}件")
        st["covered"] = sorted(covered)

    def records(self, store: Store):
        for (src, ym), recs in sorted(store.shards.items()):
            if src != self.name:
                continue
            for rid, r in recs.items():
                inst = r.get("in", [])
                people = []
                for last, fore, ini, orcid, idx in r.get("au", []):
                    people.append({"last": last, "fore": fore, "ini": ini, "orcid": orcid,
                                   "insts": [inst[i] for i in idx if i < len(inst)], "role": "author"})
                yield {"src": self.name, "id": rid, "type": "paper", "ym": ym, "topics": r.get("tp", []), "people": people}


# ---- 追加予定のデータソース(ひな形) -----------------------------
# ---- ClinicalTrials.gov ------------------------------------
# 取得の設定(検索語は、誤って拾いやすい短い語を避けています。増減はここで)
CT_TERMS = ['"endoscopic ultrasound"', '"endoscopic ultrasonography"', "EUS", "ERCP", '"endoscopic retrograde"',
            "cholangioscopy", '"endoscopic submucosal dissection"', '"endoscopic mucosal resection"', "polypectomy",
            '"peroral endoscopic myotomy"', "colonoscopy AND (\"artificial intelligence\" OR \"deep learning\" OR \"computer-aided\")",
            "endoscopy AND (\"artificial intelligence\" OR \"deep learning\")"]
CT_START_FROM = "2016-01-01"   # この日以降に開始した試験だけ取る
CT_PAGE = 200                  # 1回の通信で取る件数
CT_MAX_STUDIES = 6000          # 取りすぎ防止の上限
CT_REFRESH_DAYS = 7            # 全件を取り直す間隔(試験の情報は日々は変わらないため)
CT_SCHEMA = 2                  # 保存する項目の版(増やしたら上げる)
CT_ROLES = {"PRINCIPAL_INVESTIGATOR", "STUDY_DIRECTOR", "STUDY_CHAIR", "SUB_INVESTIGATOR"}

_CRED = {"md", "phd", "dr", "prof", "professor", "msc", "mph", "ms", "mba", "do", "mbbs", "mrcp", "frcp", "frcs", "bsc",
         "mmed", "dm", "jd", "rn", "facg", "fasge", "facp", "mhs", "ma", "mbchb", "mrcs", "dsc", "mpharm", "pharmd", "ph.d.",
         "m.d.", "ph.d", "m.d", "prof.", "dr.", "mr", "mr.", "mrs", "ms.", "mrs.", "cms", "ccrp", "dmd", "dds"}
_PARTICLES = {"van", "von", "de", "der", "den", "di", "da", "del", "della", "la", "le", "bin", "al", "el", "dos", "du", "ter", "ten"}


def _is_cred(tok: str) -> bool:
    return re.sub(r"[.\s]", "", tok).lower() in {re.sub(r"\.", "", c) for c in _CRED}


def parse_person_name(raw: str) -> tuple[str, str, str] | None:
    """"Masayuki Kitano, MD, PhD" / "Kitano, Masayuki" / "Prof. Dr. Jan van der Berg" → (姓, 名, 頭文字)。
    姓と名を確実に分けられない(1語だけなど)場合は None を返し、人物として扱いません。"""
    parts = [p.strip() for p in (raw or "").split(",") if p.strip()]
    parts = [p for p in parts if not _is_cred(p)] or []
    if not parts:
        return None
    if len(parts) >= 2 and len(parts[0].split()) == 1:          # "Kitano, Masayuki"
        last_s, fore_s = parts[0], parts[1]
    else:
        toks = [t for t in re.split(r"\s+", parts[0]) if t and not _is_cred(t)]
        if len(toks) < 2:
            return None
        k = len(toks) - 1
        while k - 1 >= 1 and toks[k - 1].lower() in _PARTICLES:
            k -= 1
        last_s, fore_s = " ".join(toks[k:]), " ".join(toks[:k])
    last_s = last_s.strip(" .")
    fore_toks = [t for t in re.split(r"[\s]+", fore_s) if t and not _is_cred(t)]
    if not last_s or not fore_toks or not re.search(r"[A-Za-z]", last_s):
        return None
    ini = "".join(re.sub(r"[^A-Za-z]", "", fold(t))[:1].upper() for t in fore_toks)
    return last_s, " ".join(fore_toks), ini


def _ct_ym(date_s: str | None) -> str | None:
    m = re.fullmatch(r"(\d{4})-(\d{2})(?:-\d{2})?", (date_s or "").strip())
    return f"{m.group(1)}-{m.group(2)}" if m else None


def parse_ct_study(st: dict) -> dict | None:
    """ClinicalTrials.gov API v2 の1件 → 保存用の記録。研究者の連絡先(メール・電話)は保存しません。"""
    ps = st.get("protocolSection", {})
    ident = ps.get("identificationModule", {})
    nct = (ident.get("nctId") or "").strip()
    title = (ident.get("briefTitle") or ident.get("officialTitle") or "").strip()
    ym = _ct_ym((ps.get("statusModule", {}).get("startDateStruct") or {}).get("date"))
    if not nct or not ym:
        return None
    cl = ps.get("contactsLocationsModule", {})
    conds = ps.get("conditionsModule", {})
    text_extra = " ".join([ps.get("descriptionModule", {}).get("briefSummary", "")] + conds.get("conditions", []) + conds.get("keywords", []))
    topics = classify_topics(title, text_extra)
    if not topics:
        return None
    sp = ps.get("sponsorCollaboratorsModule", {})
    lead = sp.get("leadSponsor", {}) or {}
    collabs = [[(c.get("name") or "").strip(), c.get("class") or ""] for c in (sp.get("collaborators") or []) if c.get("name")]
    locs = cl.get("locations", []) or []
    sites = {(l.get("facility") or "").strip().lower() or f"{l.get('city', '')}|{l.get('country', '')}" for l in locs}
    countries = {l.get("country") for l in locs if l.get("country")}
    inst_names: list[str] = []
    people: list[list] = []
    seen: set = set()

    def add(name: str, affil: str) -> None:
        nm = parse_person_name(name)
        if not nm:
            return
        idx = []
        for n in institutions(affil or ""):
            if n not in inst_names:
                inst_names.append(n)
            idx.append(inst_names.index(n))
        key = (last_key(nm[0]), nm[1].lower())
        if key in seen:
            return
        seen.add(key)
        people.append([nm[0], nm[1], nm[2], "", idx])

    for o in cl.get("overallOfficials", []) or []:
        if (o.get("role") or "PRINCIPAL_INVESTIGATOR") in CT_ROLES:
            add(o.get("name", ""), o.get("affiliation", ""))
    for loc in cl.get("locations", []) or []:
        for c in loc.get("contacts", []) or []:
            if c.get("role") in ("PRINCIPAL_INVESTIGATOR", "SUB_INVESTIGATOR"):
                add(c.get("name", ""), loc.get("facility", ""))
    return {"id": nct, "ym": ym, "rec": {
        "t": title, "j": "ClinicalTrials.gov", "d": "", "tp": topics, "in": inst_names, "au": people,
        "sp": [(lead.get("name") or "").strip(), lead.get("class") or ""], "co": collabs[:8],
        "ns": len(sites) if locs else 0, "nc": len(countries),
        "st": ps.get("statusModule", {}).get("overallStatus") or ""}}


class ClinicalTrialsSource(Source):
    """ClinicalTrials.gov(研究責任者・施設ごとの担当医師)。同じ試験に載っている人どうしを「同一研究」の線で結びます。

    ・試験情報は日々は変わらないため、CT_REFRESH_DAYS(7日)に1回、全件を取り直します。
    ・登録のない人・姓名を確実に分けられない人は、人物として扱いません。ORCIDはありません。
    ・同じ人がPubMedにも出ている場合は、姓+名+所属が一致するときだけ同一人物としてまとめます(共通の同定処理)。
    """
    name = "clinicaltrials"
    API = "https://clinicaltrials.gov/api/v2/studies"

    def _page(self, params: dict) -> dict:
        tries = [params, {k: v for k, v in params.items() if k not in ("fields", "filter.advanced")}]
        err = None
        for p in tries:
            try:
                return json.loads(F.http_get(self.API + "?" + urllib.parse.urlencode(p)))
            except Exception as e:  # noqa: BLE001
                err = e
        raise RuntimeError(err)

    def update(self, store: Store, ctx: dict) -> None:
        today = ctx["today"]
        st = store.state.setdefault("clinicaltrials", {"last_full": None})
        if st.get("schema") != CT_SCHEMA:        # 保存する項目を増やしたときは、日数に関係なく取り直す
            st["last_full"] = None
        if st.get("last_full"):
            try:
                if (today - datetime.strptime(st["last_full"], "%Y-%m-%d").date()).days < CT_REFRESH_DAYS:
                    print("ClinicalTrials.gov: 前回の取得から日が浅いため、今回はスキップ")
                    return
            except ValueError:
                pass
        params = {"query.term": "(" + ") OR (".join(CT_TERMS) + ")", "pageSize": CT_PAGE, "format": "json",
                  "countTotal": "true", "filter.advanced": f"AREA[StartDate]RANGE[{CT_START_FROM},MAX]",
                  "fields": "IdentificationModule|StatusModule|ContactsLocationsModule|DescriptionModule|ConditionsModule|SponsorCollaboratorsModule"}
        got = seen = 0
        token, total = None, 0
        while seen < CT_MAX_STUDIES:
            p = dict(params, **({"pageToken": token} if token else {}))
            try:
                data = self._page(p)
            except Exception as e:  # noqa: BLE001
                F.warn(f"ClinicalTrials.gov の取得に失敗(次回やり直します): {e}", failed=True)
                store.flush()
                return
            total = data.get("totalCount", total)
            for study in data.get("studies", []):
                seen += 1
                item = parse_ct_study(study)
                if item:
                    store.put(self.name, item["id"], item["ym"], item["rec"])
                    got += 1
            token = data.get("nextPageToken")
            if not token:
                break
            time.sleep(0.5)
        else:
            F.warn(f"ClinicalTrials.gov が{CT_MAX_STUDIES}件を超えたため、途中で打ち切りました")
        st["last_full"] = today.strftime("%Y-%m-%d")
        st["schema"] = CT_SCHEMA
        store.flush()
        print(f"ClinicalTrials.gov: 該当 {total}件 / 確認 {seen}件 / 研究者つきで保存 {got}件")

    def trials_summary(self, store: Store) -> list[list]:
        """画面の「多施設・企業関与の臨床研究」用の一覧。
        [NCT, 年月(整数), テーマのビット, タイトル, [主導スポンサー名, 区分], [[共同機関名, 区分],...], 施設数, 国数, 状態]"""
        out = []
        for (src, ym), recs in sorted(store.shards.items(), reverse=True):
            if src != self.name:
                continue
            for rid, r in sorted(recs.items()):
                if "sp" not in r:
                    continue          # 古い形式(次の取り直しで新しくなる)
                mask = sum(1 << TOPIC_NAMES.index(t) for t in r.get("tp", []) if t in TOPIC_NAMES)
                out.append([rid, int(ym.replace("-", "")), mask, r.get("t", ""), r["sp"], r.get("co", []),
                            r.get("ns", 0), r.get("nc", 0), r.get("st", "")])
        return out

    def records(self, store: Store):
        for (src, ym), recs in sorted(store.shards.items()):
            if src != self.name:
                continue
            for rid, r in recs.items():
                inst = r.get("in", [])
                if not r.get("au"):
                    continue
                people = [{"last": last, "fore": fore, "ini": ini, "orcid": "",
                           "insts": [inst[i] for i in idx if i < len(inst)], "role": "investigator"}
                          for last, fore, ini, _o, idx in r.get("au", [])]
                yield {"src": self.name, "id": rid, "type": "trial", "ym": ym, "topics": r.get("tp", []), "people": people}


class ConferenceSource(Source):
    """公開された学会プログラム(演者・共同演者・座長・セッション)。まだ実装していません。

    実装するときの目安:
      ・学会ごとに公開形式(HTML・PDF・CSV)が違うので、学会ごとに小さなクラスを作ります
      ・records(): {"src": "jges-2025", "type": "session", "id": セッションID, "ym": 開催年月, "topics": [...],
                   "people": [{"last","fore","ini","orcid":"", "insts":[所属], "role":"speaker" or "chair"}]}
      ・type が "session" のレコードは、画面で「同一セッション」の線として描かれます
      ・日本語名簿は、ローマ字化や所属の表記ゆれがあるため、同定の信頼度は低めに出ます(ORCIDがないため)
    """
    name = "conference"


# ORCIDの公開API(業績・所属の補強)は、ここに enrich_with_orcid() を足す想定です。
# いまは、PubMedの著者欄に載っているORCID iDだけを同定に使っています(通信なし)。

SOURCES: list[Source] = [PubMedSource(), ClinicalTrialsSource()]   # 新しいソースを作ったら、ここに足す


# ------------------------------------------------------------
# 研究者の同定
# ------------------------------------------------------------
class UnionFind:
    def __init__(self, n: int):
        self.p = list(range(n))

    def find(self, x: int) -> int:
        p = self.p
        while p[x] != x:
            p[x] = p[p[x]]
            x = p[x]
        return x

    def union(self, a: int, b: int) -> int:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[rb] = ra
        return ra


def resolve_people(recs: list[dict]):
    """著者の出現(論文ごとの1人)を「研究者」にまとめる。保守的に: 根拠が重ならなければ統合しない。"""
    apps = []          # (rec_i, last, fore, ini, orcid, inst_keys)
    rec_apps: list[list[int]] = []
    inst_display: dict[str, str] = {}
    for ri, r in enumerate(recs):
        idxs = []
        for p in r["people"]:
            if not p.get("last"):
                continue
            keys = []
            for n in p.get("insts", []):
                k = inst_key(n)
                if k:
                    inst_display.setdefault(k, n)
                    keys.append(k)
            apps.append((ri, p["last"], p.get("fore", ""), p.get("ini", ""), p.get("orcid", ""), tuple(keys)))
            idxs.append(len(apps) - 1)
        rec_apps.append(idxs)
    n = len(apps)
    parts = [fore_parts(a[2], a[3]) for a in apps]                       # (名, 頭文字, ミドル)
    nkey = [f"{last_key(a[1])}_{parts[i][1]}" for i, a in enumerate(apps)]
    uf = UnionFind(n)
    recset: dict[int, set] = {}        # 根 → その研究者が載っている論文(統合後のみ)
    orc: dict[int, set] = {}           # 根 → ORCIDの集合
    for i, a in enumerate(apps):
        if a[4]:
            orc[i] = {a[4]}

    def recs_of(root: int) -> set:
        return recset.get(root) or {apps[root][0]}

    def try_union(a: int, b: int) -> bool:
        ra, rb = uf.find(a), uf.find(b)
        if ra == rb:
            return False
        oa, ob = orc.get(ra, set()), orc.get(rb, set())
        if oa and ob and oa.isdisjoint(ob):
            return False                                 # ORCIDが違えば別人
        sa, sb = recs_of(ra), recs_of(rb)
        if not sa.isdisjoint(sb):
            return False                                 # 同じ論文に載っている2人は別人
        root = uf.union(ra, rb)
        other = rb if root == ra else ra
        recset[root] = sa | sb
        recset.pop(other, None)
        if oa or ob:
            orc[root] = oa | ob
            orc.pop(other, None)
        return True

    # 段階1: ORCIDが同じなら同一人物(名前の表記が違っても)
    by_orcid: dict[str, int] = {}
    for i, a in enumerate(apps):
        if a[4]:
            if a[4] in by_orcid:
                try_union(by_orcid[a[4]], i)
            else:
                by_orcid[a[4]] = i
    # 段階2: 姓+フルネームの名+所属機関が一致(根拠A+B)
    bucket: dict[tuple, int] = {}
    for i, a in enumerate(apps):
        first = parts[i][0]
        if not first:
            continue
        for k in a[5]:
            sig = (last_key(a[1]), first, k)
            if sig in bucket:
                try_union(bucket[sig], i)
            else:
                bucket[sig] = i

    # 段階3: 同じ名前(姓+頭文字)の候補どうしを、根拠の重なりで統合(2種類以上の根拠が必要)
    def evidence(root_members: list[int]) -> dict:
        ev = {"full": set(), "mid": set(), "inst": set(), "co": set(), "top": set(), "orc": set()}
        for i in root_members:
            ri = apps[i][0]
            if parts[i][0]:
                ev["full"].add(parts[i][0])
            ev["mid"] |= parts[i][2]
            ev["inst"].update(apps[i][5])
            if apps[i][4]:
                ev["orc"].add(apps[i][4])
            ev["top"].update(recs[ri]["topics"])
            if len(rec_apps[ri]) <= MAX_AUTHORS_FOR_EDGES:
                ev["co"].update(nkey[j] for j in rec_apps[ri] if j != i)
        return ev

    groups: dict[str, set] = defaultdict(set)
    for i in range(n):
        groups[nkey[i]].add(uf.find(i))
    members: dict[int, list[int]] = defaultdict(list)
    for i in range(n):
        members[uf.find(i)].append(i)

    def compatible(ea: dict, eb: dict) -> bool:
        if ea["orc"] and eb["orc"] and ea["orc"].isdisjoint(eb["orc"]):
            return False
        if ea["full"] and eb["full"] and ea["full"].isdisjoint(eb["full"]):
            return False                                  # 名のフルネームが食い違えば別人
        if ea["mid"] and eb["mid"] and ea["mid"].isdisjoint(eb["mid"]):
            return False
        return True

    def score(ea: dict, eb: dict) -> int:
        s = 0
        if ea["full"] & eb["full"]:
            s += 2                                        # 根拠A: フルネームの名が一致
        if ea["inst"] & eb["inst"]:
            s += 2                                        # 根拠B: 所属機関が一致
        shared = len(ea["co"] & eb["co"])
        s += 2 if shared >= 2 else (1 if shared == 1 else 0)   # 根拠C: 共著者の重なり
        if len(ea["top"] & eb["top"]) >= 2:
            s += 1                                        # 根拠D: 研究テーマの重なり(補助)
        return s

    skipped_groups = 0
    for key, roots0 in groups.items():
        roots = {uf.find(r) for r in roots0}
        if len(roots) < 2:
            continue
        if len(roots) > STAGE3_MAX_CLUSTERS:
            skipped_groups += 1
            continue
        evs = {r: evidence(members[r]) for r in roots}
        while True:
            best, pair = 0, None
            rl = sorted(evs)
            for x in range(len(rl)):
                for y in range(x + 1, len(rl)):
                    a, b = rl[x], rl[y]
                    if not recs_of(a).isdisjoint(recs_of(b)) or not compatible(evs[a], evs[b]):
                        continue
                    s = score(evs[a], evs[b])
                    if s > best:
                        best, pair = s, (a, b)
            if not pair or best < 4:
                break
            a, b = pair
            if not try_union(a, b):
                break
            root = uf.find(a)
            merged = {k: evs[a][k] | evs[b][k] for k in evs[a]}
            members[root] = members[a] + members[b]
            for r in (a, b):
                evs.pop(r, None)
                if r != root:
                    members.pop(r, None)
            evs[root] = merged
    # 最終の所属をまとめる
    final: dict[int, list[int]] = defaultdict(list)
    for i in range(n):
        final[uf.find(i)].append(i)
    group_roots: dict[str, set] = defaultdict(set)
    for i in range(n):
        group_roots[nkey[i]].add(uf.find(i))
    return apps, parts, nkey, rec_apps, final, group_roots, inst_display, skipped_groups


def person_level(mem: list[int], apps, parts, rec_apps, recs, nkey) -> tuple[str, int, int]:
    """(信頼度, ORCID付きの論文数, 論文数)。"""
    npap = len({apps[i][0] for i in mem})
    oc = len({apps[i][0] for i in mem if apps[i][4]})
    if oc == npap:
        return "orcid", oc, npap
    if npap == 1:
        return "single", oc, npap
    s = 0
    fulls = Counter(parts[i][0] for i in mem if parts[i][0])
    if fulls and fulls.most_common(1)[0][1] >= 2:
        s += 1                                             # 根拠A: 同じフルネームが複数の論文に
    inst_papers: dict[str, set] = defaultdict(set)
    co_papers: dict[str, set] = defaultdict(set)
    for i in mem:
        ri = apps[i][0]
        for k in apps[i][5]:
            inst_papers[k].add(ri)
        if len(rec_apps[ri]) <= MAX_AUTHORS_FOR_EDGES:
            for j in rec_apps[ri]:
                if j != i:
                    co_papers[nkey[j]].add(ri)
    if any(len(v) >= 2 for v in inst_papers.values()):
        s += 1                                             # 根拠B: 同じ所属が複数の論文に
    if sum(1 for v in co_papers.values() if len(v) >= 2) >= 2:
        s += 1                                             # 根拠C: 同じ共著者が複数の論文に
    return ("high" if s >= 3 else "medium"), oc, npap


# ------------------------------------------------------------
# network.json の作成
# ------------------------------------------------------------
def build_network(recs: list[dict], store_info: dict, trials: list | None = None) -> dict:
    apps, parts, nkey, rec_apps, final, group_roots, inst_display, skipped = resolve_people(recs)
    kept = []
    for root, mem in final.items():
        npap = len({apps[i][0] for i in mem})
        if npap >= MIN_PAPERS:
            kept.append((npap, root))
    kept.sort(key=lambda x: (-x[0], x[1]))
    if len(kept) > MAX_PEOPLE:
        F.warn(f"研究者が{len(kept)}人いるため、論文数の多い{MAX_PEOPLE}人だけを出力します")
        kept = kept[:MAX_PEOPLE]
    pid_of_root = {root: i for i, (_, root) in enumerate(kept)}
    root_of = {i: root for root, mem in final.items() for i in mem}

    inst_index: dict[str, int] = {}
    inst_names: list[str] = []
    people = []
    for npap, root in kept:
        mem = final[root]
        level, oc, _ = person_level(mem, apps, parts, rec_apps, recs, nkey)
        names = Counter()
        for i in mem:
            if parts[i][0]:
                names[(apps[i][2].strip(), apps[i][1].strip())] += 1
        if names:
            fore, last = names.most_common(1)[0][0]
        else:
            fore, last = Counter((apps[i][3] or apps[i][2], apps[i][1]) for i in mem).most_common(1)[0][0]
        orc = Counter(apps[i][4] for i in mem if apps[i][4])
        ic = Counter()
        for i in mem:
            for k in set(apps[i][5]):
                ic[k] += 1
        ilist = []
        for k, c in ic.most_common(3):
            if k not in inst_index:
                inst_index[k] = len(inst_names)
                inst_names.append(inst_display[k])
            ilist.append([inst_index[k], c])
        yms = sorted(recs[apps[i][0]]["ym"] for i in mem)
        same = max(len(group_roots[nkey[i]]) for i in mem) - 1
        people.append({"n": f"{fore} {last}".strip(), "o": orc.most_common(1)[0][0] if orc else "", "lv": level,
                       "np": npap, "oc": oc, "hm": same, "i": ilist, "y": [int(yms[0][:4]), int(yms[-1][:4])]})

    src_codes = {k: i for i, k in enumerate(SOURCE_INFO)}
    out_recs = []
    for ri, r in enumerate(recs):
        pids = sorted({pid_of_root[root_of[a]] for a in rec_apps[ri] if root_of[a] in pid_of_root})
        if not pids:
            continue
        mask = sum(1 << TOPIC_NAMES.index(t) for t in r["topics"] if t in TOPIC_NAMES)
        out_recs.append([r["id"], int(r["ym"].replace("-", "")), mask, pids,
                         RECORD_TYPES.index(r["type"]), src_codes.get(r["src"], 0), len(rec_apps[ri])])
    out_recs.sort(key=lambda x: (-x[1], x[0]))
    return {
        "schema": 1,
        "generated": datetime.now(JST).strftime("%Y-%m-%d %H:%M"),
        "meta": {
            "sources": [{"key": k, **v} for k, v in SOURCE_INFO.items()],
            "record_types": RECORD_TYPES,
            "topics": TOPIC_NAMES,
            "min_papers": MIN_PAPERS,
            "max_authors_for_edges": MAX_AUTHORS_FOR_EDGES,
            "counts": {"records": len(recs), "appearances": len(apps), "people_total": len(final), "people_kept": len(people),
                       "skipped_common_name_groups": skipped},
            "coverage": store_info,
        },
        "trials": trials or [],
        "insts": inst_names,
        "people": people,
        "records": out_recs,
    }


def coverage_info(store: Store) -> dict:
    st = store.state.get("pubmed", {})
    today = datetime.now(JST).date()
    wanted = []
    y, m = today.year, today.month
    for _ in range(BACKFILL_YEARS * 12):
        wanted.append(f"{y:04d}-{m:02d}")
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    covered = set(st.get("covered", []))
    missing = [w for w in wanted if w not in covered]
    return {"target_oldest": wanted[-1], "months_missing": len(missing), "complete": not missing,
            "last_recent": st.get("last_recent")}


def main(argv: list[str]) -> None:
    build_only = "--build" in argv
    store = Store()
    ctx = {"today": datetime.now(JST).date()}
    if not build_only:
        for src in SOURCES:
            try:
                src.update(store, ctx)
            except Exception as e:  # noqa: BLE001
                F.warn(f"{src.name} の更新に失敗: {e}", failed=True)
        store.flush()
    recs = [r for src in SOURCES for r in src.records(store)]
    if not recs:
        print("保存済みの論文がまだありません(network.json は作りません)")
        return
    trials = [t for src in SOURCES if hasattr(src, "trials_summary") for t in src.trials_summary(store)]
    net = build_network(recs, coverage_info(store), trials)
    OUTPUT.write_text(json.dumps(net, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    c = net["meta"]["counts"]
    print(f"完了: 論文 {c['records']}件 / 著者の出現 {c['appearances']} / 研究者(まとめ後) {c['people_total']}人 "
          f"→ 図の対象 {c['people_kept']}人(論文{MIN_PAPERS}本以上) / network.json {OUTPUT.stat().st_size / 1e6:.1f}MB")
    cov = net["meta"]["coverage"]
    print(f"取得状況: 過去{BACKFILL_YEARS}年のうち、未取得 {cov['months_missing']}か月" + ("(完了)" if cov["complete"] else "(次回以降に続きを取得します)"))


if __name__ == "__main__":
    main(sys.argv[1:])
