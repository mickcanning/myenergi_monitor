"""myenergi monitor: live device values from the myenergi API, and report charts from monitor.py logs."""
import json
import logging
import math
import os
import re
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from pathlib import Path

from flask import Flask, abort, jsonify, redirect, render_template, request, send_file, url_for
import io
from urllib.parse import urlencode

import car
import charts
import ember
import energy
import harvi_signal
import tariff as tariffs
import flow
import fusionsolar
import recorder
from auth import init_auth
import live_chart
from devices import format_duration, summarise
from myenergi_client import MyEnergiClient, MyEnergiError

log = logging.getLogger(__name__)

ID_RE = re.compile(r"^[0-9a-f]{32}$")
UPLOAD_MAX_AGE_S = 7 * 24 * 3600
STALE_READING_S = 300     # the Overview warns once the hub's latest report is older than this (cf. devices.freshness)


def load_dotenv(path=".env"):
    """Tiny .env loader (KEY=VALUE per line); real environment variables win."""
    p = Path(__file__).with_name(path)
    if not p.exists():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def parse_names(text):
    """'1234567=Solar & Battery,7654321=Grid' -> {'1234567': 'Solar & Battery', ...}"""
    out = {}
    for part in (text or "").split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _num(name, default, lo, hi, cast=float):
    try:
        v = cast(request.args.get(name, default))
    except (TypeError, ValueError):
        return default
    return min(max(v, lo), hi)


def parse_history_from(value):
    """HISTORY_FROM: a date (YYYY-MM-DD) or a number of days back; default 365 days. Returns a date or an int."""
    value = (value or "").strip()
    if not value:
        return 365
    if value.isdigit():
        return int(value)
    try:
        return date.fromisoformat(value)
    except ValueError:
        log.warning("HISTORY_FROM %r isn't a date (YYYY-MM-DD) or a number of days: using 365 days", value)
        return 365


def create_app(test_config=None):
    load_dotenv()
    app = Flask(__name__, instance_relative_config=True)
    app.config.update(
        HUB_SERIAL=os.environ.get("MYENERGI_HUB_SERIAL"),
        API_KEY=os.environ.get("MYENERGI_API_KEY"),
        GRID_HARVI_SNO=os.environ.get("GRID_HARVI_SNO"),
        HARVI_NAMES=parse_names(os.environ.get("HARVI_NAMES")),
        REFRESH_SECONDS=int(os.environ.get("REFRESH_SECONDS", "15")),
        WIDGET_TOKEN=os.environ.get("WIDGET_TOKEN", ""),     # optional key for /api/overview (desktop widget)
        MAX_CONTENT_LENGTH=25 * 1024 * 1024,
        UPLOAD_DIR=os.path.join(app.instance_path, "uploads"),
        DB_PATH=os.path.join(app.instance_path, "readings.db"),
        RECORD=os.environ.get("RECORD", "1").lower() not in ("0", "false", "no"),
        POLL_SECONDS=int(os.environ.get("POLL_SECONDS", "15")),
        RETENTION_DAYS=int(os.environ.get("RETENTION_DAYS", "180")),   # raw readings; everything else is kept
        HISTORY_FROM=parse_history_from(os.environ.get("HISTORY_FROM")),  # backfill the hub's history to here
        TIMEZONE=os.environ.get("TZ") or "Europe/London",    # day/week/month boundaries on the Energy page
        EMBER_EMAIL=os.environ.get("EMBER_EMAIL"),            # optional: EPH Ember heating (hot water tank probe)
        EMBER_PASSWORD=os.environ.get("EMBER_PASSWORD"),
        FUSIONSOLAR_USER=os.environ.get("FUSIONSOLAR_USER"),  # optional: Huawei battery & solar (FusionSolar)
        FUSIONSOLAR_PASSWORD=os.environ.get("FUSIONSOLAR_PASSWORD"),
        FUSIONSOLAR_SUBDOMAIN=os.environ.get("FUSIONSOLAR_SUBDOMAIN") or "region01eu5",
        BATTERY_RESERVE=float(os.environ.get("BATTERY_RESERVE") or 20),  # % the battery stops discharging at
        BATTERY_KWH=float(os.environ.get("BATTERY_KWH") or 0) or None,  # capacity, if FusionSolar doesn't say
    )
    if test_config:
        app.config.update(test_config)
    if app.config.get("BEHIND_PROXY", os.environ.get("BEHIND_PROXY", "").lower() in ("1", "true", "yes")):
        # Behind a reverse proxy (e.g. nginx doing HTTPS): trust one hop of X-Forwarded-* headers so the app
        # sees the real scheme, host and client address. Only enable this when a proxy is in front.
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1)
    os.makedirs(app.config["UPLOAD_DIR"], exist_ok=True)
    init_auth(app)   # no-op unless APP_PASSWORD is set
    app.add_template_filter(format_duration, "duration")
    app.add_template_filter(lambda w: flow.fmt_power(flow._num(w)), "power")
    os.makedirs(os.path.dirname(app.config["DB_PATH"]) or ".", exist_ok=True)
    store = app.extensions["store"] = recorder.Store(app.config["DB_PATH"])

    def get_client():
        if "client" not in app.extensions:
            app.extensions["client"] = MyEnergiClient(app.config["HUB_SERIAL"], app.config["API_KEY"])
        return app.extensions["client"]

    def default_grid(serials):
        names = app.config["HARVI_NAMES"]
        configured = app.config["GRID_HARVI_SNO"]
        if configured in serials:
            return configured
        for s in serials:
            if "grid" in names.get(s, "").lower():
                return s
        return serials[0]

    # ---- always-on recording -----------------------------------------------
    # Polls the API in the background for as long as the app runs (one gunicorn worker = one recorder).
    # ---- optional EPH Ember heating system ------------------------------------
    def get_ember():
        if not (app.config.get("EMBER_EMAIL") and app.config.get("EMBER_PASSWORD")):
            return None
        if "ember" not in app.extensions:
            app.extensions["ember"] = ember.EmberClient(app.config["EMBER_EMAIL"], app.config["EMBER_PASSWORD"])
        return app.extensions["ember"]

    def ember_zones_now():
        """Ember zones from the recorder (read within 15 minutes), else read now; None without Ember."""
        if get_ember() is None:
            return None
        latest = store.latest_temps()
        if latest and time.time() - latest[0] < 900:
            return latest[1]
        return get_ember().zones()

    # ---- optional Huawei FusionSolar (battery state of charge, solar) -----------
    def get_fusionsolar():
        if not (app.config.get("FUSIONSOLAR_USER") and app.config.get("FUSIONSOLAR_PASSWORD")):
            return None
        if "fusionsolar" not in app.extensions:
            app.extensions["fusionsolar"] = fusionsolar.FusionSolarClient(
                app.config["FUSIONSOLAR_USER"], app.config["FUSIONSOLAR_PASSWORD"], app.config["FUSIONSOLAR_SUBDOMAIN"],
                session_path=os.path.join(os.path.dirname(app.config["DB_PATH"]) or ".", "fusionsolar-session.json"))
        return app.extensions["fusionsolar"]

    def app_tz():
        try:
            return ZoneInfo(app.config["TIMEZONE"])
        except (ZoneInfoNotFoundError, ValueError):
            return ZoneInfo("UTC")

    def battery_capacity():
        rec_ = app.extensions.get("recorder")
        cur = rec_ and rec_.huawei_now
        fs = app.extensions.get("fusionsolar")
        return (cur and cur[1].get("capacity_kwh")) or (fs and fs.capacity_kwh) or app.config.get("BATTERY_KWH")

    def battery_now():
        """FusionSolar's newest 5-minute reading if it's under 20 minutes old (the recorder stores one every 5
        minutes; else the recorder's last current reading), or None: {soc %, solar W, age s, capacity kWh,
        reserve %, avg_w: mean battery W (+ charging) over the last 30 minutes, n: readings in that mean}."""
        now = app.config.get("NOW") or time.time()
        rec_ = app.extensions.get("recorder")
        cur = rec_ and rec_.huawei_now
        extra = {"capacity": battery_capacity(), "reserve": app.config.get("BATTERY_RESERVE", 20)}
        row = store.latest_huawei()
        if row and now - row[0] < 1200:
            out = {"soc": row[1], "solar": row[3], "age": max(0, now - row[0])}
        elif cur and cur[1].get("soc") is not None and now - cur[0] < 1200:
            out = {"soc": cur[1]["soc"], "solar": cur[1].get("solar"), "age": now - cur[0]}
        else:
            return None
        avg, n = store.huawei_battery_avg(now - 1800 - 600, now)    # readings are published ~5-10 min late
        return {**out, **extra, "avg_w": avg, "n": n}

    rec = None
    if app.config["RECORD"] and app.config["HUB_SERIAL"] and app.config["API_KEY"] and not app.config.get("TESTING"):
        rec = app.extensions["recorder"] = recorder.Recorder(
            store, lambda: get_client().status(), app.config["POLL_SECONDS"], app.config["RETENTION_DAYS"],
            get_history=lambda kind, sno, day: get_client().day_history(kind, sno, day),
            history_from=app.config["HISTORY_FROM"],
            get_ember=(lambda: get_ember().zones()) if get_ember() else None,
            get_huawei_now=(lambda: get_fusionsolar().now()) if get_fusionsolar() else None,
            get_huawei_day=(lambda d: get_fusionsolar().day(d, app_tz())) if get_fusionsolar() else None,
            tz=app_tz())
        rec.start()

    # ---- live values -------------------------------------------------------
    # Which CT clamps to display is a per-device choice, kept on disk (single-user local app).
    ct_prefs_file = Path(app.config["UPLOAD_DIR"]) / "ct_prefs.json"

    def get_ct_prefs():
        try:
            data = json.loads(ct_prefs_file.read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def apply_ct_prefs(devices):
        """Mark each CT as shown/hidden. Default ("auto"): show CTs that have a purpose assigned."""
        prefs = get_ct_prefs()
        for d in devices:
            key = f"{d['kind']}:{d['sno']}"
            chosen = prefs.get(key)
            in_use = [c["slot"] for c in d["cts"] if str(c["name"]).strip().lower() not in ("none", "")]
            auto = in_use or [c["slot"] for c in d["cts"]]
            slots = chosen if isinstance(chosen, list) else auto
            d["ct_key"], d["ct_mode"] = key, ("custom" if isinstance(chosen, list) else "auto")
            for c in d["cts"]:
                c["shown"] = c["slot"] in slots
        return devices

    # Live CT chart: drawn from the recorded readings when recording is on (so it survives restarts);
    # otherwise from readings seen since the app started, growing each time the dashboard polls.
    ct_history = live_chart.CtHistory()
    CHART_WINDOW_S = 2 * 3600

    # A photo dropped into static/img/devices/ (e.g. zappi.jpg) wins over the bundled illustration.
    image_dir = Path(app.static_folder) / "img" / "devices"

    def device_image(kind):
        for ext in ("webp", "png", "jpg", "jpeg", "svg"):
            if (image_dir / f"{kind}.{ext}").is_file():
                return f"img/devices/{kind}.{ext}"
        return "img/devices/device.svg"

    def current_status():
        """The recorder's latest poll when it's fresh (one API call serves both), else ask the API."""
        rec = app.extensions.get("recorder")
        if rec and rec.latest and time.time() - rec.latest[0] < 2 * rec.interval + 5:
            return rec.latest[1]
        return get_client().status()

    def live_devices():
        devices = apply_ct_prefs(summarise(current_status(), app.config["HARVI_NAMES"]))
        for d in devices:
            d["image"] = url_for("static", filename=device_image(d["kind"]))
            if app.extensions.get("recorder"):
                points = store.recent_points(d["kind"], d["sno"], time.time() - CHART_WINDOW_S)
            else:
                ct_history.record(d)
                points = ct_history.points(d)
            d["ct_chart"] = live_chart.build(points, d["cts"])
        return devices

    @app.post("/ct-prefs/<kind>/<sno>")
    def set_ct_prefs(kind, sno):
        if not (re.fullmatch(r"[a-z0-9_]{1,20}", kind) and re.fullmatch(r"[0-9A-Za-z_-]{1,20}", sno)):
            abort(400)
        key, prefs = f"{kind}:{sno}", get_ct_prefs()
        if request.form.get("auto"):
            prefs.pop(key, None)                                   # back to the automatic choice
        else:
            prefs[key] = sorted({int(s) for s in request.form.getlist("slot") if s in ("1", "2", "3")})
        ct_prefs_file.write_text(json.dumps(prefs))
        if request.headers.get("X-Requested-With") == "fetch":
            return "", 204
        return redirect(url_for("dashboard"))

    @app.get("/healthz")
    def healthz():
        """Liveness check for Docker: answers without calling the myenergi API."""
        return "ok", 200, {"Content-Type": "text/plain"}

    def overview_context():
        status = current_status()
        devices = summarise(status, app.config["HARVI_NAMES"])     # only for the hub's reading time
        hub = next((d for d in devices if d["is_hub"]), devices[0] if devices else None)
        store.note_tank_temps(status)
        eddi = next((r for r in status.get("eddi", []) or [] if isinstance(r, dict) and "sno" in r), None)
        show_temp = bool(eddi) and store.tank_temp_varies(eddi["sno"])
        zones = ember_zones_now() or []
        hw = ember.hot_water(zones)
        rooms = [z for z in zones if not z["hot_water"] and z["current"] is not None]
        return {"flow": flow.build(status, show_tank_temp=show_temp, tank=hw["current"] if hw else None,
                                   rooms=rooms, battery=battery_now()),
                "error": None,
                "reading_utc": hub and hub["report_utc"], "reading_age": hub and hub["age_s"],
                "stale": not hub or hub["age_s"] is None or hub["age_s"] > STALE_READING_S}

    @app.get("/")
    def overview():
        try:
            ctx = overview_context()
        except MyEnergiError as e:
            ctx = {"flow": None, "devices": [], "error": str(e)}
        return render_template("overview.html", refresh=app.config["REFRESH_SECONDS"], **ctx)

    @app.get("/partials/overview")
    def overview_partial():
        try:
            return render_template("_overview.html", **overview_context())
        except MyEnergiError as e:
            return render_template("_overview.html", flow=None, devices=[], error=str(e)), 502

    @app.get("/energy")
    def energy_page():
        """Home energy use for a day (per half hour), week or month (per day) or year (per month)."""
        try:
            tz = ZoneInfo(app.config["TIMEZONE"])
        except (ZoneInfoNotFoundError, ValueError):
            tz = ZoneInfo("UTC")
        now_ts = app.config.get("NOW") or time.time()
        today = datetime.fromtimestamp(now_ts, tz).date()
        period = request.args.get("period", "day")
        if period not in energy.PERIODS:
            period = "day"
        try:
            day = date.fromisoformat(request.args.get("date", ""))
        except ValueError:
            day = today
        s = energy.summarise(store, period, day, tz, now_ts)
        energy.add_costs(s, tariffs.load(store), lambda t, b: tariffs.costs(store, t, b, now_ts, tz))
        energy.add_battery(s, store, app.config.get("BATTERY_RESERVE", 20), battery_capacity(), now_ts)
        bnow = battery_now() if s.get("battery") and s["in_progress"] else None
        if bnow and s["battery"].get("current") and bnow.get("avg_w") is not None and bnow["avg_w"] < 0:
            left = flow.battery_runtime(bnow["soc"], -bnow["avg_w"], bnow["avg_w"], bnow["n"], bnow["capacity"],
                                        bnow["reserve"])
            s["battery"]["left"] = flow.fmt_hours(left[0]) if left else None
        nav = {"prev": energy.shift(period, day, -1).isoformat(), "next": energy.shift(period, day, 1).isoformat(),
               "today": today.isoformat(), "has_next": not s["in_progress"] and not s["future"],
               "is_now": s["in_progress"]}
        return render_template("energy.html", s=s, ch=energy.chart(s), nav=nav, day=day.isoformat(),
                               tz_name=app.config["TIMEZONE"], periods=energy.PERIODS, money=tariffs.money,
                               fmt_hours=flow.fmt_hours, at=lambda ts: datetime.fromtimestamp(ts, tz))

    @app.get("/car")
    def car_page():
        """Car charging sessions per day, what each cost, and the rolling average cost per day."""
        try:
            tz = ZoneInfo(app.config["TIMEZONE"])
        except (ZoneInfoNotFoundError, ValueError):
            tz = ZoneInfo("UTC")
        now_ts = app.config.get("NOW") or time.time()
        today = datetime.fromtimestamp(now_ts, tz).date()
        period = request.args.get("period", "month")
        if period not in car.PERIODS:
            period = "month"
        try:
            day = date.fromisoformat(request.args.get("date", ""))
        except ValueError:
            day = today
        t = tariffs.load(store)
        s = car.summarise(store, period, day, tz, now_ts, t)
        nav = {"prev": car.shift(period, day, -1).isoformat(), "next": car.shift(period, day, 1).isoformat(),
               "has_next": not s["in_progress"] and not s["future"]}
        return render_template("car.html", s=s, ch=car.chart(s, t), nav=nav, day=day.isoformat(),
                               periods=car.PERIODS, avg_days=car.AVG_DAYS, tz_name=app.config["TIMEZONE"],
                               money=tariffs.money)

    @app.route("/settings/tariff", methods=["GET", "POST"])
    def tariff_settings():
        """The electricity tariff: currency plus any number of named rates (time range, price per kWh)."""
        errors, saved = [], False
        if request.method == "POST":
            f = request.form
            t, errors = tariffs.parse(f.get("currency"), f.getlist("name"), f.getlist("start"),
                                      f.getlist("end"), f.getlist("price"))
            if not errors:
                tariffs.save(store, t)
                saved = True
        else:
            t = tariffs.load(store) or {"currency": "£", "rates": [
                {"name": "Day", "start": "08:00", "end": "23:00", "price": None},
                {"name": "Night", "start": "23:00", "end": "08:00", "price": None}]}
        return render_template("tariff.html", t=t, errors=errors, saved=saved,
                               schedule=tariffs.schedule(t) if not errors else [],
                               tz_name=app.config["TIMEZONE"]), (400 if errors else 200)

    @app.get("/live")
    def dashboard():
        try:
            devices, error = live_devices(), None
        except MyEnergiError as e:
            devices, error = [], str(e)
        return render_template("dashboard.html", devices=devices, error=error,
                               refresh=app.config["REFRESH_SECONDS"])

    @app.get("/partials/devices")
    def devices_partial():
        try:
            return render_template("_devices.html", devices=live_devices(), error=None)
        except MyEnergiError as e:
            return render_template("_devices.html", devices=[], error=str(e)), 502

    @app.get("/api/overview")
    def api_overview():
        """The Overview's numbers for a desktop widget. With APP_PASSWORD set, it also accepts
        `Authorization: Bearer <WIDGET_TOKEN>` in place of a signed-in session."""
        now = time.time()
        try:
            ctx = overview_context()
        except MyEnergiError as e:
            return jsonify(error=str(e), fetched_at=now), 502
        f = ctx["flow"]
        nodes = [{"key": n["key"], "label": n["label"], "watts": n["watts"], "power": n["value"],
                  "caption": n["caption"], "state": n["cls"], "soc": n.get("soc"), "icon": n["icon"]}
                 for n in f["nodes"]]
        return jsonify(nodes=nodes, self_pct=f["self_pct"], stale=ctx["stale"],
                       reading_utc=ctx["reading_utc"], reading_age_s=ctx["reading_age"], fetched_at=now)

    @app.get("/api/status")
    def api_status():
        try:
            return jsonify(devices=live_devices(), fetched_at=time.time())
        except MyEnergiError as e:
            return jsonify(error=str(e)), 502

    # ---- uploaded logs -----------------------------------------------------
    def upload_path(log_id):
        if not ID_RE.match(log_id):
            abort(404)
        p = Path(app.config["UPLOAD_DIR"]) / f"{log_id}.csv"
        if not p.exists():
            abort(404)
        return p

    @lru_cache(maxsize=4)
    def load_cached(path, mtime):
        with open(path, "rb") as f:
            return charts.load_log(f)

    # The "current report" is remembered on disk (this is a single-user local app), so it
    # survives switching tabs and restarting the app until a new log is uploaded.
    pointer = Path(app.config["UPLOAD_DIR"]) / "current_report.json"

    def get_current():
        try:
            cur = json.loads(pointer.read_text())
            if ID_RE.match(cur["id"]) and (Path(app.config["UPLOAD_DIR"]) / f"{cur['id']}.csv").exists():
                return {"id": cur["id"], "query": cur.get("query", "")}
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def set_current(log_id, query=""):
        pointer.write_text(json.dumps({"id": log_id, "query": query}))

    @app.context_processor
    def nav_links():
        cur = get_current()
        upload_link = None
        if cur:
            upload_link = url_for("report", log_id=cur["id"]) + ("?" + cur["query"] if cur["query"] else "")
        # "Harvi health" opens the report on recorded data; an uploaded CSV report stays one click away.
        return {"report_link": url_for("stored_report"), "upload_report_link": upload_link,
                "has_current_report": cur is not None}

    def cleanup_uploads():
        cutoff = time.time() - UPLOAD_MAX_AGE_S
        cur = get_current()
        for p in Path(app.config["UPLOAD_DIR"]).glob("*.csv"):
            if cur and p.stem == cur["id"]:
                continue                       # never delete the report being shown
            if p.stat().st_mtime < cutoff:
                p.unlink(missing_ok=True)

    @app.route("/upload", methods=["GET", "POST"])
    def upload():
        error = None
        if request.method == "POST":
            f = request.files.get("log")
            if not f or not f.filename:
                error = "Choose a CSV file first."
            elif not f.filename.lower().endswith(".csv"):
                error = "Only .csv files written by monitor.py are supported."
            else:
                data = f.read()
                try:
                    charts.load_log(io.BytesIO(data))        # validate before keeping it
                except charts.LogFormatError as e:
                    error = str(e)
                else:
                    cleanup_uploads()
                    log_id = uuid.uuid4().hex
                    (Path(app.config["UPLOAD_DIR"]) / f"{log_id}.csv").write_bytes(data)
                    set_current(log_id)
                    return redirect(url_for("report", log_id=log_id))
        return render_template("upload.html", error=error), (400 if error else 200)

    def report_params(log):
        serials = log.serials("harvi")
        grid = request.args.get("grid")
        if grid not in serials:
            grid = default_grid(serials)
        return dict(
            grid_sno=grid,
            thresh_s=_num("thresh", 30, 1, 3600),
            gap_s=_num("gap", 120, 1, 36000),
            ct_w=_num("ct", 500, 0, 100000),
            night_start=_num("ns", 23, 0, 23, int),
            night_end=_num("ne", 8, 0, 23, int),
        )

    @app.get("/report/<log_id>")
    def report(log_id):
        p = upload_path(log_id)
        log = load_cached(str(p), p.stat().st_mtime)
        params = report_params(log)
        stats = charts.analyse(log, **params)
        cur = get_current()
        if cur and cur["id"] == log_id and cur["query"] != request.query_string.decode():
            set_current(log_id, request.query_string.decode())      # remember the chosen settings too
        return render_template("report.html", source="upload", png_url=url_for("report_png", log_id=log_id),
                               log_id=log_id, log=log, params=params, stats=stats,
                               serials=log.serials("harvi"), names=app.config["HARVI_NAMES"],
                               query=request.query_string.decode())

    @lru_cache(maxsize=8)
    def render_cached(path, mtime, names, **params):
        log = load_cached(path, mtime)
        return charts.render_png(log, names=dict(names), **params)

    @app.get("/report/<log_id>.png")
    def report_png(log_id):
        p = upload_path(log_id)
        log = load_cached(str(p), p.stat().st_mtime)
        params = report_params(log)
        theme = "dark" if request.args.get("theme") == "dark" else "light"
        png = render_cached(str(p), p.stat().st_mtime, tuple(sorted(app.config["HARVI_NAMES"].items())),
                            theme=theme, **params)
        return send_file(io.BytesIO(png), mimetype="image/png", download_name=f"harvi_report_{log_id[:8]}.png")

    # ---- report from recorded data -------------------------------------------
    MAX_SPAN = timedelta(days=31)          # keeps chart drawing quick (~0.5M rows at 15 s polling)
    DT_FMT = "%Y-%m-%dT%H:%M"              # <input type="datetime-local">, read as UTC like the rest of the app

    def parse_dt(s):
        try:
            return datetime.strptime(s or "", DT_FMT).replace(tzinfo=timezone.utc)
        except ValueError:
            return None

    def stored_range():
        """The chosen [start, end], clamped to the recorded data; defaults to the last 24 hours."""
        span = store.span()
        if not span:
            return None
        lo = datetime.fromtimestamp(span[0], timezone.utc).replace(second=0)
        hi = datetime.fromtimestamp(span[1], timezone.utc).replace(second=0) + timedelta(minutes=1)
        clamp = lambda d: min(max(d, lo), hi)                               # noqa: E731
        end = clamp(parse_dt(request.args.get("to")) or hi)
        start = clamp(parse_dt(request.args.get("from")) or end - timedelta(hours=24))
        note = None
        if start > end:
            start, end, note = end, start, "The start was after the end, so the two were swapped."
        elif start == end:                     # empty range (e.g. both outside the data): widen to 24 h
            start = max(lo, end - timedelta(hours=24))
            end = max(end, min(hi, start + timedelta(hours=24)))
        if end - start > MAX_SPAN:
            start, note = end - MAX_SPAN, "Reports cover at most 31 days, so the start was moved forward."
        # Quick ranges. Ones that reach back past the first recording all cover the same data, so they become a
        # single "All data" button rather than several buttons that look like they do nothing.
        presets = []
        for label, d in (("Last 6 h", timedelta(hours=6)), ("Last 24 h", timedelta(days=1)),
                         ("Last 7 days", timedelta(days=7)), ("Last 31 days", MAX_SPAN)):
            if hi - d <= lo:
                presets.append(("All data", {"from": lo.strftime(DT_FMT), "to": hi.strftime(DT_FMT)}))
                break
            presets.append((label, {"from": (hi - d).strftime(DT_FMT), "to": hi.strftime(DT_FMT)}))
        return {"lo": lo, "hi": hi, "start": start, "end": end, "note": note, "presets": presets,
                "from_s": start.strftime(DT_FMT), "to_s": end.strftime(DT_FMT)}

    @lru_cache(maxsize=2)
    def stored_log(start_ts, end_ts, last_poll):      # last_poll in the key: new data invalidates the cache
        return store.load_log(start_ts, end_ts)

    @lru_cache(maxsize=4)
    def render_stored(start_ts, end_ts, last_poll, names, **params):
        return charts.render_png(stored_log(start_ts, end_ts, last_poll), names=dict(names), **params)

    def stored_inputs():
        r = stored_range()
        if r is None:
            return None, None, None
        start_ts, end_ts = int(r["start"].timestamp()), int(r["end"].timestamp())
        key = (start_ts, end_ts, store.last_poll_before(end_ts))
        return r, key, stored_log(*key)

    def recording_status():
        rec = app.extensions.get("recorder")
        fmt = lambda ts: datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")   # noqa: E731
        return {"on": rec is not None, "interval": app.config["POLL_SECONDS"],
                "retention": app.config["RETENTION_DAYS"],
                "last_ok": fmt(rec.last_ok) if rec and rec.last_ok else None,
                "last_error": (fmt(rec.last_error[0]), rec.last_error[1]) if rec and rec.last_error and
                              (not rec.last_ok or rec.last_error[0] > rec.last_ok) else None}

    @app.get("/report")
    def stored_report():
        r, key, lg = stored_inputs()
        status = recording_status()
        if r is None or not lg.serials("harvi"):
            return render_template("report_empty.html", rng=r, recording=status)
        params = report_params(lg)
        query = urlencode({**request.args.to_dict(), "from": r["from_s"], "to": r["to_s"]})
        return render_template("report.html", source="stored", png_url=url_for("stored_report_png"),
                               rng=r, recording=status, log=lg, params=params,
                               signal=signal_context(r, params["grid_sno"]),
                               stats=charts.analyse(lg, **params), serials=lg.serials("harvi"),
                               names=app.config["HARVI_NAMES"], query=query)

    # ---- Harvi signal quality -----------------------------------------------
    SIGNAL_DAYS = 60
    CHANGE_WINDOW_S = 7 * 86400     # compare up to a week either side of a change
    CHANGE_SETTLE_S = 1800          # ignore half an hour around a change (fitting it interrupts the signal)

    def local_tz():
        try:
            return ZoneInfo(app.config["TIMEZONE"])
        except (ZoneInfoNotFoundError, ValueError):
            return ZoneInfo("UTC")

    def signal_context(r, grid_sno):
        tz, now = local_tz(), app.config.get("NOW") or time.time()
        span = store.span()
        first_day = max(datetime.fromtimestamp(span[0], tz).date(),
                        datetime.fromtimestamp(now, tz).date() - timedelta(days=SIGNAL_DAYS - 1))
        start = datetime.combine(first_day, datetime.min.time(), tz).timestamp()
        hourly = harvi_signal.hours(store, start, now, grid_sno, now)
        snos = sorted({sno for per in hourly.values() for sno in per},
                      key=lambda x: (str(x) != str(grid_sno), str(x)))
        if not snos:
            return None
        hour_list = sorted(hourly)

        def hours_in(a, b):
            return [h for h in hour_list if a <= h and h + 3600 <= b]

        # the selected range
        lo, hi = r["start"].timestamp(), r["end"].timestamp()
        in_range = [h for h in hour_list if lo <= h < hi]
        headline = [{"sno": sno, **harvi_signal.summary(harvi_signal._sum(hourly, sno, in_range))} for sno in snos]

        # daily trend
        days, d, today = [], first_day, datetime.fromtimestamp(now, tz).date()
        while d <= today:
            a = datetime.combine(d, datetime.min.time(), tz).timestamp()
            b = datetime.combine(d + timedelta(days=1), datetime.min.time(), tz).timestamp()
            hs = [h for h in hour_list if a <= h < b]
            days.append({"date": d, "a": a, "b": b,
                         "per": {sno: harvi_signal.summary(harvi_signal._sum(hourly, sno, hs)) for sno in snos}})
            d += timedelta(days=1)
        changes = store.changes()
        trend = harvi_signal_chart(days, snos, changes, tz)

        # before / after each change
        comparisons = []
        for i, ch in enumerate(changes):
            prev_ts = changes[i - 1]["ts"] if i else 0
            next_ts = changes[i + 1]["ts"] if i + 1 < len(changes) else now
            b0, b1 = max(prev_ts, ch["ts"] - CHANGE_WINDOW_S, start), ch["ts"] - CHANGE_SETTLE_S
            a0, a1 = ch["ts"] + CHANGE_SETTLE_S, min(next_ts, ch["ts"] + CHANGE_WINDOW_S, now)
            comparisons.append({**ch, "when": datetime.fromtimestamp(ch["ts"], tz),
                                "before": (datetime.fromtimestamp(b0, tz), datetime.fromtimestamp(b1, tz)),
                                "after": (datetime.fromtimestamp(a0, tz), datetime.fromtimestamp(max(a0, a1), tz)),
                                "rows": harvi_signal.compare(hourly, snos, hours_in(b0, b1), hours_in(a0, a1), tz)})
        return {"snos": snos, "headline": headline, "days": days, "trend": trend, "changes": comparisons,
                "heat": signal_heatmaps(hourly, snos, days[-HEAT_DAYS:], changes, tz, now),
                "interference": harvi_signal.interference(hourly, snos, in_range),
                "now_local": datetime.fromtimestamp(now, tz).strftime("%Y-%m-%dT%H:%M"),
                "tz": app.config["TIMEZONE"], "powered_w": harvi_signal.POWERED_W,
                "silence_s": harvi_signal.SILENCE_S}

    HEAT_DAYS = 21
    HEAT_BINS = (1.0, 1.5, 2.0, 2.5, 3.0, 3.5)      # reports per powered minute: 7 shades, light (few) to dark

    def signal_heatmaps(hourly, snos, days, changes, tz, now):
        """A day x hour-of-day grid of reports per powered minute for each Harvi, oldest day at the top, with a
        bottom row averaging each hour over the days shown. The current hour is marked `now`."""
        t_now = datetime.fromtimestamp(now, tz)

        def cell(v, powered, chg=None, day=None, hour=None):
            q = None if v is None else sum(v >= x for x in HEAT_BINS)
            return {"q": q, "v": v, "p": powered, "chg": chg, "now": (day, hour) == (t_now.date(), t_now.hour)}

        marks = {}
        for ch in changes:
            t = datetime.fromtimestamp(ch["ts"], tz)
            marks[(t.date(), t.hour)] = f"{t:%H:%M} {ch['note']}"
        maps = []
        for k, sno in enumerate(snos):
            rows, avg = harvi_signal.heatmap(hourly, sno, days, tz)
            maps.append({"sno": sno, "k": k,
                         "rows": [{"label": r["date"].strftime("%a %-d %b"),
                                   "cells": [cell(v, r["powered"][h], marks.get((r["date"], h)), r["date"], h)
                                             for h, v in enumerate(r["cells"])]} for r in rows],
                         "avg": [cell(v, None) for v in avg]})
        edges = (0,) + HEAT_BINS
        legend = [f"< {HEAT_BINS[0]:g}"] + [f"{a:g}–{b:g}" for a, b in zip(edges[1:], HEAT_BINS[1:])] + \
            [f"{HEAT_BINS[-1]:g}+"]
        return {"maps": maps, "legend": legend, "days": len(days)}

    def harvi_signal_chart(days, snos, changes, tz):
        """Daily hit rate and silences per powered hour, as two panels in a 1000 x 100 viewBox."""
        n = len(days)
        t0, t1 = days[0]["a"], days[-1]["b"]
        rate_max, rate_step = energy._nice_max(max([d["per"][s]["silence_rate"] or 0 for d in days for s in snos] + [0.5]))

        def series(key, mx, scale=1.0):
            out = []
            for k, sno in enumerate(snos):
                pts = []
                for i, d in enumerate(days):
                    v = d["per"][sno][key]
                    pts.append(None if v is None else ((i + 0.5) / n * 1000, round(100 - v * scale / mx * 100, 2)))
                segs, cur = [], []
                for p in pts:
                    if p is None:
                        if cur:
                            segs.append(cur)
                        cur = []
                    else:
                        cur.append(p)
                if cur:
                    segs.append(cur)
                out.append({"sno": sno, "k": k, "segs": [" ".join(f"{x:.1f},{y}" for x, y in sg) for sg in segs],
                            "dots": [{"x": round(x / 10, 2), "y": y} for x, y in (p for p in pts if p)]})
            return out

        every = max(1, round(n / 10))
        rep_max = 4.0 if max([d["per"][s]["rate"] or 0 for d in days for s in snos] + [0]) <= 4 else \
            energy._nice_max(max(d["per"][s]["rate"] or 0 for d in days for s in snos))[0]
        return {"hit": series("rate", rep_max), "rate": series("silence_rate", rate_max),
                "hit_ticks": [{"y": round(100 - v / rep_max * 100, 2), "text": f"{v:g}"}
                              for v in [rep_max * i / 4 for i in range(1, 5)]],
                "rate_ticks": [{"y": round(100 - v / rate_max * 100, 2), "text": f"{v:g}"}
                               for v in [rate_step * i for i in range(1, int(round(rate_max / rate_step)) + 1)]],
                "xlabels": [{"x": round((i + 0.5) / n * 100, 2), "text": d["date"].strftime("%-d %b")}
                            for i, d in enumerate(days) if i % every == 0 or i == n - 1],
                "marks": [{"x": round((c["ts"] - t0) / (t1 - t0) * 100, 2), "note": c["note"],
                           "when": datetime.fromtimestamp(c["ts"], tz).strftime("%-d %b %H:%M")}
                          for c in changes if t0 <= c["ts"] <= t1],
                "hover": [{"d": d["date"].strftime("%a %-d %b"),
                           "v": [{"rep": d["per"][s]["rate"], "hit": d["per"][s]["hit"], "rate": d["per"][s]["silence_rate"],
                                  "med": d["per"][s]["median"], "ph": round(d["per"][s]["powered_h"], 1)}
                                 for s in snos]} for d in days]}

    # ---- quick A/B signal test ------------------------------------------------
    AB_LIVE_S = 15 * 60          # the "right now" rate covers this long
    AB_BLOCK_MIN = 15            # suggested time between swaps

    def ab_context(test, now, tz, grid_sno):
        """Blocks, results and a chart for one A/B test."""
        end = test["ended"] or now
        start = test["started"]
        mins = harvi_signal.minute_counts(store, min(start, now - AB_LIVE_S), end, grid_sno)
        seen = {sno for (sno,) in store._conn().execute(
            "SELECT DISTINCT sno FROM readings WHERE device = 'harvi' AND poll >= ? AND poll < ?",
            (min(start, now - AB_LIVE_S), end))}
        snos = sorted(seen | set(mins), key=lambda x: (str(x) != str(grid_sno), str(x)))
        per = []
        span = max(end - start, 60)
        for k, sno in enumerate(snos):
            blocks = harvi_signal.ab_blocks(mins.get(sno, {}), test["switches"], end)
            res = harvi_signal.ab_compare(blocks)
            live = [g for m, g in mins.get(sno, {}).items() if m >= now - AB_LIVE_S]
            vals = [b["rate"] for b in blocks if b["rate"] is not None] + [res["a_rate"] or 0, res["b_rate"] or 0]
            ymax = 4.0 if max(vals + [0]) <= 4 else math.ceil(max(vals))
            chart = [{"arm": b["arm"], "x0": round((b["from"] - start) / span * 100, 2),
                      "x1": round((b["end"] - start) / span * 100, 2),
                      "xs": round((b["start"] - start) / span * 100, 2),
                      "y": None if b["rate"] is None or b["powered"] < harvi_signal.AB_MIN_BLOCK_MIN
                      else round(100 - b["rate"] / ymax * 100, 2),
                      "rate": b["rate"], "powered": b["powered"],
                      "when": f"{datetime.fromtimestamp(b['start'], tz):%H:%M}–{datetime.fromtimestamp(b['end'], tz):%H:%M}"}
                     for b in blocks]
            per.append({"sno": sno, "k": k, "res": res, "chart": chart,
                        "ticks": [{"y": round(100 - v / ymax * 100, 2), "text": f"{v:g}"}
                                  for v in [ymax * i / 4 for i in range(1, 5)]],
                        "live": sum(live) / len(live) if live else None, "live_min": len(live)})
        hours, t = [], (start // 3600 + 1) * 3600
        while t < end:
            if (t - start) / span > 0.04 and (end - t) / span > 0.04:
                hours.append({"x": round((t - start) / span * 100, 2), "text": f"{datetime.fromtimestamp(t, tz):%H:%M}"})
            t += 3600
        last_ts, last_arm = test["switches"][-1]
        return {"per": per, "xlabels": [{"x": 0, "text": f"{datetime.fromtimestamp(start, tz):%H:%M}"}] + hours +
                [{"x": 100, "text": f"{datetime.fromtimestamp(end, tz):%H:%M}"}],
                "arm": last_arm, "since": datetime.fromtimestamp(last_ts, tz), "on_for": now - last_ts,
                "next": datetime.fromtimestamp(last_ts + AB_BLOCK_MIN * 60, tz),
                "settling": now - last_ts < harvi_signal.AB_SETTLE_S}

    @app.get("/signal/test")
    def ab_page():
        tz, now = local_tz(), app.config.get("NOW") or time.time()
        serials = sorted({s for (s,) in store._conn().execute(
            "SELECT DISTINCT sno FROM readings WHERE device = 'harvi' AND poll >= ?", (now - 7 * 86400,))})
        grid_sno = default_grid(serials) if serials else app.config["GRID_HARVI_SNO"]
        tests = store.ab_tests()
        active = next((t for t in tests if t["ended"] is None), None)
        show = active
        if request.args.get("id"):
            show = next((t for t in tests if str(t["id"]) == request.args["id"]), active)
        ctx = ab_context(show, now, tz, grid_sno) if show else None
        return render_template("signal_test.html", tests=tests, active=active, show=show, ab=ctx, tz=tz,
                               tz_name=app.config["TIMEZONE"], names=app.config["HARVI_NAMES"],
                               settle_min=harvi_signal.AB_SETTLE_S // 60, block_min=AB_BLOCK_MIN,
                               min_block=harvi_signal.AB_MIN_BLOCK_MIN, now=now,
                               fmt_dt=lambda ts: datetime.fromtimestamp(ts, tz))

    @app.post("/signal/test/start")
    def ab_start():
        f = request.form
        a, b = (f.get("a") or "").strip()[:80], (f.get("b") or "").strip()[:80]
        name = (f.get("name") or "").strip()[:120] or f"{a} vs {b}"
        if a and b:
            store.ab_start(name, a, b, app.config.get("NOW") or time.time())
        return redirect(url_for("ab_page"))

    def _ab_ts():
        now = app.config.get("NOW") or time.time()
        try:
            ago = max(0, min(30, int(request.form.get("ago", "0"))))
        except ValueError:
            ago = 0
        return now - ago * 60

    @app.post("/signal/test/<int:test_id>/switch")
    def ab_switch(test_id):
        t = store.ab_test(test_id)
        if t and t["ended"] is None:
            arm = request.form.get("arm")
            if arm not in ("a", "b"):
                arm = "b" if t["switches"][-1][1] == "a" else "a"
            ts = max(_ab_ts(), t["switches"][-1][0] + 60)
            if arm != t["switches"][-1][1]:
                store.ab_switch(test_id, ts, arm)
        return redirect(url_for("ab_page"))

    @app.post("/signal/test/<int:test_id>/undo")
    def ab_undo(test_id):
        store.ab_undo(test_id)
        return redirect(url_for("ab_page"))

    @app.post("/signal/test/<int:test_id>/finish")
    def ab_finish(test_id):
        store.ab_finish(test_id, app.config.get("NOW") or time.time())
        return redirect(url_for("ab_page", id=test_id))

    @app.post("/signal/test/<int:test_id>/delete")
    def ab_delete(test_id):
        store.ab_delete(test_id)
        return redirect(url_for("ab_page"))

    @app.post("/signal/changes")
    def add_change():
        note = (request.form.get("note") or "").strip()[:200]
        try:
            when = datetime.strptime(request.form.get("when", ""), "%Y-%m-%dT%H:%M").replace(tzinfo=local_tz())
        except ValueError:
            when = None
        if note and when:
            store.add_change(when.timestamp(), note)
        return redirect(url_for("stored_report", **{k: v for k, v in request.args.items()}) + "#signal")

    @app.post("/signal/changes/<int:change_id>/delete")
    def delete_change(change_id):
        store.delete_change(change_id)
        return redirect(url_for("stored_report", **{k: v for k, v in request.args.items()}) + "#signal")

    @app.get("/report.png")
    def stored_report_png():
        r, key, lg = stored_inputs()
        if r is None or not lg.serials("harvi"):
            abort(404)
        theme = "dark" if request.args.get("theme") == "dark" else "light"
        png = render_stored(*key, tuple(sorted(app.config["HARVI_NAMES"].items())), theme=theme,
                            **report_params(lg))
        name = f"harvi_report_{r['start']:%Y%m%d-%H%M}_{r['end']:%Y%m%d-%H%M}.png"
        return send_file(io.BytesIO(png), mimetype="image/png", download_name=name)

    return app


if __name__ == "__main__":
    # Bound to localhost only: the page shows your energy data and uses your API key.
    create_app().run(host="127.0.0.1", port=int(os.environ.get("PORT", "5001")), debug=False)
