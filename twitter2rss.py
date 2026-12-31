#!/usr/bin/env python3
# /// script
# requires-python = ">=3.9"
# dependencies = [
#   "requests",
#   "feedgen",
# ]
# ///

"""twitter2rss: turn public X/Twitter accounts into RSS feeds via api.fxtwitter.com.

One <user>.xml per user.

    uv run twitter2rss.py Barchart cs_zhaozilong
    uv run twitter2rss.py $(cat users.txt)

LIMITS
- Public accounts only; each run sees the latest ~20 posts.
- Photos are embedded via the i0.wp.com image proxy; videos show a thumbnail
  that links to the post on X.
"""

import argparse
import html
import re
import sys
import time
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

import requests
from feedgen.feed import FeedGenerator


MAX_ITEMS = 100


def fetch_statuses(user):
    # fxtwitter returns spurious 404s now and then; retry before giving up.
    for attempt in range(3):
        if attempt:
            time.sleep(5 * attempt)
        response = requests.get(
            f"https://api.fxtwitter.com/2/profile/{user}/statuses",
            timeout=20,
            headers={"User-Agent": "twitter2rss"},
        )
        if response.ok:
            break
    response.raise_for_status()
    return response.json().get("results") or []


def media_html(media, post_url):
    parts = []
    for item in (media or {}).get("all", []):
        url = item.get("url") if item.get("type") == "photo" else item.get("thumbnail_url")
        if url:
            # pbs.twimg.com is blocked in mainland China; load via an image proxy.
            # Not wsrv.nl: it is on Cloudflare, which some VPNs misroute (error 1034).
            url = f"https://i0.wp.com/{url.split('://', 1)[-1].split('?')[0]}?w=1000&ssl=1"
            img = (
                f'<img src="{html.escape(url, quote=True)}" '
                f'style="max-width:100%;height:auto;" />'
            )
            if item.get("type") != "photo" and post_url:
                # Mail clients can't play inline; video.twimg.com rejects foreign referers.
                link = html.escape(post_url, quote=True)
                img = f'<a href="{link}">{img}<br/>▶ 播放视频</a>'
            parts.append(f"<p>{img}</p>")
    return parts


def text_html(text):
    return "<p>" + html.escape(text or "").replace("\n", "<br/>") + "</p>"


def translate_zh(statuses):
    """Translate English posts to Chinese in one request.

    Returns {id(status): chinese_text}; empty if translation fails.
    """
    english = [s for s in statuses if s and s.get("lang") == "en" and s.get("text")]
    if not english:
        return {}
    for attempt in range(3):
        if attempt:
            time.sleep(10 * attempt)
        try:
            response = requests.post(
                "https://translate.googleapis.com/translate_a/t",
                params={"client": "gtx", "sl": "en", "tl": "zh-CN"},
                data={"q": [s["text"] for s in english]},
                timeout=30,
            )
            response.raise_for_status()
            return {id(s): zh for s, zh in zip(english, response.json()) if zh}
        except Exception as error:
            print(f"translation failed (attempt {attempt + 1}): {error}", file=sys.stderr)
    print("keeping English only", file=sys.stderr)
    return {}


def bilingual_html(status, zh):
    """ZH first, then the original text."""
    original = text_html(status.get("text"))
    return text_html(zh) + original if zh else original


def build_description(status, translations):
    parts = [bilingual_html(status, translations.get(id(status)))]
    parts += media_html(status.get("media"), status.get("url"))

    quote = status.get("quote")
    if quote:
        who = html.escape((quote.get("author") or {}).get("screen_name", ""))
        link = html.escape(quote.get("url", ""), quote=True)
        parts.append(
            f'<blockquote><p><a href="{link}">@{who}</a></p>'
            f"{bilingual_html(quote, translations.get(id(quote)))}{''.join(media_html(quote.get('media'), quote.get('url')))}</blockquote>"
        )

    return "\n".join(parts)


def load_old_items(user):
    """{guid: (title, description, pubDate)} from the previously published feed."""
    for path in (f"docs/{user}.xml", f"{user}.xml"):
        try:
            root = ET.parse(path).getroot()
        except (OSError, ET.ParseError):
            continue
        return {
            item.findtext("guid"): (
                item.findtext("title"),
                item.findtext("description"),
                item.findtext("pubDate"),
            )
            for item in root.iter("item")
        }
    return {}


def build_feed(user, statuses, old_items=None):
    old_items = old_items or {}
    # Same tweet can appear twice (e.g. a self-retweet); keep the first.
    seen = set()
    statuses = [s for s in statuses if s.get("url") and not (s["url"] in seen or seen.add(s["url"]))]

    feed = FeedGenerator()
    feed.title(f"@{user}")
    feed.link(href=f"https://x.com/{user}")
    feed.description(f"Posts from x.com/{user}")

    # Google Translate is not deterministic; only translate new posts so
    # published items never change (readers would re-send them).
    new = [s for s in statuses if s["url"] not in old_items]
    translations = translate_zh(new + [s.get("quote") for s in new])

    for status in statuses:
        url = status["url"]
        entry = feed.add_entry(order="append")
        entry.id(url)
        entry.link(href=url)

        # Cap by display width (CJK = 2) so Chinese titles stay short enough
        # that mail clients don't truncate at the last space.
        zh = translations.get(id(status))
        title, width = "", 0
        for ch in " ".join((zh or status.get("text") or "").split()):
            width += 2 if unicodedata.east_asian_width(ch) in "WF" else 1
            if width > 80:
                break
            title += ch
        title = title or "Media post"
        if status.get("reposted_by"):
            who = (status.get("author") or {}).get("screen_name", "")
            title = f"RT @{who}: {title}"
        description = build_description(status, translations)
        if url in old_items:
            title, description, _ = old_items[url]
        entry.title(title)
        entry.description(description)
        entry.content(description, type="html")

        ts = status.get("created_timestamp")
        if ts:
            entry.pubDate(datetime.fromtimestamp(ts, tz=timezone.utc))

    # fxtwitter sometimes returns an old timeline instead of the latest one;
    # keep previously published items so recent posts don't vanish.
    for url, (title, description, pub_date) in old_items.items():
        if url in seen:
            continue
        entry = feed.add_entry(order="append")
        entry.id(url)
        entry.link(href=url)
        entry.title(title)
        entry.description(description)
        entry.content(description, type="html")
        if pub_date:
            entry.pubDate(pub_date)
    entries = sorted(
        feed.entry(),
        key=lambda e: e.pubDate() or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )
    feed.entry(entries[:MAX_ITEMS], replace=True)

    # Keep lastBuildDate stable when the feed has not changed.
    dates = [e.pubDate() for e in feed.entry() if e.pubDate()]
    if dates:
        feed.lastBuildDate(max(dates))

    return feed


def user_name(text):
    text = text.lstrip("@")
    if not re.fullmatch(r"\w{1,15}", text, re.ASCII):
        raise argparse.ArgumentTypeError(f"{text!r} is not a valid X username")
    return text


def update_feed(user):
    feed = build_feed(user, fetch_statuses(user), load_old_items(user))
    if not feed.entry():
        raise ValueError("no posts found (private, suspended, or API error?)")
    feed.rss_file(f"{user}.xml", pretty=True)
    return len(feed.entry())


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("users", nargs="+", type=user_name, metavar="user")
    users = parser.parse_args().users

    failed = []
    for user in users:
        try:
            count = update_feed(user)
        except Exception as error:
            failed.append(user)
            print(f"{user}: FAILED, old feed kept. {error}", file=sys.stderr)
        else:
            print(f"{user}: wrote {count} posts to {user}.xml", flush=True)

    if failed:
        sys.exit(f"{len(failed)} of {len(users)} user(s) failed: {', '.join(failed)}")


if __name__ == "__main__":
    main()
