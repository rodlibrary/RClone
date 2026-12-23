"""Runs the real rclone against a pretend Google account.   python -m pytest tests"""
import csv
import json
import os
import re
import sys
import urllib.parse
import urllib.request
import threading

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "tests")]
import fake_google  # noqa: E402
from archive_transfer import engine, fsutil, google_api  # noqa: E402

RCLONE = engine.find_rclone(os.environ.get("RCLONE", ""))
pytestmark = pytest.mark.skipif(not RCLONE, reason="rclone isn't installed")


@pytest.fixture(scope="session")
def google(tmp_path_factory):
    base, env = fake_google.start(tmp_path_factory.mktemp("tls"))
    g = google_api
    g.TOKEN_URL, g.REVOKE_URL, g.USERINFO_URL = base + "/token", base + "/revoke", base + "/userinfo"
    g.DRIVE_URL, g.GMAIL_URL, g.CALENDAR_URL = base, base + "/gmail", base + "/cal"
    return env


def session():
    s = google_api.Session("cid", "secret", {"access_token": "tok", "refresh_token": "ref"})
    s.email = "dean@example.edu"
    return s


def transfer(google, tmp_path, **kw):
    kw = {"services": ("drive", "gmail", "calendar"), "gmail_mbox": True, **kw}
    job = engine.Job("Office of the Dean", "A. Archivist", "Dean 2026", str(tmp_path), "dean@example.edu", **kw)
    return engine.Transfer(job, session(), RCLONE, extra_env=google)


def table(t, name):
    with open(os.path.join(t.job.root, "metadata", name), encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def test_whole_transfer(google, tmp_path):
    fake_google.reset()
    t = transfer(google, tmp_path)
    s = t.scan()
    assert (s["files"], s["google_docs"], s["messages"], s["calendars"]) == (12, 1, 2, ["Dean / main"])
    assert s["unexportable"] == ["Minutes/Survey"]
    assert t.run() == []
    t.finish()
    rows = {r["Google file ID"]: r for r in table(t, "drive_files.csv")}
    # Every Drive file arrived, byte for byte, including both of every clash.
    for fid, f in fake_google.FILES.items():
        if "_data" in f:
            path = os.path.join(t.job.root, rows[fid]["Saved as"].lstrip("'"))
            assert open(path, "rb").read() == f["_data"], f["name"]
            assert fsutil.close_enough(os.stat(path).st_mtime, fsutil.parse_time(f["modifiedTime"]))
            assert fsutil.parse_time(rows[fid]["Created (UTC)"]) == pytest.approx(fsutil.parse_time(f["createdTime"]), abs=.01)
    assert rows["gdoc00000001"]["Status"] == "transferred"
    assert rows["gdoc00000001"]["Google type"] == fake_google.DOC
    assert rows["gform0000001"]["Status"] == "not exportable"
    minutes = os.path.join(t.job.root, "data", "Drive", "Minutes")
    assert os.stat(minutes).st_mtime in [fsutil.parse_time(fake_google.FILES[f]["modifiedTime"])
                                         for f in ("folderA00000", "folderA00001")]
    # Mail is byte for byte what Gmail returned.
    for r in table(t, "gmail_messages.csv"):
        path = os.path.join(t.job.root, r["Saved as"])
        m = fake_google.MESSAGES[r["Gmail ID"]]
        assert open(path, "rb").read() == m["_raw"]
        assert os.stat(path).st_mtime == int(m["internalDate"]) / 1000
        assert "Committees/Senate" in r["Labels"]
    mbox = open(os.path.join(t.job.root, "data", "Gmail", "all_messages.mbox"), "rb").read()
    assert b"\n>From the desk" in mbox and b"\n>>From quoted" in mbox
    # The app only ever read from the account.
    assert {m for m, p in fake_google.SEEN} == {"GET"}
    # No sign-in secret reached the disk.
    for folder, _, names in os.walk(tmp_path):
        for n in names:
            data = open(os.path.join(folder, n), "rb").read()
            assert b"refresh_token" not in data and b"access_token" not in data
    bagit = pytest.importorskip("bagit")
    bagit.Bag(t.job.root).validate()
    ics = open(os.path.join(t.job.root, table(t, "calendars.csv")[0]["Access copy"]), "rb").read()
    assert all(len(line) <= 75 for line in ics.split(b"\r\n"))
    cal = pytest.importorskip("icalendar").Calendar.from_ical(ics)
    events = cal.walk("VEVENT")
    assert len(events) == 4 and str(events[0]["SUMMARY"]) == "Senate; budget, review"
    assert sum(str(e["UID"]) == "r1@google.com" for e in events) == 2


def test_problems_are_reported_then_retried(google, tmp_path):
    fake_google.reset()
    fake_google.BROKEN["corrupt"].add("file00000001")
    fake_google.BROKEN["missing"].add("file00000009")
    t = transfer(google, tmp_path, services=("drive",))
    t.scan()
    failed = {name for _, name, _ in t.run()}
    assert failed == {"Minutes/jan.txt", "100%.txt"}
    fake_google.BROKEN["corrupt"].clear()
    fake_google.BROKEN["missing"].clear()
    again = transfer(google, tmp_path, services=("drive",))  # as if the app had been restarted
    assert again.scan()["resuming"]
    assert again.run() == []
    again.finish()
    with pytest.raises(engine.TransferError, match="already a finished"):
        transfer(google, tmp_path, services=("drive",)).run()


def test_cannot_mix_two_accounts_in_one_folder(google, tmp_path):
    fake_google.reset()
    t = transfer(google, tmp_path, services=("calendar",))
    t.scan(); t.run()
    other = transfer(google, tmp_path, services=("gmail",))
    with pytest.raises(engine.TransferError, match="different"):
        other.run()


def test_following_shortcuts_and_one_folder(google, tmp_path):
    fake_google.reset()
    assert transfer(google, tmp_path, services=("drive",), follow_shortcuts=True).scan()["files"] == 13
    assert transfer(google, tmp_path, services=("drive",), folder_id="folderA00000").scan()["files"] == 1


def test_stop(google, tmp_path):
    fake_google.reset()
    t = transfer(google, tmp_path)
    t.scan()
    t.stop.set()
    with pytest.raises(google_api.Cancelled):
        t.run()


def test_sign_in(google):
    def browser(url):
        q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).items()}
        assert q["code_challenge_method"] == "S256" and "readonly" in q["scope"]
        assert not re.search(r"auth/(drive|calendar|gmail\.modify)( |$)", q["scope"])

        def visit():
            with pytest.raises(urllib.error.HTTPError):  # a forged answer is ignored
                urllib.request.urlopen(q["redirect_uri"] + "/?code=bad&state=wrong")
            urllib.request.urlopen(q["redirect_uri"] + "/?code=ok&state=" + q["state"]).read()
        threading.Thread(target=visit).start()
    s = google_api.sign_in("cid", "sec", {"drive", "gmail"}, threading.Event(), browser)
    assert s.email == "dean@example.edu" and s.services() == {"drive", "gmail", "calendar"}
    assert s.shared_drives() == [("Provost records", "sd1")] and s.revoke()


def test_names_and_links():
    assert fsutil.local_path("a:b/c?.") == "a\uff1ab/c\uff1f\uff0e"
    assert engine.folder_id_from_link("https://drive.google.com/drive/u/0/folders/1AbC-def_ghijk?usp=sharing") == "1AbC-def_ghijk"
    for bad in ("", "a/b", "x.", ".hidden"):
        with pytest.raises(engine.TransferError):
            engine.check_name(bad)
    with pytest.raises(engine.TransferError):
        engine.folder_id_from_link("https://example.com")
