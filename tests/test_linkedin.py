from datetime import datetime, timedelta, timezone

import pandas as pd

import ingest.linkedin as li
from ingest.common import read_table

DAY_MS = 86400 * 1000


def ms(d):
    return int(d.timestamp() * 1000)


def tr(start):
    return {"timeRange": {"start": ms(start), "end": ms(start) + DAY_MS}}


class FakeLinkedIn(li.LinkedIn):
    def __init__(self, followers=100, deny_pages=False):
        self.followers, self.deny_pages, self.calls = followers, deny_pages, []
        self.page_views = 7

    def days(self, path):
        q = path.split("timeIntervals=(timeRange:(start:")[1]
        start, end = int(q.split(",")[0]), int(q.split("end:")[1].split(")")[0])
        return [datetime.fromtimestamp(t / 1000, timezone.utc) for t in range(start, end, DAY_MS)]

    def get(self, path):
        self.calls.append(path)
        if path.startswith("/networkSizes/"):
            assert "urn%3Ali%3Aorganization%3A42" in path
            return {"firstDegreeSize": self.followers}
        if path.startswith("/organizationalEntityFollowerStatistics"):
            return {"elements": [{**tr(d), "followerGains": {"organicFollowerGain": 2, "paidFollowerGain": 0}}
                                 for d in self.days(path)]}
        if path.startswith("/organizationPageStatistics"):
            if self.deny_pages:
                return None
            return {"elements": [{**tr(d), "totalPageStatistics": {"views": {"allPageViews": {
                "pageViews": self.page_views}}}} for d in self.days(path)]}
        if path.startswith("/organizationalEntityShareStatistics"):
            return {"elements": [{**tr(d), "totalShareStatistics": {"impressionCount": 50, "clickCount": 3,
                                                                     "likeCount": 2, "commentCount": 0,
                                                                     "shareCount": 1, "engagement": 0.1}}
                                 for d in self.days(path)]}
        raise AssertionError(path)


def setup(monkeypatch, fake):
    monkeypatch.setenv("LINKEDIN_ORG_ID", "42")
    monkeypatch.setenv("LINKEDIN_ACCESS_TOKEN", "x")
    for k in ("LINKEDIN_CLIENT_ID", "LINKEDIN_CLIENT_SECRET", "LINKEDIN_REFRESH_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(li, "LinkedIn", lambda token, version: fake)


def test_not_configured_skips(data_dir, monkeypatch, capsys):
    for k in ("LINKEDIN_ORG_ID", "LINKEDIN_ACCESS_TOKEN", "LINKEDIN_REFRESH_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    li.main()  # no SystemExit: refresh.sh must not fail while the app awaits approval
    assert "not configured" in capsys.readouterr().out
    assert read_table("linkedin_stats") is None


def test_incremental_merge_keeps_history(data_dir, monkeypatch):
    fake = FakeLinkedIn()
    setup(monkeypatch, fake)
    li.main()
    stats = read_table("linkedin_stats")
    assert len(stats) == li.MAX_DAYS and stats.date.is_unique
    assert stats.page_views.iloc[0] == 7 and stats.impressions.iloc[-1] == 50
    assert len(read_table("linkedin_daily")) == 1

    # Pretend an old row exists that LinkedIn no longer serves (older than 12 months): must survive
    old_day = stats.date.min() - pd.Timedelta(days=100)
    extra = stats.iloc[[0]].assign(date=old_day)
    li.write_table(pd.concat([extra, stats]), "linkedin_stats")

    # Second run: only the last week is re-fetched; pages endpoint now denied -> old views kept
    fake.calls.clear()
    fake.deny_pages, fake.followers = True, 101
    li.main()
    stats2 = read_table("linkedin_stats")
    assert len(stats2) == li.MAX_DAYS + 1 and stats2.date.is_unique
    assert old_day in set(stats2.date)
    assert stats2.page_views.notna().all()          # not wiped by the 403
    follower_call = next(c for c in fake.calls if c.startswith("/organizationalEntityFollowerStatistics"))
    assert len(fake.days(follower_call)) == li.REFETCH_DAYS + 1  # resume, not a full year
    daily = read_table("linkedin_daily")
    assert len(daily) == 1 and daily.followers.iloc[0] == 101   # same day -> one row


def test_default_version():
    assert li.default_version(pd.Timestamp("2026-12-08")) == "202610"
    assert li.default_version(pd.Timestamp("2026-01-15")) == "202511"
