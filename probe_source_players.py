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
    for home in ["https://www.ign.com/videos", "https://www.pcgamer.com/videos/"]:
        try:
            p = Probe()
            p.feed(get(home))
            host = urlsplit(home).hostname
            candidates = []
            for href in p.links:
                u = urljoin(home, href)
                q = urlsplit(u)
                if q.hostname != host or not re.search(r"/videos/[^/]+|trailer|gameplay|footage", q.path, re.I):
                    continue
                u = u.split("#")[0].split("?")[0]
                if u not in candidates:
                    candidates.append(u)
            print("SOURCE_CANDIDATES", home, len(candidates))
            for url in candidates[:4]:
                try:
                    page = get(url)
                    p = Probe()
                    p.feed(page)
                    with __import__("unittest.mock", fromlist=["patch"]).patch.object(bot.requests, "get") as mock_get:
                        mock_get.return_value.text = page
                        media = bot.find_post_media({}, url)
                    # Report only domains and paths, not signed URL query parameters.
                    urls = re.findall(r'https?://[^"\'<>\s\\]+?\.(?:mp4|m3u8)(?:\?[^"\'<>\s\\]*)?', page.replace("\\/", "/"), re.I)
                    assets = list(dict.fromkeys(u.split("?")[0] for u in urls))[:12]
                    record = {"page":url,"media":media,"players":p.players[:12],"asset_candidates":assets}
                    records.append(record)
                    print("PLAYER_PROBE", json.dumps(record, ensure_ascii=False))
                except Exception as ex:
                    print("SOURCE_ERROR", url, type(ex).__name__)
        except Exception as ex:
            print("SOURCE_ERROR", home, type(ex).__name__)
    with open("telegram_preview/player-probe.json","w",encoding="utf-8") as f:
        json.dump(records,f,ensure_ascii=False,indent=2)
    print("PROBE_TOTAL",len(records))

if __name__ == "__main__":
    main()
