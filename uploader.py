import os
import time
from datetime import datetime, timedelta, timezone
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TOKEN_FILE = os.path.join(BASE_DIR, "token.json")

CATEGORY_TAGS = {
    "cars": ["GTA 6 Cars", "GTA 6 Vehicles", "GTA 6 Driving"],
    "police": ["GTA 6 Police", "GTA 6 Wanted Level", "GTA 6 Chase"],
    "water": ["GTA 6 Water Physics", "GTA 6 Ocean", "GTA 6 Vice City"],
    "heist": ["GTA 6 Heist", "GTA 6 Robbery", "GTA 6 Combat"],
    "city": ["GTA 6 Vice City", "GTA 6 Map", "GTA 6 Graphics"],
}

def get_authenticated_service():
    if not os.path.exists(TOKEN_FILE):
        raise FileNotFoundError("token.json nebyl nalezen! Ujisti se, ze je token.json ve stejne slozce.")
    creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        with open(TOKEN_FILE, "w") as f:
            f.write(creds.to_json())
    return build("youtube", "v3", credentials=creds)

def parse_schedule_time(time_str: str) -> str:
    """Prevede '17:00' nebo '21:00' v casove zone Europe/Prague (CET/CEST) na UTC ISO format."""
    h, m = map(int, time_str.split(":"))
    if ZoneInfo is not None:
        try:
            tz = ZoneInfo("Europe/Prague")
            now_local = datetime.now(tz)
            sched_local = now_local.replace(hour=h, minute=m, second=0, microsecond=0)
            if sched_local <= now_local:
                sched_local += timedelta(days=1)
            sched_utc = sched_local.astimezone(timezone.utc)
            return sched_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            pass

    now = datetime.now()
    sched_local = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if sched_local <= now:
        sched_local += timedelta(days=1)
    sched_utc = sched_local - timedelta(hours=1)
    return sched_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

def upload_short(video_path: str, title: str, description: str = None, privacy: str = "public", schedule: str = None, delete_after: bool = True, category: str = None, music: str = None, used_clips: list = None):
    if not os.path.exists(video_path):
        print(f"Chyba: Video {video_path} neexistuje.")
        return None

    youtube = get_authenticated_service()

    full_title = f"{title} #Shorts" if "#Shorts" not in title and "#shorts" not in title else title
    cat_key = (category or "").strip().lower()
    cat_tag_list = CATEGORY_TAGS.get(cat_key, [])
    cat_hashtag = f" #{cat_key.capitalize()}" if cat_key else ""

    teaser = description or ""
    try:
        # Drops CTA sentences (one CTA line below is enough) and any "leak" wording.
        from video_narrator import clean_public_text
        teaser = clean_public_text(teaser)
    except Exception:
        pass
    teaser = teaser or "Which GTA 6 feature are you trying first?"
    full_desc = (
        f"{teaser}\n\n"
        "👍 Like & subscribe for daily GTA 6 gameplay tips!\n\n"
        f"#GTA6 #GrandTheftAuto #Gaming #RockstarGames{cat_hashtag} #Shorts\n\n"
        # Required by the CC BY 4.0 licence of the background track (auto_bot.MUSIC_TRACKS rotates them)
        f'Music: "{music or "Newer Wave"}" Kevin MacLeod (incompetech.com)\n'
        "Licensed under Creative Commons: By Attribution 4.0 License\n"
        "http://creativecommons.org/licenses/by/4.0/"
    )
    try:
        from footage_credits import description_credit  # CC BY gameplay: naming the author is a licence condition
        credit = description_credit(used_clips)
    except Exception as e:
        print(f"⚠️ Kredity zaberu se nepodarilo sestavit: {e}")
        credit = ""
    if credit:
        full_desc += "\n\n" + credit

    status_dict = {"selfDeclaredMadeForKids": False}
    publish_at = parse_schedule_time(schedule) if schedule else None
    if publish_at:
        hours_ahead = (datetime.strptime(publish_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                       - datetime.now(timezone.utc)).total_seconds() / 3600.0
        if hours_ahead > 12:
            # The render overran the slot (e.g. 19:00 already passed) -> parse_schedule_time rolled it to
            # tomorrow, where it would collide with tomorrow's video. Publish now instead.
            print(f"⚠️ Slot {schedule} uz probehl (dalsi termin za {hours_ahead:.1f} h) - publikuji ihned.")
            publish_at = None
            privacy = "public"
    if publish_at:
        status_dict["privacyStatus"] = "private"
        status_dict["publishAt"] = publish_at
        print(f"Planuji zverejneni videa na: {schedule} Europe/Prague ({status_dict['publishAt']})...")
    else:
        status_dict["privacyStatus"] = privacy

    tags = ["GTA 6", "GTA VI", "Grand Theft Auto", "Gaming", "Shorts", "Rockstar Games"] + cat_tag_list
    body = {
        "snippet": {
            "title": full_title[:100],
            "description": full_desc,
            "tags": tags,
            "categoryId": "20",
            # English narration for an English audience (US 40 %, GB/CA/AU next): tells YouTube which
            # viewers to test the Short on; was unset until 2026-12-21.
            "defaultLanguage": "en",
            "defaultAudioLanguage": "en",
        },
        "status": status_dict
    }

    print(f"Nahravam na YouTube: '{full_title}' (Status: {status_dict.get('privacyStatus')})...")
    media = MediaFileUpload(video_path, chunksize=1024*1024*5, resumable=True, mimetype="video/mp4")
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    chunk_retries = 0
    while response is None:
        try:
            status, response = request.next_chunk()
            chunk_retries = 0
            if status:
                print(f"-> Nahrano: {int(status.progress() * 100)}%")
        except Exception as chunk_err:
            chunk_retries += 1
            if chunk_retries > 3:
                raise
            print(f"⚠️ Docasna chyba uploadu ({chunk_err}), opakuji pokus {chunk_retries}/3...")
            time.sleep(2.0 * chunk_retries)

    vid_id = response.get("id")
    url = f"https://youtu.be/{vid_id}"
    print(f"\n🎉 VIDEO USPESNE NAHRANO!")
    print(f"Odkaz: {url}\n")

    if delete_after and vid_id:
        try:
            os.remove(video_path)
            print(f"Cistim disk: smazano video {os.path.basename(video_path)}.")
        except Exception as e:
            print(f"Varovani: Nepodarilo se smazat video: {e}")

    return url
