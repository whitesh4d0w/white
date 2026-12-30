#!/usr/bin/env python3
"""
tiktok_buffer.py - Automated TikTok Posting via Buffer GraphQL API.
100% Standard Library & System Curl - ZERO PIP DEPENDENCIES NEEDED!
"""

import os
import sys
import json
import time
import urllib.request
import urllib.error
import subprocess
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

# Načtení .env čistě pomocí standardní knihovny bez nutnosti balíčku 'dotenv'
def load_env_file():
    env_file = BASE_DIR / ".env"
    if env_file.exists():
        try:
            with open(env_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        k = k.strip()
                        v = v.strip().strip('"').strip("'")
                        if k and v:
                            os.environ[k] = v
        except Exception as e:
            print(f"Varování: Nepodařilo se přečíst .env: {e}")

load_env_file()

BUFFER_API_URL = "https://api.buffer.com"


def get_headers():
    load_env_file()
    key = os.getenv("BUFFER_API_KEY", "").strip()
    if not key:
        raise ValueError(f"BUFFER_API_KEY chybí v {BASE_DIR / '.env'}! Přidej ho tam (https://publish.buffer.com/settings/api).")
    return {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {key}",
    }


def query_graphql(query: str, variables: dict = None) -> dict:
    payload = {"query": query}
    if variables:
        payload["variables"] = variables
    data_bytes = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(BUFFER_API_URL, data=data_bytes, headers=get_headers(), method="POST")

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            res_body = resp.read().decode("utf-8")
            data = json.loads(res_body)
            if "errors" in data:
                raise RuntimeError(f"Buffer GraphQL Error: {json.dumps(data['errors'], indent=2)}")
            return data.get("data", {})
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8")
        raise RuntimeError(f"Buffer API HTTP {e.code}: {err_body}")
    except Exception as e:
        raise RuntimeError(f"Chyba spojení s Buffer API: {e}")


def list_buffer_channels():
    """Vrátí všechny připojené sociální kanály v Bufferu."""
    org_query = """
    query GetOrganizations {
      account {
        organizations {
          id
          name
        }
      }
    }
    """
    org_data = query_graphql(org_query)
    organizations = org_data.get("account", {}).get("organizations", [])
    if not organizations:
        raise RuntimeError("V Buffer účtu nebyla nalezena žádná organizace.")

    all_channels = []
    channels_query = """
    query GetChannels($input: ChannelsInput!) {
      channels(input: $input) {
        id
        name
        displayName
        service
        isQueuePaused
      }
    }
    """
    for org in organizations:
        org_id = org["id"]
        ch_data = query_graphql(channels_query, {"input": {"organizationId": org_id}})
        channels = ch_data.get("channels", [])
        for ch in channels:
            ch["organizationId"] = org_id
            all_channels.append(ch)

    return all_channels


def get_tiktok_channel_id(channel_filter: str = None) -> str:
    """Najde správný TikTok kanál."""
    env_ch_id = os.getenv("BUFFER_TIKTOK_CHANNEL_ID", "").strip()
    if env_ch_id and not channel_filter:
        return env_ch_id

    channels = list_buffer_channels()
    tiktok_channels = [ch for ch in channels if ch.get("service") == "tiktok"]

    if not tiktok_channels:
        available = ", ".join([f"{c.get('service')}:{c.get('displayName') or c.get('name')}" for c in channels])
        raise RuntimeError(f"V Bufferu nebyl nalezen žádný TikTok kanál! Dostupné kanály: {available}")

    if channel_filter:
        for ch in tiktok_channels:
            name = (ch.get("displayName") or ch.get("name") or "").lower()
            if channel_filter.lower() in name:
                return ch["id"]

    return tiktok_channels[0]["id"]


def _curl(args: list, timeout: int = 120, agent: str = "Mozilla/5.0") -> tuple:
    res = subprocess.run(["curl", "-s", "--max-time", str(timeout), "-A", agent, *args],
                         capture_output=True, text=True)
    return res.returncode, res.stdout.strip()


def _litterbox(video_p: Path) -> str:
    # Temporary (72 h), the host Buffer reads reliably; its HTTP 500s come and go -> wait and try again.
    for wait in (0, 30, 90):
        if wait:
            print(f"  ⏳ Litterbox: dalsi pokus za {wait} s...")
            time.sleep(wait)
        rc, out = _curl(["-F", "reqtype=fileupload", "-F", "time=72h", "-F", f"fileToUpload=@{video_p}",
                         "https://litterbox.catbox.moe/resources/internals/api.php"])
        if rc == 0 and out.startswith("http"):
            return out
        print(f"  ⚠️ Litterbox nevratil odkaz (curl {rc}): {out[:160]}")
    return ""


def _catbox(video_p: Path) -> str:
    # Same operator as Litterbox but permanent (anonymous, random name); the video is public on YouTube anyway.
    rc, out = _curl(["-F", "reqtype=fileupload", "-F", f"fileToUpload=@{video_p}", "https://catbox.moe/user/api.php"])
    if rc == 0 and out.startswith("http"):
        return out
    print(f"  ⚠️ Catbox nevratil odkaz (curl {rc}): {out[:160]}")
    return ""


def _tmpfile_link(video_p: Path) -> str:
    # Temporary (about a week). The MIME type must be given, otherwise it serves application/octet-stream.
    rc, out = _curl(["-F", f"file=@{video_p};type=video/mp4", "https://tmpfile.link/api/upload"])
    try:
        return str(json.loads(out).get("downloadLink") or "")
    except ValueError:
        print(f"  ⚠️ tmpfile.link nevratil odkaz (curl {rc}): {out[:160]}")
        return ""


def _pomf_lain(video_p: Path) -> str:
    # Correct HEAD / GET, but it refuses node-fetch and axios clients, so only the second choice.
    rc, out = _curl(["-F", f"files[]=@{video_p};type=video/mp4", "https://pomf.lain.la/upload.php"],
                    agent="curl/8")  # 403 for a bare browser user agent
    try:
        return str(json.loads(out)["files"][0]["url"])
    except (ValueError, KeyError, IndexError, TypeError):
        print(f"  ⚠️ pomf.lain.la nevratil odkaz (curl {rc}): {out[:160]}")
        return ""


def _x0(video_p: Path) -> str:
    rc, out = _curl(["-F", f"file=@{video_p}", "https://x0.at"])
    if rc == 0 and out.startswith("http"):
        return out
    print(f"  ⚠️ x0.at nevratil odkaz (curl {rc}): {out[:160]}")
    return ""


# Buffer asks for the headers (HEAD) before it takes a link. Dec 30, 2026: filebin's presigned link answers HEAD
# with 403, Catbox says length 0, tmpfiles.org links redirect to an HTML page, Litterbox returns HTTP 500 for
# full-size videos since ~Dec 27, uguu.se is gone, x0.at 413/503, envs.sh takes 2 MB at most.
HOSTS = [("tmpfile.link", "tmpfile.link", _tmpfile_link), ("lain.la", "pomf.lain.la", _pomf_lain),
         ("litter.catbox", "Litterbox (72h)", _litterbox), ("files.catbox", "Catbox", _catbox), ("x0.at", "x0.at", _x0)]
_DEAD: set = set()  # hosts that failed in this run: not tried (and waited for) again after a Buffer rejection


def link_ok(url: str, size: int) -> str:
    """'' when HEAD shows a video of the full size, else what is wrong with the link."""
    rc, head = _curl(["-IL", url], timeout=30)
    last = head.replace("\r", "").strip().split("\n\n")[-1].lower()
    fields = dict(ln.split(":", 1) for ln in last.splitlines()[1:] if ":" in ln)
    status = last.splitlines()[0].split()[1] if rc == 0 and len(last.split()) > 1 else "?"
    ctype, length = fields.get("content-type", "").strip(), fields.get("content-length", "").strip()
    if status == "200" and ctype.startswith("video/") and length == str(size):
        return ""
    return f"HEAD {status}, typ {ctype or '-'}, delka {length or '-'} z {size}"


def upload_temp_video(video_path: Path, skip: tuple = ()) -> str:
    """Upload the video to the first working host from HOSTS and return a public link for Buffer.
    `skip` = host keys whose link Buffer already could not read."""
    video_p = Path(video_path).resolve()
    if not video_p.exists():
        raise FileNotFoundError(f"Video neexistuje: {video_p}")
    print(f"📦 Nahrávám video ({video_p.stat().st_size / (1024 * 1024):.1f} MB) pro veřejný odkaz pro Buffer...")
    for n, (key, name, fn) in enumerate(HOSTS, 1):
        if key in skip or key in _DEAD:
            continue
        print(f"  [{n}/{len(HOSTS)}] Zkouším {name}...")
        try:
            url = fn(video_p)
        except Exception as e:
            print(f"  ⚠️ {name} selhalo: {e}")
            url = ""
        if url:
            bad = link_ok(url, video_p.stat().st_size)
            if not bad:
                print(f"  -> {name} úspěch: {url}")
                return url
            print(f"  ⚠️ {name}: odkaz by Buffer neprecetl ({bad})")
        _DEAD.add(key)
    raise RuntimeError(f"Všichni {len(HOSTS)} hostingoví poskytovatelé pro Buffer selhali!")


def post_video_to_buffer_queue(video_path: str, caption: str, channel_filter: str = None) -> dict:
    """Zařadí video do Buffer fronty pro TikTok."""
    video_p = Path(video_path).resolve()
    channel_id = get_tiktok_channel_id(channel_filter)

    mutation = """
    mutation CreateVideoPost($input: CreatePostInput!) {
      createPost(input: $input) {
        ... on PostActionSuccess {
          post {
            id
            dueAt
            status
          }
        }
        ... on MutationError {
          message
        }
      }
    }
    """

    rejected = []
    while True:
        # Všechny hosty selhaly/odmítnuté -> upload_temp_video vyhodí RuntimeError
        video_url = upload_temp_video(video_p, skip=tuple(rejected))
        variables = {
            "input": {
                "text": caption,
                "channelId": channel_id,
                "schedulingType": "automatic",
                "mode": "shareNow",
                "assets": [
                    {
                        "video": {
                            "url": video_url,
                        }
                    }
                ],
            }
        }

        print(f"🚀 Odesílám video do fronty Bufferu pro kanál {channel_id}...")
        result = query_graphql(mutation, variables)
        create_post = result.get("createPost", {})

        # Jen u nečitelného odkazu (post nevznikl) zkusíme jiný hosting
        host = next((k for k, _, _ in HOSTS if k in video_url), None)
        if host and host not in rejected and "could not be read" in create_post.get("message", ""):
            print(f"  ⚠️ Buffer nepřečetl odkaz z {host} ({create_post.get('message', '')[:200]}), zkouším další hosting...")
            rejected.append(host)
            continue
        break

    if "message" in create_post:
        raise RuntimeError(f"Buffer odmítl video: {create_post['message']}")

    post_info = create_post.get("post", {})
    post_id = post_info.get("id")
    due_at = post_info.get("dueAt")
    print(f"✅ Video úspěšně zařazeno do Buffer fronty!")
    print(f"   Post ID: {post_id}")
    print(f"   Naplánovaný čas (UTC): {due_at}")
    return post_info


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Buffer TikTok Uploader CLI")
    parser.add_argument("--list-channels", action="store_true", help="Vypíše všechny připojené kanály a jejich ID")
    parser.add_argument("--video", help="Cesta k video souboru")
    parser.add_argument("--caption", default="#Shorts #Viral", help="Popisek videa")
    parser.add_argument("--channel", help="Filtr názvu kanálu (např. 'GTA' nebo 'Minecraft')")

    args = parser.parse_args()

    if args.list_channels:
        print("🔍 Načítám připojené kanály z Bufferu...")
        channels = list_buffer_channels()
        print(f"\nNalezeno {len(channels)} kanálů:")
        for ch in channels:
            print(f"- ID: {ch['id']} | Služba: {ch['service']} | Název: {ch.get('displayName') or ch.get('name')}")
    elif args.video:
        post_video_to_buffer_queue(args.video, args.caption, args.channel)
    else:
        parser.print_help()
