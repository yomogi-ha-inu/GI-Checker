#!/usr/bin/env python3
"""ERCP・EUS重点の新着記事をメールで通知するスクリプト。

fetch.py が作った data.json の中から、「重点」の印が付いていて、まだ通知していない
記事だけを1通のメールにまとめて送ります。送った記事の印は notified.json に記録します。

メールの設定(パスワードなど)は、ファイルには書かず GitHub の「Secrets」に入れます。
  GMAIL_ADDRESS      送信に使うGmailアドレス
  GMAIL_APP_PASSWORD Googleの「アプリパスワード」(16文字)
  MAIL_TO            送り先(省略すると GMAIL_ADDRESS と同じ)

設定がなければ何もせず終了するので、通知なしでダッシュボードだけ使うこともできます。
動作確認だけしたいときは、環境変数 DRY_RUN=1 を付けると、送らずに内容だけ表示します。
"""

import html
import json
import os
import smtplib
import sys
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

DATA = Path(__file__).with_name("data.json")
NOTIFIED = Path(__file__).with_name("notified.json")
MAX_ITEMS = 20      # 1通に載せる最大件数(初回など大量にあるときの安全弁)
EXCERPT = 380       # 抄録の抜粋の長さ(文字数)

MAX_AGE_DAYS = 7    # 初回取得日(first_seen)がこれより古い記事は通知しない(判定基準を変えた直後に、過去分が大量に届くのを防ぐ)

JST = timezone(timedelta(hours=9))


def excerpt(text: str, n: int = EXCERPT) -> str:
    text = " ".join((text or "").split())
    if not text:
        return ""
    if len(text) <= n:
        return text
    cut = text[:n]
    p = max(cut.rfind(". "), cut.rfind("。"))
    if p > n * 0.5:
        return cut[: p + 1] + " …"
    return cut.rstrip() + "…"


def pub_label(it: dict) -> str:
    """出版日の表示。新形式(pub_date)でも旧形式(date)でも読める。不明なら「出版日不明」。"""
    p = it.get("pub_date") if "pub_date" in it else it.get("date")
    if not p:
        return "出版日不明"
    prec = it.get("pub_date_precision") or "day"
    return "出版 " + (p[:4] if prec == "year" else p[:7] if prec == "month" else p)


def dashboard_url() -> str:
    repo = os.environ.get("GITHUB_REPOSITORY", "")  # 例: user/GI-Checker(Actions内で自動で入る)
    if "/" in repo:
        owner, name = repo.split("/", 1)
        return f"https://{owner}.github.io/{name}/"
    return ""


def build_message(targets: list[dict], rest: int, sender: str, to: str) -> EmailMessage:
    today = datetime.now(JST).strftime("%Y-%m-%d")
    url = dashboard_url()
    # 国内→海外の順に並べる(日付順は各グループ内で保たれる)
    targets = sorted(targets, key=lambda v: 0 if v.get("region") == "domestic" else 1)
    shown = targets[:MAX_ITEMS]

    plain, rows = [], []
    last = None
    for it in shown:
        rg = "国内" if it.get("region") == "domestic" else "海外"
        if rg != last:
            last = rg
            n = sum(1 for x in targets if (x.get("region") == "domestic") == (rg == "国内"))
            plain.append(f"==== {rg}({n}件) ====\n")
            rows.append(
                '<div style="margin:18px 0 12px;color:#4d5650;font-weight:700;letter-spacing:.2em;'
                'font-size:14px;border-bottom:1px solid #cfcabd;padding-bottom:4px">'
                f'{rg}<span style="font-weight:500;color:#8a948d;font-size:12px;margin-left:8px">{n}件</span></div>'
            )
        ab = excerpt(it.get("abstract", ""))
        ab_txt = ab or "(抄録はまだ登録されていません)"
        meta = " / ".join(x for x in [pub_label(it), it.get("source", "")] if x)
        plain.append(f"■ {it['title']}\n  {meta}\n  {ab_txt}\n  {it['url']}\n")
        rows.append(
            f'<div style="margin:0 0 22px;padding:0 0 18px;border-bottom:1px solid #e2ded2">'
            f'<a href="{html.escape(it["url"])}" style="color:#4d5650;font-weight:700;'
            f'font-size:15px;line-height:1.7;text-decoration:none">{html.escape(it["title"])}</a>'
            f'<div style="color:#8a948d;font-size:12px;margin:4px 0 8px">{html.escape(meta)}</div>'
            f'<div style="color:#707c74;font-size:13.5px;line-height:1.85">{html.escape(ab_txt)}</div>'
            f"</div>"
        )

    foot_plain, foot_html = "", ""
    if rest > 0:
        foot_plain += f"ほか {rest} 件はダッシュボードで確認できます。\n"
        foot_html += f"<p>ほか {rest} 件はダッシュボードで確認できます。</p>"
    if url:
        foot_plain += f"ダッシュボード: {url}\n"
        foot_html += f'<p><a href="{html.escape(url)}" style="color:#5f7a8c">ダッシュボードを開く</a></p>'

    msg = EmailMessage()
    msg["Subject"] = f"【内視鏡ウォッチ】ERCP・EUS・胆道鏡 新着 {len(targets)} 件({today})"
    msg["From"] = sender
    msg["To"] = to
    msg.set_content(
        "ERCP・EUS・胆道鏡関連の新着です。(抄録は冒頭の抜粋・原文のままです)\n\n"
        + "\n".join(plain) + "\n" + foot_plain
    )
    msg.add_alternative(
        '<div style="max-width:640px;margin:0 auto;padding:20px;background:#f5f3ec;color:#707c74;'
        "font-family:'Yu Gothic Medium','游ゴシック Medium','Yu Gothic','Hiragino Sans',Meiryo,sans-serif\">"
        '<div style="font-size:11px;letter-spacing:.3em;color:#8a948d">GASTROINTESTINAL ENDOSCOPY WATCH</div>'
        '<h2 style="color:#4d5650;font-size:19px;letter-spacing:.1em;margin:6px 0 4px">ERCP・EUS・胆道鏡 新着</h2>'
        '<div style="color:#8a948d;font-size:12px;margin-bottom:20px">抄録は冒頭の抜粋(原文)です</div>'
        + "".join(rows) + f'<div style="font-size:13px">{foot_html}</div></div>',
        subtype="html",
    )
    return msg


def main() -> None:
    if not DATA.exists():
        print("data.json がないため通知をスキップします")
        return
    items = json.loads(DATA.read_text(encoding="utf-8")).get("items", [])

    notified: list[str] = []
    if NOTIFIED.exists():
        try:
            notified = json.loads(NOTIFIED.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            notified = []
    done = set(notified)

    oldest = (datetime.now(JST) - timedelta(days=MAX_AGE_DAYS)).strftime("%Y-%m-%d")
    targets = [it for it in items
               if it.get("focus") and it["id"] not in done and (it.get("first_seen") or "9999") >= oldest]
    targets.sort(key=lambda v: (v.get("first_seen", ""), v.get("pub_date") or v.get("date") or ""), reverse=True)
    if not targets:
        print("通知する新着(ERCP・EUS重点)はありません")
        return

    dry = bool(os.environ.get("DRY_RUN"))
    addr = os.environ.get("GMAIL_ADDRESS", "").strip()
    pw = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
    to = os.environ.get("MAIL_TO", "").strip() or addr
    if not dry and not (addr and pw):
        print("メールの設定(Secrets)がないため通知をスキップします(ダッシュボードは更新されます)")
        return

    rest = max(0, len(targets) - MAX_ITEMS)
    msg = build_message(targets, rest, addr or "sender@example.com", to or "you@example.com")

    if dry:
        print("=== DRY RUN(送信しません) ===")
        print("件名:", msg["Subject"])
        print(msg.get_body(("plain",)).get_content())
        return

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
        s.login(addr, pw)
        s.send_message(msg)
    print(f"通知メールを送りました: {len(targets)} 件")

    # 送れたものだけ「通知済み」に記録する(失敗したら次回また送る)
    notified += [it["id"] for it in targets]
    NOTIFIED.write_text(json.dumps(notified[-3000:], ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        sys.exit(f"通知に失敗しました: {e}")
