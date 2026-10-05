#!/usr/bin/env python3
"""Build a static, self-contained preview of the UI (docs/ui-preview.html).

It reuses the REAL template + CSS and injects dummy job cards, so you can see
what the app looks like before deploying, and so any UI change can be
re-previewed with one command:

    python3 tools/make_preview.py

No dependencies, no network. The output inlines the stylesheet so it also
renders inside sandboxed previews.
"""

from __future__ import annotations

import base64
import html as htmlmod
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "app" / "templates" / "index.html"
STYLESHEET = ROOT / "app" / "static" / "style.css"
OUTPUT = ROOT / "docs" / "ui-preview.html"

BANNER = (
    '<div style="max-width:760px;margin:0 auto 18px;padding:10px 14px;border-radius:10px;'
    'background:rgba(255,200,87,.10);border:1px solid rgba(255,200,87,.3);'
    'color:#ffc857;font-size:12.5px;text-align:center">'
    "静的プレビュー（ダミーデータ・操作はできません）— 実物は Railway にデプロイすると動きます"
    "</div>"
)


def placeholder_thumb(colour: str, label: str) -> str:
    """Inline SVG data-URI so the preview works with zero network access."""
    svg = (
        "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 320 180'>"
        f"<rect width='320' height='180' fill='{colour}'/>"
        "<text x='160' y='98' font-family='sans-serif' font-size='26' "
        f"fill='rgba(255,255,255,.85)' text-anchor='middle'>{label}</text></svg>"
    )
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode()


def build_card(
    card: str,
    *,
    extra_class: str,
    thumb: str,
    title: str,
    byline: str,
    kind_tag: str,
    size_tag: str,
    pct: str,
    fill: str,
    detail: str,
    error: str | None = None,
    actions: str | None = None,
    hide_cancel: bool = False,
) -> str:
    out = card.replace('<article class="card job">', f'<article class="card job {extra_class}">')
    out = re.sub(r'<div class="thumb"><img[^>]*></div>',
                 f'<div class="thumb"><img src="{thumb}" alt=""></div>', out)
    out = out.replace('<h2 class="title"></h2>',
                      f'<h2 class="title">{htmlmod.escape(title)}</h2>')
    out = out.replace('<p class="byline"></p>',
                      f'<p class="byline">{htmlmod.escape(byline)}</p>')
    out = out.replace('<span class="tag kind"></span>',
                      f'<span class="tag kind">{kind_tag}</span>')
    out = out.replace('<span class="tag size"></span>',
                      f'<span class="tag size">{size_tag}</span>' if size_tag
                      else '<span class="tag size" hidden></span>')
    out = out.replace('<div class="fill"></div>', f'<div class="fill" style="width:{fill}"></div>')
    out = out.replace('<span class="pct">0%</span>', f'<span class="pct">{pct}</span>')
    out = out.replace('<span class="detail"></span>', f'<span class="detail">{detail}</span>')

    if error:
        out = out.replace('<div class="alert error" hidden></div>',
                          f'<div class="alert error">{htmlmod.escape(error)}</div>')

    if actions is not None:
        # Replace the WHOLE block, otherwise the template's own buttons survive.
        out = re.sub(r'<div class="actions" hidden>.*?</div>\s*(?=<|$)',
                     f'<div class="actions">{actions}</div>', out, count=1, flags=re.S)

    if hide_cancel:
        out = out.replace('<button type="button" class="icon cancel"',
                          '<button type="button" class="icon cancel" hidden', 1)
    return out


SAMPLES = [
    dict(
        extra_class="",
        thumb=placeholder_thumb("#2b3550", "1080p"),
        title="【公式】サンプル動画のタイトルがここに入ります（2行まで表示）",
        byline="Sample Channel ・ 12:34",
        kind_tag="動画 (MP4) ≤1080p",
        size_tag="推定 84.3 MB",
        pct="47%",
        fill="47%",
        detail="ダウンロード中 39.6 MB / 84.3 MB ・ 3.2 MB/s ・ 残り 14秒",
    ),
    dict(
        extra_class="done",
        thumb=placeholder_thumb("#1f4037", "MP3"),
        title="Podcast #128 — 音声をMP3で保存する例",
        byline="Example Podcast ・ 48:02",
        kind_tag="音声 (MP3) 192kbps",
        size_tag="44.1 MB",
        pct="100%",
        fill="100%",
        detail="44.1 MB ・ 準備完了",
        hide_cancel=True,
        actions=('<a class="primary download" href="#" onclick="return false">ファイルを保存</a>'
                 '<span class="expire">あと 8分22秒で自動削除</span>'),
    ),
    dict(
        extra_class="failed",
        thumb=placeholder_thumb("#4a2230", "403"),
        title="年齢制限つき動画（失敗したときの表示例）",
        byline="Some Channel ・ 3:21",
        kind_tag="動画 (MP4) ≤720p",
        size_tag="",
        pct="失敗",
        fill="100%",
        detail="",
        hide_cancel=True,
        error="年齢制限付きの動画です。ログイン済みクッキー（YOUTUBE_COOKIES）が必要です。",
    ),
    dict(
        extra_class="failed",
        thumb=placeholder_thumb("#3a3f4d", "MP4"),
        title="配信が終わってサーバー上から削除されたジョブ",
        byline="Another Channel ・ 7:05",
        kind_tag="動画 (MP4) ≤480p",
        size_tag="28.7 MB",
        pct="期限切れ",
        fill="100%",
        detail="",
        hide_cancel=True,
        error="サーバー上のファイルは削除されました（配信完了または有効期限切れ）。必要なら再取得できます。",
        actions=('<button type="button" class="ghost">もう一度ダウンロード</button>'
                 '<span class="expire"></span>'),
    ),
    dict(
        extra_class="indeterminate",
        thumb=placeholder_thumb("#3a2f4d", "…"),
        title="キューで待機中のジョブ（同時実行数を超えるとここで待ちます）",
        byline="",
        kind_tag="音声 (M4A / 無変換)",
        size_tag="",
        pct="…",
        fill="30%",
        detail="待機中",
    ),
]


def main() -> int:
    tpl = TEMPLATE.read_text(encoding="utf-8")
    css = STYLESHEET.read_text(encoding="utf-8")

    match = re.search(r'<template id="tpl-job">(.*?)</template>', tpl, re.S)
    if not match:
        print("could not find the #tpl-job template", file=sys.stderr)
        return 1
    card = match.group(1).strip()

    cards = "\n".join(build_card(card, **sample) for sample in SAMPLES)

    out = re.sub(r'<template id="tpl-job">.*?</template>', "", tpl, flags=re.S)
    out = out.replace('<section id="jobs" class="jobs" aria-live="polite"></section>',
                      f'<section id="jobs" class="jobs" aria-live="polite">\n{cards}\n</section>')
    out = out.replace('<link rel="stylesheet" href="/static/style.css">', f"<style>\n{css}\n</style>")
    out = out.replace('<script src="/static/app.js" defer></script>', "")
    out = out.replace('<div class="seg" id="kind-seg" role="radiogroup"></div>',
                      '<div class="seg" id="kind-seg" role="radiogroup">'
                      '<button type="button" aria-checked="true">動画 (MP4)</button>'
                      '<button type="button" aria-checked="false">音声 (MP3)</button>'
                      '<button type="button" aria-checked="false">音声 (M4A / 無変換)</button>'
                      '</div>')
    out = out.replace('<select id="quality"></select>',
                      '<select id="quality">'
                      "<option>4K (2160p)</option><option>1440p</option>"
                      "<option selected>1080p</option><option>720p</option>"
                      "<option>480p</option><option>360p</option></select>")
    out = out.replace('<span class="hint" id="domain-hint"></span>',
                      '<span class="hint" id="domain-hint">'
                      "1ファイル上限 300MB ・ 対応: youtube.com / youtu.be</span>")
    out = out.replace('<span id="stats">—</span>',
                      '<span id="stats">v1.0.0 ・ 処理中 1 / 同時実行数 1 ・ 一時領域 空き 918.4 MB</span>')
    out = re.sub(r'(<input id="url"[^>]*?)placeholder="([^"]*)"',
                 r'\1value="https://www.youtube.com/watch?v=dQw4w9WgXcQ" placeholder="\2"',
                 out, count=1)
    out = out.replace('<div class="shell">', '<div class="shell">\n' + BANNER)
    out = out.replace("<title>YouTube Downloader</title>",
                      "<title>UI Preview — YouTube Downloader</title>")

    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(out, encoding="utf-8")
    print(f"wrote {OUTPUT} ({OUTPUT.stat().st_size:,} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
