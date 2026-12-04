"""Run with:  python -m pytest -q   (or: python tests/test_app.py)"""
import io
import re
import time
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import os  # noqa: E402
# Never reach real services from the tests: values already in the environment win over the developer's .env.
os.environ["EMBER_EMAIL"] = ""
os.environ["EMBER_PASSWORD"] = ""
os.environ["FUSIONSOLAR_USER"] = ""
os.environ["FUSIONSOLAR_PASSWORD"] = ""

import app as app_module  # noqa: E402
from charts import LogFormatError, load_log  # noqa: E402

HEADER = "poll_utc,device,sno,report_utc,age_s,new_report,stale,eddi_age_s,ectp1,ectp2,ectp3\n"


def make_csv():
    """Two Harvis + an Eddi over 40 minutes; the grid Harvi has one long silence at ~4 kW."""
    t0 = datetime(2026, 11, 18, 23, 0, tzinfo=timezone.utc)
    lines = [HEADER]
    last = {"g": t0, "s": t0}
    for i in range(160):                       # 15 s polls
        t = t0 + timedelta(seconds=15 * i)
        for key, sno, ct in (("g", "111", 4000), ("s", "222", -3000)):
            silent = key == "g" and 60 <= i < 80          # 5-minute silence on the grid Harvi
            if not silent and i % 2 == 0:
                last[key] = t
            age = (t - last[key]).total_seconds()
            lines.append(f"{t.isoformat()},harvi,{sno},{last[key].isoformat()},{age},0,0,3,{ct},0,0\n")
        lines.append(f"{t.isoformat()},eddi,999,{t.isoformat()},4.0,1,0,,0,0,0\n")
    return "".join(lines)


class FakeClient:
    def status(self):
        return {
            "eddi": [{"sno": 999, "dat": "18-11-2026", "tim": "23:00:00", "ectp1": 5, "ectt1": "Internal Load",
                      "ectp2": 0, "ectt2": "None", "ectp3": 0, "ectt3": "None", "frq": 50.01, "vol": 2345, "sta": 3,
                      "isVHubEnabled": True, "fwv": "3202S5.754"}],
            "harvi": [{"sno": 111, "dat": "18-11-2026", "tim": "22:58:00", "ectp1": 4000, "ectt1": "Grid",
                       "fwv": "3170S0.000"}],
            "asn": "s18.myenergi.net",
        }


def make_app(tmp_path):
    a = app_module.create_app({"TESTING": True, "UPLOAD_DIR": str(tmp_path), "DB_PATH": str(tmp_path / "readings.db"), "HUB_SERIAL": "1", "API_KEY": "k",
                               "HARVI_NAMES": {"111": "Grid", "222": "Solar & Battery"}, "APP_PASSWORD": ""})
    a.extensions["client"] = FakeClient()
    return a


def test_dashboard_and_api(tmp_path):
    c = make_app(tmp_path).test_client()
    html = c.get("/live").get_data(as_text=True)
    assert "Eddi" in html and "Internal Load" in html and "Grid" in html
    assert "50.01 Hz" in html and "234.5 V" in html          # auto-scaled units
    data = c.get("/api/status").get_json()
    assert [d["kind"] for d in data["devices"]] == ["eddi", "harvi"]
    assert [d["is_hub"] for d in data["devices"]] == [True, False]
    assert html.count('class="hub-badge"') == 1 and "isVHubEnabled" not in html     # badge, not a raw field
    assert "Serial 999" in html and "Firmware 5.754" in html and 'title="fwv 3202S5.754"' in html
    assert html.count("Firmware ") == 1 and "Serial 111" in html                 # Harvi sends 0.000: no firmware shown
    assert c.get("/partials/devices").status_code == 200
    images = [d["image"] for d in data["devices"]]
    assert images[0].startswith("/static/img/devices/eddi.") and "harvi." in images[1]
    assert all(c.get(src).status_code == 200 for src in images)


def test_upload_and_report(tmp_path):
    c = make_app(tmp_path).test_client()
    r = c.post("/upload", data={"log": (io.BytesIO(make_csv().encode()), "log.csv")},
               content_type="multipart/form-data")
    assert r.status_code == 302
    page = c.get(r.headers["Location"])
    body = page.get_data(as_text=True)
    assert page.status_code == 200 and "Gaps of concern" in body and "Solar &amp; Battery" in body
    png = c.get(r.headers["Location"] + ".png")
    assert png.status_code == 200 and png.data[:8] == b"\x89PNG\r\n\x1a\n"
    dark = c.get(r.headers["Location"] + ".png?theme=dark")
    assert dark.status_code == 200 and dark.data[:8] == png.data[:8] and dark.data != png.data
    # switching the grid Harvi and thresholds still renders
    assert c.get(r.headers["Location"] + ".png?grid=222&thresh=60&gap=30&ct=100&ns=22&ne=6").status_code == 200


def test_current_report_persists(tmp_path):
    a = make_app(tmp_path)
    c = a.test_client()
    # the nav tab goes to the recorded-data report; no uploaded report to go back to yet
    assert 'href="/report"' in c.get("/upload").get_data(as_text=True)
    assert "last uploaded report" not in c.get("/upload").get_data(as_text=True)
    loc = c.post("/upload", data={"log": (io.BytesIO(make_csv().encode()), "log.csv")},
                 content_type="multipart/form-data").headers["Location"]
    # the upload page links back to the uploaded report
    assert f'href="{loc}"' in c.get("/upload").get_data(as_text=True)
    # chosen settings are remembered too
    c.get(loc + "?grid=222&thresh=45")
    assert f'href="{loc}?grid=222&amp;thresh=45"' in c.get("/upload").get_data(as_text=True)
    # ...and survive an app restart
    c2 = make_app(tmp_path).test_client()
    assert f'href="{loc}?grid=222&amp;thresh=45"' in c2.get("/upload").get_data(as_text=True)
    # a new upload replaces the current report
    loc2 = c2.post("/upload", data={"log": (io.BytesIO(make_csv().encode()), "again.csv")},
                   content_type="multipart/form-data").headers["Location"]
    assert loc2 != loc and f'href="{loc2}"' in c2.get("/upload").get_data(as_text=True)
    # a failed upload leaves the current report in place
    c2.post("/upload", data={"log": (io.BytesIO(b"nope"), "bad.csv")}, content_type="multipart/form-data")
    assert f'href="{loc2}"' in c2.get("/upload").get_data(as_text=True)


def test_ct_choice(tmp_path):
    c = make_app(tmp_path).test_client()
    page = lambda cl=c: cl.get("/live").get_data(as_text=True)
    # automatic: only the CT with a purpose is shown, unused ones are hidden
    html = page()
    assert "<td>Internal Load</td>" in html and "<td>None</td>" not in html and "1 of 3, automatic" in html
    # choose CT 1 and 2 for the Eddi
    r = c.post("/ct-prefs/eddi/999", data={"slot": ["1", "2", "9"]}, headers={"X-Requested-With": "fetch"})
    assert r.status_code == 204
    html = page()
    assert "<td>None</td>" in html and "2 of 3, chosen by you" in html
    # the choice survives an app restart and is per device (the Harvi is still automatic)
    html = page(make_app(tmp_path).test_client())
    assert "2 of 3, chosen by you" in html and "1 of 1, automatic" in html
    # none selected, then back to automatic
    c.post("/ct-prefs/eddi/999", data={}, headers={"X-Requested-With": "fetch"})
    assert "No CTs selected" in page()
    c.post("/ct-prefs/eddi/999", data={"auto": "1"}, headers={"X-Requested-With": "fetch"})
    assert "1 of 3, automatic" in page()
    # without JavaScript the form redirects back to the dashboard; bad names are rejected
    assert c.post("/ct-prefs/eddi/999", data={"auto": "1"}).status_code == 302
    assert c.post("/ct-prefs/ed%20di/999", data={}).status_code in (400, 404)
    # the raw API still returns every CT
    cts = c.get("/api/status").get_json()["devices"][0]["cts"]
    assert len(cts) == 3


class TickingClient:
    """Each poll the Eddi reports again (new time, new load); the Harvi stays quiet after its first report."""
    def __init__(self):
        self.n = 0

    def status(self):
        self.n += 1
        return {
            "eddi": [{"sno": 999, "dat": "18-11-2026", "tim": f"23:00:{self.n:02d}", "ectp1": 100 * self.n,
                      "ectt1": "Internal Load"}],
            "harvi": [{"sno": 111, "dat": "18-11-2026", "tim": "22:58:00", "ectp1": 4000, "ectt1": "Grid"}],
        }


def test_ct_chart_builds_up(tmp_path):
    a = make_app(tmp_path)
    a.extensions["client"] = TickingClient()
    c = a.test_client()
    charts_of = lambda: [d["ct_chart"] for d in c.get("/api/status").get_json()["devices"]]
    eddi, harvi = charts_of()
    assert eddi["waiting"] and eddi["count"] == 1
    for _ in range(3):
        eddi, harvi = charts_of()
    assert not eddi["waiting"] and eddi["series"][0]["path"].count("L") == 3     # 4 readings -> 4 points
    assert harvi["waiting"] and harvi["count"] == 1                              # repeated report not re-added
    assert [s["v"] for s in __import__("json").loads(eddi["hover"])["s"]] == [[100, 200, 300, 400]]
    html = c.get("/partials/devices").get_data(as_text=True)
    assert 'class="ct-chart"' in html and "collecting readings" in html


def test_upload_rejects_bad_files(tmp_path):
    c = make_app(tmp_path).test_client()
    for name, content in (("x.txt", b"hello"), ("x.csv", b"a,b\n1,2\n"), ("x.csv", b"")):
        r = c.post("/upload", data={"log": (io.BytesIO(content), name)}, content_type="multipart/form-data")
        assert r.status_code == 400
    assert c.get("/report/../../etc/passwd").status_code == 404
    assert c.get("/report/" + "0" * 32).status_code == 404


def test_load_log_errors():
    try:
        load_log(io.StringIO("a,b\n1,2\n"))
    except LogFormatError as e:
        assert "missing columns" in str(e)
    else:
        raise AssertionError("expected LogFormatError")


class FakeOpener:
    """Stands in for urllib: the director replies with a scripted server header; any other host serves JSON."""
    def __init__(self, host, log, asn):
        self.host, self.log, self.asn = host, log, asn

    def open(self, url, timeout=None):
        import email.message, io, urllib.error
        self.log.append(self.host)
        headers = email.message.Message()
        if self.host == "director.myenergi.net" and url.endswith("/cgi-jstatus-H"):     # host discovery
            headers["X_MYENERGI-asn"] = self.asn.pop(0)
            if self.asn and self.asn[0] == "401":
                self.asn.pop(0)
                raise urllib.error.HTTPError(url, 401, "Unauthorized", headers, None)
        if self.host == "undefined":
            raise OSError(8, "nodename nor servname provided, or not known")
        r = io.BytesIO(b'[{"eddi": [{"sno": 1}]}]')
        r.headers = headers
        return r


def test_client_ignores_undefined_server_name():
    from myenergi_client import MyEnergiClient, MyEnergiError
    c = MyEnergiClient("1", "k", cache_seconds=0)
    log, asn = [], ["undefined"]
    c._opener = lambda host: FakeOpener(host, log, asn)
    assert c.status()["eddi"] == [{"sno": 1}]
    assert "undefined" not in log and log[-1] == "director.myenergi.net"     # fell back to the director
    # once a real server has worked, a later bad answer falls back to it
    asn += ["s18.myenergi.net"]
    c._host = None
    c.status()
    asn += ["undefined"]
    c._host = None
    c.status()
    assert log[-1] == "s18.myenergi.net"
    # a 401 carrying "undefined" with no server known yet is reported as an auth problem, not a DNS error
    c2 = MyEnergiClient("1", "k", cache_seconds=0)
    asn2 = ["undefined", "401"]
    c2._opener = lambda host: FakeOpener(host, [], asn2)
    try:
        c2.status()
    except MyEnergiError as e:
        assert "Authentication failed" in str(e)
    else:
        raise AssertionError("expected MyEnergiError")


def test_behind_proxy(tmp_path):
    def scheme_seen(proxy):
        a = make_app(tmp_path) if not proxy else app_module.create_app(
            {"TESTING": True, "UPLOAD_DIR": str(tmp_path), "DB_PATH": str(tmp_path / "readings.db"), "HUB_SERIAL": "1", "API_KEY": "k", "BEHIND_PROXY": True, "APP_PASSWORD": ""})
        a.add_url_rule("/_scheme", "_scheme", lambda: __import__("flask").request.url_root)
        return a.test_client().get("/_scheme", headers={"X-Forwarded-Proto": "https",
                                                         "X-Forwarded-Host": "energy.example.com"}).get_data(as_text=True)
    assert scheme_seen(False) == "http://localhost/"                 # headers ignored unless enabled
    assert scheme_seen(True) == "https://energy.example.com/"


def make_locked_app(tmp_path, password="s3cret pass", **extra):
    a = app_module.create_app({"TESTING": True, "UPLOAD_DIR": str(tmp_path / "up"), "DB_PATH": str(tmp_path / "readings.db"), "HUB_SERIAL": "1", "API_KEY": "k",
                               "APP_PASSWORD": password, "SECRET_KEY_FILE": str(tmp_path / "secret_key"),
                               "AUTH_FAIL_DELAY": 0, **extra})
    a.extensions["client"] = FakeClient()
    return a


def test_api_overview(tmp_path):
    data = make_app(tmp_path).test_client().get("/api/overview").get_json()
    by = {n["key"]: n for n in data["nodes"]}
    assert by["grid"]["watts"] == 4000 and by["grid"]["power"] == "4.0 kW" and by["grid"]["caption"] == ["Importing"]
    assert by["grid"]["label"] == "Grid" and "<" in by["grid"]["icon"] and data["stale"] is True
    assert {"self_pct", "reading_utc", "reading_age_s", "fetched_at"} <= data.keys()
    # with a password set, the widget key opens /api/overview (only); a wrong or missing key gets 401
    c = make_locked_app(tmp_path, WIDGET_TOKEN="w1dget-key").test_client()
    assert c.get("/api/overview").status_code == 401
    assert c.get("/api/overview", headers={"Authorization": "Bearer nope"}).status_code == 401
    ok = {"Authorization": "Bearer w1dget-key"}
    assert c.get("/api/overview", headers=ok).status_code == 200
    assert c.get("/api/status", headers=ok).status_code == 401 and c.get("/", headers=ok).status_code == 302
    # no key configured: a blank bearer doesn't open it
    c2 = make_locked_app(tmp_path).test_client()
    assert c2.get("/api/overview", headers={"Authorization": "Bearer "}).status_code == 401


def test_login(tmp_path):
    a = make_locked_app(tmp_path)
    c = a.test_client()
    # signed out: pages redirect to the login form, background calls get 401, health check stays open
    r = c.get("/report/abc?x=1")
    assert r.status_code == 302 and "/login?next=/report/abc?x%3D1" in r.headers["Location"]
    assert c.get("/api/status").status_code == 401
    assert c.get("/partials/devices").status_code == 401
    assert c.post("/ct-prefs/eddi/999", data={}).status_code == 401
    assert c.get("/healthz").status_code == 200
    assert c.get("/static/style.css").status_code == 200
    page = c.get("/login").get_data(as_text=True)
    assert 'type="password"' in page and "Live values" not in page and "Sign out" not in page
    # wrong password, then the right one (going back to where we were headed)
    assert c.post("/login", data={"password": "nope"}).status_code == 401
    r = c.post("/login", data={"password": "s3cret pass", "next": "/upload"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/upload")
    cookie = r.headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Lax" in cookie and "Secure" not in cookie   # plain http here
    assert c.get("/api/status").status_code == 200
    assert "Sign out" in c.get("/").get_data(as_text=True)
    # off-site "next" targets are ignored
    c2 = a.test_client()
    for bad in ("//evil.com", "https://evil.com/", "/\\evil.com"):
        r = c2.post("/login", data={"password": "s3cret pass", "next": bad})
        assert r.headers["Location"] == "/", bad
        c2.post("/logout")
    # sign out
    c.post("/logout")
    assert c.get("/api/status").status_code == 401
    # the signing key persists, so a restart keeps you signed in; a new password signs everyone out
    c.post("/login", data={"password": "s3cret pass"})
    a2 = make_locked_app(tmp_path)
    c3 = a2.test_client()
    c3.set_cookie("session", c.get_cookie("session").value)
    assert c3.get("/api/status").status_code == 200
    a3 = make_locked_app(tmp_path, password="changed")
    c4 = a3.test_client()
    c4.set_cookie("session", c.get_cookie("session").value)
    assert c4.get("/api/status").status_code == 401


def test_login_secure_cookie_and_throttle(tmp_path):
    a = make_locked_app(tmp_path, BEHIND_PROXY=True)
    c = a.test_client()
    r = c.post("/login", data={"password": "s3cret pass"}, headers={"X-Forwarded-Proto": "https"})
    assert "Secure" in r.headers["Set-Cookie"]                       # served over https via the proxy
    c = a.test_client()
    for _ in range(5):
        assert c.post("/login", data={"password": "wrong"}).status_code == 401
    r = c.post("/login", data={"password": "s3cret pass"})            # locked out, even with the right one
    assert r.status_code == 429 and "Too many" in r.get_data(as_text=True)


def recorded_status(ts):
    """API status at unix time ts: the Eddi reports every poll, the grid Harvi every 30 s with one
    5-minute silence (while 4 kW flows), the solar Harvi every 60 s."""
    from datetime import datetime as dt, timezone as tz
    def stamp(x):
        d = dt.fromtimestamp(x, tz.utc)
        return {"dat": d.strftime("%d-%m-%Y"), "tim": d.strftime("%H:%M:%S")}
    t0 = 1795000000                                   # fixed start so the silence lands in a known place
    grid_ts = ts - (ts % 30)
    if t0 + 3600 <= grid_ts < t0 + 3900:
        grid_ts = t0 + 3600 - 30
    return {"eddi": [{"sno": 999, **stamp(ts), "ectp1": 50, "ectt1": "Internal Load"}],
            "harvi": [{"sno": 111, **stamp(grid_ts), "ectp1": 4000, "ectt1": "Grid"},
                      {"sno": 222, **stamp(ts - (ts % 60)), "ectp1": -1500, "ectt1": "Generation"}]}


def fill_store(store, start, hours, step=15):
    import recorder
    # Test data only: skip the per-commit fsync, which makes thousands of tiny commits take minutes in Docker.
    store._conn().execute("PRAGMA synchronous = OFF")
    clock = {"t": start}
    rec = recorder.Recorder(store, lambda: recorded_status(clock["t"]), interval=step)
    for i in range(int(hours * 3600 / step)):
        clock["t"] = start + i * step
        rec.poll_once(now=clock["t"])
    return rec


def test_recorder_and_store(tmp_path):
    import recorder
    store = recorder.Store(tmp_path / "r.db")
    assert store.span() is None
    t0 = 1795000000
    rec = fill_store(store, t0, 2)
    lo, hi = store.span()
    assert lo == t0 and hi == t0 + 2 * 3600 - 15 and rec.last_ok == hi
    lg = store.load_log(t0, t0 + 3600)
    assert lg.serials("harvi") == ["111", "222"] and len(lg.rows[("harvi", "111")]) == 241
    r = lg.rows[("harvi", "111")][10]
    assert r.ct == 4000 and r.age == (r.t - r.report).total_seconds()
    assert ("zappi", "1") not in lg.rows and ("eddi", "999") in lg.rows
    # live chart points: one per distinct report
    pts = store.recent_points("harvi", "222", t0)
    assert len(pts) == 121 and pts[0][1] == {1: -1500.0}           # 2 h of 60 s reports, plus one just before t0
    # a failed poll is remembered and recording carries on
    def boom():
        raise RuntimeError("API down")
    rec.get_status = boom
    rec.poll_once(now=hi + 15)
    assert rec.last_error[1] == "API down" and store.span()[1] == hi
    # old raw readings are pruned past the retention period; the power flows are kept for the energy history
    flows_before = store._conn().execute("SELECT COUNT(*) FROM flows").fetchone()[0]
    assert store.prune(t0 + 3600) > 0 and store.span()[0] == t0 + 3600
    assert store._conn().execute("SELECT COUNT(*) FROM flows").fetchone()[0] == flows_before > 0


def make_recorded_app(tmp_path, hours=26, step=30):
    a = app_module.create_app({"TESTING": True, "UPLOAD_DIR": str(tmp_path / "up"), "DB_PATH": str(tmp_path / "r.db"),
                               "HUB_SERIAL": "1", "API_KEY": "k", "APP_PASSWORD": "",
                               "HARVI_NAMES": {"111": "Grid", "222": "Solar"}})
    a.extensions["client"] = FakeClient()
    fill_store(a.extensions["store"], 1795000000 - 3600 * (hours - 2), hours, step=step)
    return a


def test_stored_report(tmp_path):
    from datetime import datetime as dt, timezone as tz
    c = make_recorded_app(tmp_path).test_client()
    lo, hi = c.application.extensions["store"].span()
    fmt = lambda x: dt.fromtimestamp(x, tz.utc).strftime("%Y-%m-%dT%H:%M")
    # the nav goes to the recorded-data report; default range is the last 24 h of data
    page = c.get("/live").get_data(as_text=True)
    assert 'href="/report"' in page
    html = c.get("/report").get_data(as_text=True)
    assert 'type="datetime-local"' in html and f'value="{fmt(hi + 60)}"' in html
    assert f'min="{fmt(lo)}"' in html and "All data" in html   # 26 h recorded: 7 and 31 days merge into All data
    assert "Gaps of concern" in html and "None found" not in html           # the ~5-minute silence is found
    # a narrower range, the chart for it, and the same in dark
    q = f"from={fmt(hi - 3 * 3600)}&to={fmt(hi - 3600)}&grid=111"
    html = c.get("/report?" + q).get_data(as_text=True)
    assert "None found with these settings" in html                          # silence is outside this window
    png = c.get("/report.png?" + q)
    assert png.status_code == 200 and png.data[:4] == b"\x89PNG"
    assert "attachment" not in png.headers.get("Content-Disposition", "inline")
    assert c.get("/report.png?" + q + "&theme=dark").data != png.data
    # out-of-range and back-to-front inputs are clamped with a note
    html = c.get(f"/report?from={fmt(hi)}&to={fmt(lo)}").get_data(as_text=True)
    assert "The start was after the end" in html
    html = c.get("/report?from=2000-01-01T00:00&to=2100-01-01T00:00").get_data(as_text=True)
    assert f'value="{fmt(lo)}"' in html or "at most 31 days" in html
    assert c.get("/report?from=garbage").status_code == 200


def test_stored_report_long_range_and_empty(tmp_path):
    c = make_recorded_app(tmp_path, hours=33 * 24, step=300).test_client()   # just needs > 31 days of data
    html = c.get("/report?from=2000-01-01T00:00&to=2100-01-01T00:00").get_data(as_text=True)
    assert "at most 31 days" in html
    # nothing recorded yet
    a = app_module.create_app({"TESTING": True, "UPLOAD_DIR": str(tmp_path / "up2"), "DB_PATH": str(tmp_path / "e.db"),
                               "HUB_SERIAL": "1", "API_KEY": "k", "APP_PASSWORD": ""})
    html = a.test_client().get("/report").get_data(as_text=True)
    assert "upload a log" in html and a.test_client().get("/report.png").status_code == 404


def test_live_chart_from_recorded_data(tmp_path):
    import time as _t
    import recorder
    a = make_app(tmp_path)
    store = a.extensions["store"]
    now = int(_t.time())
    def status_at(ts):
        from datetime import datetime as dt, timezone as tz
        d = dt.fromtimestamp(ts, tz.utc)
        return {"eddi": [{"sno": 999, "dat": d.strftime("%d-%m-%Y"), "tim": d.strftime("%H:%M:%S"),
                          "ectp1": 100, "ectt1": "Internal Load"}]}
    clock = {"t": now - 600}
    rec = recorder.Recorder(store, lambda: status_at(clock["t"]))
    for i in range(10):
        clock["t"] = now - 600 + i * 60
        rec.poll_once(now=clock["t"])
    a.extensions["recorder"] = rec                       # as if the background recorder were running
    eddi = a.test_client().get("/api/status").get_json()["devices"][0]
    assert not eddi["ct_chart"]["waiting"] and eddi["ct_chart"]["minutes"] == 9
    # a fresh recorder poll is reused by the dashboard instead of a second API call
    rec.latest = (_t.time(), {"zappi": [{"sno": 42, "ectp1": 7000, "ectt1": "Internal Load"}]})
    assert [d["kind"] for d in a.test_client().get("/api/status").get_json()["devices"]] == ["zappi"]
    rec.latest = (_t.time() - 3600, rec.latest[1])                  # stale: ask the API again
    assert a.test_client().get("/api/status").get_json()["devices"][0]["kind"] == "eddi"


def test_format_duration():
    from devices import format_duration
    assert [format_duration(x) for x in (0, 42, 59.6, 60, 312, 3600, 3605, 54025, 190000)] == \
        ["0s", "42s", "1m 0s", "1m 0s", "5m 12s", "1h 0m 0s", "1h 0m 5s", "15h 0m 25s", "2d 4h 46m 40s"]
    assert format_duration(None) == ""


def test_silences_respect_recording_gaps():
    from datetime import datetime as dt, timedelta as td, timezone as tz
    from charts import Row, silences, concerns, recording_gaps
    t0 = dt(2026, 11, 18, 10, 0, tzinfo=tz.utc)

    def polls(spec):
        """spec: list of (poll_offset_s, report_offset_s) -> rows polled every 15 s with 4 kW in the CT."""
        return [Row(t0 + td(seconds=p), t0 + td(seconds=r), p - r, 4000.0) for p, r in spec]

    # 1. continuous polling, Harvi silent 10:00:00 -> 10:05:00: one 300 s silence, as before
    rows = polls([(i, 0 if i < 300 else 300) for i in range(0, 600, 15)])
    s = silences(rows)
    assert [(x["gap"], x["cut_short"]) for x in s] == [(300.0, False)] and len(concerns(rows, 120, 500)) == 1
    # 2. app stopped 10:01 -> 11:00 and the Harvi's report is fresh when polling resumes: not a silence
    rows = polls([(i, i - i % 30) for i in range(0, 60, 15)] + [(i, i - i % 30) for i in range(3600, 3700, 15)])
    assert recording_gaps(rows) and concerns(rows, 120, 500) == []
    assert max(x["gap"] for x in silences(rows)) <= 45
    # 3. same outage, but after restart the cloud still shows the 10:00:30 report until 11:02: the cloud's
    #    timestamp proves it was silent the whole time, so that counts (ends at the new report)
    rows = polls([(i, 0 if i < 30 else 30) for i in range(0, 60, 15)] +
                 [(i, 30 if i < 3720 else 3720) for i in range(3600, 3800, 15)])
    s = silences(rows)
    assert s[-1]["gap"] == 3690 and not s[-1]["cut_short"]
    # 4. silent from 10:00 while polling until 10:10, then the app stops; afterwards the report is fresh:
    #    only the observed 10 minutes count, cut short at the last poll that still showed the old report
    rows = polls([(i, 0) for i in range(0, 615, 15)] + [(i, i) for i in range(5000, 5100, 15)])
    s = silences(rows)
    assert (s[0]["gap"], s[0]["cut_short"], s[0]["end"]) == (600.0, True, t0 + td(seconds=600))


def test_stored_report_with_recording_gap(tmp_path):
    """The app was down for 2 h in the middle of the data: no false gap of concern, gap shown on the page."""
    import recorder
    a = app_module.create_app({"TESTING": True, "UPLOAD_DIR": str(tmp_path / "up"), "DB_PATH": str(tmp_path / "r.db"),
                               "HUB_SERIAL": "1", "API_KEY": "k", "APP_PASSWORD": ""})
    store = a.extensions["store"]
    store._conn().execute("PRAGMA synchronous = OFF")
    t0 = 1795000000 - 6 * 3600
    def fresh_status(ts):                       # every device reports every 30 s, 4 kW in the grid CT
        from datetime import datetime as dt, timezone as tz
        d = dt.fromtimestamp(ts - ts % 30, tz.utc)
        stamp = {"dat": d.strftime("%d-%m-%Y"), "tim": d.strftime("%H:%M:%S")}
        return {"eddi": [{"sno": 999, **stamp, "ectp1": 0}], "harvi": [{"sno": 111, **stamp, "ectp1": 4000}]}
    clock = {"t": t0}
    rec = recorder.Recorder(store, lambda: fresh_status(clock["t"]))
    for ts in list(range(t0, t0 + 2 * 3600, 15)) + list(range(t0 + 4 * 3600, t0 + 6 * 3600, 15)):
        clock["t"] = ts
        rec.poll_once(now=ts)
    html = a.test_client().get("/report").get_data(as_text=True)
    assert "None found with these settings" in html                      # the 2 h outage is not a gap of concern
    assert "Not recording for 2h 0m 15s" in html and "1 pause," in html
    png = a.test_client().get("/report.png")
    assert png.status_code == 200 and png.data[:4] == b"\x89PNG"


def test_flow_values():
    import flow
    status = {
        "eddi": [{"sno": 1, "isVHubEnabled": True, "grd": 15, "gen": 0, "div": 1200, "sta": 3, "tp1": 55,
                  "ectp1": 1200, "ectt1": "Internal Load"}],
        "zappi": [{"sno": 2, "div": 0, "pst": "A", "zmo": 3, "ectp1": 0, "ectt1": "Internal Load"}],
        "harvi": [{"sno": 3, "ectp1": 3000, "ectt1": "Generation & Battery"},
                  {"sno": 4, "ectp1": -1000, "ectt1": "Grid"}],
    }
    v = flow.compute(status)
    assert v["grid"] == -1000 and v["solar"] == 3000 and v["eddi"] == 1200 and v["zappi"] == 0
    assert v["home"] == 800 and v["self_pct"] == 100                 # exporting: all use is self-powered
    b = flow.build(status)
    by = {n["key"]: n for n in b["nodes"]}
    assert by["solar"]["label"] == "Solar & battery" and by["grid"]["caption"] == ["Exporting"]
    assert by["eddi"]["caption"] == ["Heating"] and by["zappi"]["caption"] == ["Car unplugged", "Eco+ mode"]
    by = {n["key"]: n for n in flow.build(status, show_tank_temp=True)["nodes"]}
    assert by["eddi"]["caption"] == ["Heating", "Tank 55 °C"]
    assert by["grid"]["active"] and by["zappi"]["link"]["cls"] == "idle"
    # importing at night, no Grid CT: falls back to the hub's grd; battery charging shows as negative solar
    status["harvi"] = [{"sno": 3, "ectp1": -500, "ectt1": "Generation & Battery"}]
    status["eddi"][0].update(grd=2000, div=0)
    v = flow.compute(status)
    assert v["grid"] == 2000 and v["home"] == 1500 and v["self_pct"] == 0
    assert {n["key"]: n for n in flow.build(status)["nodes"]}["solar"]["caption"] == ["Battery charging"]
    assert flow.fmt_power(873) == "873 W" and flow.fmt_power(-1234) == "1.2 kW" and flow.fmt_power(None) == "–"


def test_overview_page(tmp_path):
    c = make_app(tmp_path).test_client()
    html = c.get("/").get_data(as_text=True)
    assert '<h1 class="sr-only">Overview</h1>' in html and "Readings from" not in html and 'class="flow"' in html
    assert 'class="stale-warning"' in html and "No new readings for" in html        # the fixture's readings are old and 'class="on">Overview' in html
    assert "4.0 kW" in html and "Hot water" in html and "Importing" in html     # 4000 W on the Grid CT
    assert 'class="device-strip"' not in html                                    # devices live on the Live values tab
    assert c.get("/partials/overview").status_code == 200
    assert 'id="eddi-999"' in c.get("/live").get_data(as_text=True)


def test_energy_buckets_and_totals(tmp_path):
    from datetime import date, datetime as dt
    from zoneinfo import ZoneInfo
    import energy, recorder
    tz = ZoneInfo("Europe/London")
    st = recorder.Store(tmp_path / "e.db")
    st._conn().execute("PRAGMA synchronous = OFF")
    day0 = dt(2026, 3, 28, tzinfo=tz).timestamp()          # Sat 28 Mar; clocks go forward on Sun 29 Mar
    rows = [(int(t), 0, 0, 0, 0, 1000.0) for t in range(int(day0), int(day0) + 3 * 86400, 15)]   # 1 kW flat
    with st._conn() as c:
        c.executemany("INSERT INTO flows (poll, grid, solar, eddi, zappi, home) VALUES (?, ?, ?, ?, ?, ?)", rows)
    now = day0 + 3 * 86400 + 3600
    s = energy.summarise(st, "day", date(2026, 3, 28), tz, now)
    assert len(s["rows"]) == 48 and abs(s["total"] - 24) < 0.01 and s["rows"][0]["label"] == "00:00"
    assert abs(s["rows"][-1]["cum"] - 24) < 0.01 and s["coverage"] > 0.99
    dst = energy.summarise(st, "day", date(2026, 3, 29), tz, now)          # a 23-hour day
    assert len(dst["rows"]) == 46 and abs(dst["total"] - 23) < 0.01
    assert [r["label"] for r in dst["rows"][2:4]] == ["02:00", "02:30"]   # 01:00-01:59 doesn't exist that day
    wk = energy.summarise(st, "week", date(2026, 3, 28), tz, now)
    assert [r["label"] for r in wk["rows"]] == ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    assert abs(wk["total"] - (24 + 23)) < 0.05 and wk["rows"][0]["kwh"] == 0 and wk["coverage"] < 0.5
    # periods that run into the future stop at now; a recording pause isn't stretched
    cur = energy.summarise(st, "day", date(2026, 3, 31), tz, now)
    assert cur["in_progress"] and cur["rows"][-1]["kwh"] is None and abs(cur["total"] - 1) < 0.02
    yr = energy.summarise(st, "year", date(2026, 3, 31), tz, now)
    assert len(yr["rows"]) == 12 and abs(yr["rows"][2]["kwh"] - 72) < 0.1 and yr["rows"][3]["kwh"] is None   # April: not yet
    assert energy.shift("month", date(2026, 1, 31), 1) == date(2026, 2, 28)
    assert energy.period_bounds("week", date(2026, 11, 20), tz)[2] == "Week of 16 – 22 Nov 2026"
    assert s["self_pct"] == 100 and s["total_grid"] == 0           # grid 0 W: all from solar/battery

    # the grid share: 1 kW home + 1 kW hot water, importing 500 W -> a quarter of home use came from the grid;
    # with the battery charging at 1 kW too, 1.5 kW imported over 3 kW of demand -> half
    st2 = recorder.Store(tmp_path / "split.db")
    t1 = int(dt(2026, 6, 1, tzinfo=tz).timestamp())
    with st2._conn() as c:
        c.executemany("INSERT INTO flows (poll, grid, solar, eddi, zappi, home) VALUES (?, ?, ?, ?, ?, ?)",
                      [(t, 500, 1500, 1000, 0, 1000) for t in range(t1, t1 + 3600, 15)] +
                      [(t, 1500, -1000, 1000, 0, 1000) for t in range(t1 + 3600, t1 + 7200, 15)] +
                      [(t, None, 0, 0, 0, 1000) for t in range(t1 + 7200, t1 + 10800, 15)])
    sp = energy.summarise(st2, "day", date(2026, 6, 1), tz, t1 + 86400)
    hours = [(round(r["solar"], 3), round(r["grid"], 3)) for r in sp["rows"][:6]]
    assert hours[:2] == [(0.375, 0.125)] * 2 and hours[2:4] == [(0.25, 0.25)] * 2   # per half hour
    assert hours[4] == (0.0, 0.5) and hours[5][0] == 0 and hours[5][1] > 0.49   # grid unknown: counted as grid
    # (the very last reading has no next poll, so its 15 s aren't counted)
    assert sp["self_pct"] == round(100 * 1.25 / sp["total"])
    ch2 = energy.chart(sp)
    assert [p["cls"] for p in ch2["bars"][0]["parts"]] == ["solar", "grid"] and ch2["bars"][4]["parts"][0]["cls"] == "grid"
    assert energy._nice_max(14.4) == (15, 5) and energy._nice_max(579)[0] == 750

    ch = energy.chart(s)
    assert len(ch["bars"]) == 48 and ch["last"]["x"] == 100.0 and [l["text"] for l in ch["xlabels"]][:2] == ["00:00", "03:00"]


def test_flow_recording_and_backfill(tmp_path):
    import recorder
    st = recorder.Store(tmp_path / "b.db")
    fill_store(st, 1795000000, 1, step=60)                  # recorded before flows existed...
    with st._conn() as c:
        c.execute("DELETE FROM flows")
    rec = recorder.Recorder(st, lambda: recorded_status(1795000000 + 3600))
    rec.poll_once(now=1795000000 + 3600)                      # ...the next poll records a flow and backfills
    n, home = st._conn().execute("SELECT COUNT(*), MIN(home) FROM flows").fetchone()
    assert n == 61 and home == 4000 + -1500 - 50                 # grid + generation - eddi internal load
    assert st.backfill_flows(recorded_status(1795000000)) == 0   # nothing left to fill


def test_energy_page(tmp_path):
    a = make_recorded_app(tmp_path, hours=6, step=60)
    a.config["NOW"] = 1795000000 + 3 * 3600
    c = a.test_client()
    html = c.get("/energy").get_data(as_text=True)
    assert "Home energy use" in html and "Energy usage" in html and ">Running total <" not in html and "Home energy source" in html
    assert 'class="use-area use-home"' in html and 'class="use-area use-charge"' in html   # battery charging layer
    # this data imports 4 kW against 4 kW of demand (home, hot water, battery charging): all from the grid
    assert "From solar &amp; battery" in html and 'class="bar grid' in html and 'class="bar solar' not in html
    assert "Imported from the grid" in html and 'class="eplot imports"' in html and 'class="ibar home"' in html
    assert "Hot water &amp; car" not in html and "Hot water & car" not in html          # split into the two devices
    assert 'class="on" aria-current="true">Day' in html and 'class="eplot cum"' in html
    assert 'href="/energy" class="on">Energy</a>' in html and 'class="on">Overview' not in html   # its own tab
    for p in ("week", "month", "year"):
        assert c.get(f"/energy?period={p}").status_code == 200
    assert c.get("/energy?period=bogus&date=nope").status_code == 200
    assert "hasn't started yet" in c.get("/energy?period=year&date=2099-01-01").get_data(as_text=True)
    assert "No readings were recorded" in c.get("/energy?period=day&date=2020-01-01").get_data(as_text=True)
    assert 'href="/energy"' in c.get("/").get_data(as_text=True)          # the Overview's Home node links here


def test_estimate_combines_measured_and_sampled(tmp_path):
    import estimate, recorder
    st = recorder.Store(tmp_path / "est.db")
    t0 = 1795000000 // 1800 * 1800
    # samples: solar alternates 800/1200 W (mean 1 kW); the sampled home is 1.9 kW (it missed some spikes)
    rows = [(t, 1400, 800 if (t // 15) % 2 else 1200, 500, 0, 1900) for t in range(t0, t0 + 3600, 15)
            if not (t0 + 600 <= t < t0 + 900)]                       # a 5-minute polling gap
    with st._conn() as c:
        c.executemany("INSERT INTO flows (poll, grid, solar, eddi, zappi, home) VALUES (?, ?, ?, ?, ?, ?)", rows)
    # the hub measured 1.5 kW import and 0.5 kW to the Eddi every minute of the first 50 minutes
    st.save_minutes("2026-11-18", [(m, 1500 * 60, 0, 500 * 60, None, None) for m in range(t0, t0 + 3000, 60)], complete=False)
    hh = estimate.compute(st, t0, t0 + 3600)
    home, grid, var, covered, measured, sampled, imp, exp_, g_batt, g_dev, eddi, zappi, charge = hh[t0]
    assert abs(imp - 0.75) < 1e-9 and exp_ == 0 and g_batt == 0
    assert abs(eddi - 0.25) < 1e-9 and zappi == 0 and charge == 0     # old-style rows: diversion counts as Eddi
    assert abs(g_dev - 0.15) < 0.01 and abs(grid + g_batt + g_dev - imp) < 0.01   # import fully accounted for
    assert abs(home - 1.0) < 0.01                       # 1.5 kW + 1 kW solar - 0.5 kW Eddi = 2 kW for 30 min
    assert abs(grid - 0.6) < 0.01                       # 1.5 kW of the 2.5 kW demand came from the grid
    assert covered == measured == 1800                  # the polling gap is filled by interpolation
    # sampled only: 1.9 kW for the ~25 minutes polled (the reading before the gap counts for up to 60 s)
    assert 0 < estimate.ci95(var) < 0.05 and 1.9 * 25 / 60 < sampled < 1.9 * 26.5 / 60
    home2, _, _, covered2, measured2 = hh[t0 + 1800][:5]
    assert covered2 == 1800 and measured2 == 1200       # last 10 minutes: no measured data yet -> samples
    assert abs(home2 - (2.0 * 20 + 1.9 * 10) / 60) < 0.01
    # no variation in the solar readings -> no sampling error
    with st._conn() as c:
        c.execute("UPDATE flows SET solar = 1000")
    assert estimate.compute(st, t0, t0 + 1800)[t0][2] == 0
    # final half hours are cached once their day's history is complete
    st.save_minutes(_day(t0), [(m, 1500 * 60, 0, 500 * 60, 500 * 60, 0) for m in range(t0, t0 + 3600, 60)], complete=True)
    with st._conn() as c:
        c.execute("INSERT OR REPLACE INTO history_days VALUES (?, 0, 1)", (_day(t0),))
    got = estimate.half_hours(st, t0, t0 + 3600, now=t0 + 86400 * 2)
    assert set(st.cached_hh(t0, t0 + 3600)) == {t0, t0 + 1800} and abs(got[t0 + 1800][0] - 1.0) < 0.01


def _day(ts):
    from datetime import datetime as dt, timezone as tz
    return dt.fromtimestamp(ts, tz.utc).strftime("%Y-%m-%d")


def test_history_sync(tmp_path):
    import recorder
    st = recorder.Store(tmp_path / "h.db")
    now = 1795000000
    with st._conn() as c:
        c.execute("INSERT INTO flows (poll, grid, solar, eddi, zappi, home) VALUES (?, 0, 0, 0, 0, 0)", (now - 2 * 86400,))   # recording began 2 days ago
    calls = []

    def history(kind, sno, day):
        calls.append((kind, day))
        from datetime import datetime as dt, timezone as tz
        d0 = int(dt.strptime(day, "%Y-%m-%d").replace(tzinfo=tz.utc).timestamp())
        if kind == "eddi":
            return [(m, {"imp": 600, "exp": 60, "h1d": 120}) for m in range(d0, d0 + 86400 + 60, 60)]
        return [(m, {"imp": 999, "h1b": 240}) for m in range(d0, d0 + 86400, 60)]

    status = {"eddi": [{"sno": 1, "isVHubEnabled": True}], "zappi": [{"sno": 2}], "harvi": [{"sno": 3}]}
    rec = recorder.Recorder(st, lambda: status, get_history=history)
    days = rec.sync_history(status, now)
    # newest first, a few days per sync, reaching back before recording began (the car page uses those days)
    assert days == [_day(now - i * 86400) for i in range(rec.HISTORY_DAYS_PER_SYNC)]
    assert {k for k, _ in calls} == {"eddi", "zappi"}
    hist = st.history_days()
    assert not hist[_day(now)][1] and hist[_day(now - 86400)][1]                     # today isn't complete
    m = st.minutes(now - 86400, now - 86400 + 60)
    assert list(m.values()) == [(600, 60, 360, 120, 240)]   # hub's import/export; Eddi + Zappi, then each
    assert st._conn().execute("SELECT COUNT(*) FROM minutes").fetchone()[0] == 10 * 1440   # the 1441st minute is dropped
    calls.clear()
    # then today again, and the backfill carries on further back
    assert rec.sync_history(status, now + 600) == [_day(now)] + [_day(now - i * 86400) for i in range(10, 19)]
    for k in range(40):
        rec.sync_history(status, now + 600 * (k + 2))
    calls.clear()
    assert rec.sync_history(status, now + 600 * 50) == [_day(now)] and len(calls) == 2   # all done: only today
    oldest = st._conn().execute("SELECT MIN(ts) FROM minutes").fetchone()[0]
    assert _day(oldest) == _day(now - 365 * 86400)                                  # default: a year back
    # HISTORY_FROM as a date (e.g. when the car charger was installed) stops the backfill there
    from datetime import date
    rec2 = recorder.Recorder(recorder.Store(tmp_path / "h2.db"), lambda: status, get_history=history,
                             history_from=date.fromisoformat(_day(now - 15 * 86400)))
    rec2.store._conn().execute("INSERT INTO flows (poll, grid, solar, eddi, zappi, home) VALUES (?, 0, 0, 0, 0, 0)", (now,))
    rec2.store._conn().commit()
    got = rec2.sync_history(status, now) + rec2.sync_history(status, now + 600)
    assert got[-1] == _day(now - 15 * 86400) and rec2.sync_history(status, now + 1200) == [_day(now)]
    import app as app_module
    assert app_module.parse_history_from("2026-03-24") == date(2026, 3, 24)
    assert app_module.parse_history_from("730") == 730 and app_module.parse_history_from("") == 365
    assert app_module.parse_history_from("soon") == 365
    # the Energy tab still starts on the first recorded day: its home figures need our solar samples
    import estimate
    assert estimate.half_hours(st, now - 5 * 86400, now - 4 * 86400, now) == {}


def test_estimate_overnight_battery_charging(tmp_path):
    """Off-peak: 3.9 kW imported while the battery charges at 3.4 kW -> the home used 0.5 kW."""
    import estimate, recorder
    st = recorder.Store(tmp_path / "night.db")
    t0 = 1795000000 // 1800 * 1800
    with st._conn() as c:
        c.executemany("INSERT INTO flows (poll, grid, solar, eddi, zappi, home) VALUES (?, ?, ?, ?, ?, ?)",
                      [(t, 3900, -3400, 0, 0, 500) for t in range(t0, t0 + 1800, 15)])
    st.save_minutes("2026-11-18", [(m, 3900 * 60, 0, 0, 0, 0) for m in range(t0, t0 + 1800, 60)], complete=False)
    st.save_minutes("2026-11-17", [(m, 1000 * 60, 0, 0, 0, 0) for m in range(t0 - 1800, t0, 60)], complete=False)
    hh = estimate.compute(st, t0 - 1800, t0 + 1800)
    home, grid, _, _, _, _, imp, _, g_batt, g_dev, _, _, charge = hh[t0]
    assert abs(charge - 1.7) < 1e-6
    assert abs(imp - 1.95) < 1e-9 and abs(home - 0.25) < 1e-6 and abs(grid - 0.25) < 1e-6
    assert abs(g_batt - 1.7) < 1e-6 and g_dev == 0
    # before recording started there's measured import but no solar & battery reading: counted, not attributed
    before = hh[t0 - 1800]
    assert abs(before[6] - 0.5) < 1e-9 and before[0] == before[1] == before[8] == 0 and before[3] == 0


def test_minutes_table_upgrade(tmp_path):
    """A database from before Eddi and Zappi were kept apart gains the columns and refetches its history."""
    import sqlite3, recorder
    db = tmp_path / "old.db"
    c = sqlite3.connect(db)
    c.executescript("""CREATE TABLE minutes (ts INTEGER PRIMARY KEY, imp REAL, exp REAL, div REAL);
                       CREATE TABLE history_days (day TEXT PRIMARY KEY, fetched INTEGER, complete INTEGER);
                       INSERT INTO minutes VALUES (60, 1, 2, 3); INSERT INTO history_days VALUES ('2026-11-19', 1, 1);""")
    c.commit()
    c.close()
    st = recorder.Store(db)
    assert st.minutes(0, 120) == {60: (1, 2, 3, None, None)} and st.history_days() == {}


def test_quiet_solar_harvi_counts_as_zero(tmp_path):
    """Replays 20 Nov 02:00-05:00: charging stopped, but the Generation & Battery Harvi went quiet and the API
    kept returning its last reading (-3013 W) for hours while the hub measured ~750 W of import."""
    from datetime import datetime as dt, timezone as tz
    import estimate, flow, recorder
    now = dt(2026, 11, 20, 3, 0, tzinfo=tz.utc)
    stamp = lambda d: {"dat": d.strftime("%d-%m-%Y"), "tim": d.strftime("%H:%M:%S")}
    status = {"eddi": [{"sno": 1, "isVHubEnabled": True, "grd": 750, "div": 0, **stamp(now)}],
              "harvi": [{"sno": 218, "ectp1": 750, "ectt1": "Grid", **stamp(now)},
                        {"sno": 227, "ectp1": -3013, "ectt1": "Generation & Battery",
                         **stamp(dt(2026, 11, 20, 2, 0, tzinfo=tz.utc))}]}
    v = flow.compute(status, now=now)
    assert v["solar_stale"] and v["solar"] == 0 and v["home"] == 750 and v["solar_age"] == 3600
    assert {n["key"]: n for n in flow.build(status)["nodes"]}["solar"]["caption"] == ["Idle (Harvi quiet)"]
    status["harvi"][1].update(stamp(now))                               # a fresh report is trusted
    assert flow.compute(status, now=now)["solar"] == -3013

    # history recorded before the fix: corrected once from the stored report ages
    st = recorder.Store(tmp_path / "q.db")
    t0 = int(now.timestamp())
    with st._conn() as c:
        c.executemany("INSERT INTO flows (poll, grid, solar, eddi, zappi, home) VALUES (?, 750, -3013, 0, 0, 0)",
                      [(t0 + i * 15,) for i in range(4)])
        c.executemany("INSERT INTO readings VALUES (?, 'harvi', '227', ?, ?, -3013, 0, 0)",
                      [(t0 + i * 15, t0 - 3600, 3600 + i * 15) for i in range(4)])
    status["harvi"][1].update(sno=227)
    assert st.fix_stale_solar(status) == 4 and st.fix_stale_solar(status) == 0
    assert st._conn().execute("SELECT DISTINCT solar, home FROM flows").fetchall() == [(0.0, 750.0)]

    # a reading only a minute or two old that contradicts the measured import is also taken as 0
    st2 = recorder.Store(tmp_path / "q2.db")
    hh = t0 // 1800 * 1800
    with st2._conn() as c:
        c.executemany("INSERT INTO flows VALUES (?, 750, -3013, 0, 0, 0, ?)",
                      [(t, 90 + (t - hh) % 60) for t in range(hh, hh + 1800, 15)])
    st2.save_minutes("2026-11-20", [(m, 750 * 60, 0, 0, 0, 0) for m in range(hh, hh + 1800, 60)], complete=False)
    home, _, _, _, _, _, imp, _, g_batt, _, _, _, charge = estimate.compute(st2, hh, hh + 1800)[hh]
    assert abs(home - 0.375) < 1e-6 and charge == 0 and g_batt == 0 and abs(imp - 0.375) < 1e-9


def _signal_store(tmp_path, loss_before, loss_after, change):
    """Two Harvis transmitting every 20 s while their CT carries 3 kW; each transmission is lost with the given
    probability; the second Harvi has no current (so is quiet) for the middle 2 hours of each 6."""
    import random, recorder
    random.seed(7)
    st = recorder.Store(tmp_path / f"sig{loss_before}{loss_after}.db")
    st._conn().execute("PRAGMA synchronous = OFF")
    t0 = 1795000000 // 86400 * 86400
    rows, last, nxt = [], {"g": (t0, 3000), "b": (t0, 3000)}, {"g": t0, "b": t0}
    for t in range(t0, t0 + 2 * 86400, 15):
        for sno in ("g", "b"):
            w = 0 if sno == "b" and (t - t0) % 21600 >= 7200 and (t - t0) % 21600 < 14400 else 3000
            while nxt[sno] <= t:
                if w and random.random() > (loss_before if t < change else loss_after):
                    last[sno] = (nxt[sno], w)
                nxt[sno] += 20
            rows.append((t, "harvi", sno, last[sno][0], t - last[sno][0], last[sno][1], 0, 0))
    with st._conn() as c:
        c.executemany("INSERT INTO readings VALUES (?, ?, ?, ?, ?, ?, 0, 0)", [r[:6] for r in rows])
    return st, t0


def test_harvi_signal_metrics(tmp_path):
    import harvi_signal
    t0 = 1795000000 // 86400 * 86400
    change = t0 + 86400
    st, _ = _signal_store(tmp_path, 0.3, 0.1, change)
    hourly = harvi_signal.compute(st, t0, t0 + 2 * 86400, grid_sno="g")
    before = [h for h in hourly if h < change - 1800]
    after = [h for h in hourly if h >= change + 1800]
    sg_b = harvi_signal.summary(harvi_signal._sum(hourly, "g", before))
    sg_a = harvi_signal.summary(harvi_signal._sum(hourly, "g", after))
    # ~3 transmissions a minute, 70% then 90% get through (polling every 15 s sees nearly all of them)
    assert 1.8 < sg_b["rate"] < 2.3 and 2.3 < sg_a["rate"] < 2.8 and sg_a["silences"] < sg_b["silences"]
    # the second Harvi's quiet spells with no current don't count against it: its powered time is ~2/3
    sb = harvi_signal.summary(harvi_signal._sum(hourly, "b", before))
    sg = harvi_signal.summary(harvi_signal._sum(hourly, "g", before))
    assert 0.55 < sb["powered_h"] / sg["powered_h"] < 0.75 and abs(sb["rate"] - sg["rate"]) < 0.3
    cmp = {r["sno"]: r for r in harvi_signal.compare(hourly, ["g", "b"], before, after)}
    assert cmp["g"]["tone"] == "good" and 15 < cmp["g"]["rate_pct"][0] < 45
    # no change -> no verdict either way
    st2, _ = _signal_store(tmp_path, 0.2, 0.2, change)
    h2 = harvi_signal.compute(st2, t0, t0 + 2 * 86400, grid_sno="g")
    assert {r["tone"] for r in harvi_signal.compare(h2, ["g"], [h for h in h2 if h < change], [h for h in h2 if h >= change])} == {"none"}


def test_signal_matched_hours_huawei_states_and_heatmap(tmp_path):
    import random, time, harvi_signal
    from datetime import timezone as tzu
    # A strong daily pattern (2.0 reports/min overnight, 3.5 in the day) and an after-period whose hours lean
    # towards the night: the plain means mislead, the like-for-like comparison sees the real +0.2.
    random.seed(3)
    t0 = 1795000000 // 86400 * 86400

    def counts(rate):
        c = harvi_signal._empty()
        c.update(powered=60, heard=60, reports=round(rate * 60))
        return c
    hourly = {}
    for day in range(6):
        for hod in range(24):
            after = day >= 3
            if after and 8 <= hod < 20 and hod % 3:      # most daytime hours missing after the change
                continue
            base = 3.5 if 8 <= hod < 20 else 2.0
            hourly[t0 + day * 86400 + hod * 3600] = {"g": counts(base + (0.2 if after else 0) + random.gauss(0, 0.1))}
    before = [h for h in hourly if h < t0 + 3 * 86400]
    after = [h for h in hourly if h >= t0 + 3 * 86400]
    plain = harvi_signal.compare(hourly, ["g"], before, after)[0]
    like = harvi_signal.compare(hourly, ["g"], before, after, tz=tzu.utc)[0]
    assert plain["method"] == "plain" and plain["rate_diff"][0] < 0 and plain["tone"] != "good"   # misled by the mix
    assert like["method"] == "matched" and like["tone"] == "good"
    assert abs(like["rate_diff"][0] - 0.2) < 0.06 and like["rate_diff"][1] < 0.1
    assert like["matched_after"] == len(after) and like["matched_before"] == 3 * 16   # 16 hours of the day both sides
    # too few hours of the day on both sides -> plain comparison
    few = harvi_signal.compare(hourly, ["g"], before[:2], after[:2], tz=tzu.utc)[0]
    assert few["method"] == "plain"

    # the heatmap: 24 cells per day, None where unpowered, and an hourly average row
    days = [{"date": None, "a": t0 + d * 86400, "b": t0 + (d + 1) * 86400} for d in range(6)]
    rows, avg = harvi_signal.heatmap(hourly, "g", days, tzu.utc)
    assert len(rows) == 6 and all(len(r["cells"]) == 24 for r in rows)
    assert rows[4]["cells"][10] is None and rows[4]["cells"][9] is not None and rows[0]["cells"][10] is not None
    assert 2.0 < avg[2] < 2.4 and 3.3 < avg[12] < 3.9

    # battery and solar states from FusionSolar split the interference check; rows appear only with data
    change = t0 + 86400
    st, _ = _signal_store(tmp_path, 0.2, 0.2, change)
    hs = list(range(t0, t0 + 2 * 86400, 3600))
    h1 = harvi_signal.hours(st, t0, t0 + 2 * 86400, "g", t0 + 3 * 86400)
    labels = [r["label"] for r in harvi_signal.interference(h1, ["g"], hs)[0]["rows"]]
    assert labels == ["Immersion heater on", "Car charging"]
    st.save_minutes("2026-11-17", [], complete=True)            # makes the computed hours final, so cached
    st.save_minutes(time.strftime("%Y-%m-%d", time.gmtime(t0 + 86400)), [], complete=True)
    h1 = harvi_signal.hours(st, t0, t0 + 2 * 86400, "g", t0 + 3 * 86400)
    assert st._conn().execute("SELECT COUNT(*) FROM signal_hours").fetchone()[0] >= 24
    data = st._conn().execute("SELECT data FROM signal_hours LIMIT 1").fetchone()[0]
    assert f'"v": {harvi_signal.VERSION}' in data
    # FusionSolar history arriving later recounts those hours: charging for 12 h, idle after; sun 08-16
    rows = [(t, 50, 2000 if t < t0 + 43200 else 0, 1500 if 8 <= (t - t0) // 3600 % 24 < 16 else 0)
            for t in range(t0, t0 + 2 * 86400, 300)]
    st.save_huawei_day("x", rows, complete=True)
    assert st._conn().execute("SELECT COUNT(*) FROM signal_hours").fetchone()[0] == 0
    h2 = harvi_signal.hours(st, t0, t0 + 2 * 86400, "g", t0 + 3 * 86400)
    got = {r["label"]: r for r in harvi_signal.interference(h2, ["g"], hs)[0]["rows"]}
    assert list(got) == ["Immersion heater on", "Car charging", "Battery charging", "Battery discharging",
                         "Solar generating"]
    assert got["Battery charging"]["on_p"] > 600 and got["Battery charging"]["base"] == "Battery idle"
    assert got["Battery discharging"]["on"] is None
    assert got["Battery charging"]["verdict"] == "No clear difference"    # same loss throughout
    assert got["Solar generating"]["on_p"] > 600 and got["Solar generating"]["off_p"] > 1200
    # an old-format cached row (no version) is recomputed rather than trusted
    with st._conn() as c:
        c.execute("UPDATE signal_hours SET data = '{\"powered\": 1}'")
    h3 = harvi_signal.hours(st, t0, t0 + 2 * 86400, "g", t0 + 3 * 86400)
    assert h3[t0]["g"]["powered"] == h2[t0]["g"]["powered"] > 1


def test_ab_test_analysis(tmp_path):
    import random, harvi_signal as hs
    random.seed(11)
    t0 = 1795000000 // 3600 * 3600
    sw = [(t0 + i * 900, "ab"[i % 2]) for i in range(16)]           # 4 hours, a swap every 15 minutes
    end = t0 + 16 * 900

    def minutes(effect, drift=0.0):
        out = {}
        for m in range(t0, end, 60):
            arm = sw[(m - t0) // 900][1]
            base = 2.5 + drift * (m - t0) / 3600 + random.gauss(0, 0.25)
            out[m] = max(0, base * (1 + effect if arm == "b" else 1))
        return out
    # blocks skip the settling minutes after each swap
    blocks = hs.ab_blocks(minutes(0), sw, end)
    assert len(blocks) == 16 and all(b["powered"] == 15 - hs.AB_SETTLE_S // 60 for b in blocks)
    assert blocks[1]["arm"] == "b" and blocks[1]["from"] == t0 + 900 + hs.AB_SETTLE_S
    # a 30% improvement shows, even with reception drifting down steadily through the evening
    r = hs.ab_compare(hs.ab_blocks(minutes(0.3, drift=-0.3), sw, end))
    assert r["tone"] == "good" and 20 < r["pct"] < 40 and r["swaps"] == 15 and r["a_blocks"] == r["b_blocks"] == 8
    r = hs.ab_compare(hs.ab_blocks(minutes(-0.3), sw, end))
    assert r["tone"] == "bad"
    # no difference: no verdict, and an estimate of the swaps needed
    r = hs.ab_compare(hs.ab_blocks(minutes(0, drift=0.4), sw, end))
    assert r["tone"] == "none" and r["needed"] and abs(r["pct"]) < r["half_pct"]
    # stretches without enough powered minutes don't count; one swap isn't enough for a range
    few = hs.ab_blocks({m: 3 for m in range(t0, t0 + 1800, 60)}, sw[:2], t0 + 1800)
    r = hs.ab_compare(few)
    assert r["swaps"] == 1 and r["half"] is None and r["verdict"] == "Not enough data yet"
    short = hs.ab_blocks({m: 3 for m in range(t0, t0 + 1800, 60)}, [(t0, "a"), (t0 + 600, "b")], t0 + 1800)
    assert hs.ab_compare(short)["swaps"] == 0                       # A had only 7 powered minutes


def test_ab_test_pages(tmp_path):
    a = make_recorded_app(tmp_path, hours=6, step=15)
    st = a.extensions["store"]
    now = st.span()[1]
    a.config["NOW"] = now
    c = a.test_client()
    html = c.get("/signal/test").get_data(as_text=True)
    assert "Start a test" in html and "How it works" in html
    assert "quick A/B test" in c.get("/report").get_data(as_text=True)
    c.post("/signal/test/start", data={"a": "By the tank", "b": "On the cable"})
    t = st.ab_active()
    assert t["name"] == "By the tank vs On the cable" and t["switches"] == [(int(now), "a")]
    a.config["NOW"] = now + 900
    c.post(f"/signal/test/{t['id']}/switch", data={"arm": "b", "ago": "2"})
    c.post(f"/signal/test/{t['id']}/switch", data={"arm": "b"})               # already on B: ignored
    assert st.ab_test(t["id"])["switches"] == [(int(now), "a"), (int(now + 900 - 120), "b")]
    html = c.get("/signal/test").get_data(as_text=True)
    assert "I've swapped to A: By the tank" in html and "Results so far" in html and "now on" in html
    c.post(f"/signal/test/{t['id']}/undo")
    c.post(f"/signal/test/{t['id']}/undo")                                      # never removes the start
    assert st.ab_test(t["id"])["switches"] == [(int(now), "a")]
    c.post(f"/signal/test/{t['id']}/finish")
    assert st.ab_active() is None
    html = c.get(f"/signal/test?id={t['id']}").get_data(as_text=True)
    assert "Earlier tests" in html and "Start a test" in html and ">Results <" in html
    c.post(f"/signal/test/{t['id']}/delete")
    assert st.ab_tests() == []


def test_battery_runs_and_energy_panel(tmp_path):
    import energy
    t0 = 1795000000 // 86400 * 86400
    # charges to 100% by 05:00, sits full until 14:00, a solar top-up at 16:00, reaches 20% at 22:00 and stays
    pts, soc = [], 40.0
    for t in range(t0, t0 + 2 * 86400, 300):
        h = (t - t0) % 86400 / 3600
        if 2 <= h < 5:
            w = 3000.0
        elif 5 <= h < 14:
            w = 0.0
        elif 16 <= h < 16.5:
            w = 500.0
        else:
            w = -1000.0
        if (w > 0 and soc >= 100) or (w < 0 and soc <= 20):
            w = 0.0
        soc = max(20.0, min(100.0, soc + w * 300 / 3.6e6 / 10 * 100))
        pts.append((t, round(soc, 1), w))
    runs, cur = energy.battery_runs(pts, 20)
    assert len(runs) == 3                        # day 1 from 40% (the start), then each evening
    r = runs[1]
    assert r["start_soc"] == 100 and (r["start"] - t0) % 86400 == 14 * 3600 - 300   # the last moment at 100%
    assert r["end_soc"] <= 21 and r["charged_kwh"] > 0.2 and 7.5 < r["used_kwh"] < 8.5
    assert cur is None
    # a run in progress at the end
    _, cur = energy.battery_runs(pts[:int((86400 + 18 * 3600) / 300)], 20)
    assert cur and cur["start_soc"] == 100 and cur["end_soc"] < 100
    # a gap of over an hour within a run is flagged
    gappy = [p for p in pts if not (t0 + 86400 + 15 * 3600 <= p[0] < t0 + 86400 + 17 * 3600)]
    assert energy.battery_runs(gappy, 20)[0][2]["gap"]

    a = make_recorded_app(tmp_path, hours=6, step=60)
    st = a.extensions["store"]
    st.save_huawei_day("x", [(t, soc, w, 0) for t, soc, w in pts], complete=True)
    a.config["NOW"] = t0 + 2 * 86400 - 60
    a.config["TIMEZONE"] = "UTC"
    c = a.test_client()
    day = time.strftime("%Y-%m-%d", time.gmtime(t0 + 86400))
    html = c.get(f"/energy?period=day&date={day}").get_data(as_text=True)
    assert "Battery charge" in html and 'class="soc-line"' in html and "Reserve 20%" in html
    assert "100% at 13:55 → 20% at" in html and "lasted <b>" in html
    html = c.get(f"/energy?period=week&date={day}").get_data(as_text=True)
    assert "Ran down to its 20% reserve" in html and "Each time it ran down" in html
    html = c.get(f"/energy?period=year&date={day}").get_data(as_text=True)
    assert 'class="soc-band"' in html and "daily lowest to highest" in html
    # no FusionSolar readings: no battery panel
    html = c.get("/energy?period=day&date=2020-01-01").get_data(as_text=True)
    assert "Battery charge" not in html


def test_signal_page_and_change_log(tmp_path):
    a = make_recorded_app(tmp_path, hours=6, step=60)
    a.config["NOW"] = 1795000000 + 3 * 3600
    c = a.test_client()
    html = c.get("/report").get_data(as_text=True)
    assert 'id="signal"' in html and "reports per powered minute" in html and "No changes logged yet" in html
    r = c.post("/signal/changes", data={"when": "2026-11-19T10:15", "note": "Larger antenna"})
    assert r.status_code == 302 and r.headers["Location"].endswith("#signal")
    html = c.get("/report").get_data(as_text=True)
    assert "Larger antenna" in html and "Reports/min before" in html
    assert "Hour by hour" in html and html.count('class="heat-c') >= 48 and ' chg"' in html
    assert len(re.findall(r'class="heat-c[^"]* now"', html)) == 2   # the current hour, once per Harvi
    cid = a.extensions["store"].changes()[0]["id"]
    assert c.post("/signal/changes", data={"when": "nonsense", "note": "x"}).status_code == 302
    assert len(a.extensions["store"].changes()) == 1                   # a bad time is ignored
    c.post(f"/signal/changes/{cid}/delete")
    assert a.extensions["store"].changes() == []


def test_tank_temp_only_shown_once_it_changes(tmp_path):
    """No probe fitted: the Eddi reports a fixed 62, even through a boost, so it isn't shown until it varies."""
    a = make_app(tmp_path)
    c = a.test_client()
    st = a.extensions["store"]
    fake = a.extensions["client"]
    base = fake.status()
    fake.status = lambda: {**base, "eddi": [{**base["eddi"][0], "tp1": 62, "tp2": 127}]}
    assert "Tank 62" not in c.get("/").get_data(as_text=True)
    assert "Tank 62" not in c.get("/").get_data(as_text=True)          # the same value again: still hidden
    st.note_tank_temps({"eddi": [{"sno": 999, "tp1": 127}]})            # 127 = no probe, never counted
    assert not st.tank_temp_varies(999)
    fake.status = lambda: {**base, "eddi": [{**base["eddi"][0], "tp1": 58, "tp2": 127}]}
    assert "Tank 58 °C" in c.get("/").get_data(as_text=True)            # it changed: a real probe


class FakeEmber:
    """Stands in for ember.EmberClient: the heating system's zones, or None when it can't be reached."""
    def __init__(self, tank=61.0):
        self.tank, self.calls = tank, 0

    def zones(self):
        self.calls += 1
        if self.tank is None:
            return None
        return [{"name": "Downstairs", "current": 21.2, "target": 23.0, "active": False, "hot_water": False},
                {"name": "Upstairs", "current": 21.4, "target": 23.0, "active": False, "hot_water": False},
                {"name": "Hot Water", "current": self.tank, "target": 60.0, "active": True, "hot_water": True}]


def test_ember_tank_temperature(tmp_path):
    import ember, recorder
    assert ember.hot_water(FakeEmber().zones())["current"] == 61.0 and ember.hot_water(None) is None
    a = app_module.create_app({"TESTING": True, "UPLOAD_DIR": str(tmp_path), "DB_PATH": str(tmp_path / "e.db"),
                               "HUB_SERIAL": "1", "API_KEY": "k", "APP_PASSWORD": "",
                               "EMBER_EMAIL": "x@example.com", "EMBER_PASSWORD": "pw"})
    a.extensions["client"] = FakeClient()
    fake = a.extensions["ember"] = FakeEmber()
    c = a.test_client()
    html = c.get("/").get_data(as_text=True)
    assert "Tank 61 °C" in html                                         # read straight from Ember
    assert "Downstairs 21.2°C" in html and "Upstairs 21.4°C" in html   # rooms on the Home node
    fake.tank = None                                                     # Ember down: the rest still works
    html = c.get("/").get_data(as_text=True)
    assert "Tank" not in html and "Hot water" in html

    # the recorder reads Ember every 5 minutes, alongside the myenergi polls
    st = a.extensions["store"]
    fake.tank = 55.0
    rec = recorder.Recorder(st, FakeClient().status, get_ember=fake.zones)
    t0 = 1795000000
    for i in range(41):                                                  # 10 minutes of 15 s polls
        rec.poll_once(now=t0 + i * 15)
        fake.tank += 0.1
    temps = st.tank_temps(t0, t0 + 3600)
    assert [t[0] - t0 for t in temps] == [0, 300, 600] and temps[0][1] == 55.0 and temps[0][3] == 1
    assert "Tank 55 °C" not in c.get("/").get_data(as_text=True)         # too old: read Ember again
    # the Energy tab draws the tank's temperature and gives each slot's range in the tooltip
    a.config["NOW"] = t0 + 900
    html = c.get("/energy").get_data(as_text=True)
    assert html.index("Grid import per") < html.index("Hot water tank")     # the tank chart comes last
    assert "Hot water tank" in html and 'class="tank-line"' in html
    assert "Home temperatures" in html and 'class="room-line room1"' in html and '"Upstairs": 21.4' in html
    assert html.index("Hot water tank") < html.index("Home temperatures") and '"t": [55.0, 59.0]' in html   # 55, 57, 59 in one half hour


def test_chart_with_a_single_poll_is_quick():
    """Just after starting there may be one poll: the time axis must not end up with a zero-length range (it
    once asked for 420,480 ticks and took ~35 s)."""
    import time
    from charts import render_png
    csv = HEADER + ("2026-11-24T10:54:47+00:00,harvi,111,2026-11-24T10:54:40+00:00,7,1,0,,4000,0,0\n"
                    "2026-11-24T10:54:47+00:00,harvi,222,2026-11-24T10:54:30+00:00,17,1,0,,-3000,0,0\n")
    t = time.time()
    png = render_png(load_log(io.BytesIO(csv.encode())), "111")
    assert png[:4] == b"\x89PNG" and time.time() - t < 5


def test_quick_ranges_merge_into_all_data(tmp_path):
    a = make_recorded_app(tmp_path, hours=30, step=300)          # 30 hours recorded
    html = a.test_client().get("/report").get_data(as_text=True)
    assert "Last 6 h" in html and "Last 24 h" in html and "All data" in html
    assert "Last 7 days" not in html and "Last 31 days" not in html


def test_tariff_rules():
    import tariff
    t, err = tariff.parse("£", ["Day", "Night", "Nightboost"], ["08:00", "23:00", "02:00"],
                          ["23:00", "08:00", "04:00"], ["0.30", "0.10", "0.05"])
    assert not err
    tab = tariff.table(t)
    assert tab[1 * 60] == (0.10, 1) and tab[3 * 60] == (0.05, 2) and tab[12 * 60] == (0.30, 0)   # cheapest wins
    assert tariff.schedule(t) == [("00:00", "02:00", "Night", 0.10), ("02:00", "04:00", "Nightboost", 0.05),
                                  ("04:00", "08:00", "Night", 0.10), ("08:00", "23:00", "Day", 0.30),
                                  ("23:00", "00:00", "Night", 0.10)]
    # gaps are refused and named; blank rows are ignored; bad values are explained
    _, err = tariff.parse("£", ["Day", ""], ["08:00", ""], ["20:00", ""], ["0.3", ""])
    assert err == ["The rates must cover all 24 hours. Not covered: 00:00-08:00, 20:00-00:00."]
    _, err = tariff.parse("", ["X"], ["8am"], ["09:00"], ["cheap"])
    assert len(err) == 3
    _, err = tariff.parse("£", ["All day"], ["00:00"], ["00:00"], ["0.2"])          # start == end: whole day
    assert not err
    assert tariff.money(3.456, "£") == "£3.46" and tariff.money(3.456, "GBP") == "£3.46"
    assert tariff.money(3.456, "kr") == "3.46 kr"


def test_tariff_costs_and_pages(tmp_path):
    from datetime import datetime as dt
    from zoneinfo import ZoneInfo
    import tariff
    tz = ZoneInfo("Europe/London")
    a = make_app(tmp_path)
    st = a.extensions["store"]
    c = a.test_client()
    # the tariff page: defaults, a refused tariff with a gap, then a saved one
    assert "Day" in c.get("/settings/tariff").get_data(as_text=True)
    r = c.post("/settings/tariff", data={"currency": "£", "name": ["Day"], "start": ["08:00"], "end": ["20:00"],
                                         "price": ["0.3"]})
    assert r.status_code == 400 and "Not covered" in r.get_data(as_text=True)
    r = c.post("/settings/tariff", data={"currency": "£", "name": ["Day", "Night", "Nightboost"],
                                         "start": ["08:00", "23:00", "02:00"], "end": ["23:00", "08:00", "04:00"],
                                         "price": ["0.30", "0.10", "0.05"]})
    assert r.status_code == 200 and "Tariff saved" in r.get_data(as_text=True)
    assert tariff.load(st)["rates"][2]["name"] == "Nightboost"

    # 1 kW imported all day on 1 Dec (GMT): 2 h Nightboost, 7 h Night, 15 h Day
    d0 = int(dt(2026, 12, 1, tzinfo=tz).timestamp())
    st.save_minutes("2026-12-01", [(m, 1000 * 60, 0, 0, 0, 0) for m in range(d0, d0 + 86400, 60)], complete=True)
    buckets = [(d0 + h * 3600, d0 + (h + 1) * 3600) for h in range(24)]
    per = tariff.costs(st, tariff.load(st), buckets, d0 + 86400, tz)
    assert abs(per[3]["cost"] - 0.05) < 1e-9 and abs(per[5]["cost"] - 0.10) < 1e-9 and abs(per[12]["cost"] - 0.30) < 1e-9
    assert abs(sum(p["cost"] for p in per) - (2 * 0.05 + 7 * 0.10 + 15 * 0.30)) < 1e-6
    # British Summer Time: the rates follow the clock, so 1 kW at 02:30 BST is Nightboost
    s0 = int(dt(2026, 7, 1, 2, 30, tzinfo=tz).timestamp())
    st.save_minutes("2026-07-01", [(m, 1000 * 60, 0, 0, 0, 0) for m in range(s0, s0 + 600, 60)], complete=True)
    per = tariff.costs(st, tariff.load(st), [(s0, s0 + 600)], s0 + 600, tz)
    assert per[0]["by_rate"] == {"Nightboost": (per[0]["kwh"], per[0]["cost"])} and abs(per[0]["cost"] - 0.05 / 6) < 1e-9

    # the Energy tab shows the cost
    a.config["NOW"] = d0 + 86400 + 3600
    html = c.get("/energy?period=day&date=2026-12-01").get_data(as_text=True)
    assert "Cost of import" in html and "£5.30" in html and "Cost of grid import" in html and "Nightboost" in html
    # stacked by tariff band, coloured in the tariff's own order (Day, Night, Nightboost)
    assert 'class="cbar r0"' in html and 'class="cbar r1"' in html and 'class="cbar r2"' in html
    import re
    assert re.findall(r'<i class="(r\d)"></i>(\w+)', html)[:3] == [("r0", "Day"), ("r1", "Night"), ("r2", "Nightboost")]


def test_device_import_split_between_hot_water_and_car(tmp_path):
    """Grid import to the devices is split per half hour in proportion to each one's use."""
    from zoneinfo import ZoneInfo
    import energy, estimate
    a = make_app(tmp_path)
    st = a.extensions["store"]
    tz = ZoneInfo("Europe/London")
    d0 = 1795000000 // 86400 * 86400
    f = estimate.FIELDS

    def hh(**kw):
        return tuple(kw.get(k, 0.0) for k in f)
    halves = {d0 + 1800 * 2: hh(imp=3.0, grid_dev=3.0, eddi=1.0, zappi=2.0, covered=1800, measured=1800),
              d0 + 1800 * 3: hh(imp=1.0, grid_dev=1.0, eddi=1.0, covered=1800, measured=1800)}
    orig = estimate.half_hours
    estimate.half_hours = lambda *args, **kw: halves
    try:
        from datetime import datetime, timezone
        s = energy.summarise(st, "week", datetime.fromtimestamp(d0, timezone.utc).date(), tz, d0 + 86400)
    finally:
        estimate.half_hours = orig
    assert abs(s["imports"]["eddi"] - 2.0) < 1e-9 and abs(s["imports"]["zappi"] - 2.0) < 1e-9
    assert abs(s["imports"]["unattr"]) < 1e-9


def test_car_charging_sessions_and_costs(tmp_path):
    """Sessions from the Zappi's measured minutes: pauses stay in one session, solar's share is free, each
    minute is priced at its rate, a session past midnight belongs to the day it started; plus the page."""
    from datetime import date, datetime as dt
    from zoneinfo import ZoneInfo
    import car, recorder, tariff
    tz = ZoneInfo("Europe/London")
    a = make_app(tmp_path)
    st = a.extensions["store"]
    tariff.save(st, {"currency": "£", "rates": [
        {"name": "Day", "start": "08:00", "end": "23:00", "price": 0.30},
        {"name": "Night", "start": "23:00", "end": "08:00", "price": 0.10},
        {"name": "Nightboost", "start": "02:00", "end": "04:00", "price": 0.05}]})
    d1 = int(dt(2026, 12, 1, tzinfo=tz).timestamp())          # GMT, so local = UTC
    car_w = {}
    for m in range(d1 + 2 * 3600, d1 + 3 * 3600, 60):        # 02:00-03:00 at 7 kW, paused 02:20-02:40
        if not (d1 + 2 * 3600 + 1200 <= m < d1 + 2 * 3600 + 2400):
            car_w[m] = 7000
    for m in range(d1 + 13 * 3600, d1 + 13 * 3600 + 1800, 60):    # 13:00-13:30 at 2 kW with solar
        car_w[m] = 2000
    for m in range(d1 + 2 * 86400 + 23 * 3600 + 1800, d1 + 3 * 86400 + 1800, 60):   # 3 Dec 23:30 - 00:30
        car_w[m] = 6000
    for day in range(4):
        rows = []
        for m in range(d1 + day * 86400, d1 + (day + 1) * 86400, 60):
            w = car_w.get(m, 0)
            imp = 1000 if 13 * 3600 <= m - d1 - day * 86400 < 13 * 3600 + 1800 and w else w + 200
            rows.append((m, imp * 60, 0, w * 60, 0, w * 60))
        st.save_minutes(f"2026-12-0{day + 1}", rows, complete=True)
    with st._conn() as c:                                      # 1.5 kW of solar during the midday session
        c.executemany("INSERT INTO flows (poll, grid, solar, eddi, zappi, home) VALUES (?, ?, ?, ?, ?, ?)",
                      [(t, 1000, 1500, 0, 2000, 500) for t in range(d1 + 13 * 3600, d1 + 13 * 3600 + 1800, 15)])
    now = d1 + 3 * 86400 + 12 * 3600                           # midday on 4 Dec
    ss = car.sessions(st, d1, now, tariff.load(st), tz)
    assert [x["local_start"].strftime("%d %H:%M") for x in ss] == ["01 02:00", "01 13:00", "03 23:30"]
    night, solar, late = ss
    assert abs(night["kwh"] - 7 * 40 / 60) < 1e-6 and abs(night["cost"] - 7 * 40 / 60 * 0.05) < 1e-6
    assert night["by_rate"].keys() == {"Nightboost"}
    assert abs(solar["kwh"] - 1.0) < 1e-6 and abs(solar["grid"] - 0.4) < 1e-6      # 1 kW / (1 + 1.5) kW
    assert abs(solar["cost"] - 0.4 * 0.30) < 1e-6 and abs(solar["solar"] - 0.6) < 1e-6
    assert abs(late["kwh"] - 6.0) < 1e-6 and abs(late["cost"] - 0.60) < 1e-6        # all Night, both days
    s = car.summarise(st, "month", date(2026, 12, 4), tz, now, tariff.load(st))
    days = {x["date"].day: x for x in s["days"]}
    assert len(days[1]["sessions"]) == 2 and not days[2]["sessions"] and len(days[3]["sessions"]) == 1
    total = 7 * 40 / 60 * 0.05 + 0.12 + 0.60
    assert abs(s["total_cost"] - total) < 1e-6 and s["sessions"] == 3 and s["charge_days"] == 2
    assert abs(days[4]["avg"] - total / 4) < 1e-6 and days[4]["avg_n"] == 4        # 4 days recorded so far
    assert abs(days[1]["avg"] - (7 * 40 / 60 * 0.05 + 0.12)) < 1e-6
    ch = car.chart(s, tariff.load(st))
    assert [r["name"] for r in ch["rates"]] == ["Day", "Night", "Nightboost"] and ch["line"]

    # a backfilled day (the hub's history, no solar & battery samples): the car is costed for at most the import
    st2 = recorder.Store(tmp_path / "backfill.db")
    b0 = int(dt(2026, 6, 10, 12, tzinfo=tz).timestamp())      # BST: 12:00 local is in "Day"
    st2.save_minutes("2026-06-10", [(m, 2000 * 60, 0, 7000 * 60, 0, 7000 * 60) for m in range(b0, b0 + 3600, 60)]
                     + [(m, 0, 3000 * 60, 4000 * 60, 0, 4000 * 60) for m in range(b0 + 3600, b0 + 7200, 60)],
                     complete=True)
    (bs,) = car.sessions(st2, b0 - 3600, b0 + 86400, tariff.load(st), tz)
    assert abs(bs["kwh"] - 11.0) < 1e-6 and abs(bs["grid"] - 2.0) < 1e-6           # 2 kW import, then pure solar
    assert abs(bs["cost"] - 2.0 * 0.30) < 1e-6

    a.config["NOW"] = now
    html = a.test_client().get("/car").get_data(as_text=True)
    assert "Car charging" in html and "December 2026" in html and "Day total" in html
    assert "13:00–13:30" in html and "23:30–00:30" in html and "next day" in html
    assert 'class="cbar r2"' in html and 'class="avg-line"' in html and money_in(html, total)
    assert 'href="/car" class="on">Car</a>' in html
    assert a.test_client().get("/car?period=year&date=bogus").status_code == 200
    st.set_setting("tariff", "")
    assert "Set your tariff" in a.test_client().get("/car").get_data(as_text=True)


def money_in(html, v):
    return f"£{v:.2f}" in html


class FakeFusionSolar:
    """Stands in for fusionsolar.FusionSolarClient: 5-minute days of a battery discharging 1% per slot."""
    def __init__(self):
        self.up, self.asked = True, []

    def now(self):
        if not self.up:
            return None
        return {"soc": 42.0, "battery": -864.0, "solar": 0.0, "load": 841.0, "charged_kwh": 9.89,
                "discharged_kwh": 8.89, "mode": "TOU"}

    def day(self, d, tz):
        self.asked.append(d)
        if not self.up:
            return None
        start = int(datetime(d.year, d.month, d.day, tzinfo=tz).timestamp())
        return [(start + i * 300, 90.0 - i, -500.0, 100.0) for i in range(3)]


def test_fusionsolar_parsing_and_recording(tmp_path):
    import fusionsolar, recorder
    from datetime import date
    from zoneinfo import ZoneInfo
    flow_json = {"data": {"flow": {"nodes": [
        {"name": "neteco.pvms.devTypeLangKey.string", "value": "1.25"},
        {"name": "neteco.pvms.devTypeLangKey.inverter", "value": None, "devIds": ["NE=2"]},
        {"name": "neteco.pvms.devTypeLangKey.energy_store", "value": "0.719", "devIds": ["NE=1"],
         "deviceTips": {"SOC": "42.0", "CHARGE_CAPACITY": "9.89", "DISCHARGE_CAPACITY": "8.82",
                        "CHARGE_MODE_VALUE": "TOU", "BATTERY_POWER": "-0.719"}},
        {"name": "neteco.pvms.KPI.kpiView.electricalLoad", "value": "0.737"}]}}}
    assert fusionsolar.parse_flow(flow_json) == {"soc": 42.0, "battery": -719.0, "solar": 1250.0, "load": 737.0,
                                                 "charged_kwh": 9.89, "discharged_kwh": 8.82, "mode": "TOU"}
    pt = lambda v, t: {"counterValue": v, "startTime": t, "period": 300}
    rows = fusionsolar.parse_history(
        {"30007": {"pmDataList": [pt(80.0, 0), pt(79.0, 300), pt(1.7976931348623157e+308, 600)]},
         "30005": {"pmDataList": [pt(-0.556, 0), pt("--", 300)]}},
        {"31001": {"pmDataList": [pt(300.0, 300)]}, "31002": {"pmDataList": [pt(2.0, 300)]},
         "31004": {"pmDataList": [pt(100.0, 300)]}, "31005": {"pmDataList": [pt(1.0, 300)]}})
    assert rows == [(0, 80.0, -556.0, None), (300, 79.0, None, 700.0)]     # empty slots (1.8e308, "--") skipped

    # the recorder reads FusionSolar every 5 minutes: today, then a few earlier days per sync, newest first
    tz = ZoneInfo("Europe/London")
    st = recorder.Store(tmp_path / "h.db")
    fake = FakeFusionSolar()
    now = datetime(2026, 11, 25, 16, 40, tzinfo=tz).timestamp()
    rec = recorder.Recorder(st, FakeClient().status, get_huawei_now=fake.now,
                            get_huawei_day=lambda d: fake.day(d, tz), tz=tz, history_from=date(2026, 11, 10))
    assert rec.sync_huawei(now) == ["2026-11-25", "2026-11-24", "2026-11-23", "2026-11-22", "2026-11-21"]
    assert rec.huawei_now == (now, fake.now())
    assert st.huawei_days()["2026-11-24"] and not st.huawei_days()["2026-11-25"]   # today stays incomplete
    assert rec.sync_huawei(now + 300)[:2] == ["2026-11-25", "2026-11-20"]           # backfill carries on
    for i in range(3):
        rec.sync_huawei(now + 600 + i * 300)
    assert min(st.huawei_days()) == "2026-11-10" and len(st.huawei_days()) == 16     # stops at history_from
    start = datetime(2026, 11, 24, tzinfo=tz).timestamp()
    assert st.huawei(start, start + 86400) == [(start, 90.0, -500.0, 100.0), (start + 300, 89.0, -500.0, 100.0),
                                               (start + 600, 88.0, -500.0, 100.0)]
    fake.up, last = False, rec.huawei_now                                 # FusionSolar down: nothing breaks
    fake.asked.clear()
    assert rec.sync_huawei(now + 3600) == [] and fake.asked == [date(2026, 11, 25)]
    assert rec.huawei_now == last                                         # keeps the last good reading

    # the Overview shows the battery's state of charge on the solar & battery node
    a = app_module.create_app({"TESTING": True, "UPLOAD_DIR": str(tmp_path), "DB_PATH": str(tmp_path / "o.db"),
                               "HUB_SERIAL": "1", "API_KEY": "k", "APP_PASSWORD": "", "NOW": now + 60})
    class WithBattery(FakeClient):
        def status(self):
            s = super().status()
            fresh = datetime.now(timezone.utc)                            # a quiet Harvi would count as 0 W
            s["harvi"].append({"sno": 222, "dat": fresh.strftime("%d-%m-%Y"), "tim": fresh.strftime("%H:%M:%S"),
                               "ectp1": 900,
                               "ectt1": "Generation & Battery", "fwv": "3170S0.000"})
            return s
    a.extensions["client"] = WithBattery()
    c = a.test_client()
    assert "soc-ring" not in c.get("/").get_data(as_text=True)           # FusionSolar not set up: one node
    import re
    nodes = lambda html: {k: w for k, w in re.findall(r'data-node="(\w+)">(?:(?!data-node).)*?class="node-value"[^>]*>([^<]+)<',
                                                           html, re.S) if k in ("solar", "battery", "grid")}
    a.extensions["recorder"] = rec
    rec.huawei_now = (now, {"soc": 42.0, "solar": 300.0})                 # 900 W live = 300 W solar + 600 W battery
    html = c.get("/").get_data(as_text=True)
    assert nodes(html) == {"solar": "300 W", "battery": "600 W", "grid": "4.0 kW"} and '>42%</text>' in html
    assert "1 min ago" in html and 'class="soc-ring"' in html and 'stroke-dasharray="73.2 232.5"' in html
    assert 'stroke-dasharray="174.4 232.5" transform="rotate(135 190 100)"' in html   # the 270° track
    assert 'class="node src-solar"' in html                                # discharging: a source
    a.config["NOW"] = now + 1300                                         # over 20 minutes old: one node again
    html = c.get("/").get_data(as_text=True)
    assert "soc-ring" not in html and "Solar &amp; battery" in html
    st_o = a.extensions["store"]                                         # the newest stored 5-minute reading wins
    st_o.save_huawei_day("2026-11-25", [(int(now + 900), 55.0, -1200.0, 2.0)], complete=False)
    html = c.get("/").get_data(as_text=True)
    assert nodes(html) == {"solar": "0 W", "battery": "900 W", "grid": "4.0 kW"} and "7 min ago" in html

    # the split itself: solar from FusionSolar (night noise ignored), the battery takes the rest, live
    import flow
    assert flow.split_solar(-1500, {"solar": 8.0}) == (0.0, -1500)       # night: all of it is the battery
    assert flow.split_solar(500, {"solar": 1200.0}) == (1200.0, -700.0)   # sunny: the battery soaks up 700 W
    v = flow.build({"harvi": [{"sno": 1, "ectp1": -1500, "ectt1": "Generation & Battery"}]},
                   battery={"soc": 30.0, "solar": 0.0, "age": 300})
    batt = next(n for n in v["nodes"] if n["key"] == "battery")
    assert batt["cls"] == "load" and batt["caption"] == ["Charging"] and v["split"]
    assert batt["link"]["angle"] == -90.0                                 # arrow points up into the battery

    # time left: the charge above the 20% reserve at the last half hour's average rate (kettle-proof)
    assert fusionsolar.rated_capacity([{"name": "SOC", "realValue": "42"},
                                       {"name": "Rated capacity", "realValue": "13.800", "value": "13.800"}]) == 13.8
    assert flow.battery_runtime(42, 3000, -750, 6, 13.8) == (22 / 100 * 13.8 * 3.6e6 / 750, "to 20%")  # 4 h 03 min
    assert flow.battery_runtime(42, 864, -750, 2, 13.8)[0] == 22 / 100 * 13.8 * 3.6e6 / 864     # too few: live
    assert flow.battery_runtime(42, 864, 2000, 6, 13.8)[0] == 22 / 100 * 13.8 * 3.6e6 / 864     # was charging: live
    assert flow.battery_runtime(40, -2760, 2760, 6, 13.8) == (60 / 100 * 13.8 * 3.6e6 / 2760, "to full")  # 3 h
    assert flow.battery_runtime(42, 864, -750, 6, None) is None and flow.battery_runtime(42, 5, -750, 6, 13.8) is None
    assert flow.battery_runtime(19, 500, -500, 6, 13.8) is None
    assert [flow.fmt_hours(x) for x in (40, 2700, 14592, 3 * 86400)] == ["1 min", "45 min", "4 h 05 min",
                                                                          "over 2 days"]
    st_o.save_huawei_day("2026-11-25", [(int(now + 900 - k * 300), 55.0, -1200.0, 2.0) for k in range(1, 6)],
                         complete=False)
    rec.huawei_now = (now + 900, {"soc": 55.0, "capacity_kwh": 13.8})
    html = c.get("/").get_data(as_text=True)                             # 35% of 13.8 kWh at 1.2 kW = 4.03 h, to 5 min
    assert '>4 h 00 min to 20%</text>' in html
    v = flow.build({"harvi": [{"sno": 1, "ectp1": 300, "ectt1": "Generation & Battery"}]},
                   battery={"soc": 20.0, "solar": 0.0, "age": 300, "capacity": 13.8})
    assert next(n for n in v["nodes"] if n["key"] == "battery")["caption"] == ["Discharging", "At reserve"]


if __name__ == "__main__":
    import tempfile
    for fn in (test_dashboard_and_api, test_upload_and_report, test_current_report_persists,
               test_ct_choice, test_ct_chart_builds_up, test_upload_rejects_bad_files, test_behind_proxy,
               test_api_overview, test_login, test_login_secure_cookie_and_throttle, test_recorder_and_store,
               test_stored_report, test_stored_report_long_range_and_empty, test_live_chart_from_recorded_data,
               test_stored_report_with_recording_gap, test_overview_page, test_energy_buckets_and_totals,
               test_flow_recording_and_backfill, test_energy_page, test_estimate_combines_measured_and_sampled,
               test_history_sync, test_estimate_overnight_battery_charging, test_minutes_table_upgrade,
               test_quiet_solar_harvi_counts_as_zero, test_harvi_signal_metrics, test_signal_matched_hours_huawei_states_and_heatmap,
               test_ab_test_analysis, test_ab_test_pages, test_battery_runs_and_energy_panel, test_signal_page_and_change_log,
               test_tank_temp_only_shown_once_it_changes, test_ember_tank_temperature,
               test_quick_ranges_merge_into_all_data, test_tariff_costs_and_pages,
               test_device_import_split_between_hot_water_and_car, test_car_charging_sessions_and_costs,
               test_fusionsolar_parsing_and_recording):
        with tempfile.TemporaryDirectory() as d:
            fn(Path(d))
            print("ok", fn.__name__)
    test_load_log_errors()
    print("ok test_load_log_errors")
    test_chart_with_a_single_poll_is_quick()
    print("ok test_chart_with_a_single_poll_is_quick")
    test_tariff_rules()
    print("ok test_tariff_rules")
    test_format_duration()
    print("ok test_format_duration")
    test_flow_values()
    print("ok test_flow_values")
    test_silences_respect_recording_gaps()
    print("ok test_silences_respect_recording_gaps")
    test_client_ignores_undefined_server_name()
    print("ok test_client_ignores_undefined_server_name")
