#!/usr/bin/env python3
"""消化器内視鏡 関連の論文・ニュースを集めて data.json に蓄積するスクリプト。

標準ライブラリだけで動くので、追加のインストールは不要です。
GitHub Actions から毎日実行される想定ですが、手元でも `python fetch.py` で動きます。

▼ 自分好みに変えたいときは、下の「設定」の部分だけ触ればOKです。
   (検索式・ニュース元・テーマ分類・重点の判定基準・保存期間は、すべて設定部にあります)
▼ APIキーなどはファイルに書きません。必要なら環境変数(GitHubではSecrets)で渡します。
   NCBI_API_KEY ... 省略可。PubMedの取得制限がゆるくなります。
"""

import html
import json
from collections import Counter
import os
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

# ============================================================
# 設定
# ============================================================

# ------------------------------------------------------------
# 1. PubMed(論文)
# ------------------------------------------------------------
# 領域ごとに検索式を分けています。分けることで1回の件数が減り、取りこぼしにくくなります。
# 同じ論文が複数の領域に当たっても、PMIDで1件にまとめられます。
PUBMED_QUERY_GROUPS = {
    "EUS・ERCP・胆膵": (
        '"ERCP"[Title/Abstract] OR "EUS"[Title/Abstract] '
        'OR "endoscopic ultrasound"[Title/Abstract] OR "endoscopic ultrasonography"[Title/Abstract] '
        'OR "endoscopic retrograde"[Title/Abstract] OR cholangioscop*[Title/Abstract] '
        'OR pancreatoscop*[Title/Abstract] OR "sphincterotomy"[Title/Abstract] '
        'OR "hepaticogastrostomy"[Title/Abstract] OR "choledochoduodenostomy"[Title/Abstract] '
        'OR "lumen-apposing"[Title/Abstract] OR "necrosectomy"[Title/Abstract] '
        'OR ("gastroenterostomy"[Title/Abstract] AND endoscop*[Title/Abstract]) '
        'OR ("biliary"[Title/Abstract] AND endoscop*[Title/Abstract]) '
        'OR ("pancreatic"[Title/Abstract] AND endoscop*[Title/Abstract])'
    ),
    "ESD・EMR・内視鏡治療": (
        '"endoscopic submucosal dissection"[Title/Abstract] OR "endoscopic mucosal resection"[Title/Abstract] '
        'OR "endoscopic resection"[Title/Abstract]'
    ),
    "大腸・上部消化管": (
        '"colonoscopy"[Title/Abstract] OR "esophagogastroduodenoscopy"[Title/Abstract] '
        'OR "upper gastrointestinal endoscopy"[Title/Abstract] OR "gastroscopy"[Title/Abstract]'
    ),
    "AI・新技術": (
        '("artificial intelligence"[Title/Abstract] OR "deep learning"[Title/Abstract] '
        'OR "computer-aided"[Title/Abstract]) AND endoscop*[Title/Abstract]'
    ),
    "その他(総合)": (
        '"Endoscopy, Gastrointestinal"[MeSH Terms] OR "capsule endoscopy"[Title/Abstract] '
        'OR "bronchoscopy"[Title/Abstract] OR "gastrointestinal endoscopy"[Title/Abstract] '
        'OR enteroscopy[Title/Abstract]'
    ),
}
PUBMED_DAYS = 14            # 通常、直近何日分を取りにいくか(Entrez登録日ベース)
PUBMED_OVERLAP_DAYS = 2     # 前回成功日からの空き日数に、この日数を足して取りこぼしを防ぐ
PUBMED_MAX_DAYS = 60        # 空き日数が長くても、遡るのはこの日数まで
PUBMED_PAGE_SIZE = 200      # 1ページの件数(ページを送って全件取る)
PUBMED_MAX_PER_GROUP = 1000 # 1つの検索式で取る件数の安全上限(超えたら警告を出す)

# ------------------------------------------------------------
# 2. ニュース・ソース
# ------------------------------------------------------------
NEWS_DAYS = 7               # 通常、直近何日分のニュースを取るか
NEWS_MAX_DAYS = 30

# (a) キーワード検索(Googleニュース)。言語が "ja" なら「国内」、"en" なら「海外」。
NEWS_QUERIES = [
    ("消化器内視鏡", "消化器内視鏡 OR 内視鏡治療 OR 内視鏡 ESD", "ja"),
    ("内視鏡AI", "内視鏡 AI 診断支援", "ja"),
    ("内視鏡 機器・承認", "内視鏡 承認 OR 保険適用 OR 新製品", "ja"),
    ("ERCP・EUS", "ERCP OR 超音波内視鏡 OR 膵胆道 内視鏡", "ja"),
    ("Interventional EUS", "超音波内視鏡 EUS-BD OR EUS-HGS OR 胆道ドレナージ OR 胃空腸吻合", "ja"),
    ("胆道鏡", "胆道鏡 OR cholangioscopy", "ja"),
    ("GI endoscopy", "gastrointestinal endoscopy", "en"),
    ("Endoscopy AI", "endoscopy artificial intelligence", "en"),
    ("ERCP/EUS", "ERCP OR endoscopic ultrasound", "en"),
    ("Interventional EUS", "EUS-guided biliary drainage OR gastroenterostomy OR lumen-apposing metal stent", "en"),
    ("Cholangioscopy", "cholangioscopy", "en"),
]

# (b) 主要学会のニュース / (c) GI関連メーカーのプレスリリース
#     サイトのドメインを書くだけで、「そのサイトの記事だけをGoogleニュースで検索」します。
#     RSSのURLを調べなくてよい代わりに、Googleニュースに載っていない記事は拾えません。
#     (追加・削除は自由。lang は "ja" か "en"、region は "domestic" か "overseas")
SOCIETIES = [
    {"name": "日本消化器内視鏡学会", "site": "jges.net", "lang": "ja", "region": "domestic"},
    {"name": "日本消化器病学会", "site": "jsge.or.jp", "lang": "ja", "region": "domestic"},
    {"name": "ASGE", "site": "asge.org", "lang": "en", "region": "overseas"},
    {"name": "ESGE", "site": "esge.com", "lang": "en", "region": "overseas"},
    {"name": "AGA", "site": "gastro.org", "lang": "en", "region": "overseas"},
]
COMPANIES = [
    {"name": "オリンパス", "site": "olympus.co.jp", "lang": "ja", "region": "domestic"},
    {"name": "Olympus (Global)", "site": "olympus-global.com", "lang": "en", "region": "overseas"},
    {"name": "富士フイルム", "site": "fujifilm.com", "lang": "ja", "region": "domestic"},
    {"name": "PENTAX Medical", "site": "pentaxmedical.com", "lang": "en", "region": "overseas"},
    {"name": "Boston Scientific", "site": "bostonscientific.com", "lang": "en", "region": "overseas"},
    {"name": "Cook Medical", "site": "cookmedical.com", "lang": "en", "region": "overseas"},
    {"name": "Medtronic", "site": "news.medtronic.com", "lang": "en", "region": "overseas"},
]
SITE_KEYWORDS = {  # サイト検索に添えるキーワード(そのサイトの内視鏡関連だけに絞る)
    "ja": "内視鏡 OR 消化器",
    "en": "endoscopy OR endoscopic OR ERCP OR EUS",
}

# (d) 主要GI雑誌 — PubMedを「雑誌名」で検索します(RSSのURLより確実です)。
#     journal は PubMed(NLM)の略称。all_articles が True なら、その雑誌の新着は全部取り込み、
#     False なら、上の領域別検索式にも当てはまるもの(=内視鏡関連)だけ取り込みます。
JOURNALS = [
    {"journal": "Gastrointest Endosc", "all_articles": True},
    {"journal": "Endoscopy", "all_articles": True},
    {"journal": "Dig Endosc", "all_articles": True},
    {"journal": "Endosc Int Open", "all_articles": True},
    {"journal": "DEN Open", "all_articles": True},
    {"journal": "Endosc Ultrasound", "all_articles": True},
    {"journal": "VideoGIE", "all_articles": True},
    {"journal": "Clin Endosc", "all_articles": True},
    {"journal": "Gastroenterology", "all_articles": False},
    {"journal": "Gut", "all_articles": False},
    {"journal": "Clin Gastroenterol Hepatol", "all_articles": False},
    {"journal": "Am J Gastroenterol", "all_articles": False},
    {"journal": "J Gastroenterol", "all_articles": False},
    {"journal": "J Hepatobiliary Pancreat Sci", "all_articles": False},
    {"journal": "Lancet Gastroenterol Hepatol", "all_articles": False},
]

# (e) RSSのURLを直接指定したいとき(雑誌・学会・企業・どれでも)。最初は空です。
#     例:
#     {"name": "○○学会ニュース", "url": "https://example.com/feed.xml",
#      "category": "society",   # "journal"(雑誌) / "society"(学会) / "press"(プレス) / "news"
#      "kind": "news",          # 雑誌の論文RSSなら "paper"
#      "region": "domestic",    # "domestic"(国内) / "overseas"(海外)
#      "filter": True},         # True なら、内視鏡に関係ない記事は捨てる(下のRELEVANCE_TERMS)
RSS_SOURCES = [
]
RELEVANCE_TERMS = [  # RSS_SOURCES で filter=True のとき、どれか1つ含む記事だけ残す
    "endoscop*", "endosonography", "ERCP", "EUS", "colonoscop*", "gastroscop*",
    "bronchoscop*", "cholangioscop*", "ESD", "EMR", "内視鏡", "消化管",
]

# ------------------------------------------------------------
# 3. テーマ分類(ダッシュボードのテーマボタン)
# ------------------------------------------------------------
# ・英字の語は「前後が英数字でない」場合だけ一致します(例: "AI" は "Said" には当たりません)
# ・末尾に * を付けると前方一致(例: "pancrea*" → pancreatic, pancreatitis)
# ・すべて大文字の語(EUS, ERCP, AI など)は大文字小文字を区別します
# ・日本語は部分一致です
TOPICS = {
    "ESD/EMR": ["ESD", "EMR", "submucosal dissection", "mucosal resection", "粘膜下層剥離", "粘膜切除"],
    "AI・診断支援": ["artificial intelligence", "deep learning", "machine learning", "computer-aided",
                  "AI", "人工知能", "診断支援", "ディープラーニング"],
    "胆膵・ERCP": ["ERCP", "pancrea*", "biliary", "bile duct", "胆管", "膵", "胆道"],
    "EUS": ["endoscopic ultrasound", "endoscopic ultrasonography", "EUS", "超音波内視鏡"],
    "Interventional EUS": [
        "EUS-BD", "EUS-HGS", "EUS-CDS", "EUS-GBD", "EUS-PD", "EUS-GE", "EUS-GJ", "EUS-AG",
        "EUS-guided", "endoscopic ultrasound-guided", "endoscopic ultrasonography-guided",
        "hepaticogastrostomy", "choledochoduodenostomy", "gastroenterostomy", "gastrojejunostomy",
        "gallbladder drainage", "pancreatic duct drainage", "lumen-apposing", "LAMS", "necrosectomy",
        "pancreatic fluid collection", "walled-off", "rendezvous",
        "gastric varices", "gastric variceal", "cyanoacrylate", "coil embolization",
        "超音波内視鏡下", "EUS下", "胃空腸吻合", "肝内胆管胃吻合", "胆管十二指腸吻合",
        "ネクロセクトミー", "胃静脈瘤",
    ],
    "Cholangioscopy": ["cholangioscop*", "SpyGlass", "胆道鏡", "胆管鏡"],
    "大腸": ["colonoscopy", "colorectal", "colon", "colonic", "polyp*", "大腸", "ポリープ"],
    "食道・胃": ["esophag*", "gastric", "stomach", "Barrett", "食道", "胃", "ピロリ", "H. pylori"],
    "気管支鏡": ["bronchoscop*", "airway", "気管支"],
    "カプセル・小腸": ["capsule endoscopy", "small bowel", "enteroscopy", "カプセル", "小腸"],
    "機器・承認": ["承認", "保険適用", "保険収載", "新製品", "発売", "FDA", "clearance", "PMDA", "薬事"],
}
# テーマごとの「タイトルにこれが入っていたらそのテーマにはしない」語
TOPIC_EXCLUDE = {
    "Interventional EUS": ["fine-needle", "fine needle", "FNA", "FNB", "tissue acquisition", "biopsy",
                           "生検", "穿刺吸引", "laparoscopic", "robotic", "surgical", "percutaneous", "腹腔鏡"],
}
TOPIC_ABSTRACT_MIN_HITS = 2   # タイトルに無くても、抄録に「別々の語」がこの数以上あればテーマを付ける(0で無効)
TOPIC_TITLE_ONLY = ["機器・承認"]  # このテーマは抄録を見ない(論文の抄録で誤って付きやすいため)

# ------------------------------------------------------------
# 4. 重点(★)の判定基準 — ダッシュボードの「★ 重点」とメール通知の対象
# ------------------------------------------------------------
# タイトルと抄録(ニュースは概要)を見て、次のどれかに当てはまれば重点にします。
#   ルール1: タイトルに strong_terms がある
#   ルール2: 抄録に strong_terms が abstract_strong_min 回以上ある(1回だけの言及は背景説明が多い)
#   ルール3: タイトルに domain_terms があり、かつ technique_terms(または抄録のstrong_terms)もあり、
#            かつタイトルに negative_terms が無い(胆膵の外科・化学療法などを除くため)
# 判定の理由は data.json の focus_reason に残り、ダッシュボードの「★ 重点」に
# マウスを乗せると見られます。外れが多い語は、ここから削ってください。
FOCUS_RULES = {
    "strong_terms": [  # 内視鏡手技を指す、ほぼ曖昧さのない語
        "ERCP", "EUS", "endoscopic ultrasound", "endoscopic ultrasonography", "endosonography",
        "endoscopic retrograde", "cholangioscop*", "pancreatoscop*", "SpyGlass",
        "sphincterotomy", "papillotomy", "papillectomy", "EPBD", "ENBD", "ERBD",
        "hepaticogastrostomy", "choledochoduodenostomy", "lumen-apposing", "LAMS", "necrosectomy",
        "超音波内視鏡", "逆行性膵胆管造影", "内視鏡的逆行性", "胆道鏡", "胆管鏡", "膵管鏡",
        "胆道ドレナージ", "胆管ドレナージ", "乳頭切開", "乳頭括約筋切開",
    ],
    "domain_terms": [  # 胆膵などの領域を指す語(これだけでは重点にしない)
        "biliary", "bile duct", "cholangi*", "choledoch*", "pancrea*", "gallbladder", "gallstone",
        "papilla*", "ampullary", "gastroenterostomy", "gastrojejunostomy", "gastric varices",
        "gastric variceal", "pancreatic fluid collection", "walled-off",
        "胆管", "胆道", "胆嚢", "膵", "乳頭", "胃空腸吻合", "胃静脈瘤",
    ],
    "technique_terms": [  # 内視鏡的な手技・器具を指す語
        "endoscop*", "stent*", "drainage", "lithotripsy", "sphincter*", "needle", "ablation",
        "ductoscopy", "内視鏡", "ステント", "ドレナージ", "結石破砕", "穿刺",
    ],
    "negative_terms": [  # タイトルにあればルール3を適用しない
        "percutaneous", "laparoscopic", "robotic", "robot-assisted", "pancreatoduodenectomy",
        "pancreaticoduodenectomy", "hepatectomy", "transplant*", "chemotherapy", "radiotherapy",
        "MRCP", "経皮", "腹腔鏡", "ロボット",
    ],
    "abstract_strong_min": 2,
}

# ------------------------------------------------------------
# 5. 国内/海外の分け方
# ------------------------------------------------------------
# ニュース: ソース設定のregion(検索の言語が ja なら国内)。
# 論文: 筆頭著者または最終著者の所属に "Japan" がある、または日本語の論文なら「国内」。

# ------------------------------------------------------------
# 6. 保存ルール
# ------------------------------------------------------------
KEEP_DAYS = 365          # 「初回取得日(first_seen)」も「出版日」もこれより古い記事だけ捨てる
ABSTRACT_KEEP_DAYS = 180 # 初回取得日からこれより古い記事は、抄録だけ消してファイルを軽くする
ABSTRACT_MAX_CHARS = 1200
OUTPUT = Path(__file__).with_name("data.json")
USER_AGENT = "endoscopy-dashboard/1.0 (personal use)"

# ------------------------------------------------------------
# 7. ホットワード(デバイス・スコープ名と、頻出語)
# ------------------------------------------------------------
# 3種類の方法で拾います。どれも「ダッシュボードのホットワード欄」に出ます。
#  (1) 辞書: 下の DEVICE_DICT に書いた製品名・メーカー名(確実。ただし載せた分だけ)
#  (2) 型番: オリンパス系のスコープ型番(例: TJF-Q290V, GF-UCT260)を自動で拾う
#  (3) 候補: 抄録の中で「名前 (メーカー名, 都市, 国)」と書かれている箇所から、辞書にない製品名を自動で拾う
#      (例: "a 25G ProCore needle (Cook Medical, Bloomington, IN, USA)" → ProCore needle)
#      (3)は精度が高くないので、画面では「候補」と表示します。良い候補は辞書に足してください。
#
# ★辞書の初期値は、代表的な製品だけの出発点です(網羅していません)。
#   足すときは、「表示名: [この名前でも探す表記, ...]」の形で1行足します。
#   ・英字は前後が英数字でないときだけ一致。すべて大文字の語(AXIOS など)は大文字小文字を区別します。
#   ・"Acquire" のように普通の英単語と同じ名前は、"re:" で始めて正規表現にし、前後の語で絞ります。
DEVICE_DICT = {
    "スコープ・システム": {
        "EVIS X1": ["EVIS X1", "EVIS-X1"],
        "EVIS EXERA III": ["EVIS EXERA III", "EXERA III", "EVIS EXERA 3"],
        "ELUXEO": ["ELUXEO"],
        "LASEREO": ["LASEREO"],
        "EXALT Model D": ["EXALT Model D", "EXALT"],
        "aScope": ["aScope", "aScope Duodeno"],
        "G-EYE": ["G-EYE"],
        "Third Eye Retroscope": ["Third Eye Retroscope"],
        "Invendoscope": ["Invendoscope"],
    },
    "胆道鏡・膵管鏡": {
        "SpyGlass": ["SpyGlass", "SpyScope", "SpyBite"],
        "eyeMax": ["eyeMax"],
        "Polyscope": ["Polyscope"],
    },
    "ステント": {
        "AXIOS": ["AXIOS", "Hot AXIOS", "HotAXIOS"],
        "Spaxus": ["Spaxus"],
        "NAGI": ["NAGI"],
        "Niti-S": ["Niti-S"],
        "HANAROSTENT": ["HANAROSTENT", "Hanaro stent"],
        "WallFlex": ["WallFlex"],
        "Zilver 635": ["Zilver 635", "Zilver"],
        "Viabil": ["Viabil"],
    },
    "穿刺針・生検針": {
        "ProCore": ["ProCore"],
        "SharkCore": ["SharkCore"],
        "EchoTip": ["EchoTip"],
        "Acquire": [r"re:\bAcquire(?=\s+(?:needle|FNB|\d{2}\s?-?G))"],
        "Expect": [r"re:\bExpect(?=\s+(?:slimline|needle|FNA|\d{2}\s?-?G))"],
    },
    "ナイフ・高周波": {
        "DualKnife": ["DualKnife", "Dual knife", "Dual-knife"],
        "IT knife": ["IT knife", "IT-knife", "ITknife"],
        "FlushKnife": ["FlushKnife", "Flush knife"],
        "HookKnife": ["HookKnife", "Hook knife"],
        "Clutch Cutter": ["Clutch Cutter"],
        "SB knife": ["SB knife", "SB-knife"],
        "HybridKnife": ["HybridKnife", "Hybrid knife"],
        "ProKnife": ["ProKnife"],
    },
    "クリップ・縫合": {
        "OTSC": ["OTSC", "over-the-scope clip", "over-the-scope-clip", "over the scope clip"],
        "Resolution 360": ["Resolution 360", "Resolution360"],
        "QuickClip": ["QuickClip"],
        "EZ Clip": ["EZ Clip", "EZ-Clip"],
        "OverStitch": ["OverStitch"],
        "X-Tack": ["X-Tack"],
    },
    "止血・粘膜下注入・その他処置具": {
        "Hemospray": ["Hemospray"],
        "EndoClot": ["EndoClot"],
        "Nexpowder": ["Nexpowder"],
        "Eleview": ["Eleview"],
        "ORISE gel": ["ORISE gel"],
        "EndoRotor": ["EndoRotor"],
        "Endocuff": ["Endocuff"],
    },
    "カプセル内視鏡": {
        "PillCam": ["PillCam"],
        "MiroCam": ["MiroCam"],
        "OMOM": ["OMOM"],
        "ENDOCAPSULE": ["ENDOCAPSULE", "EndoCapsule"],
        "NaviCam": ["NaviCam"],
        "CapsoCam": ["CapsoCam"],
    },
    "AI・CAD": {
        "GI Genius": ["GI Genius"],
        "EndoBRAIN": ["EndoBRAIN", "EndoBRAIN-EYE"],
        "CAD EYE": ["CAD EYE", "CADEYE"],
        "ENDO-AID": ["ENDO-AID"],
        "WISE VISION": ["WISE VISION"],
        "ENDOANGEL": ["ENDOANGEL"],
        "CADDIE": ["CADDIE"],
        "CADe": ["CADe"],
        "CADx": ["CADx"],
    },
    "画像強調・観察技術": {
        "NBI": ["NBI", "narrow band imaging", "narrow-band imaging"],
        "BLI": ["BLI", "blue laser imaging", "blue light imaging"],
        "LCI": ["LCI", "linked color imaging"],
        "TXI": ["TXI", "texture and color enhancement imaging"],
        "RDI": ["RDI", "red dichromatic imaging"],
        "i-SCAN": ["i-SCAN", "iSCAN"],
        "pCLE": ["pCLE", "probe-based confocal laser endomicroscopy", "Cellvizio"],
        "endocytoscopy": ["endocytoscopy"],
    },
    "メーカー": {
        "Olympus": ["Olympus", "オリンパス"],
        "Fujifilm": ["Fujifilm", "Fuji Film", "富士フイルム"],
        "PENTAX Medical": ["Pentax", "PENTAX", "ペンタックス"],
        "Boston Scientific": ["Boston Scientific", "ボストン・サイエンティフィック"],
        "Cook Medical": ["Cook Medical", "クックメディカル"],
        "Medtronic": ["Medtronic", "メドトロニック"],
        "Micro-Tech": ["Micro-Tech", "MicroTech"],
        "Taewoong": ["Taewoong"],
        "M.I.Tech": ["M.I.Tech", "MI Tech"],
        "Creo Medical": ["Creo Medical"],
        "Ovesco": ["Ovesco"],
        "ConMed": ["ConMed", "CONMED"],
        "US Endoscopy": ["US Endoscopy"],
        "Ambu": ["Ambu"],
        "Medi-Globe": ["Medi-Globe"],
        "Apollo Endosurgery": ["Apollo Endosurgery"],
        "Erbe": ["Erbe", "ERBE"],
        "Given Imaging": ["Given Imaging"],
        "住友ベークライト": ["住友ベークライト"],
        "センチュリーメディカル": ["センチュリーメディカル"],
    },
}
# 型番の自動検出(オリンパス系スコープなど)。英大文字+ハイフン+数字を含む形だけ拾います。
DEVICE_MODEL_REGEX = r"\b(?:GIF|CF|PCF|TJF|JF|GF|BF|EG|EC|EB|EUS|CHF)-[A-Z0-9]{0,4}\d{2,4}[A-Z0-9]{0,4}\b"
MODEL_CATEGORY = "スコープ型番(自動検出)"
# 「(メーカー名, 都市, 国)」の表記を見つけるための、メーカー名の追加分(辞書の「メーカー」に加えて使う)
MAKER_EXTRA = ["Hitachi", "Sonoscape", "Aohua", "EndoChoice", "Mauna Kea", "Steris", "Interscope",
               "Arc Medical", "Smart Medical", "CapsoVision", "AnX Robotics", "Odin Vision", "Cybernet", "NEC"]
# 製品名の候補から外す語(統計ソフトなどが「名前 (会社, 都市, 国)」の形で書かれるため)
CAND_EXCLUDE = {"spss", "sas", "stata", "graphpad", "prism", "medcalc", "redcap", "excel", "microsoft", "windows",
                "statistics", "statistical", "software", "version", "package", "python", "matlab", "rstudio",
                "ibm", "inc", "ltd", "corp", "table", "figure", "fig", "survey", "questionnaire", "program"}

# 頻出語(英語は単語と2語の組、日本語はカタカナ語)。
TERMS_MIN_DF = 3          # 記事3件未満にしか出ない語は無視する
TERMS_PER_ITEM = 40       # 1記事に保存する語の最大数(頻度の高い語を優先)
DEVICE_CAND_MIN_DF = 2    # 製品名の候補は、記事2件以上に出たものだけ残す
TERM_STOPWORDS = set("""a an the and or of in on at to for with without by from as is are was were be been being
this that these those it its their there which who whom whose than then thus also may might can could should would
will shall not no nor but if while when where after before during between among within into over under about above
below up down out off per via versus vs using used use uses based compared comparison study studies trial trials
patients patient group groups case cases series review analysis analyses results result methods method conclusions
conclusion background objective objectives aim aims purpose introduction discussion data new novel significant
significantly higher lower rate rates risk outcome outcomes associated association factors factor evaluation
assessment role current potential efficacy safety effective safe including included include however only both each
other more most less least many much very well high low early late long short one two three four five six first
second third mean median years year months month weeks week days day time total overall number whether had has have
having did does done do performed perform performing undergoing underwent received treated treatment treatments
procedure procedures technique techniques management clinical retrospective prospective randomized controlled
multicenter single center centre cohort meta systematic report reports we our their can all any some such
ci sd se or hr rr iqr auc roc ns na us usa uk""".split())
TERM_DOMAIN_STOP = set("""endoscopic endoscopy endoscope endoscopes gastrointestinal gi digestive""".split())
JP_TERM_STOP = {"ニュース", "システム", "データ", "サービス", "プロジェクト", "コース", "センター", "メディカル"}

# ============================================================
# ここから下は基本さわらなくてOK
# ============================================================

JST = timezone(timedelta(hours=9))
NOW = datetime.now(JST)
JP_CHARS = re.compile(r"[぀-ヿ一-鿿]")
EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"

WARNINGS: list[str] = []
STATE = {"failed": False}   # 取得の一部に失敗したら True(その日は「前回成功日」を更新しない)


def warn(msg: str, failed: bool = False) -> None:
    if len(WARNINGS) < 200:
        WARNINGS.append(msg)
    print(f"[警告] {msg}", file=sys.stderr)
    print(f"::warning::{msg}")   # GitHub Actionsの画面に警告として表示される
    if failed:
        STATE["failed"] = True


def _safe_url(url: str) -> str:
    """ログにAPIキーが出ないよう伏せる(公開リポジトリのログは誰でも読めるため)"""
    return re.sub(r"(api_key=)[^&]+", r"\1***", url)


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
    raise RuntimeError(f"取得失敗: {_safe_url(url)} ({_safe_url(str(last))})")


# ------------------------------------------------------------
# 語の照合(誤判定を減らすための共通エンジン)
# ------------------------------------------------------------
_PATTERNS: dict[str, re.Pattern] = {}


def _pattern(term: str) -> re.Pattern:
    p = _PATTERNS.get(term)
    if p is None:
        if term.startswith("re:"):
            p = re.compile(term[3:])   # "re:" で始まる語は正規表現として扱う(普通の単語と紛れやすい製品名用)
        elif term.isascii():
            wild = term.endswith("*")
            core = term[:-1] if wild else term
            body = re.escape(core)
            # 英数字の連続の途中ではマッチさせない。ハイフン・日本語の隣はOK(例: 胃ESDの / EUS-BD)
            pat = rf"(?<![A-Za-z0-9]){body}" + (r"[A-Za-z]*" if wild else r"(?![A-Za-z0-9])")
            case_sensitive = core == core.upper() and any(c.isalpha() for c in core)
            p = re.compile(pat, 0 if case_sensitive else re.I)
        else:
            p = re.compile(re.escape(term))   # 日本語を含む語は部分一致
        _PATTERNS[term] = p
    return p


def find_terms(text: str, terms: list[str]) -> list[str]:
    """text に含まれる語(重複なし)を返す"""
    if not text:
        return []
    return [t for t in terms if _pattern(t).search(text)]


def count_hits(text: str, terms: list[str]) -> int:
    if not text:
        return 0
    return sum(len(_pattern(t).findall(text)) for t in terms)


def tag_topics(title: str, abstract: str = "") -> list[str]:
    tags = []
    for name, words in TOPICS.items():
        if find_terms(title, TOPIC_EXCLUDE.get(name, [])):
            continue
        hit = bool(find_terms(title, words))
        if (not hit and abstract and TOPIC_ABSTRACT_MIN_HITS and name not in TOPIC_TITLE_ONLY):
            hit = len(find_terms(abstract, words)) >= TOPIC_ABSTRACT_MIN_HITS
        if hit:
            tags.append(name)
    return tags


def classify_focus(title: str, abstract: str = "") -> tuple[bool, str]:
    """重点(ERCP・EUS・胆道鏡など)かどうかと、その理由を返す。基準は FOCUS_RULES。"""
    R = FOCUS_RULES
    hit = find_terms(title, R["strong_terms"])
    if hit:
        return True, f"タイトルに「{hit[0]}」"
    n = count_hits(abstract, R["strong_terms"])
    if n >= R["abstract_strong_min"]:
        first = find_terms(abstract, R["strong_terms"])[0]
        return True, f"抄録に「{first}」など{n}回"
    domain = find_terms(title, R["domain_terms"])
    if domain and not find_terms(title, R["negative_terms"]):
        tech = find_terms(f"{title} {abstract}", R["technique_terms"]) or find_terms(abstract, R["strong_terms"])
        if tech:
            return True, f"タイトルに「{domain[0]}」+「{tech[0]}」"
    return False, ""


# ------------------------------------------------------------
# 日付(出版日 pub_date と、初回取得日 first_seen は別のものとして扱う)
# ------------------------------------------------------------
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def parse_date(s: str | None) -> tuple[str | None, str | None]:
    """(YYYY-MM-DD, 精度) を返す。精度は day / month / year。解釈できなければ (None, None)。
    今日の日付で埋めることはしません。"""
    if not s:
        return None, None
    s = s.strip()
    if re.match(r"[A-Za-z]{3},\s", s):  # RSSの形式(例: Sun, 06 Dec 2026 01:00:00 GMT)
        try:
            return parsedate_to_datetime(s).astimezone(JST).strftime("%Y-%m-%d"), "day"
        except Exception:  # noqa: BLE001
            return None, None
    m = re.match(r"(\d{4})\s+([A-Za-z]{3})[a-z]*(?:\s+(\d{1,2}))?", s)  # PubMed形式(例: 2026 Dec 3 / 2026 Nov)
    if m and m.group(2).lower() in _MONTHS:
        try:
            d = int(m.group(3)) if m.group(3) else 1
            iso = datetime(int(m.group(1)), _MONTHS[m.group(2).lower()], d).strftime("%Y-%m-%d")
            return iso, ("day" if m.group(3) else "month")
        except ValueError:
            return None, None
    m = re.match(r"(\d{4})(?:[-/ ](\d{1,2})(?:[-/ ](\d{1,2}))?)?", s)  # 数字形式(例: 2026-12-03 / 2026/12/03 00:00)
    if m:
        try:
            iso = datetime(int(m.group(1)), int(m.group(2) or 1), int(m.group(3) or 1)).strftime("%Y-%m-%d")
            return iso, ("day" if m.group(3) else "month" if m.group(2) else "year")
        except ValueError:
            return None, None
    return None, None


def pick_date(candidates: list, ctx: str) -> tuple[str | None, str | None]:
    """候補を順に試し、最初に解釈できたものを返す。全部だめなら (None, None) と警告。"""
    raws = [c for c in candidates if c]
    for raw in raws:
        iso, prec = parse_date(raw)
        if iso:
            return iso, prec
    warn(f"出版日を取得できませんでした: {ctx}" + (f"(元の値: {raws[0]!r})" if raws else "(日付なし)"))
    return None, None


# ------------------------------------------------------------
# PubMed
# ------------------------------------------------------------
def _pubmed_sleep() -> None:
    time.sleep(0.12 if os.environ.get("NCBI_API_KEY", "").strip() else 0.4)


def eutils(endpoint: str, params: dict) -> bytes:
    params = dict(params)
    key = os.environ.get("NCBI_API_KEY", "").strip()   # 公開コードには書かず、環境変数(Secrets)から読む
    if key:
        params["api_key"] = key
    return http_get(EUTILS + endpoint + "?" + urllib.parse.urlencode(params))


def pubmed_search(query: str, days: int) -> tuple[list[str], int]:
    """ページを送りながらIDを全部集める。(ID一覧, PubMed側の総件数) を返す。"""
    ids: list[str] = []
    count = 0
    start = 0
    while True:
        res = json.loads(eutils("esearch.fcgi", {
            "db": "pubmed", "term": query, "retmode": "json", "sort": "date",
            "datetype": "edat", "reldate": days,
            "retmax": PUBMED_PAGE_SIZE, "retstart": start,
        }))
        r = res.get("esearchresult", {})
        count = int(r.get("count", 0))
        page = r.get("idlist", [])
        ids += page
        start += len(page)
        if not page or start >= count or len(ids) >= PUBMED_MAX_PER_GROUP:
            break
        _pubmed_sleep()
    return ids, count


def fetch_details(ids: list[str]) -> dict[str, dict]:
    """PubMedの抄録と、筆頭・最終著者の所属が日本かどうかを取得する。
    失敗しても全体は止めない(抄録なし・海外扱いになるだけ)。"""
    try:
        root = ET.fromstring(eutils("efetch.fcgi", {"db": "pubmed", "id": ",".join(ids), "retmode": "xml"}))
    except Exception as e:  # noqa: BLE001
        warn(f"抄録・所属の取得に失敗: {e}", failed=True)
        return {}
    out = {}
    for art in root.iter("PubmedArticle"):
        pid = art.findtext("./MedlineCitation/PMID")
        if not pid:
            continue
        parts = []
        for ab in art.findall("./MedlineCitation/Article/Abstract/AbstractText"):
            text = re.sub(r"\s+", " ", "".join(ab.itertext())).strip()
            if not text:
                continue
            label = ab.get("Label")
            parts.append(f"{label}: {text}" if label else text)
        authors = art.findall("./MedlineCitation/Article/AuthorList/Author")
        ends = [authors[0], authors[-1]] if authors else []
        japan = any(
            re.search(r"\bJapan\b", "".join(aff.itertext()), re.I)
            for a in ends for aff in a.findall("./AffiliationInfo/Affiliation")
        )
        out[pid.strip()] = {"abstract": " ".join(parts)[:ABSTRACT_MAX_CHARS], "japan": japan}
    return out


def _chunks(seq: list, n: int):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def fetch_pubmed(days: int, stats: dict) -> list[dict]:
    groups = dict(PUBMED_QUERY_GROUPS)
    all_q = " OR ".join(f"({q})" for q in PUBMED_QUERY_GROUPS.values())
    for j in JOURNALS:
        jq = f'"{j["journal"]}"[Journal]'
        groups[f"雑誌: {j['journal']}"] = jq if j.get("all_articles") else f"({jq}) AND ({all_q})"

    found: dict[str, str] = {}   # PMID → 最初に当たった検索グループ(重複は1件にまとまる)
    for name, query in groups.items():
        try:
            ids, count = pubmed_search(query, days)
        except Exception as e:  # noqa: BLE001
            warn(f"PubMed検索に失敗: {name}: {e}", failed=True)
            stats[f"PubMed/{name}"] = -1
            continue
        stats[f"PubMed/{name}"] = len(ids)
        if count > len(ids):
            warn(f"PubMed「{name}」は{count}件ありましたが、上限のため{len(ids)}件だけ取得しました"
                 "(取りこぼしの可能性。検索式を分けるか PUBMED_MAX_PER_GROUP を増やしてください)", failed=True)
        for i in ids:
            found.setdefault(i, name)
        _pubmed_sleep()

    ids = list(found)
    if not ids:
        return []
    summaries: dict = {}
    details: dict = {}
    for chunk in _chunks(ids, 150):
        try:
            summ = json.loads(eutils("esummary.fcgi", {"db": "pubmed", "id": ",".join(chunk), "retmode": "json"}))
            summaries.update(summ.get("result", {}))
        except Exception as e:  # noqa: BLE001
            warn(f"PubMedの書誌情報の取得に失敗: {e}", failed=True)
        _pubmed_sleep()
        details.update(fetch_details(chunk))
        _pubmed_sleep()

    items = []
    for pid in ids:
        r = summaries.get(pid)
        if not isinstance(r, dict):
            continue
        title = re.sub(r"\s+", " ", r.get("title", "")).strip()
        if not title:
            continue
        authors = [a.get("name", "") for a in r.get("authors", [])]
        author_txt = ", ".join(authors[:3]) + (" ほか" if len(authors) > 3 else "")
        d = details.get(pid, {})
        japan = d.get("japan", False) or ("jpn" in (r.get("lang") or []))
        # 出版日: 電子版の日付 → 誌面の日付 → PubMedの並べ替え用日付(最後の手段)
        pub_date, prec = pick_date([r.get("epubdate"), r.get("pubdate"), r.get("sortpubdate")], f"PMID {pid}")
        doi = next((a.get("value") for a in r.get("articleids", []) if a.get("idtype") == "doi"), "")
        items.append({
            "id": f"pmid:{pid}",
            "kind": "paper",
            "category": "paper",
            "title": title,
            "url": f"https://pubmed.ncbi.nlm.nih.gov/{pid}/",
            "source": r.get("fulljournalname") or r.get("source", "PubMed"),
            "authors": author_txt,
            "pub_date": pub_date,
            "pub_date_precision": prec,
            "abstract": d.get("abstract", ""),
            "doi": doi,
            "region": "domestic" if japan else "overseas",
        })
    return items


# ------------------------------------------------------------
# ニュース・RSS
# ------------------------------------------------------------
def _strip_html(raw: str, limit: int = 600) -> str:
    text = re.sub(r"<[^>]+>", " ", html.unescape(raw or ""))
    return re.sub(r"\s+", " ", html.unescape(text)).strip()[:limit]


def parse_rss(xml_bytes: bytes, label: str, kind: str, region: str = "overseas",
              category: str = "news", use_summary: bool = False, apply_filter: bool = False) -> list[dict]:
    items = []
    root = ET.fromstring(xml_bytes)

    def add(title, link, source, raw_date_candidates, summary):
        title = re.sub(r"\s+", " ", title).strip()
        if not title or not link:
            return
        if apply_filter and not find_terms(f"{title} {summary}", RELEVANCE_TERMS):
            return
        pub_date, prec = pick_date(raw_date_candidates, f"{label}: {title[:40]}")
        items.append({
            "id": "url:" + link, "kind": kind, "category": category,
            "title": title, "url": link, "source": source, "authors": "",
            "pub_date": pub_date, "pub_date_precision": prec,
            "abstract": summary, "region": region,
        })

    for it in root.iter("item"):  # RSS 2.0
        title = (it.findtext("title") or "").strip()
        src = it.find("source")
        source = (src.text.strip() if src is not None and src.text else label)
        # Googleニュースは「タイトル - 媒体名」形式なので媒体名を外す
        if src is not None and title.endswith(" - " + source):
            title = title[: -len(" - " + source)]
        summary = ""
        if use_summary:
            summary = _strip_html(it.findtext("description") or it.findtext("{http://purl.org/rss/1.0/modules/content/}encoded") or "")
        add(title, (it.findtext("link") or "").strip(), source,
            [it.findtext("pubDate"), it.findtext("{http://purl.org/dc/elements/1.1/}date")], summary)

    ns = "{http://www.w3.org/2005/Atom}"
    for e in root.iter(ns + "entry"):  # Atom
        l = e.find(ns + "link")
        summary = _strip_html(e.findtext(ns + "summary") or e.findtext(ns + "content") or "") if use_summary else ""
        add((e.findtext(ns + "title") or ""), (l.get("href") if l is not None else ""), label,
            [e.findtext(ns + "published"), e.findtext(ns + "updated")], summary)
    return items


def google_news_url(query: str, lang: str, days: int) -> str:
    q = urllib.parse.quote(f"{query} when:{days}d")
    if lang == "ja":
        return f"https://news.google.com/rss/search?q={q}&hl=ja&gl=JP&ceid=JP:ja"
    return f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"


def fetch_google(label: str, query: str, lang: str, region: str, category: str, days: int, stats: dict) -> list[dict]:
    key = f"{label}[{lang}]"
    try:
        items = parse_rss(http_get(google_news_url(query, lang, days)), label, "news", region, category)
    except Exception as e:  # noqa: BLE001
        warn(f"ニュース取得に失敗: {key}: {e}", failed=True)
        stats[key] = -1
        return []
    stats[key] = len(items)
    time.sleep(1)
    return items


def fetch_news(days: int, stats: dict) -> list[dict]:
    items: list[dict] = []
    for label, query, lang in NEWS_QUERIES:
        items += fetch_google(label, query, lang, "domestic" if lang == "ja" else "overseas", "news", days, stats)
    for group, category in ((SOCIETIES, "society"), (COMPANIES, "press")):
        for s in group:
            query = f'site:{s["site"]} {SITE_KEYWORDS.get(s["lang"], "")}'.strip()
            items += fetch_google(s["name"], query, s["lang"], s["region"], category, days, stats)
    for s in RSS_SOURCES:
        try:
            got = parse_rss(http_get(s["url"]), s["name"], s.get("kind", "news"), s.get("region", "overseas"),
                            s.get("category", "news"), use_summary=True, apply_filter=s.get("filter", True))
            items += got
            stats[s["name"]] = len(got)
        except Exception as e:  # noqa: BLE001
            warn(f"RSS取得に失敗: {s.get('name')}: {e}", failed=True)
            stats[s.get("name", "rss")] = -1
    return items


# ------------------------------------------------------------
# 保存・移行・重複排除
# ------------------------------------------------------------
def migrate(v: dict, today: str) -> dict:
    """旧形式(date だけ持つ)の記事を新形式(pub_date / first_seen)にそろえる。"""
    if "pub_date" not in v:
        v["pub_date"] = v.get("date") or None
        v["pub_date_precision"] = "day" if v["pub_date"] else None
    v.setdefault("pub_date_precision", "day" if v.get("pub_date") else None)
    v.setdefault("first_seen", today)
    v.setdefault("abstract", "")
    v.setdefault("category", "paper" if v.get("kind") == "paper" else "news")
    if v.get("region") not in ("domestic", "overseas"):
        v["region"] = "domestic" if JP_CHARS.search(v.get("title", "")) else "overseas"
    return v


def title_key(title: str) -> str:
    t = unicodedata.normalize("NFKC", title).lower()
    return re.sub(r"[\W_]+", "", t)


def dedupe(items: list[dict]) -> list[dict]:
    """同じ記事(同じタイトル)を1件にまとめる。PMID付きの論文を優先し、なければ古い方を残す。"""
    best: dict[str, dict] = {}
    order = sorted(items, key=lambda v: (0 if v["id"].startswith("pmid:") else 1, v["first_seen"], v["id"]))
    for v in order:
        k = title_key(v["title"])
        if len(k) < 15:
            k = "id:" + v["id"]   # 短すぎるタイトルは別記事と同一視しない
        keep = best.get(k)
        if keep is None:
            best[k] = v
            continue
        keep["first_seen"] = min(keep["first_seen"], v["first_seen"])
        for f in ("abstract", "doi"):
            if not keep.get(f) and v.get(f):
                keep[f] = v[f]
        if not keep.get("pub_date") and v.get("pub_date"):
            keep["pub_date"], keep["pub_date_precision"] = v["pub_date"], v.get("pub_date_precision")
    return list(best.values())


# ------------------------------------------------------------
# ホットワード(デバイス名・頻出語)の抽出
# ------------------------------------------------------------
DEVICE_CATEGORY: dict[str, str] = {c: cat for cat, ents in DEVICE_DICT.items() for c in ents}
_MODEL_RE = re.compile(DEVICE_MODEL_REGEX)
_MAKER_TERMS = [alias for aliases in DEVICE_DICT.get("メーカー", {}).values() for alias in aliases] + MAKER_EXTRA
_COUNTRY_RE = re.compile(
    r",\s*(?:[A-Z]{2}\s*,\s*)?(?:USA|U\.S\.A\.|Japan|Germany|UK|United Kingdom|China|Korea|South Korea|"
    r"Republic of Korea|Taiwan|Ireland|France|Netherlands|Switzerland|Austria|Denmark|Italy|Spain|Canada|"
    r"Israel|Australia|Singapore|Sweden)\s*$")
_CAND_RE = re.compile(r"((?:[^\s()]+\s+){0,4}[^\s()]+)\s*\(([^()]{3,90})\)")
_CONNECT_WORDS = set("a an the and or of in on at to for with without by from as using use used via versus vs "
                     "after before during following including plus then also".split())
_GENERIC_NOUNS = {"needle", "stent", "scope", "system", "device", "catheter", "knife", "clip", "forceps", "probe",
                  "balloon", "generator", "processor", "endoscope", "platform", "kit", "wire", "guidewire",
                  "basket", "snare", "cap", "capsule", "gel", "sheath", "dilator", "prosthesis"}
_UNIT_RE = re.compile(r"\d+(?:\.\d+)?-?(?:gauge|g|fr|f|mm|cm|french)", re.I)
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)*")
_CHUNK_SPLIT = re.compile(r"[.;:!?()\[\]\n]|,\s|\s[–—-]\s")
_KATAKANA_RE = re.compile(r"[ァ-ヶー]{3,}")


def _norm_name(s: str) -> str:
    return re.sub(r"[\s\-_/]+", " ", s.strip().lower())


def find_devices(text: str) -> list[str]:
    """辞書と型番パターンで、デバイス名・製品名・メーカー名を拾う(1記事に同じ名前は1回)。"""
    found: list[str] = []
    for ents in DEVICE_DICT.values():
        for canon, aliases in ents.items():
            if find_terms(text, aliases):
                found.append(canon)
    for m in _MODEL_RE.finditer(text):
        code = m.group(0)
        DEVICE_CATEGORY.setdefault(code, MODEL_CATEGORY)
        if code not in found:
            found.append(code)
    return found


def _name_like(tok: str) -> bool:
    if not tok or _UNIT_RE.fullmatch(tok):
        return False
    return (tok[0].isupper() or any(c.isupper() for c in tok[1:])
            or (bool(re.search(r"\d", tok)) and bool(re.search(r"[A-Za-z]", tok))))


def extract_device_candidates(text: str) -> list[tuple[str, str]]:
    """「名前 (メーカー, 都市, 国)」の表記から、辞書にない製品名の候補を拾う。(名前, メーカー) のリスト。"""
    out: list[tuple[str, str]] = []
    seen = set()
    for m in _CAND_RE.finditer(text or ""):
        pre, inside = m.group(1), m.group(2)
        mk = find_terms(inside, _MAKER_TERMS)
        if mk:
            maker = mk[0]
        elif _COUNTRY_RE.search(inside):
            maker = inside.split(";")[-1].split(",")[0].strip()[:30]
        else:
            continue
        picked: list[str] = []
        for t in reversed(pre.split()):
            t0 = t.strip(",.;:")
            if not t0 or t0.lower() in _CONNECT_WORDS:
                break
            if t0.lower() in _GENERIC_NOUNS or _name_like(t0):
                picked.append(t0)
            else:
                break
        picked.reverse()
        name = " ".join(picked) if any(_name_like(t) for t in picked) else ""
        if not name and ";" in inside:   # 例: "a duodenoscope (TJF-Q180V; Olympus, Tokyo, Japan)" → 型番を名前にする
            seg = inside.split(";")[0].strip()
            if re.search(r"\d", seg) and re.search(r"[A-Za-z]", seg) and len(seg) <= 24:
                name = seg
        name = name.strip()
        low = [t.lower() for t in name.replace("-", " ").split()]
        if (len(name) < 2 or len(name) > 40 or re.fullmatch(r"[\d.\s%-]+", name)
                or any(t in CAND_EXCLUDE for t in low) or find_devices(name)):
            continue
        key = _norm_name(name)
        if key not in seen:
            seen.add(key)
            out.append((name, maker))
    return out


def strip_maker_parens(text: str) -> str:
    """「(メーカー名, 都市, 国)」の括弧を取り除く(都市名や州の略称が頻出語に混ざらないように)。"""
    def repl(m: re.Match) -> str:
        inside = m.group(1)
        return " " if (find_terms(inside, _MAKER_TERMS) or _COUNTRY_RE.search(inside)) else m.group(0)
    return re.sub(r"\(([^()]{3,90})\)", repl, text or "")


def extract_terms(text: str) -> set[str]:
    """頻出語の候補(英語の単語と2語の組、日本語のカタカナ語)。1記事に同じ語は1回。"""
    terms: set[str] = set()
    text = strip_maker_parens(text)
    for chunk in _CHUNK_SPLIT.split(text):
        seq: list[tuple[str, bool, bool] | None] = []
        for w in _WORD_RE.findall(chunk):
            parts = w.split("-")
            if any(len(p) >= 2 and p.isupper() for p in parts) or re.search(r"[a-z][A-Z]", w):
                term = w                      # EUS, EUS-BD, SpyGlass など(大文字を残す)
            else:
                term = w.lower()
                if len(term) > 4 and term.endswith("ies"):
                    term = term[:-3] + "y"
                elif len(term) > 3 and term.endswith("s") and not term.endswith(("ss", "us", "is")):
                    term = term[:-1]
            low = term.lower()
            if low in TERM_STOPWORDS or (len(term) < 3 and not term.isupper()) or len(term) < 2:
                seq.append(None)
                continue
            domain = low in TERM_DOMAIN_STOP
            seq.append((term, not domain, True))
        for i, s in enumerate(seq):
            if s and s[1]:
                terms.add(s[0])
            if s and i + 1 < len(seq) and seq[i + 1] and (s[1] or seq[i + 1][1]):
                terms.add(f"{s[0]} {seq[i + 1][0]}")
    for kw in _KATAKANA_RE.findall(text or ""):
        if kw not in JP_TERM_STOP:
            terms.add(kw)
    return terms


def enrich(v: dict) -> None:
    pruned = bool(v.get("abstract_pruned"))   # 抄録を整理済みの古い記事は、判定済みの内容をそのまま使う
    ab = v.get("abstract", "")
    if not pruned:
        v["topics"] = tag_topics(v["title"], ab)
        v["focus"], v["focus_reason"] = classify_focus(v["title"], ab)
    if not pruned or "devices" not in v:
        text = f"{v['title']}. {ab}"
        v["devices"] = find_devices(text)
        v["_cands"] = extract_device_candidates(text)   # 以下の2つは集計用の一時データ(finalize_hotwordsで消す)
        v["_tset"] = extract_terms(text)


def finalize_hotwords(items: list[dict]) -> None:
    """全記事を見て、少数の記事にしか出ない語・候補を落とし、各記事の terms / dev_cands を確定する。"""
    df: Counter = Counter()
    cdf: Counter = Counter()
    for v in items:
        for t in v.get("_tset", ()):
            df[t] += 1
        for key in {_norm_name(n) for n, _ in v.get("_cands", ())}:
            cdf[key] += 1
    for v in items:
        if "_tset" in v:
            ts = [t for t in v.pop("_tset") if df[t] >= TERMS_MIN_DF]
            ts.sort(key=lambda t: (-df[t], t))
            v["terms"] = ts[:TERMS_PER_ITEM]
        if "_cands" in v:
            v["dev_cands"] = [[n, m] for n, m in v.pop("_cands") if cdf[_norm_name(n)] >= DEVICE_CAND_MIN_DF]
        v.setdefault("terms", [])
        v.setdefault("dev_cands", [])
        v.setdefault("devices", [])


def main() -> None:
    today = NOW.strftime("%Y-%m-%d")
    meta_old: dict = {}
    old: dict[str, dict] = {}
    data_updated = ""
    if OUTPUT.exists():
        try:
            data = json.loads(OUTPUT.read_text(encoding="utf-8"))
            meta_old = data.get("meta") or {}
            data_updated = (data.get("updated") or "")[:10]
            for it in data.get("items", []):
                if it.get("id") and it.get("title"):
                    old[it["id"]] = migrate(it, today)
        except Exception as e:  # noqa: BLE001
            warn(f"既存のdata.jsonが読めませんでした(新規作成として続行します): {e}")

    # 前回うまく取れた日からの空き日数ぶん、取得期間を延ばす(workflowが止まっていても取りこぼさない)
    last_ok = meta_old.get("last_success") or data_updated or None
    gap = 0
    if last_ok:
        try:
            gap = max(0, (NOW.date() - datetime.strptime(last_ok, "%Y-%m-%d").date()).days)
        except ValueError:
            gap = 0
    pubmed_days = min(PUBMED_MAX_DAYS, max(PUBMED_DAYS, gap + PUBMED_OVERLAP_DAYS))
    news_days = min(NEWS_MAX_DAYS, max(NEWS_DAYS, gap + 1))
    print(f"取得期間: PubMed {pubmed_days}日 / ニュース {news_days}日(前回成功: {last_ok or 'なし'})")

    stats: dict[str, int] = {}
    new_items: list[dict] = []
    try:
        new_items += fetch_pubmed(pubmed_days, stats)
    except Exception as e:  # noqa: BLE001
        warn(f"PubMed取得に失敗: {e}", failed=True)
    new_items += fetch_news(news_days, stats)

    added = 0
    for it in new_items:
        prev = old.get(it["id"])
        if prev:
            it["first_seen"] = prev["first_seen"]   # 初回取得日は最初の値を守る
            if not it.get("abstract") and prev.get("abstract"):
                it["abstract"] = prev["abstract"]
            if not it.get("pub_date") and prev.get("pub_date"):
                it["pub_date"], it["pub_date_precision"] = prev["pub_date"], prev.get("pub_date_precision")
        else:
            it["first_seen"] = today
            added += 1
        it.setdefault("abstract", "")
        old[it["id"]] = it

    items = dedupe(list(old.values()))

    # 古い記事の整理: 初回取得日も出版日も古いものだけ捨てる(古い出版日の論文でも、取得したばかりなら残す)
    cutoff = (NOW - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    items = [v for v in items if v["first_seen"] >= cutoff or (v.get("pub_date") or "") >= cutoff]

    # 設定を変えたときに過去の記事にも反映されるよう、毎回テーマと重点を付け直す
    for v in items:
        enrich(v)
    finalize_hotwords(items)   # 抄録を消す前に、デバイス名と頻出語を抽出・確定する

    # ファイルを軽くするため、古い記事の抄録だけ消す
    prune_cut = (NOW - timedelta(days=ABSTRACT_KEEP_DAYS)).strftime("%Y-%m-%d")
    for v in items:
        if v.get("abstract") and v["first_seen"] < prune_cut:
            v["abstract"] = ""
            v["abstract_pruned"] = True
        v["date"] = v.get("pub_date") or v["first_seen"]   # 旧形式との互換用(並べ替え用)。新しい処理では使わない

    items.sort(key=lambda v: (v["first_seen"], v.get("pub_date") or ""), reverse=True)

    bad = sum(1 for v in items if not v.get("pub_date"))
    if STATE["failed"]:
        last_success = meta_old.get("last_success") or (data_updated or None)   # 一部失敗した日は更新しない
    else:
        last_success = today
    meta = {
        "schema": 2,
        "last_success": last_success,
        "warnings": WARNINGS[:30],
        "source_stats": stats,
        "undated_items": bad,
    }
    used = {d for v in items for d in v.get("devices", [])}
    device_cats = {d: DEVICE_CATEGORY.get(d, MODEL_CATEGORY) for d in sorted(used)}
    out = {"updated": NOW.strftime("%Y-%m-%d %H:%M"), "meta": meta, "topics": list(TOPICS.keys()),
           "device_cats": device_cats, "device_cat_order": list(DEVICE_DICT.keys()) + [MODEL_CATEGORY],
           "items": items}
    OUTPUT.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")

    print("--- ソースごとの取得件数(0や-1のソースは設定の見直し対象) ---")
    for k, n in stats.items():
        print(f"  {k}: {n}")
    print(f"完了: 新規 {added} 件 / 合計 {len(items)} 件 / 警告 {len(WARNINGS)} 件 / 出版日不明 {bad} 件")

    if not items:
        sys.exit("データが1件も取得できませんでした")


if __name__ == "__main__":
    main()
