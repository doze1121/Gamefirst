"""Read-only Steam News API experiment; never use unrelated store trailers."""
import os
import json
import re
from datetime import datetime, timezone, timedelta
from html import escape
os.environ["TELEGRAM_TOKEN"] = "steam-probe-only"
os.environ["TELEGRAM_CHANNEL"] = "@steam-probe-only"
import bot

# Sample of games with active developer announcements, for diagnostics only.
APPS = {730:"Counter-Strike 2", 570:"Dota 2", 1086940:"Baldur's Gate 3", 1091500:"Cyberpunk 2077", 1245620:"Elden Ring", 553850:"Helldivers 2"}

def main():
    os.makedirs("telegram_preview", exist_ok=True)
    records = []
    for appid, game in APPS.items():
        try:
            r = bot.requests.get("https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/", params={"appid":appid,"count":5,"maxlength":0,"feeds":"steam_community_announcements"},timeout=12)
            print("STEAM_HTTP",appid,r.status_code)
            r.raise_for_status()
            items = r.json().get("appnews",{}).get("newsitems",[])
            for item in items:
                if item.get("feedname") != "steam_community_announcements":
                    continue
                body = item.get("contents","")
                # Only assets explicitly referenced by this announcement, not app store metadata.
                body = body.replace("{STEAM_CLAN_IMAGE}", "https://clan.cloudflare.steamstatic.com/images")
                assets = re.findall(r'https://[^<>\s"\'\[\]]+\.(?:mp4|m3u8)(?:\?[^<>\s"\'\[\]]*)?', body, re.I)
                embeds = re.findall(r'\[previewyoutube=([A-Za-z0-9_-]{11})(?:;[^\]]*)?\]',body)
                record = {"appid":appid,"game":game,"title":item.get("title"),"url":item.get("url"),"date":item.get("date"),"assets":list(dict.fromkeys(assets)),"youtube":list(dict.fromkeys(embeds))}
                records.append(record)
                print("STEAM_ANNOUNCEMENT",json.dumps(record,ensure_ascii=False))
        except Exception as ex:
            print("STEAM_ERROR",appid,type(ex).__name__)
    with open("telegram_preview/steam-probe.json","w",encoding="utf-8") as f:
        json.dump(records,f,ensure_ascii=False,indent=2)
    print("STEAM_TOTAL",len(records),"NATIVE",sum(bool(x["assets"]) for x in records),"YOUTUBE",sum(bool(x["youtube"]) for x in records))

if __name__=="__main__":
    main()
