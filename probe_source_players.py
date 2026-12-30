"""Inspect public source pages; no credentials, no publishing, no downloads."""
import os
import json
import re
from urllib.parse import urlsplit, urljoin
from html.parser import HTMLParser
os.environ["TELEGRAM_TOKEN"] = "probe-only"
os.environ["TELEGRAM_CHANNEL"] = "@probe-only"
import bot

class Probe(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.players = []
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "a" and a.get("href"):
            self.links.append(a["href"])
        if tag in ("video", "source", "iframe", "video-js", "jwplayer", "brightcove-player") or any(k.startswith("data-") and any(x in k for x in ("video", "player", "hls", "mp4")) for k in a):
            self.players.append({"tag": tag, "attributes": {k:str(v)[:250] for k,v in a.items() if k in ("src","class","id","type") or k.startswith("data-") and any(x in k for x in ("video","player","hls","mp4"))}})

def get(url):
    r = bot.requests.get(url, timeout=12, headers={"User-Agent":"Mozilla/5.0"})
    print("SOURCE_HTTP", r.status_code, url)
    r.raise_for_status()
    return r.text

def main():
    os.makedirs("telegram_preview", exist_ok=True)
    records = []
    # Select individual editorial articles from RSS, never tag/archive pages.
    from datetime import datetime, timezone, timedelta
    from unittest.mock import patch
    candidates = bot.collect_candidates({"ids":[]}, set(), datetime.now(timezone.utc)-timedelta(days=14))
    selected = []
    for _, source, entry, _ in candidates:
        url = entry.get("link","")
        title = entry.get("title","")
        if not re.search(r"\b(trailer|gameplay|footage|teaser|video)\b", title, re.I):
            continue
        if not url.startswith("https://") or re.search(r"/(?:tag|page|category)/",urlsplit(url).path):
            continue
        if url not in [x[1] for x in selected]:
            selected.append((source,url,entry))
    # Known first-party article with an explicit MP4, used as historical fixture only.
    selected.insert(0, ("Xbox Wire fixture", "https://news.xbox.com/en-us/2022/10/18/personalize-elite-series-2-controller-xbox-design-lab/amp/", {"title": "Xbox Design Lab video"}))
    # Evaluate official press RSS separately before adding it to the publishing queue.
    for source, url in [("Games Press", "https://www.gamespress.com/News/RSS"), ("Xbox Wire", "https://news.xbox.com/en-us/feed/")]:
        try:
            feed = bot.feedparser.parse(url)
            print("PRESS_FEED", source, len(feed.entries))
            for entry in feed.entries[:4]:
                link = entry.get("link", "")
                if link.startswith("https://") and link not in [x[1] for x in selected]:
                    selected.insert(1, (source, link, entry))
        except Exception as ex:
            print("PRESS_FEED_ERROR", source, type(ex).__name__)
    print("TARGETED_ARTICLES",len(selected))
    for source,url,entry in selected[:12]:
        try:
            page = get(url)
            p = Probe()
            p.feed(page)
            with patch.object(bot.requests,"get") as mock_get:
                mock_get.return_value.text = page
                media = bot.find_post_media(entry,url)
            # Page-wide assets are diagnostics ONLY, never eligible for publication.
            urls = re.findall(r'https?://[^"\'<>\s\\]+?\.(?:mp4|m3u8)(?:\?[^"\'<>\s\\]*)?',page.replace("\\/","/"),re.I)
            assets = list(dict.fromkeys(u.split("?")[0] for u in urls))[:12]
            record = {"source":source,"title":entry.get("title"),"page":url,"media":media,"players":p.players[:30],"asset_candidates":assets}
            if source == "Xbox Wire fixture":
                import tempfile
                with tempfile.TemporaryDirectory() as work:
                    candidates = media["videos"] + media["streams"]
                    record["fixture_download_ok"] = bool(candidates and bot.download_article_video(candidates[0], work, native_only=True))
                    print("OFFICIAL_FIXTURE_DOWNLOAD", record["fixture_download_ok"])
            records.append(record)
            print("PLAYER_PROBE",json.dumps(record,ensure_ascii=False))
        except Exception as ex:
            print("SOURCE_ERROR",url,type(ex).__name__)
    # Identify repeated page-wide assets as possible common site content.
    from collections import Counter
    counts = Counter(u for record in records for u in record["asset_candidates"])
    print("COMMON_ASSETS",json.dumps([u for u,n in counts.items() if n>1]))
    with open("telegram_preview/player-probe.json","w",encoding="utf-8") as f:
        json.dump(records,f,ensure_ascii=False,indent=2)
    print("PROBE_TOTAL",len(records))

if __name__ == "__main__":
    main()
