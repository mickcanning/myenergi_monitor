"""Harvi signal quality from the recorded data: is the Eddi hearing the Harvis better or worse?

The API gives no signal strength, so it is inferred from when reports arrive. A Harvi goes quiet for two
reasons: no current through its clamp (it powers itself from that current, so it can't transmit) or a poor
radio link (it transmits but the Eddi doesn't hear it). Only the second says anything about the antenna, so
every metric counts only time when the Harvi had current to power it ("powered"):

  powered minute   Grid Harvi: the hub's own measured grid import/export (independent of the Harvi) was at
                   least POWERED_W that minute. Other Harvis, or minutes without the hub's history: the
                   Harvi's readings before and after were both at least POWERED_W, and it wasn't silent for
                   longer than LONG_QUIET_S. (When the current stops the API keeps the last, high, reading, so
                   both sides of a no-current spell look powered; a poor link loses single reports, not quarter
                   hours, so a silence that long is taken as no current.)
  report rate      new reports received per powered minute. The headline number: higher is better. It falls in
                   proportion to the share of transmissions lost. (A Harvi transmits every ~20 s and polling every
                   15 s can see at most 4 per minute, so a perfect link shows roughly 2.5-3.)
  heard            the share of powered minutes with at least one report (less sensitive: a minute only counts
                   as missed when every transmission in it is lost).
  report interval  time between consecutive reports while powered (median and 95th percentile).
  silence          an interval of at least SILENCE_S while powered; counted per powered hour.

Minutes and intervals while the app wasn't polling don't count. The interference check splits the report rate
by what was running at the time: the immersion heater (Eddi), the car charger (Zappi), and, when FusionSolar is
set up, the battery charging or discharging and the solar panels generating (Huawei inverters are a common
source of radio noise).

Before/after comparisons use clock hours as the unit (minutes within an hour are not independent). Reception
follows a daily pattern (it depends on what's running in the house), so each local hour of the day is compared
only with the same hour of the day on the other side of the change, and the differences are pooled with an
approximate 95% interval. With too few matching hours it falls back to comparing the plain hourly means (Welch).
"""
import json
import math
from datetime import datetime
from bisect import bisect_left, bisect_right
from statistics import mean, median, variance

POWERED_W = 500          # current through the clamp needed before a quiet Harvi counts against the signal
SILENCE_S = 120          # an interval this long while powered is a silence
DEVICE_ON_W = 100        # immersion heater / car charger "on"
MAX_POLL_GAP_S = 120     # polling gaps longer than this are recording pauses, not silences
MIN_HOUR_MINUTES = 10    # an hour needs this many powered minutes to count in before/after comparisons
LONG_QUIET_S = 900       # without independent measurements, a silence longer than this is taken as no current
BATTERY_ON_W = 100       # battery charging / discharging (FusionSolar's 5-minute reading)
SOLAR_ON_W = 50          # solar panels generating
HUAWEI_SLOT_S = 300
HOUR = 3600
VERSION = 2              # cached hours from an older version are recomputed
# The states each powered minute is split by: (key, label). Recorded as <key>_p (powered minutes),
# <key>_h (minutes heard) and <key>_r (reports).
STATES = ("eddi", "zappi", "idle", "bchg", "bdis", "bidle", "sun", "dark")


def _empty():
    out = {"powered": 0, "heard": 0, "reports": 0, "silences": 0, "intervals": [], "hw": 0}
    for k in STATES:
        out.update({f"{k}_p": 0, f"{k}_h": 0, f"{k}_r": 0})
    return out


def compute(store, start, end, grid_sno, minutes_out=None):
    """{hour start: {sno: counts}} for whole hours in [start, end). With minutes_out (a dict), also records
    {(sno, minute start): reports} for every powered minute."""
    start, end = int(start) // HOUR * HOUR, -(-int(end) // HOUR) * HOUR
    pad = 3 * HOUR
    rows = store._conn().execute(
        "SELECT poll, sno, report, ct1 FROM readings WHERE device = 'harvi' AND poll >= ? AND poll < ? "
        "ORDER BY sno, poll", (start - pad, end + pad)).fetchall()
    polls = sorted({r[0] for r in store._conn().execute(
        "SELECT DISTINCT poll FROM readings WHERE poll >= ? AND poll < ?", (start - pad, end + pad))})
    mins = store.minutes(start, end)
    flows = store._conn().execute("SELECT poll, eddi, zappi FROM flows WHERE poll >= ? AND poll < ?",
                                  (start, end)).fetchall()
    huawei = {ts: (batt, solar) for ts, _, batt, solar in store.huawei(start - HUAWEI_SLOT_S, end)}
    sampled_on = {}
    for poll, ed, zp in flows:
        m = poll // 60 * 60
        e, z = sampled_on.get(m, (False, False))
        sampled_on[m] = (e or (ed or 0) >= DEVICE_ON_W, z or (zp or 0) >= DEVICE_ON_W)

    def recording(a, b):
        """True when polling ran with no pause longer than MAX_POLL_GAP_S across [a, b]."""
        i, j = bisect_left(polls, a - MAX_POLL_GAP_S), bisect_right(polls, b + MAX_POLL_GAP_S)
        seg = polls[i:j]
        if not seg or seg[0] > a or seg[-1] < b:
            return False
        return all(y - x <= MAX_POLL_GAP_S for x, y in zip(seg, seg[1:]))

    def device_on(m):
        meas = mins.get(m)
        if meas is not None and (meas[3] is not None or meas[4] is not None):
            return (meas[3] or 0) / 60 >= DEVICE_ON_W, (meas[4] or 0) / 60 >= DEVICE_ON_W
        return sampled_on.get(m, (False, False))

    def huawei_states(m):
        """The battery and solar states for minute m from FusionSolar's 5-minute reading, or ()."""
        batt, solar = huawei.get(m // HUAWEI_SLOT_S * HUAWEI_SLOT_S, (None, None))
        out = []
        if batt is not None:
            out.append("bchg" if batt >= BATTERY_ON_W else "bdis" if batt <= -BATTERY_ON_W else "bidle")
        if solar is not None:
            out.append("sun" if solar >= SOLAR_ON_W else "dark")
        return out

    by_sno = {}
    for poll, sno, report, w in rows:
        if report is None:
            continue
        reps = by_sno.setdefault(sno, [])
        if not reps or report > reps[-1][0]:
            reps.append((report, abs(w or 0)))

    out = {h: {} for h in range(start, end, HOUR)}
    for sno, reps in by_sno.items():
        times = [t for t, _ in reps]
        is_grid = str(sno) == str(grid_sno)
        for h in range(start, end, HOUR):
            out[h][sno] = _empty()
        # minutes
        for m in range(start, end, 60):
            if not recording(m, m + 59):
                continue
            meas = mins.get(m)
            if is_grid and meas is not None and meas[0] is not None:
                powered = abs((meas[0] or 0) - (meas[1] or 0)) / 60 >= POWERED_W
            else:
                k = bisect_right(times, m)                       # first report after the minute starts
                if k == 0 or k >= len(reps):
                    continue
                powered = (min(reps[k - 1][1], reps[k][1]) >= POWERED_W
                           and reps[k][0] - reps[k - 1][0] <= LONG_QUIET_S)
            if not powered:
                continue
            got = bisect_left(times, m + 60) - bisect_left(times, m)
            if minutes_out is not None:
                minutes_out[(sno, m)] = got
            heard = got > 0
            c = out[m // HOUR * HOUR][sno]
            c["powered"] += 1
            c["heard"] += heard
            c["reports"] += got
            e_on, z_on = device_on(m)
            hw = huawei_states(m)
            c["hw"] += bool(hw)
            states = [k for k, on in (("eddi", e_on), ("zappi", z_on), ("idle", not e_on and not z_on)) if on] + hw
            for key in states:
                c[f"{key}_p"] += 1
                c[f"{key}_h"] += heard
                c[f"{key}_r"] += got
        # intervals between reports while powered (assigned to the hour the interval ends in)
        for (t0, w0), (t1, w1) in zip(reps, reps[1:]):
            if not (start <= t1 < end) or not recording(t0, t1):
                continue
            ms = [mins.get(m) for m in range(t0 // 60 * 60, t1, 60)]
            if is_grid and ms and all(x is not None and x[0] is not None for x in ms):
                powered = all(abs((x[0] or 0) - (x[1] or 0)) / 60 >= POWERED_W for x in ms)
            else:
                powered = min(w0, w1) >= POWERED_W and t1 - t0 <= LONG_QUIET_S
            if not powered:
                continue
            c = out[t1 // HOUR * HOUR][sno]
            c["intervals"].append(t1 - t0)
            if t1 - t0 >= SILENCE_S:
                c["silences"] += 1
    return out


def hours(store, start, end, grid_sno, now):
    """compute(), using cached results for finished hours (their day's measured history is complete)."""
    start, end = int(start) // HOUR * HOUR, -(-int(end) // HOUR) * HOUR
    final_until = min(store.complete_until() or 0, now - HOUR)
    out = {}
    for h, sno, data in store._conn().execute(
            "SELECT hour, sno, data FROM signal_hours WHERE hour >= ? AND hour < ? AND grid = ?",
            (start, min(end, final_until), str(grid_sno))):
        d = json.loads(data)
        if d.pop("v", None) == VERSION:
            out.setdefault(h, {})[sno] = d
    missing = [h for h in range(start, end, HOUR) if h not in out and h < now]
    runs, run = [], []
    for h in missing:
        if run and h != run[-1] + HOUR:
            runs.append(run)
            run = []
        run.append(h)
    if run:
        runs.append(run)
    chunks = [r[i:i + 24] for r in runs for i in range(0, len(r), 24)]      # a day at a time keeps memory small
    for r in chunks:
        got = compute(store, r[0], r[-1] + HOUR, grid_sno)
        out.update(got)
        rows = [(h, sno, str(grid_sno), json.dumps({**c, "v": VERSION})) for h, per in got.items()
                if h + HOUR <= final_until for sno, c in per.items()]
        rows += [(h, "", str(grid_sno), json.dumps({"v": VERSION})) for h, per in got.items()
                 if h + HOUR <= final_until and not per]
        if rows:
            with store._conn() as c:
                c.executemany("INSERT OR REPLACE INTO signal_hours VALUES (?, ?, ?, ?)", rows)
    for per in out.values():
        per.pop("", None)
    return out


def _sum(hourly, sno, hs):
    tot = _empty()
    for h in hs:
        c = hourly.get(h, {}).get(sno)
        if not c:
            continue
        for k in tot:
            tot[k] = tot[k] + c.get(k, tot[k] * 0)
    return tot


def summary(tot):
    """Readable metrics from summed counts."""
    iv = sorted(tot["intervals"])
    p_hours = tot["powered"] / 60
    return {
        "powered_h": p_hours,
        "hit": tot["heard"] / tot["powered"] if tot["powered"] else None,
        "rate": tot["reports"] / tot["powered"] if tot["powered"] else None,
        "median": median(iv) if iv else None,
        "p95": iv[min(len(iv) - 1, int(math.ceil(0.95 * len(iv))) - 1)] if iv else None,
        "silences": tot["silences"],
        "silence_rate": tot["silences"] / p_hours if p_hours >= 0.25 else None,
    }


def rate_ci(k, n, eff=4):
    """Approximate 95% interval for a rate of k reports in n minutes. Neighbouring minutes are correlated, so
    the variance is inflated by a rough design effect `eff`, which widens the interval."""
    if not n:
        return None
    r = k / n
    h = 1.96 * math.sqrt(max(k, 1) * eff) / n
    return max(0.0, r - h), r + h


# Interference rows: (state, label, baseline state, baseline label).
INTERFERENCE = (("eddi", "Immersion heater on", "idle", "Heater and charger off"),
                ("zappi", "Car charging", "idle", "Heater and charger off"),
                ("bchg", "Battery charging", "bidle", "Battery idle"),
                ("bdis", "Battery discharging", "bidle", "Battery idle"),
                ("sun", "Solar generating", "dark", "No solar"))


def interference(hourly, snos, hs):
    """Reports per powered minute while each thing was running (the immersion heater, the car charger, the battery
    charging or discharging, solar generating) against minutes when it wasn't, per Harvi. The battery and solar
    rows only appear once there's FusionSolar data for the range."""
    out = []
    for sno in snos:
        t = _sum(hourly, sno, hs)
        rows = []
        for key, label, base, base_label in INTERFERENCE:
            if key in ("bchg", "bdis", "sun") and not t["hw"]:
                continue
            on_p, on_r, off_p, off_r = t[f"{key}_p"], t[f"{key}_r"], t[f"{base}_p"], t[f"{base}_r"]
            if not on_p:
                rows.append({"label": label, "base": base_label, "on": None})
                continue
            on, off = on_r / on_p, (off_r / off_p if off_p else None)
            ci_on, ci_off = rate_ci(on_r, on_p), rate_ci(off_r, off_p)
            verdict = "Not enough data yet"
            if on_p >= 60 and off_p >= 60 and ci_on and ci_off:
                if ci_on[1] < ci_off[0]:
                    verdict = "Fewer reports get through while it's on: points to interference"
                elif ci_on[0] > ci_off[1]:
                    verdict = "More reports get through while it's on"
                else:
                    verdict = "No clear difference"
            rows.append({"label": label, "base": base_label, "on": on, "on_p": on_p, "off": off, "off_p": off_p,
                         "ci_on": ci_on, "ci_off": ci_off, "verdict": verdict})
        out.append({"sno": sno, "rows": rows})
    return out


def _hour_values(hourly, sno, hs):
    """Per clock hour with enough powered minutes: (hour, reports per powered minute, silences per powered hour)."""
    vals = []
    for h in hs:
        c = hourly.get(h, {}).get(sno)
        if c and c["powered"] >= MIN_HOUR_MINUTES:
            vals.append((h, c.get("reports", 0) / c["powered"], c["silences"] / (c["powered"] / 60)))
    return vals


def _t95(df):
    """Two-sided 95% Student t quantile (approximate for in-between df)."""
    table = {1: 12.71, 2: 4.30, 3: 3.18, 4: 2.78, 5: 2.57, 6: 2.45, 7: 2.36, 8: 2.31, 9: 2.26, 10: 2.23,
             12: 2.18, 15: 2.13, 20: 2.09, 30: 2.04, 60: 2.00, 120: 1.98}
    if df >= 120:
        return 1.96
    return table[min(k for k in table if k >= df)] if df > 1 else 12.71


def welch(a, b):
    """(mean b - mean a, half-width of an approximate 95% interval), or None."""
    if len(a) < 3 or len(b) < 3:
        return None
    d = mean(b) - mean(a)
    se = math.sqrt(variance(a) / len(a) + variance(b) / len(b))
    n = min(len(a), len(b))
    t = 1.96 if n >= 30 else {3: 4.30, 4: 3.18, 5: 2.78, 6: 2.57, 7: 2.45, 8: 2.36, 9: 2.31}.get(n, 2.2 if n < 15 else 2.1)
    return d, t * se


MIN_MATCHED_GROUPS = 3   # hours of the day seen on both sides before a like-for-like comparison is used


def matched(a, b):
    """Like-for-like difference: a and b are [(group, value)] (the group is the hour of the day). Within each
    group seen on both sides the difference of the means is taken; they're pooled, weighting each by how many
    hours it has, with a 95% interval from the scatter within groups. Returns (difference, half-width, mean of
    a over the matched groups, hours of a used, hours of b used), or None with too little to go on."""
    ga, gb = {}, {}
    for g, v in a:
        ga.setdefault(g, []).append(v)
    for g, v in b:
        gb.setdefault(g, []).append(v)
    both = [g for g in ga if g in gb]
    if len(both) < MIN_MATCHED_GROUPS:
        return None
    sw = sd = sbase = ss = 0.0
    n = 0
    for g in both:
        xa, xb = ga[g], gb[g]
        ma, mb = mean(xa), mean(xb)
        w = 1 / (1 / len(xa) + 1 / len(xb))
        sw, sd, sbase = sw + w, sd + w * (mb - ma), sbase + w * ma
        ss += sum((x - ma) ** 2 for x in xa) + sum((x - mb) ** 2 for x in xb)
        n += len(xa) + len(xb)
    df = n - 2 * len(both)
    if df < 3:
        return None
    sigma = math.sqrt(ss / df)
    return (sd / sw, _t95(df) * sigma / math.sqrt(sw), sbase / sw,
            sum(len(ga[g]) for g in both), sum(len(gb[g]) for g in both))


def compare(hourly, snos, before_hs, after_hs, tz=None):
    """Before vs after a change, per Harvi. With tz, each local hour of the day is compared like for like
    (see matched()); otherwise, or with too few matching hours, the plain hourly means (Welch)."""
    def hod(h):
        return datetime.fromtimestamp(h, tz).hour if tz else None

    out = []
    for sno in snos:
        a, b = _hour_values(hourly, sno, before_hs), _hour_values(hourly, sno, after_hs)
        sa, sb = summary(_sum(hourly, sno, before_hs)), summary(_sum(hourly, sno, after_hs))
        m = matched([(hod(h), r) for h, r, _ in a], [(hod(h), r) for h, r, _ in b]) if tz else None
        if m:
            ms = matched([(hod(h), x) for h, _, x in a], [(hod(h), x) for h, _, x in b])
            rate, sil, base, method = m[:2], ms[:2] if ms else None, m[2], "matched"
            used = (m[3], m[4])
        else:
            rate = welch([x[1] for x in a], [x[1] for x in b])
            sil = welch([x[2] for x in a], [x[2] for x in b])
            base, method, used = sa["rate"], "plain", (len(a), len(b))
        if rate is None:
            verdict, tone = "Not enough data yet", "none"
        elif rate[0] - rate[1] > 0:
            verdict, tone = "Better: more reports getting through", "good"
        elif rate[0] + rate[1] < 0:
            verdict, tone = "Worse: fewer reports getting through", "bad"
        else:
            verdict, tone = "No clear change yet", "none"
        pct = None
        if rate and base:
            pct = (100 * rate[0] / base, 100 * rate[1] / base)
        out.append({"sno": sno, "before": sa, "after": sb, "hours_before": len(a), "hours_after": len(b),
                    "rate_diff": rate, "rate_pct": pct, "silence_diff": sil, "verdict": verdict, "tone": tone,
                    "method": method, "matched_before": used[0], "matched_after": used[1]})
    return out


def heatmap(hourly, sno, days, tz):
    """Reports per powered minute for each local hour of each day: [{"date", "cells": [value or None] * 24,
    "powered": [minutes] * 24}], plus a final row "avg" averaging each hour over the days (hour-weighted)."""
    rows, sums = [], [[0, 0] for _ in range(24)]
    for d in days:
        cells, powered = [None] * 24, [0] * 24
        for h in range(int(d["a"]) // HOUR * HOUR, int(d["b"]), HOUR):
            c = hourly.get(h, {}).get(sno)
            if not c or h < d["a"]:
                continue
            k = datetime.fromtimestamp(h, tz).hour
            powered[k] += c["powered"]
            if c["powered"] >= MIN_HOUR_MINUTES:
                cells[k] = c["reports"] / c["powered"]
                sums[k][0] += cells[k]
                sums[k][1] += 1
        rows.append({"date": d["date"], "cells": cells, "powered": powered})
    avg = [s / n if n else None for s, n in sums]
    return rows, avg


# -- quick A/B tests ------------------------------------------------------------------------------------------
# Two setups (A and B, e.g. two antenna positions) are swapped back and forth every 20-30 minutes over an
# evening. Reception wanders by about 15-25% from one half hour to the next whatever you do, and longer blocks
# don't average that away, so the test relies on many swaps instead: each swap compares the blocks just before
# and after it, and slow drift cancels because every block is compared with its neighbours on both sides.
AB_SETTLE_S = 180         # ignore the first minutes after each swap (moving the antenna interrupts the signal)
AB_MIN_BLOCK_MIN = 8      # a block needs this many powered minutes to count
AB_TARGET = 0.10          # "swaps needed" aims for a 95% range of +-10% of A's rate


def minute_counts(store, start, end, grid_sno):
    """{sno: {minute start: reports}} for every powered minute in [start, end)."""
    out = {}
    compute(store, start, end, grid_sno, minutes_out=out)
    per = {}
    for (sno, m), got in out.items():
        if start <= m and m + 60 <= end:
            per.setdefault(sno, {})[m] = got
    return per


def ab_blocks(minutes, switches, end, settle=AB_SETTLE_S):
    """Split one Harvi's {minute: reports} into blocks between switches [(ts, arm)], skipping `settle` seconds
    after each. -> [{arm, start, end, powered, reports, rate}]"""
    blocks = []
    for i, (ts, arm) in enumerate(switches):
        b1 = switches[i + 1][0] if i + 1 < len(switches) else end
        b0 = min(ts + settle, b1)
        ms = [m for m in minutes if b0 <= m and m + 60 <= b1]
        reports = sum(minutes[m] for m in ms)
        blocks.append({"arm": arm, "start": ts, "from": b0, "end": b1, "powered": len(ms), "reports": reports,
                       "rate": reports / len(ms) if ms else None})
    return blocks


def ab_compare(blocks, min_minutes=AB_MIN_BLOCK_MIN):
    """B against A from alternating blocks. Every neighbouring pair of usable blocks with different setups gives
    one difference (B - A); the estimate is their mean, so each block is compared with the blocks either side
    of it and steady drift cancels. The 95% range comes from how much blocks of the same setup vary from one
    to the next (a cautious measure, as it includes any drift between them)."""
    used = [b for b in blocks if b["powered"] >= min_minutes]
    a = [b for b in used if b["arm"] == "a"]
    b_ = [b for b in used if b["arm"] == "b"]
    a_rate = sum(x["reports"] for x in a) / sum(x["powered"] for x in a) if a else None
    b_rate = sum(x["reports"] for x in b_) / sum(x["powered"] for x in b_) if b_ else None
    out = {"a_rate": a_rate, "b_rate": b_rate, "a_blocks": len(a), "b_blocks": len(b_), "swaps": 0,
           "diff": None, "half": None, "pct": None, "needed": None, "verdict": "Not enough data yet",
           "tone": "none"}
    weights = [0] * len(used)
    diffs = []
    for i in range(len(used) - 1):
        x, y = used[i], used[i + 1]
        if x["arm"] == y["arm"]:
            continue
        bb, aa = (y, x) if y["arm"] == "b" else (x, y)
        diffs.append(bb["rate"] - aa["rate"])
        weights[i] += 1
        weights[i + 1] += 1
    out["swaps"] = len(diffs)
    if not diffs:
        return out
    n = len(diffs)
    out["diff"] = d = mean(diffs)
    # block-to-block scatter within each setup
    sq, k = 0.0, 0
    for arm in ("a", "b"):
        rs = [x["rate"] for x in used if x["arm"] == arm]
        for r0, r1 in zip(rs, rs[1:]):
            sq += (r1 - r0) ** 2 / 2
            k += 1
    if a_rate:
        out["pct"] = 100 * d / a_rate
    if k < 2 or not a_rate:
        return out
    sigma = math.sqrt(sq / k)
    out["half"] = half = _t95(k) * sigma * math.sqrt(sum(w * w for w in weights)) / n
    out["half_pct"] = 100 * half / a_rate
    # a long alternating run has each block in two differences, so the range shrinks as 2 sigma / sqrt(swaps)
    out["needed"] = math.ceil((1.96 * 2 * sigma / (AB_TARGET * a_rate)) ** 2)
    if d - half > 0:
        out["verdict"], out["tone"] = "B is better: more reports getting through", "good"
    elif d + half < 0:
        out["verdict"], out["tone"] = "A is better: fewer reports get through with B", "bad"
    else:
        out["verdict"] = "No clear difference yet"
    return out
