"""
Tracker — smoothing pipeline
--------------------------------------
Fetches poll data from Google Sheets, runs kernel LOESS smoothing,
outputs a JSON file for the Datawrapper line chart and a CSV for the bar chart.

Supports optional subgroup column — if config contains "subgroupColumn" and
"subgroups", the pipeline runs separately for each subgroup and produces
separate output files per subgroup.

Usage:
    python pipeline/smooth.py [--config config.json] [--push-to-datawrapper]

Dependencies:
    pip install requests numpy
"""

import argparse
import csv
import io
import json
import math
import os
import sys
from collections import defaultdict
from datetime import datetime, timedelta

import numpy as np
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------


def get_session():
    """Requests session with retry logic for flaky external URLs."""
    session = requests.Session()
    retries = Retry(
        total=3,
        backoff_factor=2,
        status_forcelist=[500, 502, 503, 504],
        allowed_methods=["GET"]
    )
    session.mount("https://", HTTPAdapter(max_retries=retries))
    session.mount("http://",  HTTPAdapter(max_retries=retries))
    return session


def parse_args():
    p = argparse.ArgumentParser(description="Smoothing pipeline")
    p.add_argument("--config", default="config.json", help="Path to config.json")
    p.add_argument("--push-to-datawrapper", action="store_true",
                   help="Push outputs to Datawrapper via API (requires DATAWRAPPER_TOKEN env var)")
    p.add_argument("--sync-colours", action="store_true",
                   help="Also set Datawrapper party colours from the central style guide "
                        "(glasgow46239.github.io/style). Off by default.")
    return p.parse_args()

# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------

SMOOTH_KEYS = ("bandwidthDays", "minPollsInWindow", "marginOfError", "pollsterAlpha", "bootstrapMode",
               "houseWindowDays", "houseShrink")
CENTRAL_SMOOTHING = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                 "config", "smoothing.json")


def load_config(path):
    """Read a tracker config and fill in its smoothing settings from
    config/smoothing.json (bandwidths etc. live there, not in each tracker)."""
    with open(path) as f:
        config = json.load(f)
    if not os.path.exists(CENTRAL_SMOOTHING):
        return config
    with open(CENTRAL_SMOOTHING) as f:
        central = json.load(f)
    tid = os.path.basename(os.path.dirname(os.path.abspath(path)))
    t = dict(central.get("defaults", {}))
    t.update(central.get("trackers", {}).get(tid, {}))
    sm = config.setdefault("smoothing", {})
    for k, v in t.items():
        if k not in ("subgroups", "breaks"):
            sm.setdefault(k, v)
    # Election/leader "breaks" (date, label, and optional per-break bandwidthDays,
    # minPollsInWindow, pollsterAlpha) live in config/smoothing.json and win over any in the tracker config
    if "breaks" in t:
        config["breaks"] = t["breaks"]
    for sg in config.get("subgroups", []):
        over = t.get("subgroups", {}).get(sg["value"], {})
        for k in SMOOTH_KEYS:
            if k in over:
                sg[k] = over[k]
    return config

# ---------------------------------------------------------------------------
# Data fetching & parsing
# ---------------------------------------------------------------------------

def parse_date(s):
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%b-%Y"):
        try:
            return datetime.strptime(s.strip(), fmt)
        except ValueError:
            continue
    raise ValueError(f"Unrecognised date format: {s}")

def should_skip(pollster, skip_patterns):
    for pat in skip_patterns:
        if pat.lower() in pollster.lower():
            return True
    return False

_OPTION_ALIASES = {"reform": "ref", "ukip": "ukip", "ldem": "ldem", "libdem": "ldem",
                   "plaid": "pc", "restore": "rtr", "other": "oth"}


def fetch_polls_long(config):
    """Read a long-format CSV (date, pollster, sample, option, value, ...)
    built by the parser repo, and pivot it into the same poll dicts the
    Google-Sheets path produces.  Config: "dataSource": {"type": "long_csv",
    "path": "data/ldr_davey.csv"} (path relative to the repo root). Optional "aliases" map a
    parser option to a series name: {"remain / rejoin": "remain"}."""
    src           = config["dataSource"]
    skip_patterns = config.get("skipPollsterPatterns", [])
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, src["path"])
    print(f"Reading long-format data from: {path}")
    since = src.get("since")
    want = {}
    for party in config["parties"]:
        n = party["name"].lower()
        want[_OPTION_ALIASES.get(n, n)] = party["name"]
    grouped = {}
    with open(path, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if should_skip(r["pollster"], skip_patterns):
                continue
            if since and r["date"] < since:
                continue
            o = r["option"].lower()
            o = src.get("aliases", {}).get(o, _OPTION_ALIASES.get(o, o))
            if o not in want:
                continue
            key = (r["date"], r["pollster"], r["sample"].strip().lower())
            try:
                grouped.setdefault(key, {})[want[o]] = float(r["value"])
            except ValueError:
                pass
    polls = []
    for (d, pollster, sample), vals in grouped.items():
        polls.append({"date": parse_date(d), "pollster": pollster, "subgroup": sample,
                      "values": {p["name"]: vals.get(p["name"]) for p in config["parties"]}})
    polls.sort(key=lambda p: p["date"])
    print(f"Loaded {len(polls)} polls from long-format data")
    return polls


def fetch_polls(config):
    polls = _fetch_polls_raw(config)
    if config.get("smoothing", {}).get("dedupeExact", True):
        seen, unique, dropped = set(), [], 0
        for p in polls:
            key = (p["date"], p["pollster"].lower(), p["subgroup"],
                   tuple(sorted((k, v) for k, v in p["values"].items())))
            if key in seen:
                dropped += 1
                continue
            seen.add(key)
            unique.append(p)
        if dropped:
            print(f"  Removed {dropped} exact duplicate rows (same date, pollster, subgroup and figures)")
        polls = unique
    return polls

def _fetch_polls_raw(config):
    if config.get("dataSource"):
        return fetch_polls_long(config)
    url           = config["dataUrl"]
    skip_patterns = config.get("skipPollsterPatterns", [])
    parties       = config["parties"]
    subgroup_col  = config.get("subgroupColumn")

    print(f"Fetching data from: {url}")
    resp = get_session().get(url, timeout=60)
    resp.raise_for_status()

    reader = csv.reader(io.StringIO(resp.text))
    rows   = list(reader)

    header_idx = 0
    for i, row in enumerate(rows):
        if row and row[0].strip().lower() == "date":
            header_idx = i
            break

    polls = []
    for row in rows[header_idx + 1:]:
        if not row or not row[0].strip():
            continue
        try:
            date = parse_date(row[0])
        except ValueError:
            continue

        pollster = row[1].strip() if len(row) > 1 else ""
        if should_skip(pollster, skip_patterns):
            continue

        subgroup = None
        if subgroup_col is not None:
            subgroup = row[subgroup_col].strip().lower() if subgroup_col < len(row) else ""

        entry = {"date": date, "pollster": pollster, "subgroup": subgroup, "values": {}}
        for party in parties:
            col = party["col"]
            try:
                raw = row[col].strip() if col < len(row) else ""
                val = float(raw) if raw else None
            except ValueError:
                val = None
            entry["values"][party["name"]] = val

        polls.append(entry)

    polls.sort(key=lambda p: p["date"])
    print(f"Loaded {len(polls)} polls (after skipping reference rows)")
    return polls

def filter_polls_by_subgroup(polls, subgroup_value):
    """Return only polls matching a given subgroup value (case-insensitive)."""
    return [p for p in polls if p["subgroup"] == subgroup_value.lower()]

# ---------------------------------------------------------------------------
# Kernel LOESS (Tricube, fixed day bandwidth)
# ---------------------------------------------------------------------------

def tricube_weight(u):
    if abs(u) >= 1:
        return 0.0
    return (1 - abs(u) ** 3) ** 3

def _estimate(nearby, t, bw, linear, alpha=0.0):
    """Weighted local mean, or a local-linear fit (slope ridge-shrunk toward 0
    so sparse windows cannot extrapolate wildly)."""
    ws = [tricube_weight((d[0] - t) / bw) for d in nearby]
    if alpha > 0:
        # pollster-aware damping: a pollster's weights are divided by its total^alpha
        tot = {}
        for w, d in zip(ws, nearby):
            tot[d[2]] = tot.get(d[2], 0.0) + w
        ws = [w / (tot[d[2]] ** alpha) if tot[d[2]] > 0 else 0.0 for w, d in zip(ws, nearby)]
    nearby = [(d[0], d[1]) for d in nearby]
    w_sum = sum(ws)
    if w_sum <= 0:
        return None
    xs = [tx - t for tx, _ in nearby]
    if linear and len(nearby) >= 3 and (min(xs) < 0 < max(xs) or len(nearby) >= 4) \
            and max(xs) > min(xs):
        sx  = sum(w * x for w, x in zip(ws, xs))
        sxx = sum(w * x * x for w, x in zip(ws, xs))
        sy  = sum(w * y for w, (_, y) in zip(ws, nearby))
        sxy = sum(w * x * y for w, x, (_, y) in zip(ws, xs, nearby))
        det = w_sum * (sxx + SLOPE_RIDGE) - sx * sx
        if abs(det) > 1e-9:
            return round((sy * (sxx + SLOPE_RIDGE) - sx * sxy) / det, 2)
    return round(sum(w * y for w, (_, y) in zip(ws, nearby)) / w_sum, 2)



def _arrays(data_points):
    """Polls as arrays sorted by date, so each window is a slice (same results as scanning lists)."""
    pts = sorted(data_points, key=lambda d: d[0])
    codes = {}
    return (np.array([d[0] for d in pts], dtype=float),
            np.array([d[1] for d in pts], dtype=float),
            np.array([codes.setdefault(d[2], len(codes)) for d in pts], dtype=np.int64))


def _window(A, t, bw):
    ts = A[0]
    return int(np.searchsorted(ts, t - bw, "left")), int(np.searchsorted(ts, t + bw, "right"))


def _estimate_arr(A, lo, hi, t, bw, linear, alpha=0.0):
    """_estimate on the slice lo:hi of _arrays() output."""
    ts, ys, pid = A[0][lo:hi], A[1][lo:hi], A[2][lo:hi]
    xs = ts - t
    u = np.abs(xs) / bw
    ws = np.where(u < 1, (1 - u ** 3) ** 3, 0.0)
    if alpha > 0:
        tot = np.bincount(pid, weights=ws)[pid]
        with np.errstate(divide="ignore", invalid="ignore"):
            ws = np.where(tot > 0, ws / tot ** alpha, 0.0)
    w_sum = ws.sum()
    if w_sum <= 0:
        return None
    n = len(xs)
    if linear and n >= 3 and (xs.min() < 0 < xs.max() or n >= 4) and xs.max() > xs.min():
        sx, sxx = (ws * xs).sum(), (ws * xs * xs).sum()
        sy, sxy = (ws * ys).sum(), (ws * xs * ys).sum()
        det = w_sum * (sxx + SLOPE_RIDGE) - sx * sx
        if abs(det) > 1e-9:
            return round(float((sy * (sxx + SLOPE_RIDGE) - sx * sxy) / det), 2)
    return round(float((ws * ys).sum() / w_sum), 2)



def _loess_many(A, t_values, bw, min_polls, linear, alpha=0.0):
    """_estimate_arr for every t at once (one padded matrix of windows). Returns (values, counts)."""
    ts, ys, pid = A
    T = np.asarray(t_values, dtype=float)
    if len(T) == 0 or len(ts) == 0:
        return [None] * len(T), np.zeros(len(T), int)
    lo = np.searchsorted(ts, T - bw, "left"); hi = np.searchsorted(ts, T + bw, "right")
    n = hi - lo
    W = int(n.max())
    if W == 0:
        return [None] * len(T), n
    idx = lo[:, None] + np.arange(W)[None, :]
    valid = idx < hi[:, None]
    idx = np.minimum(idx, len(ts) - 1)
    xs = np.where(valid, ts[idx] - T[:, None], 0.0)
    yv = np.where(valid, ys[idx], 0.0)
    u = np.abs(xs) / bw
    ws = np.where(valid & (u < 1), (1 - u ** 3) ** 3, 0.0)
    if alpha > 0:
        P = int(pid.max()) + 1
        key = np.arange(len(T))[:, None] * P + pid[idx]
        tot = np.bincount(key.ravel(), weights=ws.ravel(), minlength=len(T) * P)[key]
        with np.errstate(divide="ignore", invalid="ignore"):
            ws = np.where(tot > 0, ws / tot ** alpha, 0.0)
    w_sum = ws.sum(1)
    with np.errstate(divide="ignore", invalid="ignore"):
        mean = (ws * yv).sum(1) / w_sum
        out = mean
        if linear:
            xmin = np.where(valid, xs, np.inf).min(1); xmax = np.where(valid, xs, -np.inf).max(1)
            sx, sxx = (ws * xs).sum(1), (ws * xs * xs).sum(1)
            sy, sxy = (ws * yv).sum(1), (ws * xs * yv).sum(1)
            det = w_sum * (sxx + SLOPE_RIDGE) - sx * sx
            use = (n >= 3) & (((xmin < 0) & (0 < xmax)) | (n >= 4)) & (xmax > xmin) & (np.abs(det) > 1e-9)
            out = np.where(use, (sy * (sxx + SLOPE_RIDGE) - sx * sxy) / det, mean)
    ok = (n >= max(min_polls, 1)) & (w_sum > 0)
    return [round(float(v), 2) if k else None for v, k in zip(out, ok)], n


SLOPE_RIDGE = 60.0


def _in_gap(ts_sorted, t, max_gap):
    """True when the polls either side of t are more than max_gap days apart."""
    if not max_gap:
        return False
    import bisect
    i = bisect.bisect_left(ts_sorted, t)
    if i < len(ts_sorted) and ts_sorted[i] == t:
        return False
    if i == 0 or i == len(ts_sorted):
        return False
    return ts_sorted[i] - ts_sorted[i - 1] > max_gap


def house_adjust(pts, bw, min_polls, linear, alpha, window, shrink=4.0, label=""):
    """Rolling house effects: take out each pollster's CURRENT lean, measured only from its own polls
    within +/-window days, against the average of everyone else's.

    1. Each poll's residual is its distance from the average of the other pollsters' polls.
    2. A poll's house effect is the tricube-weighted mean of the SAME pollster's other residuals
       within the window, shrunk toward 0 (shrink = how many polls' worth of 'no lean' is assumed;
       one or two polls barely move it).
    3. That effect is subtracted and the average re-fitted. A pollster polling alone has nothing to be
       compared with, so it gets no adjustment; a lean from years ago never carries forward.
    Returns new points; the dots on the chart keep the published figures."""
    if not window or len(pts) < 3:
        return pts
    # residual of each poll against the average of the OTHER pollsters at that date (so a pollster
    # that has the field to itself for a while does not become its own yardstick)
    by_p = {}
    for name in {d[2] for d in pts}:
        own = [d for d in pts if d[2] == name]
        others = [d for d in pts if d[2] != name]
        if not others:
            continue
        m = kernel_loess_simple(others, bw, max(1, min_polls), [d[0] for d in own], linear=linear, alpha=alpha)
        by_p[name] = [(d[0], d[1] - mi) for d, mi in zip(own, m) if mi is not None]
    arr = {p: (np.array([r[0] for r in v], float), np.array([r[1] for r in v], float))
           for p, v in by_p.items()}
    out, latest = [], {}
    for t, y, p in pts:
        h = 0.0
        if p in arr:
            tj, rj = arr[p]
            u = np.abs(tj - t) / window
            w = np.where((u < 1) & (tj != t), (1 - u ** 3) ** 3, 0.0)
            den = w.sum()
            if den > 0:
                h = float((w * rj).sum() / (den + shrink))
        out.append((t, y - h, p))
        if t >= latest.get(p, (-1, 0))[0]:
            latest[p] = (t, h)
    big = sorted(((abs(h), p, h) for p, (t, h) in latest.items() if abs(h) >= 0.5), reverse=True)[:4]
    if big:
        print(f"    House effects{(' ' + label) if label else ''} (latest, points): "
              + ", ".join(f"{p} {h:+.1f}" for _, p, h in big))
    return out


def kernel_loess(data_points, bandwidth_days, min_polls, step_days=1,
                 linear=False, max_gap=None, alpha=0.0):
    if not data_points:
        return []
    bw = bandwidth_days
    A = _arrays(data_points)
    ts_sorted = A[0].tolist()
    grid = []
    t = ts_sorted[0]
    while t <= ts_sorted[-1]:
        grid.append(t); t += step_days
    vals, n = _loess_many(A, grid, bw, min_polls, linear, alpha)
    G = np.asarray(grid, float)
    wide = np.searchsorted(A[0], G + bw * 1.8, "right") - np.searchsorted(A[0], G - bw * 1.8, "left")
    results = []
    for k, t in enumerate(grid):
        if n[k] < min_polls or _in_gap(ts_sorted, t, max_gap):
            results.append((t, None, False))
        else:
            results.append((t, vals[k], bool(wide[k] < min_polls * 2)))
    return results

def kernel_loess_simple(data_points, bandwidth_days, min_polls, t_values, linear=False, alpha=0.0):
    return _loess_many(_arrays(data_points), t_values, bandwidth_days, min_polls, linear, alpha)[0]

def bootstrap_ci(data_points, bandwidth_days, min_polls, t_values,
                 n_boot=200, ci_low=5, ci_high=95, margin_of_error=0, linear=False,
                 alpha=0.0, mode="poll"):
    if len(data_points) < min_polls:
        return [None] * len(t_values), [None] * len(t_values)
    rng = np.random.default_rng(42)
    by_pollster = {}
    for d in data_points:
        by_pollster.setdefault(d[2], []).append(d)
    names = list(by_pollster)
    boot_results = []
    for _ in range(n_boot):
        if mode == "pollster" and len(names) > 1:
            # resample whole pollsters: their polls are not independent
            picks = rng.integers(0, len(names), size=len(names))
            resampled = []
            for k, pi in enumerate(picks):
                resampled += [(t, y, f"{names[pi]}#{k}") for t, y, _ in by_pollster[names[pi]]]
        else:
            idx = rng.integers(0, len(data_points), size=len(data_points))
            resampled = [data_points[i] for i in idx]
        # Apply margin of error jitter if specified
        if margin_of_error > 0:
            jitter = rng.normal(0, margin_of_error, size=len(resampled))
            resampled = [(t, y + jitter[i], pl) for i, (t, y, pl) in enumerate(resampled)]
        boot_results.append(
            kernel_loess_simple(resampled, bandwidth_days, min_polls, t_values,
                                linear=linear, alpha=alpha)
        )
    arr = np.array([[v if v is not None else np.nan for v in row]
                    for row in boot_results])
    lows, highs = [], []
    for col_idx in range(len(t_values)):
        col   = arr[:, col_idx]
        valid = col[~np.isnan(col)]
        if len(valid) < min_polls:
            lows.append(None); highs.append(None)
        else:
            lows.append(round(float(np.percentile(valid, ci_low)), 2))
            highs.append(round(float(np.percentile(valid, ci_high)), 2))
    return lows, highs

def log_pollster_mix(polls, bw, label=""):
    """Diagnostic: who dominates overall and in the latest window."""
    if not polls:
        return
    from collections import Counter
    tot = Counter(p["pollster"] for p in polls)
    last = days_since_epoch(polls[-1]["date"])
    recent = Counter(p["pollster"] for p in polls
                     if last - days_since_epoch(p["date"]) <= bw)
    n, nr = len(polls), sum(recent.values())
    print(f"  Pollster mix {label}: {n} polls, {len(tot)} pollsters")
    for name, c in tot.most_common(6):
        r = recent.get(name, 0)
        print(f"    {name[:28]:28s} all: {c:4d} ({100*c/n:4.1f}%)   latest {bw}d: {r:3d}"
              + (f" ({100*r/nr:4.1f}%)" if nr else ""))

def days_since_epoch(dt):
    return (dt - datetime(1970, 1, 1)).days

def epoch_to_date_str(d):
    return (datetime(1970, 1, 1) + timedelta(days=int(d))).strftime("%Y-%m-%d")

# ---------------------------------------------------------------------------
# Headline generation
# ---------------------------------------------------------------------------

def generate_headline(polls, config, latest_smooth, subgroup_label=None):
    if not polls:
        return "", ""

    latest_poll = polls[-1]
    latest_date = latest_poll["date"].strftime("%-d %B %Y")
    pollster    = latest_poll["pollster"]

    party_vals = {
        p: latest_poll["values"].get(p)
        for p in [pt["name"] for pt in config["parties"] if pt["includeInLine"]]
        if latest_poll["values"].get(p) is not None
    }
    if not party_vals:
        return "", ""

    leader     = max(party_vals, key=party_vals.get)
    leader_val = party_vals[leader]

    ref          = config.get("referenceElection", {})
    ref_results  = ref.get("results", {})
    ref_label    = ref.get("label", "last election")
    ref_leader_val = ref_results.get(leader)
    change_str   = ""
    if ref_leader_val is not None:
        change    = round(leader_val - ref_leader_val, 1)
        direction = "up" if change > 0 else "down"
        change_str = f", {direction} {abs(change)} points since the {ref_label}"

    scope    = f" ({subgroup_label})" if subgroup_label else ""
    headline = f"{leader} lead{scope} at {leader_val}%{change_str}"

    intro = (
        f"Latest poll: {pollster} · {latest_date} · "
        + " · ".join(f"{p} {v}%" for p, v in sorted(party_vals.items(), key=lambda x: -x[1]))
    )

    return headline, intro

# ---------------------------------------------------------------------------
# Core build functions (operate on a filtered poll list)
# ---------------------------------------------------------------------------

OVERALL = "overall"
LINK_LEAN_DAYS = 120        # a poll with no GB figure borrows its pollster's lean from this window


def link_to_overall(polls, overall_polls, overall_json, config):
    """Tie a subsample to the GB-wide line (settings: "linkToOverall").

    Few pollsters publish every breakdown, so a subsample's own average takes on the lean of those that do.
    Before smoothing, each poll's subsample figure moves by the gap between that poll's own GB figure and
    our GB line on the day: a poll with Davey 5 points above the line has all its groups lowered by 5. The
    gaps between groups inside a poll stay as published.

    * A poll with no GB figure within 3 days uses its pollster's average gap over +/-120 days, shrunk
      toward 0 when there are few; with none to go on it stays as published.
    * B.E.N.M.A. rows (election results, not polls) are never moved.
    Returns new polls for the fit; the published figures are untouched."""
    breaks = sorted(days_since_epoch(datetime.strptime(b["date"].strip(), "%d/%m/%Y"))
                    for b in config.get("breaks", []))
    seg = lambda t: int(np.searchsorted(breaks, t, "right"))

    lines = {}                      # (party, segment) -> days, values of the GB line
    for pts in overall_json["series"].values():
        for q in pts:
            if q["value"] is not None:
                lines.setdefault((q["party"], seg(q["t"])), []).append((q["t"], q["value"]))
    lines = {k: tuple(np.array(a, float) for a in zip(*sorted(v))) for k, v in lines.items()}

    def gb(party, t):
        """The GB line on day t, or at its nearest day up to 10 days away on the same side of a break."""
        if (party, seg(t)) not in lines:
            return None
        ts, vs = lines[party, seg(t)]
        i = int(np.abs(ts - t).argmin())
        return float(vs[i]) if abs(ts[i] - t) <= 10 else None

    gaps = {}                       # (party, pollster) -> days, that pollster's GB figure minus the GB line
    for p in overall_polls:
        t = days_since_epoch(p["date"])
        for party, v in p["values"].items():
            h = gb(party, t) if v is not None else None
            if h is not None:
                gaps.setdefault((party, p["pollster"]), []).append((t, v - h, v))
    gaps = {k: tuple(np.array(a, float) for a in zip(*v)) for k, v in gaps.items()}

    out, moved, borrowed = [], 0, 0
    for p in polls:
        t, vals = days_since_epoch(p["date"]), dict(p["values"])
        if not p["pollster"].upper().startswith("B.E.N.M.A"):
            for party, v in p["values"].items():
                g = gaps.get((party, p["pollster"]))
                h = gb(party, t) if v is not None and g else None
                if h is None:
                    continue
                days = np.abs(g[0] - t)
                i = int(days.argmin())
                if days[i] <= 3:
                    shift = g[2][i] - h
                    moved += 1
                else:
                    u = days / LINK_LEAN_DAYS
                    w = np.where(u < 1, (1 - u ** 3) ** 3, 0.0)
                    shift = float((w * g[1]).sum() / (w.sum() + 1))
                    borrowed += 1
                vals[party] = min(100.0, max(0.0, v - shift))
        out.append({**p, "values": vals})
    print(f"  Linked to the GB line: {moved} figures by their poll's own GB figure, {borrowed} by the pollster's lean")
    return out


def build_line_json(polls, config, subgroup_label=None, subgroup_cfg=None, fit_polls=None):
    """fit_polls: the figures to smooth when they differ from the published ones (see link_to_overall)."""
    global_bw        = config["smoothing"]["bandwidthDays"]
    global_min_polls = config["smoothing"]["minPollsInWindow"]
    n_boot           = config["smoothing"].get("bootstrapIterations", 200)
    global_moe       = config["smoothing"].get("marginOfError", 0)

    bw        = (subgroup_cfg or {}).get("bandwidthDays",    global_bw)
    min_polls = (subgroup_cfg or {}).get("minPollsInWindow", global_min_polls)
    moe       = (subgroup_cfg or {}).get("marginOfError",    global_moe)
    parties   = [p for p in config["parties"] if p["includeInLine"]]
    _sm       = config["smoothing"]
    _sg       = subgroup_cfg or {}
    alpha     = _sg.get("pollsterAlpha", _sm.get("pollsterAlpha", 0.0))
    house_w   = _sg.get("houseWindowDays", _sm.get("houseWindowDays", 0))
    house_k   = _sg.get("houseShrink", _sm.get("houseShrink", 4.0))
    boot_mode = _sg.get("bootstrapMode", _sm.get("bootstrapMode", "poll"))
    log_pollster_mix(polls, bw, subgroup_label or "")

    # Parse break dates — splits data into independent smoothed segments
    raw_breaks = config.get("breaks", [])
    break_days = sorted([
        days_since_epoch(datetime.strptime(b["date"].strip(), "%d/%m/%Y"))
        for b in raw_breaks
    ])

    def segment_pts(pts):
        """Split (t, y) points into segments at break boundaries.
        Always returns list of (seg_idx, pts) tuples."""
        if not break_days:
            return [(0, pts)]
        segments = []
        boundaries = [float("-inf")] + break_days + [float("inf")]
        for i in range(len(boundaries) - 1):
            seg = [d for d in pts if boundaries[i] <= d[0] < boundaries[i+1]]
            if seg:
                segments.append((i, seg))
        return segments

    def segment_col_name(name, seg_idx):
        """Column name for a segment — plain name if no breaks, suffixed otherwise."""
        if not break_days:
            return name
        n = len(break_days)
        if seg_idx == 0:
            label = raw_breaks[0].get("label", "break")
            return f"{name} (pre-{label})"
        elif seg_idx >= n:
            label = raw_breaks[seg_idx - 1].get("label", "break")
            return f"{name} (post-{label})"
        else:
            label = raw_breaks[seg_idx].get("label", "break")
            return f"{name} (to {label})"

    series = {}
    for party in parties:
        name = party["name"]
        all_pts = [
            (days_since_epoch(p["date"]), p["values"][name], p["pollster"])
            for p in (fit_polls or polls)
            if p["values"].get(name) is not None
        ]
        if not all_pts:
            continue

        for seg_idx, pts in segment_pts(all_pts):
            col_name = segment_col_name(name, seg_idx)

            # Per-segment bandwidth: segment 0 uses global, segment N uses break N-1's settings
            if seg_idx == 0:
                seg_bw        = bw
                seg_min_polls = min_polls
                seg_alpha     = alpha
            else:
                seg_break = raw_breaks[seg_idx - 1]
                seg_bw        = seg_break.get("bandwidthDays",    bw)
                seg_min_polls = seg_break.get("minPollsInWindow", min_polls)
                seg_alpha     = seg_break.get("pollsterAlpha", alpha)

            linear  = bool(config["smoothing"].get("localLinear", False))
            max_gap = config["smoothing"].get("maxGapDays") or None
            if house_w:
                pts = house_adjust(pts, seg_bw, seg_min_polls, linear, seg_alpha, house_w, house_k, col_name)
            smoothed = kernel_loess(pts, seg_bw, seg_min_polls, step_days=1,
                                    linear=linear, max_gap=max_gap, alpha=seg_alpha)
            t_values = [s[0] for s in smoothed]

            print(f"    Bootstrapping CI for {col_name} (alpha {seg_alpha}, bandwidth {seg_bw}d, MoE ±{moe}pt, {n_boot} iterations)...")
            lows, highs = bootstrap_ci(pts, seg_bw, seg_min_polls, t_values, n_boot=n_boot, margin_of_error=moe, linear=linear,
                                     alpha=seg_alpha, mode=boot_mode)
            lows  = [None if sm[1] is None else lo for sm, lo in zip(smoothed, lows)]
            highs = [None if sm[1] is None else hi for sm, hi in zip(smoothed, highs)]

            series[col_name] = [
                {
                    "t":      int(t),
                    "date":   epoch_to_date_str(t),
                    "value":  v,
                    "low":    lows[i],
                    "high":   highs[i],
                    "sparse": s,
                    "party":  name
                }
                for i, (t, v, s) in enumerate(smoothed)
            ]

    # Latest smoothed values — use the last segment per party (most recent)
    latest_smooth = {}
    for col_name, pts in series.items():
        non_null = [p for p in pts if p["value"] is not None]
        if non_null:
            # Use "party" field if present, else col_name (backwards compat)
            party_key = non_null[-1].get("party", col_name)
            # Only overwrite if this segment ends later
            existing = latest_smooth.get(party_key)
            if existing is None or non_null[-1]["t"] > existing["t"]:
                latest_smooth[party_key] = {"value": non_null[-1]["value"], "t": non_null[-1]["t"]}
    latest_smooth = {k: v["value"] for k, v in latest_smooth.items()}

    headline, intro = generate_headline(polls, config, latest_smooth, subgroup_label)
    latest_poll_date = polls[-1]["date"].strftime("%d-%b-%Y") if polls else ""

    raw_dots = [
        {
            "date":     p["date"].strftime("%Y-%m-%d"),
            "pollster": p["pollster"],
            "values":   {k: v for k, v in p["values"].items() if v is not None}
        }
        for p in polls
    ]

    return {
        "meta": {
            "trackerName":       config["trackerName"],
            "subgroup":          subgroup_label or "",
            "generated":         datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "bandwidthDays":     bw,
            "minPollsInWindow":  min_polls,
            "bootstrapIterations": n_boot,
            "headline":          headline,
            "intro":             intro,
            "latestSmoothed":    latest_smooth,
            "latestPollDate":    latest_poll_date,
        },
        "series":   series,
        "rawPolls": raw_dots
    }

def build_bar_csv(polls, config, subgroup_cfg=None, line_json=None):
    if not polls:
        return ""

    # Party selection: subgroup override > global includeInBar
    bar_parties_override = (subgroup_cfg or {}).get("barParties")
    if bar_parties_override:
        party_lookup = {p["name"]: p for p in config["parties"]}
        parties = [party_lookup[name] for name in bar_parties_override if name in party_lookup]
    else:
        parties = [p for p in config["parties"] if p["includeInBar"]]

    include_other = (subgroup_cfg or {}).get("barIncludeOther",
                    config.get("barIncludeOther", False))

    # Per-subgroup reference election overrides global if present
    sg_ref      = (subgroup_cfg or {}).get("referenceElection", {})
    ref_results = sg_ref.get("results") or config.get("referenceElection", {}).get("results", {})
    ref_label   = sg_ref.get("label")   or config.get("referenceElection", {}).get("label", "Reference")

    # Use latest smoothed values if available, else fall back to raw polls
    if line_json is not None:
        latest = {name: val for name, val in line_json["meta"]["latestSmoothed"].items()}
    else:
        latest = {}
        for p in reversed(polls):
            for party in parties:
                name = party["name"]
                if name not in latest and p["values"].get(name) is not None:
                    latest[name] = p["values"][name]
            if len(latest) == len(parties):
                break

    lines = [f"Party,Latest poll,{ref_label},Change"]
    for party in parties:
        name = party["name"]
        curr = latest.get(name)
        ref  = ref_results.get(name)
        if curr is None:
            continue
        if ref is not None:
            change     = round(curr - ref, 1)
            change_str = f"+{change}" if change >= 0 else str(change)
        else:
            change_str = "n/a"
            ref        = "n/a"
        lines.append(f"{name},{curr},{ref},{change_str}")

    # Other parties: 100 minus sum of bar parties only (not all parties)
    if include_other:
        curr_sum = sum(latest.get(p["name"], 0) or 0 for p in parties)
        curr_other = round(100 - curr_sum, 1)

        ref_sum = sum(ref_results.get(p["name"], 0) or 0 for p in parties
                      if ref_results.get(p["name"]) is not None)
        ref_other = round(100 - ref_sum, 1) if ref_sum > 0 else None

        if ref_other is not None:
            change     = round(curr_other - ref_other, 1)
            change_str = f"+{change}" if change >= 0 else str(change)
            lines.append(f"Other,{curr_other},{ref_other},{change_str}")
        else:
            lines.append(f"Other,{curr_other},n/a,n/a")

    return "\n".join(lines)

def build_line_csv(json_data, polls, hist_series=None, hist_polls=None):
    series      = json_data["series"]
    if not series:
        return ""

    hist_series = hist_series or {}
    hist_polls  = hist_polls  or {}

    # series keys may be suffixed (e.g. "Lab (pre-2024 election)")
    # party_names for poll dots uses the "party" field or falls back to key
    series_keys = list(series.keys())

    # Unique base party names (for poll dot columns)
    seen = []
    for key in series_keys:
        pts = series[key]
        base = pts[0].get("party", key) if pts else key
        if base not in seen:
            seen.append(base)
    party_names = seen

    hist_smooth_cols = sorted(set(
        k for k in hist_series
        if not k.endswith(" (low)") and not k.endswith(" (high)")
    ))

    daily = defaultdict(lambda: defaultdict(list))
    for poll in polls:
        date_str = poll["date"].strftime("%Y-%m-%d")
        for name in party_names:
            val = poll["values"].get(name)
            if val is not None:
                daily[date_str][name].append(val)

    for party, date_vals in hist_polls.items():
        for date_str, val in date_vals.items():
            daily[date_str][party].append(val)

    raw_dates = sorted(daily.keys())

    smooth_lookup = {}
    for key in series_keys:
        for pt in series.get(key, []):
            if pt["value"] is not None:
                smooth_lookup.setdefault(pt["date"], {})[key] = (
                    pt["value"], pt.get("low"), pt.get("high")
                )

    all_hist_dates  = set()
    for col_data in hist_series.values():
        all_hist_dates.update(col_data.keys())

    # Where a smoothed line has a gap (no polls nearby), emit an explicit empty
    # row right after the last drawn day so charts break the line instead of
    # joining the two ends with a straight segment.
    gap_dates = set()
    for key in series_keys:
        days = sorted(d for d, v in smooth_lookup.items() if key in v)
        for a, b in zip(days, days[1:]):
            da = datetime.strptime(a, "%Y-%m-%d")
            if (datetime.strptime(b, "%Y-%m-%d") - da).days > 1:
                gap_dates.add((da + timedelta(days=1)).strftime("%Y-%m-%d"))

    all_dates = sorted(set(smooth_lookup.keys()) | all_hist_dates | set(raw_dates) | gap_dates)

    header = ["date"]
    for key in series_keys:
        header += [key, f"{key} (low)", f"{key} (high)"]
    for col in hist_smooth_cols:
        header += [col, f"{col} (low)", f"{col} (high)"]
    for name in party_names:
        header.append(f"{name} (poll)")
    lines = [",".join(header)]

    for date in all_dates:
        row = [date]
        for key in series_keys:
            entry = smooth_lookup.get(date, {}).get(key)
            if entry:
                v, lo, hi = entry
                row += [str(v),
                        "" if lo is None else str(lo),
                        "" if hi is None else str(hi)]
            else:
                row += ["", "", ""]
        for col in hist_smooth_cols:
            v  = hist_series.get(col, {}).get(date)
            lo = hist_series.get(f"{col} (low)", {}).get(date)
            hi = hist_series.get(f"{col} (high)", {}).get(date)
            row += ["" if v  is None else str(v),
                    "" if lo is None else str(lo),
                    "" if hi is None else str(hi)]
        for name in party_names:
            vals = daily.get(date, {}).get(name, [])
            avg  = round(sum(vals) / len(vals), 1) if vals else ""
            row.append("" if avg == "" else str(avg))
        lines.append(",".join(row))

    return "\n".join(lines)

# ---------------------------------------------------------------------------
# Historical series loader
# ---------------------------------------------------------------------------

def load_historical_series(config, subgroup_value=None):
    hist_config = config.get("historicalSeries")
    if not hist_config:
        return {}, {}

    url            = hist_config["url"]
    suffix         = hist_config.get("labelSuffix", " (hist)")
    wanted_parties = hist_config.get("parties", [])
    match_subgroup = hist_config.get("matchSubgroup", False)

    # Resolve {subgroup} placeholder in URL
    if match_subgroup and subgroup_value is not None:
        slug = subgroup_slug(subgroup_value)
        url  = url.replace("{subgroup}", slug)
    elif match_subgroup and subgroup_value is None:
        # No subgroup provided but matchSubgroup requested — skip
        print("  Skipping historical series: matchSubgroup=true but no subgroup active")
        return {}, {}

    print(f"  Fetching historical series from: {url}")
    try:
        resp = get_session().get(url, timeout=60)
        resp.raise_for_status()
    except requests.HTTPError as e:
        print(f"  WARNING: Could not fetch historical series ({e}), skipping")
        return {}, {}

    reader = csv.DictReader(io.StringIO(resp.text))
    rows   = list(reader)

    hist  = defaultdict(dict)
    polls = defaultdict(dict)

    for row in rows:
        date = row.get("date", "").strip()
        if not date:
            continue
        for party in wanted_parties:
            for src_key, dst_key in [
                (party,             f"{party}{suffix}"),
                (f"{party} (low)",  f"{party}{suffix} (low)"),
                (f"{party} (high)", f"{party}{suffix} (high)"),
            ]:
                if src_key in row and row[src_key].strip():
                    try:
                        hist[dst_key][date] = float(row[src_key])
                    except ValueError:
                        pass
            poll_key = f"{party} (poll)"
            if poll_key in row and row[poll_key].strip():
                try:
                    polls[party][date] = float(row[poll_key])
                except ValueError:
                    pass

    print(f"  Loaded historical series: {len(hist)} columns, {len(set(d for v in hist.values() for d in v))} dates")
    return dict(hist), dict(polls)



# ---------------------------------------------------------------------------
# Table CSV builder
# ---------------------------------------------------------------------------

def build_table_csv(line_json, config, subgroup_cfg=None, ref_months=(2, 6)):
    """
    Builds a Datawrapper-ready table CSV with portrait, party, latest %,
    and changes vs N months ago.

    Columns: Portrait, Party, Latest %, vs Xm, vs Ym

    subgroup_cfg can specify:
      - tableParties: list of party names to include
      - tableOther: bool — include an "other" row
      - tableOtherLabel: string label for the other row (e.g. "Unsure")
    """
    from datetime import datetime, timedelta

    series      = line_json["series"]
    latest_s    = line_json["meta"].get("latestSmoothed", {})
    sg          = subgroup_cfg or {}

    # Party selection
    table_parties = sg.get("tableParties")
    if table_parties:
        party_lookup = {p["name"]: p for p in config["parties"]}
        parties = [party_lookup[n] for n in table_parties if n in party_lookup]
    else:
        parties = [p for p in config["parties"] if p.get("includeInTable", p.get("includeInBar", True))]

    include_other = sg.get("tableOther", False)
    other_label   = sg.get("tableOtherLabel", "Other parties")

    # Reference dates
    now = datetime.utcnow()
    ref_dates = {m: now - timedelta(days=m * 30) for m in ref_months}

    def find_value_at(party_name, target_dt):
        target_t = (target_dt - datetime(1970, 1, 1)).days
        candidates = []
        for col_name, pts in series.items():
            base = pts[0].get("party", col_name) if pts else col_name
            if base != party_name:
                continue
            non_null = [(pt["t"], pt["value"]) for pt in pts if pt["value"] is not None]
            candidates.extend(non_null)
        if not candidates:
            return None
        closest = min(candidates, key=lambda x: abs(x[0] - target_t))
        if abs(closest[0] - target_t) <= 30:
            return closest[1]
        return None

    def fmt_change(curr, prev):
        if curr is None or prev is None:
            return ""
        diff = round(curr - prev, 1)
        return f"+{diff}" if diff >= 0 else str(diff)

    # Header
    ref_labels = [f"vs {m}m" for m in ref_months]
    header = ["Portrait", "Party", "Latest %"] + ref_labels
    lines  = [",".join(header)]

    curr_sum = 0
    prev_sums = {m: 0 for m in ref_months}

    for party in parties:
        name    = party["name"]
        portrait = party.get("portrait", "")
        curr    = latest_s.get(name)
        if curr is None:
            continue

        curr_sum += curr

        row = [portrait, name, str(round(curr, 1))]
        for m in ref_months:
            prev = find_value_at(name, ref_dates[m])
            if prev is not None:
                prev_sums[m] += prev
            row.append(fmt_change(curr, prev))
        lines.append(",".join(row))

    # Other row
    if include_other and curr_sum > 0:
        other_curr = round(100 - curr_sum, 1)
        row = ["", other_label, str(other_curr)]
        for m in ref_months:
            other_prev = round(100 - prev_sums[m], 1) if prev_sums[m] > 0 else None
            row.append(fmt_change(other_curr, other_prev))
        lines.append(",".join(row))

    return "\n".join(lines)

# ---------------------------------------------------------------------------
# Summary CSV builder
# ---------------------------------------------------------------------------

def build_summary_csv(subgroup_results, config, months_back=(2, 6)):
    """
    One row per subgroup, columns per party per timepoint.
    subgroup_results: list of (sg_label, line_json) tuples
    months_back: tuple of month offsets to include (default: 2 and 6)

    Output columns:
        subgroup, [Party] latest, [Party] Xm ago, [Party] Ym ago, ...
    """
    from datetime import datetime, timedelta

    if not subgroup_results:
        return ""

    # Collect all base party names that appear across any subgroup
    all_parties = []
    seen = set()
    for _, line_json in subgroup_results:
        for col_name in line_json["series"]:
            pts = line_json["series"][col_name]
            base = pts[0].get("party", col_name) if pts else col_name
            if base not in seen:
                seen.add(base)
                all_parties.append(base)

    # Only include parties that are includeInLine
    line_parties = [p["name"] for p in config["parties"] if p["includeInLine"]]
    parties = [p for p in all_parties if p in line_parties]

    # Reference dates
    now = datetime.utcnow()
    ref_dates = {m: now - timedelta(days=m * 30) for m in months_back}

    def find_value_at(series, party, target_dt):
        """Find smoothed value closest to target_dt for a given party."""
        target_t = (target_dt - datetime(1970, 1, 1)).days
        # Collect all segments for this party
        candidates = []
        for col_name, pts in series.items():
            base = pts[0].get("party", col_name) if pts else col_name
            if base != party:
                continue
            non_null = [(pt["t"], pt["value"]) for pt in pts if pt["value"] is not None]
            candidates.extend(non_null)
        if not candidates:
            return None
        # Find closest point to target
        closest = min(candidates, key=lambda x: abs(x[0] - target_t))
        # Only return if within 30 days of target
        if abs(closest[0] - target_t) <= 30:
            return closest[1]
        return None

    # Header
    header = ["subgroup"]
    for party in parties:
        header.append(f"{party} latest")
        for m in months_back:
            header.append(f"{party} {m}m ago")

    lines = [",".join(header)]

    for sg_label, line_json in subgroup_results:
        series   = line_json["series"]
        latest_s = line_json["meta"].get("latestSmoothed", {})
        row = [sg_label]
        for party in parties:
            # Latest smoothed value
            latest_val = latest_s.get(party)
            row.append("" if latest_val is None else str(latest_val))
            # Historical values
            for m in months_back:
                val = find_value_at(series, party, ref_dates[m])
                row.append("" if val is None else str(round(val, 1)))
        lines.append(",".join(row))

    return "\n".join(lines)

# ---------------------------------------------------------------------------
# Datawrapper push
# ---------------------------------------------------------------------------

def push_to_datawrapper(json_data, bar_csv, polls, config,
                        hist_series=None, hist_polls=None,
                        line_id_override=None, bar_id_override=None,
                        table_csv=None, table_id_override=None,
                        subgroup_cfg=None):
    token = os.environ.get("DATAWRAPPER_TOKEN")
    if not token:
        print("Warning: DATAWRAPPER_TOKEN not set, skipping Datawrapper push")
        return

    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    line_id = line_id_override or config["output"].get("datawrapperLineChartId")
    bar_id  = bar_id_override  or config["output"].get("datawrapperBarChartId")
    updated = json_data["meta"].get("latestPollDate", "")
    sync = getattr(push_to_datawrapper, "sync_colours", False)

    def colour_patch(labels):
        """Datawrapper custom-colors keyed by column/row label, from the style guide."""
        if not sync:
            return {}
        from brand import datawrapper_colours
        cols = datawrapper_colours(labels)
        return {"visualize": {"custom-colors": cols}} if cols else {}
    byline_html = (
        f'<span style="background-color:#00000010; padding:4px 4px; border-radius:4px">'
        f'Last updated {updated}</span>'
    )

    if line_id:
        line_csv = build_line_csv(json_data, polls, hist_series, hist_polls)
        requests.put(
            f"https://api.datawrapper.de/v3/charts/{line_id}/data",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "text/csv"},
            data=line_csv.encode("utf-8")
        )
        resp = requests.patch(
            f"https://api.datawrapper.de/v3/charts/{line_id}",
            headers=headers,
            json={"metadata": {"describe": {"byline": byline_html},
                               **colour_patch(line_csv.splitlines()[0].split(",")[1:])}}
        )
        print(f"Line chart patch response: {resp.status_code}")
        requests.post(
            f"https://api.datawrapper.de/v3/charts/{line_id}/publish",
            headers=headers
        )
        print(f"Pushed and republished line chart: {line_id}")

    if bar_id:
        requests.put(
            f"https://api.datawrapper.de/v3/charts/{bar_id}/data",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "text/csv"},
            data=bar_csv.encode("utf-8")
        )
        resp = requests.patch(
            f"https://api.datawrapper.de/v3/charts/{bar_id}",
            headers=headers,
            json={"metadata": {"describe": {"byline": byline_html},
                               **colour_patch([r.split(",")[0] for r in bar_csv.splitlines()[1:]])}}
        )
        print(f"Bar chart patch response: {resp.status_code}")
        requests.post(
            f"https://api.datawrapper.de/v3/charts/{bar_id}/publish",
            headers=headers
        )
        print(f"Pushed and republished bar chart: {bar_id}")

    table_id = table_id_override or config["output"].get("datawrapperTableChartId", "")
    if table_id and table_csv:
        requests.put(
            f"https://api.datawrapper.de/v3/charts/{table_id}/data",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "text/csv"},
            data=table_csv.encode("utf-8")
        )
        requests.patch(
            f"https://api.datawrapper.de/v3/charts/{table_id}",
            headers=headers,
            json={"metadata": {"describe": {"byline": byline_html}}}
        )
        requests.post(
            f"https://api.datawrapper.de/v3/charts/{table_id}/publish",
            headers=headers
        )
        print(f"Pushed and republished table chart: {table_id}")

# ---------------------------------------------------------------------------
# Output path helpers
# ---------------------------------------------------------------------------

def subgroup_slug(value):
    """Convert a subgroup value to a safe filename slug."""
    return value.lower().replace(" ", "-").replace("/", "-")

def get_output_paths(config, subgroup_value=None):
    """
    Return (line_json_path, bar_csv_path, line_csv_path, dw_line_id, dw_bar_id)
    for either the base tracker or a specific subgroup.
    """
    output = config.get("output", {})

    if subgroup_value is None:
        return (
            output.get("lineJsonPath", ""),
            output.get("barCsvPath", ""),
            output.get("lineCsvPath", ""),
            output.get("datawrapperLineChartId", ""),
            output.get("datawrapperBarChartId", ""),
        )

    slug = subgroup_slug(subgroup_value)
    subgroups_output = output.get("subgroups", {})
    sg_out = subgroups_output.get(subgroup_value, {})

    # Fall back to auto-generated paths if not explicitly configured
    base_line_json = output.get("lineJsonPath", "")
    base_bar_csv   = output.get("barCsvPath", "")
    base_line_csv  = output.get("lineCsvPath", "")

    def insert_slug(path, slug):
        root, ext = os.path.splitext(path)
        return f"{root}-{slug}{ext}"

    return (
        sg_out.get("lineJsonPath", insert_slug(base_line_json, slug) if base_line_json else ""),
        sg_out.get("barCsvPath",   insert_slug(base_bar_csv,   slug) if base_bar_csv   else ""),
        sg_out.get("lineCsvPath",  insert_slug(base_line_csv,  slug) if base_line_csv  else ""),
        sg_out.get("datawrapperLineChartId", ""),
        sg_out.get("datawrapperBarChartId",  ""),
    )

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    args   = parse_args()
    push_to_datawrapper.sync_colours = args.sync_colours
    config = load_config(args.config)

    all_polls = fetch_polls(config)
    if not all_polls:
        print("No polls loaded, exiting")
        sys.exit(1)

    subgroups = config.get("subgroups")

    if subgroups:
        # --- Subgroup mode: run pipeline once per subgroup ---
        print(f"Subgroup mode: {len(subgroups)} subgroups")
        subgroup_results = []  # collect (label, line_json) for summary CSV

        # The GB-wide line comes first: every other subsample is tied to it
        overall_sg = next((g for g in subgroups if g["value"] == OVERALL), None)
        overall_polls = filter_polls_by_subgroup(all_polls, OVERALL) if overall_sg else []
        overall_json = None
        if len(subgroups) > 1 and overall_polls and config.get("smoothing", {}).get("linkToOverall", False):
            print("\nBuilding the GB-wide line...")
            overall_json = build_line_json(overall_polls, config, subgroup_label=overall_sg.get("name", OVERALL),
                                           subgroup_cfg=overall_sg)
        for sg in subgroups:
            sg_value = sg["value"]
            sg_label = sg.get("name", sg_value)
            print(f"\n--- Subgroup: {sg_label} ---")

            polls = filter_polls_by_subgroup(all_polls, sg_value)
            if not polls:
                print(f"  No polls found for subgroup '{sg_value}', skipping")
                continue
            print(f"  {len(polls)} polls")

            # Load historical series for this subgroup
            hist_series, hist_polls = load_historical_series(config, subgroup_value=sg_value)

            print("  Building smoothed series...")
            if overall_json and sg_value == OVERALL:
                line_json = overall_json
            else:
                fit = link_to_overall(polls, overall_polls, overall_json, config) if overall_json else None
                line_json = build_line_json(polls, config, subgroup_label=sg_label, subgroup_cfg=sg, fit_polls=fit)
            bar_csv   = build_bar_csv(polls, config, subgroup_cfg=sg, line_json=line_json)

            line_json_path, bar_csv_path, line_csv_path, dw_line_id, dw_bar_id = \
                get_output_paths(config, sg_value)

            # Table chart ID and path
            sg_out      = config.get("output", {}).get("subgroups", {}).get(sg_value, {})
            dw_table_id = sg_out.get("datawrapperTableChartId", "")
            table_csv_path = sg_out.get("tableCsvPath", "")
            if not table_csv_path and bar_csv_path:
                root, ext = os.path.splitext(bar_csv_path)
                table_csv_path = root.replace("bar-", "table-") + ext

            def write(path, content):
                if not path or not content:
                    return
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w") as f:
                    f.write(content)
                print(f"  Written: {path}")

            if line_json_path:
                os.makedirs(os.path.dirname(line_json_path), exist_ok=True)
                with open(line_json_path, "w") as f:
                    json.dump(line_json, f, indent=2)
                print(f"  Written: {line_json_path}")

            write(bar_csv_path, bar_csv)

            if line_csv_path:
                write(line_csv_path, build_line_csv(line_json, polls, hist_series, hist_polls))

            table_csv = build_table_csv(line_json, config, subgroup_cfg=sg)
            write(table_csv_path, table_csv)

            print(f"  Headline: {line_json['meta']['headline']}")
            subgroup_results.append((sg_label, line_json))

            if args.push_to_datawrapper:
                push_to_datawrapper(
                    line_json, bar_csv, polls, config,
                    hist_series=hist_series, hist_polls=hist_polls,
                    line_id_override=dw_line_id or None,
                    bar_id_override=dw_bar_id or None,
                    table_csv=table_csv,
                    table_id_override=dw_table_id or None,
                    subgroup_cfg=sg
                )

        # Write summary CSV after all subgroups processed
        summary_csv_path = config.get("output", {}).get("summaryCsvPath", "")
        if summary_csv_path and subgroup_results:
            summary_csv = build_summary_csv(subgroup_results, config)
            os.makedirs(os.path.dirname(summary_csv_path), exist_ok=True)
            with open(summary_csv_path, "w") as f:
                f.write(summary_csv)
            print(f"Written: {summary_csv_path}")

    else:
        # --- Standard mode: single series ---
        hist_series, hist_polls = load_historical_series(config, subgroup_value=None)
        print("Building smoothed series with confidence intervals...")
        line_json = build_line_json(all_polls, config)
        bar_csv   = build_bar_csv(all_polls, config, line_json=line_json)

        line_json_path, bar_csv_path, line_csv_path, _, _ = get_output_paths(config)

        def write(path, content):
            if not path or not content:
                return
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(content)
            print(f"Written: {path}")

        if line_json_path:
            os.makedirs(os.path.dirname(line_json_path), exist_ok=True)
            with open(line_json_path, "w") as f:
                json.dump(line_json, f, indent=2)
            print(f"Written: {line_json_path}")

        write(bar_csv_path, bar_csv)

        if line_csv_path:
            write(line_csv_path, build_line_csv(line_json, all_polls, hist_series, hist_polls))

        print(f"\nHeadline: {line_json['meta']['headline']}")
        print(f"Intro:    {line_json['meta']['intro']}")

        if args.push_to_datawrapper:
            push_to_datawrapper(line_json, bar_csv, all_polls, config,
                                hist_series=hist_series, hist_polls=hist_polls)

if __name__ == "__main__":
    main()
