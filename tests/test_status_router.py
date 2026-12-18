"""/api/status over fixture snapshots, over none, and the check request."""
import json
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from station_web.services import snapshot as snap

FIX = Path(__file__).parent / "fixtures" / "snapshot"


def _stamp(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def snapdir(settings, tmp_path):
    d, req = tmp_path / "snap", tmp_path / "req"
    d.mkdir()
    req.mkdir()
    settings.raw["status"] = {"snapshot_dir": str(d), "snapshot_request_dir": str(req)}
    return d


def _install(snapdir, age=timedelta(seconds=30), **over):
    when = _stamp(datetime.now(timezone.utc) - age)
    for f in FIX.glob("*.json"):
        env = json.loads(f.read_text())
        env["ran_at"] = when
        env.update(over.get(env["name"], {}))
        (snapdir / f.name).write_text(json.dumps(env))


def test_no_snapshot_dir_is_not_an_error(client, settings, tmp_path):
    settings.raw["status"] = {"snapshot_dir": str(tmp_path / "nope")}
    for path in ("/api/status/station", "/api/status/check"):
        r = client.get(path)
        assert r.status_code == 200, path
    body = client.get("/api/status/station").json()
    assert set(body["snapshots"]) == set(snap.NAMES)
    assert all(not s["available"] for s in body["snapshots"].values())
    assert body["heartbeat"]["state"] == "unavailable" and body["viewers"] is None
    assert body["rows"] == []
    chk = client.get("/api/status/check").json()
    assert chk["available"] is False and chk["verdict"] == "NONE"
    for n in snap.NAMES:
        assert body["snapshots"][n]["command"] == snap.COMMANDS[n]
    assert chk["validate"] is None
    assert chk["validate_snapshot"]["available"] is False


def test_stale_check_never_passes(client, snapdir):
    _install(snapdir, age=timedelta(minutes=20),
             check={"data": {"lines": [], "verdict": "PASS", "exit": 0}, "exit": 0})
    chk = client.get("/api/status/check").json()
    assert chk["stale"] is True
    assert chk["verdict"] == "STALE"


def test_fresh_check_groups_by_stage(client, snapdir):
    _install(snapdir)
    chk = client.get("/api/status/check").json()
    assert chk["verdict"] == "FAIL" and not chk["stale"]
    assert [s["stage"] for s in chk["stages"]] == [
        "platform", "sensor", "decode", "upload"]          # empty "sink" omitted
    assert [v["severity"] for v in chk["validate"]] == ["fail", "warn"]
    sensor = chk["stages"][1]["lines"][0]
    assert sensor["mark"] == "--"


def test_failed_snapshot_shows_error(client, snapdir):
    _install(snapdir, check={"data": None, "exit": 2, "error": "smd check crashed"})
    chk = client.get("/api/status/check").json()
    assert chk["verdict"] == "NONE"
    assert chk["error"] == "smd check crashed"
    assert client.get("/api/status/station").json()["snapshots"]["check"]["error"] \
        == "smd check crashed"


def test_station_from_fixtures(client, snapdir):
    _install(snapdir)
    body = client.get("/api/status/station").json()
    assert body["identity"]["callsign"] == "AC0G"
    assert body["identity"]["sigmond"]["local"] == "a1b2c3d"
    assert body["heartbeat"]["verdict"] == "INVALID"
    assert body["viewers"]["viewers"][0]["name"] == "ka9q-web"
    psk = next(r for r in body["rows"] if r["name"] == "psk-recorder")
    assert psk["manifest_status"] == "match"
    assert psk["check"] == {"id": "decode.psk", "mark": "ok"}


def test_failed_snapshot_is_marked_failed_with_its_exit(client, snapdir):
    _install(snapdir, components={"data": None, "exit": 1, "error": "boom"})
    body = client.get("/api/status/station").json()
    comps = body["snapshots"]["components"]
    assert comps["failed"] is True and comps["exit"] == 1
    assert comps["error"] == "boom"
    assert body["snapshots"]["check"]["failed"] is False
    assert body["snapshots"]["check"]["exit"] == 1
    psk = next(r for r in body["rows"] if r["name"] == "psk-recorder")
    assert psk["repo_known"] is False


def test_empty_heartbeat_spool_reads_no_tick(client, snapdir):
    _install(snapdir, heartbeat={
        "data": None, "exit": 1,
        "error": "admin heartbeat show: no heartbeat ticks in /var/spool/hb"})
    body = client.get("/api/status/station").json()
    assert body["heartbeat"]["state"] == "no_tick"
    assert body["snapshots"]["heartbeat"]["failed"] is False


def test_stale_validate_is_null_not_empty(client, snapdir):
    _install(snapdir, age=timedelta(minutes=20))
    # check stale too; validate must not read as a clean list
    chk = client.get("/api/status/check").json()
    assert chk["validate"] is None
    assert chk["validate_snapshot"]["stale"] is True


def test_failed_validate_is_null(client, snapdir):
    _install(snapdir, validate={"data": None, "exit": 2, "error": "boom"})
    chk = client.get("/api/status/check").json()
    assert chk["validate"] is None
    assert chk["validate_snapshot"]["error"] == "boom"


def test_future_ran_at_reads_stale(client, snapdir):
    _install(snapdir, age=timedelta(minutes=-10))
    assert client.get("/api/status/check").json()["stale"] is True


def test_unavailable_snapshots_are_unknown_not_zero(client, snapdir):
    _install(snapdir)
    (snapdir / "manifest.json").unlink()
    (snapdir / "instances.json").unlink()
    rows = client.get("/api/status/station").json()["rows"]
    psk = next(r for r in rows if r["name"] == "psk-recorder")
    assert psk["manifest_status"] == "unknown"
    assert psk["instances"] is None
    meteor = next(r for r in rows if r["name"] == "meteor-scatter")
    assert meteor["manifest_status"] is None


def test_check_now_writes_one_request(client, snapdir, tmp_path):
    r = client.post("/api/status/check-now")
    assert r.status_code == 202 and r.json() == {"requested": True}
    files = list((tmp_path / "req").iterdir())
    assert [f.name for f in files] == ["check-now"]
    assert files[0].stat().st_size == 0


def test_second_press_coalesces(client, snapdir, tmp_path):
    client.post("/api/status/check-now")
    r = client.post("/api/status/check-now")
    assert r.status_code == 202
    assert r.json() == {"requested": True, "pending": True}
    assert len(list((tmp_path / "req").iterdir())) == 1


def test_cross_site_is_403(client, snapdir, tmp_path):
    for h in ({"Origin": "http://evil.example"}, {"Sec-Fetch-Site": "cross-site"},
              {"Sec-Fetch-Site": "same-site"}):
        r = client.post("/api/status/check-now", headers=h)
        assert r.status_code == 403, h
        assert r.json()["detail"] == "check requests must come from this page"
    assert list((tmp_path / "req").iterdir()) == []


def test_same_origin_and_curl_allowed(client, snapdir, tmp_path):
    r = client.post("/api/status/check-now",
                    headers={"Origin": "http://testserver",
                             "Sec-Fetch-Site": "same-origin"})
    assert r.status_code == 202
    (tmp_path / "req" / "check-now").unlink()
    assert client.post("/api/status/check-now").status_code == 202   # no headers


def test_check_now_without_dir_is_503(client, settings, tmp_path):
    settings.raw["status"] = {"snapshot_request_dir": str(tmp_path / "missing")}
    r = client.post("/api/status/check-now")
    assert r.status_code == 503
    assert r.json()["detail"] == "check requests are not available on this station"
    assert "missing" not in r.text


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes")
def test_check_now_unwritable_dir_is_503(client, snapdir, tmp_path):
    req = tmp_path / "req"
    req.chmod(0o500)
    try:
        r = client.post("/api/status/check-now")
    finally:
        req.chmod(0o700)
    assert r.status_code == 503
    assert r.json()["detail"] == "check requests are not available on this station"


# ── on demand: viewing a page asks sigmond for fresh snapshots ─────────────

def _requests(tmp_path):
    return sorted(p.name for p in (tmp_path / "req").iterdir())


def _install_all(snapdir, age):
    """The fixtures, plus a bare envelope for every snapshot they lack."""
    _install(snapdir, age=age)
    when = _stamp(datetime.now(timezone.utc) - age)
    for name in snap.NAMES:
        f = snapdir / f"{name}.json"
        if not f.exists():
            f.write_text(json.dumps({"name": name, "command": snap.COMMANDS[name],
                                     "ran_at": when, "exit": 0, "data": {},
                                     "error": None}))


def test_viewing_the_station_page_asks_for_a_refresh_when_old(client, snapdir, tmp_path):
    _install_all(snapdir, timedelta(seconds=snap.REFRESH_AFTER_S + 30))
    body = client.get("/api/status/station").json()
    assert _requests(tmp_path) == [snap.PAGE_REQUEST]
    assert body["refresh"] == {"requested": True}


def test_viewing_with_fresh_snapshots_asks_nothing(client, snapdir, tmp_path):
    _install_all(snapdir, timedelta(seconds=10))
    body = client.get("/api/status/station").json()
    assert _requests(tmp_path) == []
    assert body["refresh"] == {"requested": False}


def test_a_missing_state_snapshot_asks_for_a_refresh(client, snapdir, tmp_path):
    _install_all(snapdir, timedelta(seconds=10))
    (snapdir / "validate.json").unlink()
    client.get("/api/status/check")
    assert _requests(tmp_path) == [snap.PAGE_REQUEST]


def test_old_static_snapshots_ask_nothing(client, snapdir, tmp_path):
    _install_all(snapdir, timedelta(seconds=10))
    for name in snap.STATIC_NAMES:
        env = json.loads((snapdir / f"{name}.json").read_text())
        env["ran_at"] = _stamp(datetime.now(timezone.utc) - timedelta(hours=5))
        (snapdir / f"{name}.json").write_text(json.dumps(env))
    body = client.get("/api/status/station").json()
    assert _requests(tmp_path) == []
    for name in snap.STATIC_NAMES:
        assert body["snapshots"][name]["stale"] is False, name


def test_repeated_views_leave_one_request(client, snapdir, tmp_path):
    _install_all(snapdir, timedelta(minutes=5))
    for _ in range(3):
        assert client.get("/api/status/station").json()["refresh"] == {"requested": True}
    client.get("/api/status/check")
    assert _requests(tmp_path) == [snap.PAGE_REQUEST]


def test_check_view_says_whether_it_asked(client, snapdir, tmp_path):
    _install_all(snapdir, timedelta(minutes=5))
    assert client.get("/api/status/check").json()["refresh"] == {"requested": True}


def test_no_request_dir_still_serves_the_page(client, settings, snapdir, tmp_path):
    _install_all(snapdir, timedelta(minutes=5))
    settings.raw["status"]["snapshot_request_dir"] = str(tmp_path / "missing")
    r = client.get("/api/status/station")
    assert r.status_code == 200
    assert r.json()["refresh"] == {"requested": False}
