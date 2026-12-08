#!/usr/bin/env python3
"""
LinkedIn company page metrics via the Community Management API.

    python -m ingest.linkedin    # LINKEDIN_ORG_ID + LINKEDIN_CLIENT_ID/_SECRET/_REFRESH_TOKEN
                                 # (or a 60-day LINKEDIN_ACCESS_TOKEN); see README "LinkedIn"

Not configured -> prints a hint and exits 0, so refresh.sh keeps working while the
LinkedIn app is waiting for approval. Get the tokens once with scripts/linkedin_auth.py.

Tables (data/*.parquet):
  linkedin_daily  one row per run day: total followers (history builds up from the first run)
  linkedin_stats  one row per day: follower gains, page views, post impressions/clicks/reactions/
                  comments/reposts for the whole page. LinkedIn only serves the last 12 months, so
                  older rows exist only because earlier runs stored them: never drop them.
                  Each run re-fetches the last week (LinkedIn revises recent days).

Only aggregate page numbers are stored: no member names, no post text.
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import pandas as pd
import requests

from ingest.common import read_table, write_table

API = "https://api.linkedin.com/rest"
TOKEN_URL = "https://www.linkedin.com/oauth/v2/accessToken"
MAX_DAYS = 360      # LinkedIn keeps a rolling 12 months of daily stats
REFETCH_DAYS = 7
STAT_COLS = ["organic_follower_gain", "paid_follower_gain", "page_views", "impressions",
             "unique_impressions", "clicks", "likes", "comments", "shares", "engagement"]


def default_version(today=None) -> str:
    """LinkedIn-Version header (YYYYMM). Versions live ~1 year; two months back is released and active."""
    d = pd.Timestamp(today or pd.Timestamp.now()) - pd.DateOffset(months=2)
    return f"{d.year}{d.month:02d}"


def refresh_access_token(client_id: str, client_secret: str, refresh_token: str) -> str:
    r = requests.post(TOKEN_URL, data={"grant_type": "refresh_token", "refresh_token": refresh_token,
                                       "client_id": client_id, "client_secret": client_secret}, timeout=60)
    if r.status_code != 200:
        raise SystemExit(f"LinkedIn: refreshing the token failed (HTTP {r.status_code}: {r.text[:200]}).\n"
                         "  The refresh token lasts one year: run scripts/linkedin_auth.py again and "
                         "update LINKEDIN_REFRESH_TOKEN in .env")
    tok = r.json()
    left = int(tok.get("refresh_token_expires_in") or 0) // 86400
    if 0 < left < 30:
        print(f"  !! LinkedIn refresh token expires in {left} days: run scripts/linkedin_auth.py again")
    return tok["access_token"]


class LinkedIn:
    def __init__(self, token: str, version: str):
        self.s = requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {token}", "LinkedIn-Version": version,
                               "X-Restli-Protocol-Version": "2.0.0"})

    def get(self, path: str):
        """GET a Rest.li URL (query already encoded). None on 403 (missing scope / not a page admin)."""
        for attempt in range(5):
            r = self.s.get(API + path, timeout=60)
            if r.status_code == 429:
                time.sleep(30 * (attempt + 1))
                continue
            if r.status_code == 403:
                print(f"  403 on {path.split('?')[0]}: the signed-in user must be a page admin and the app "
                      "needs the Community Management API (scope rw_organization_admin)")
                return None
            if r.status_code == 401:
                raise SystemExit("LinkedIn: 401, token invalid or expired: run scripts/linkedin_auth.py again")
            if r.status_code == 426 or (r.status_code == 400 and "version" in r.text.lower()):
                raise SystemExit(f"LinkedIn: API version {self.s.headers['LinkedIn-Version']} rejected "
                                 f"({r.text[:200]}). Set LINKEDIN_API_VERSION=YYYYMM in .env to an active version")
            r.raise_for_status()
            return r.json()
        r.raise_for_status()


def time_intervals(start: datetime, end: datetime) -> str:
    ms = lambda d: int(d.timestamp() * 1000)  # noqa: E731
    return f"(timeRange:(start:{ms(start)},end:{ms(end)}),timeGranularityType:DAY)"


def day_of(element) -> pd.Timestamp:
    return pd.to_datetime(element["timeRange"]["start"], unit="ms").normalize()


def fetch_stats(li: LinkedIn, org: str, start: datetime, end: datetime) -> pd.DataFrame:
    """Daily page stats from the three statistics endpoints, outer-joined on date."""
    urn = quote(f"urn:li:organization:{org}", safe="")
    ti = time_intervals(start, end)
    parts = []

    data = li.get(f"/organizationalEntityFollowerStatistics?q=organizationalEntity"
                  f"&organizationalEntity={urn}&timeIntervals={ti}")
    if data is not None:
        parts.append(pd.DataFrame([{
            "date": day_of(e),
            "organic_follower_gain": (e.get("followerGains") or {}).get("organicFollowerGain"),
            "paid_follower_gain": (e.get("followerGains") or {}).get("paidFollowerGain"),
        } for e in data.get("elements", [])]))

    data = li.get(f"/organizationPageStatistics?q=organization&organization={urn}&timeIntervals={ti}")
    if data is not None:
        parts.append(pd.DataFrame([{
            "date": day_of(e),
            "page_views": (((e.get("totalPageStatistics") or {}).get("views") or {})
                           .get("allPageViews") or {}).get("pageViews"),
        } for e in data.get("elements", [])]))

    data = li.get(f"/organizationalEntityShareStatistics?q=organizationalEntity"
                  f"&organizationalEntity={urn}&timeIntervals={ti}")
    if data is not None:
        rows = []
        for e in data.get("elements", []):
            s = e.get("totalShareStatistics") or {}
            rows.append({"date": day_of(e), "impressions": s.get("impressionCount"),
                         "unique_impressions": s.get("uniqueImpressionsCount"), "clicks": s.get("clickCount"),
                         "likes": s.get("likeCount"), "comments": s.get("commentCount"),
                         "shares": s.get("shareCount"), "engagement": s.get("engagement")})
        parts.append(pd.DataFrame(rows))

    out = pd.DataFrame({"date": pd.Series(dtype="datetime64[ns]")})
    for p in parts:
        if not p.empty:
            out = out.merge(p, on="date", how="outer")
    return out.reindex(columns=["date", *STAT_COLS])


def merge_stats(old: pd.DataFrame | None, new: pd.DataFrame) -> pd.DataFrame:
    """New values win, but a value an endpoint didn't return this time (403, outage) keeps the old one."""
    if old is None or old.empty:
        out = new
    else:
        out = new.set_index("date").combine_first(old.set_index("date")).reset_index()
    out = out.reindex(columns=["date", *STAT_COLS])
    for c in STAT_COLS:
        out[c] = pd.to_numeric(out[c], errors="coerce").astype("Float64")
    out["date"] = pd.to_datetime(out["date"]).astype("datetime64[ns]")
    return out.sort_values("date").reset_index(drop=True)


def configured() -> tuple[str, str] | None:
    """(org id, access token), or None with a hint if LinkedIn isn't set up."""
    org = os.environ.get("LINKEDIN_ORG_ID", "").strip()
    cid, secret, refresh = (os.environ.get(k, "").strip() for k in
                            ("LINKEDIN_CLIENT_ID", "LINKEDIN_CLIENT_SECRET", "LINKEDIN_REFRESH_TOKEN"))
    access = os.environ.get("LINKEDIN_ACCESS_TOKEN", "").strip()
    if not org or not (access or (cid and secret and refresh)):
        print("LinkedIn: not configured (LINKEDIN_ORG_ID + LINKEDIN_REFRESH_TOKEN/_CLIENT_ID/_CLIENT_SECRET), "
              "skipping. See README 'LinkedIn'.")
        return None
    if cid and secret and refresh:
        access = refresh_access_token(cid, secret, refresh)
    return org, access


def main():
    cfg = configured()
    if cfg is None:
        return
    org, token = cfg
    li = LinkedIn(token, os.environ.get("LINKEDIN_API_VERSION") or default_version())
    now = datetime.now(timezone.utc)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    print(f"LinkedIn: organization {org}")

    size = li.get(f"/networkSizes/{quote(f'urn:li:organization:{org}', safe='')}"
                  "?edgeType=COMPANY_FOLLOWED_BY_MEMBER")
    if size is not None and "firstDegreeSize" in size:
        daily = pd.DataFrame([{"date": pd.Timestamp(today.date()), "followers": int(size["firstDegreeSize"])}])
        old = read_table("linkedin_daily")
        if old is not None:
            daily = pd.concat([old, daily]).drop_duplicates("date", keep="last")
        write_table(daily.sort_values("date").reset_index(drop=True), "linkedin_daily")

    old = read_table("linkedin_stats")
    start = today - timedelta(days=MAX_DAYS)
    if old is not None and not old.empty:
        resume = old.date.max().to_pydatetime().replace(tzinfo=timezone.utc) - timedelta(days=REFETCH_DAYS)
        start = max(start, resume)
    print(f"  daily stats {start:%Y-%m-%d} .. {today:%Y-%m-%d}")
    new = fetch_stats(li, org, start, today)
    if new.empty:
        print("  no daily stats returned")
        return
    write_table(merge_stats(old, new), "linkedin_stats")


if __name__ == "__main__":
    main()
