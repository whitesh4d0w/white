#!/usr/bin/env python3
"""
One-time login that lets the bot write ONE comment as the channel under each new Short (first_comment.py).
Scope youtube.force-ssl (Google has no narrower "comments only" scope). Token -> token_comments.json (gitignored;
never print, cat or commit it). The upload token (token.json) is not touched.

Works on the headless LXC in two steps, no browser on the server needed:
  1) venv/bin/python3 auth_comments.py
       -> prints a Google link. Open it on any device, pick the GTA Shorts channel, allow access.
          The browser then lands on http://localhost:8090/?state=...&code=... and shows "site can't be reached":
          that is expected - copy the whole address from the address bar.
  2) venv/bin/python3 auth_comments.py "<the copied address>"
       -> saves token_comments.json. The code inside the address is single-use and expires in minutes.
"""
import json
import os
import sys

from google_auth_oauthlib.flow import Flow

SCOPES = ["https://www.googleapis.com/auth/youtube.force-ssl"]
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CLIENT_SECRET_FILE = os.path.join(BASE_DIR, "client_secret.json")
TOKEN_FILE = os.path.join(BASE_DIR, "token_comments.json")
PENDING_FILE = os.path.join(BASE_DIR, "token_comments.pending.json")  # state + PKCE verifier between the steps
REDIRECT = "http://localhost:8090/"


def _flow(**kw) -> Flow:
    return Flow.from_client_secrets_file(CLIENT_SECRET_FILE, SCOPES, redirect_uri=REDIRECT, **kw)


def step_one() -> None:
    flow = _flow(autogenerate_code_verifier=True)
    url, state = flow.authorization_url(access_type="offline", prompt="consent", include_granted_scopes="false")
    fd = os.open(PENDING_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"state": state, "code_verifier": flow.code_verifier}, fh)
    print("1) Otevri tento odkaz, vyber kanal GTA Shorts a povol pristup:\n")
    print(url)
    print("\n2) Prohlizec skonci na http://localhost:8090/... ('nelze se pripojit' je v poradku).")
    print('   Zkopiruj celou adresu a spust:  venv/bin/python3 auth_comments.py "<adresa>"')


def step_two(response_url: str) -> None:
    if not os.path.exists(PENDING_FILE):
        raise SystemExit("Nejdriv spust krok 1 (bez argumentu).")
    with open(PENDING_FILE, encoding="utf-8") as fh:
        pending = json.load(fh)
    os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"  # the loopback redirect is plain http by design
    flow = _flow(state=pending["state"], code_verifier=pending["code_verifier"])
    flow.fetch_token(authorization_response=response_url.strip())
    fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(flow.credentials.to_json())
    os.remove(PENDING_FILE)
    print("OK: token_comments.json ulozen. Komentare zacnou chodit pri dalsim behu first_comment.py.")


if __name__ == "__main__":
    if not os.path.exists(CLIENT_SECRET_FILE):
        raise SystemExit(f"Chybi {os.path.basename(CLIENT_SECRET_FILE)}")
    if len(sys.argv) > 1:
        step_two(sys.argv[1])
    else:
        step_one()
