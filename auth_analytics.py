#!/usr/bin/env python3
"""
One-time login that lets the bot READ the channel's YouTube Analytics (for analytics_engine.py).
Read-only: it cannot upload, edit or delete anything.

Run it on your PC (it opens a browser), then copy token_analytics.json next to auto_bot.py on the LXC:
    python auth_analytics.py
    scp token_analytics.json root@<lxc>:/root/gta6_shorts_bot/

Before the first run, enable "YouTube Analytics API" in the same Google Cloud project as client_secret.json
(Google Cloud Console -> APIs & Services -> Library -> YouTube Analytics API -> Enable).
"""
import os

from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = [
    "https://www.googleapis.com/auth/yt-analytics.readonly",
    "https://www.googleapis.com/auth/youtube.readonly",
]
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CLIENT_SECRET_FILE = os.path.join(BASE_DIR, "client_secret.json")
TOKEN_FILE = os.path.join(BASE_DIR, "token_analytics.json")


def main():
    if not os.path.exists(CLIENT_SECRET_FILE):
        print(f"Chybi {CLIENT_SECRET_FILE}")
        return
    flow = InstalledAppFlow.from_client_secrets_file(CLIENT_SECRET_FILE, SCOPES)
    creds = flow.run_local_server(port=8080, open_browser=True,
                                  authorization_prompt_message="Otevri tuto adresu a povol pristup: {url}")
    with open(TOKEN_FILE, "w", encoding="utf-8") as f:
        f.write(creds.to_json())
    print(f"OK: ulozeno do {TOKEN_FILE} - zkopiruj ho na LXC vedle auto_bot.py")


if __name__ == "__main__":
    main()
