#!/usr/bin/env python3
"""
One-time LinkedIn sign-in: prints the LINKEDIN_* lines for .env.

    python scripts/linkedin_auth.py      # reads LINKEDIN_CLIENT_ID / _SECRET from the env or .env, else asks

Sign in as a LinkedIn user who is an admin of the OpenMS page. The refresh token lasts one year;
run this again when ingest.linkedin warns that it is about to expire.

Works over SSH as well: no local web server is needed. After you approve, the browser goes to
the redirect URL, which shows an error page; that's expected. Copy the full URL from the address bar
and paste it here.
"""
from __future__ import annotations

import os
import secrets
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import requests

ROOT = Path(__file__).resolve().parent.parent
AUTH_URL = "https://www.linkedin.com/oauth/v2/authorization"
TOKEN_URL = "https://www.linkedin.com/oauth/v2/accessToken"
SCOPES = "rw_organization_admin r_organization_social"


def dotenv(name: str) -> str:
    """Value from the environment, else from .env (simple KEY=value lines), else ''."""
    if os.environ.get(name):
        return os.environ[name]
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            k, _, v = line.partition("=")
            if k.strip() == name:
                return v.split(" #")[0].strip().strip("'\"")
    return ""


def main():
    cid = dotenv("LINKEDIN_CLIENT_ID") or input("Client ID: ").strip()
    secret = dotenv("LINKEDIN_CLIENT_SECRET") or input("Client secret: ").strip()
    redirect = dotenv("LINKEDIN_REDIRECT_URI") or "http://localhost:8765/callback"
    state = secrets.token_urlsafe(16)

    print("\n1. Open this URL, signed in as an admin of the LinkedIn page, and click Allow:\n")
    print(AUTH_URL + "?" + urlencode({"response_type": "code", "client_id": cid, "redirect_uri": redirect,
                                      "state": state, "scope": SCOPES}))
    print(f"\n2. The browser then opens {redirect}?code=... (an error page is fine).")
    back = input("   Paste that full URL here: ").strip()
    q = parse_qs(urlparse(back).query)
    if q.get("error"):
        sys.exit(f"LinkedIn refused: {q['error'][0]} {q.get('error_description', [''])[0]}")
    if q.get("state", [""])[0] != state:
        sys.exit("State mismatch: paste the URL from this sign-in, not an older one.")

    r = requests.post(TOKEN_URL, data={"grant_type": "authorization_code", "code": q["code"][0],
                                       "redirect_uri": redirect, "client_id": cid, "client_secret": secret},
                      timeout=60)
    if r.status_code != 200:
        sys.exit(f"Token exchange failed: HTTP {r.status_code} {r.text[:300]}")
    tok = r.json()

    # Pages this user administers, to fill in LINKEDIN_ORG_ID
    s = requests.Session()
    s.headers.update({"Authorization": f"Bearer {tok['access_token']}",
                      "X-Restli-Protocol-Version": "2.0.0"})
    sys.path.insert(0, str(ROOT))
    from ingest.linkedin import API, default_version
    s.headers["LinkedIn-Version"] = dotenv("LINKEDIN_API_VERSION") or default_version()
    acl = s.get(API + "/organizationAcls?q=roleAssignee&role=ADMINISTRATOR&state=APPROVED", timeout=60)
    orgs = [e["organization"].rsplit(":", 1)[-1] for e in acl.json().get("elements", [])] if acl.ok else []

    print("\n3. Put these lines into .env (keep it chmod 600):\n")
    print(f"LINKEDIN_CLIENT_ID={cid}")
    if not dotenv("LINKEDIN_CLIENT_SECRET"):
        print("LINKEDIN_CLIENT_SECRET=<the secret you typed>")
    if tok.get("refresh_token"):
        days = int(tok.get("refresh_token_expires_in", 0)) // 86400
        print(f"LINKEDIN_REFRESH_TOKEN={tok['refresh_token']}")
        print(f"\n   (refresh token valid for {days} days; run this script again before then)")
    else:
        days = int(tok.get("expires_in", 0)) // 86400
        print(f"LINKEDIN_ACCESS_TOKEN={tok['access_token']}")
        print(f"\n   No refresh token was issued (app not approved for it yet): this access token lasts "
              f"{days} days, then run this script again.")
    if len(orgs) == 1:
        print(f"LINKEDIN_ORG_ID={orgs[0]}")
    elif orgs:
        print(f"LINKEDIN_ORG_ID=<one of {', '.join(orgs)}>")
    else:
        print("LINKEDIN_ORG_ID=<number from linkedin.com/company/<number>/admin>"
              + ("" if acl.ok else f"   (listing your pages failed: HTTP {acl.status_code})"))


if __name__ == "__main__":
    main()
