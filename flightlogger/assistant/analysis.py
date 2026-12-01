"""Pure (Qt-free) analysis of an open FlightLog for the tuning assistant.

Every public function returns compact, JSON-serialisable data meant to be read by an LLM:
summary statistics instead of raw samples. Plain Python floats/ints/str/lists/dicts only,
rounded to 7 significant digits, no NaN/inf (they become None). Missing topics/fields raise
``ValueError`` with a hint about similar keys that do exist.

Time is always seconds since log start (the same time base as ``FlightLog.get``).
"""
from __future__ import annotations

import difflib
import fnmatch
import math
import re

import numpy as np
from scipy import signal as sps

from ..log import param_meta
from ..log.ulog_loader import SignalKey

_trapz = getattr(np, "trapezoid", None) or np.trapz
AXES = ("roll", "pitch", "yaw")
SEVERE_LEVELS = ("EMERGENCY", "ALERT", "CRITICAL", "ERROR", "WARNING")


# --------------------------------------------------------------------------- helpers

def _clean(o):
    """Recursively convert numpy types to Python, round floats, map NaN/inf to None."""
    if isinstance(o, dict):
        return {str(k): _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    if isinstance(o, np.ndarray):
        return [_clean(v) for v in o.tolist()]
    if isinstance(o, (bool, np.bool_)):
        return bool(o)
    if isinstance(o, (int, np.integer)):
        return int(o)
    if isinstance(o, (float, np.floating)):
        f = float(o)
        return float(f"{f:.7g}") if math.isfinite(f) else None
    if isinstance(o, bytes):
        return o.decode("utf-8", "replace")
    return o


def _all_keys(log) -> list[str]:
    keys = []
    for ti in log.topics():
        for f in ti.fields + ti.derived:
            keys.append(f"{ti.name}:{ti.instance}/{f}")
    return keys


def _similar(log, key: str, n: int = 8) -> str:
    keys = _all_keys(log)
    topic = key.split(":")[0].split("/")[0]
    close = difflib.get_close_matches(key, keys, n=n, cutoff=0.5)
    same_topic = [k for k in keys if k.startswith(topic + ":")][:n]
    hint = close or same_topic
    return ("; similar available keys: " + ", ".join(hint)) if hint else \
           "; use list_topics to see what the log contains"


def _get(log, key: str) -> tuple[np.ndarray, np.ndarray]:
    """log.get with ValueError (and hints) instead of KeyError."""
    try:
        SignalKey.parse(key)
    except (ValueError, IndexError):
        raise ValueError(f"Bad signal key {key!r}; expected 'topic:instance/field', "
                         "e.g. 'vehicle_attitude:0/roll_deg'" + _similar(log, key)) from None
    if not log.has_signal(key):
        raise ValueError(f"Signal {key!r} not found in this log" + _similar(log, key))
    return log.get(key)


def _first_available(log, keys: list[str]) -> str | None:
    return next((k for k in keys if log.has_signal(k)), None)


def flight_window(log, t_start=None, t_end=None) -> tuple[float, float]:
    """Analysis window in log seconds. Default: first takeoff to the following landing; else
    (no landing event) to the last disarm after takeoff; else first arming to disarming; else
    the whole log. Explicit values override the default, are clamped to [0, duration], and an
    empty window raises ValueError."""
    dur = float(log.duration)
    ev = log.events()
    d0, d1 = 0.0, dur
    takeoffs = [e.t for e in ev if e.kind == "takeoff"]
    armed = [e.t for e in ev if e.kind == "armed"]
    if takeoffs:
        d0 = takeoffs[0]
        later = [e.t for e in ev if e.kind in ("landed", "disarmed") and e.t > d0]
        landed = [e.t for e in ev if e.kind == "landed" and e.t > d0]
        d1 = landed[0] if landed else (later[-1] if later else dur)
    elif armed:
        d0 = armed[0]
        dis = [e.t for e in ev if e.kind == "disarmed" and e.t > d0]
        d1 = dis[-1] if dis else dur
    t0 = d0 if t_start is None else float(t_start)
    t1 = d1 if t_end is None else float(t_end)
    t0, t1 = max(0.0, t0), min(dur, t1)
    if not t1 > t0:
        raise ValueError(f"Empty time window [{t0:.2f}, {t1:.2f}] s (log duration {dur:.2f} s)")
    return float(t0), float(t1)


def _win(t, y, t0, t1):
    m = (t >= t0) & (t <= t1)
    return t[m], y[m]


def _stats(y) -> dict:
    y = np.asarray(y, dtype=float)
    y = y[np.isfinite(y)]
    if not len(y):
        return {"n": 0}
    return {"n": int(len(y)), "mean": y.mean(), "std": y.std(), "min": y.min(), "max": y.max()}


def _uniform(t, y, fs=None):
    """Resample onto a uniform grid (rate = 1/median dt unless fs given). Returns (t_u, y_u, fs)."""
    t = np.asarray(t, float)
    y = np.asarray(y, float)
    ok = np.isfinite(y) & np.isfinite(t)
    t, y = t[ok], y[ok]
    if len(t) < 8:
        raise ValueError("Not enough samples in the window")
    dt = np.diff(t)
    dt = dt[dt > 0]
    if not len(dt):
        raise ValueError("Timestamps are not increasing")
    if fs is None:
        fs = 1.0 / float(np.median(dt))
    tu = np.arange(t[0], t[-1], 1.0 / fs)
    return tu, np.interp(tu, t, y), float(fs)


def _wrap180(x):
    return (np.asarray(x) + 180.0) % 360.0 - 180.0


def _decimate_idx(n: int, k: int) -> np.ndarray:
    if n <= k:
        return np.arange(n)
    return np.unique(np.linspace(0, n - 1, k).round().astype(int))


# --------------------------------------------------------------------------- overview

def flight_overview(log) -> dict:
    """Duration, analysis window, airframe, modes, events, warnings, param change counts, rates."""
    t0, t1 = flight_window(log)
    p = log.params
    airframe = {k: p[k] for k in ("SYS_AUTOSTART", "CA_AIRFRAME", "MAV_TYPE") if k in p}
    for k in ("sys_name", "ver_sw_release", "ver_sw", "ver_hw"):
        v = log.info.get(k)
        if v not in (None, ""):
            airframe[k] = str(v)
    msgs = [m for m in log.messages() if m.level.upper() in SEVERE_LEVELS]
    defaults = log.default_params()
    n_changed = None
    if defaults is not None:
        n_changed = sum(1 for k, v in p.items()
                        if k in defaults and abs(float(defaults[k]) - float(v)) > 1e-5)
    rates = {}
    for name in ("sensor_combined", "vehicle_angular_velocity", "vehicle_attitude",
                 "vehicle_attitude_setpoint", "vehicle_rates_setpoint", "actuator_outputs",
                 "actuator_motors", "sensor_gyro", "vehicle_imu_status"):
        for ti in log.topics():
            if ti.name == name and ti.instance == (log.instances(name) or [0])[0]:
                rates[name] = round(ti.rate_hz, 2)
    return _clean({
        "duration_s": log.duration,
        "analysis_window": {"t_start": t0, "t_end": t1},
        "airframe": airframe,
        "modes": [{"name": s.name, "t0": s.t0, "t1": s.t1} for s in log.mode_segments()],
        "events": [{"t": e.t, "kind": e.kind, "label": e.label} for e in log.events()],
        "warnings_total": len(msgs),
        "warnings": [{"t": m.t, "level": m.level, "text": m.text} for m in msgs[:50]],
        "params": {"total": len(p), "changed_vs_default": n_changed,
                   "defaults_in_log": defaults is not None,
                   "changed_in_flight": len(log.param_changes())},
        "topic_rates_hz": rates,
    })


# --------------------------------------------------------------------------- tracking

def _estimate_delay_ms(t, sp, act, max_ms: float = 200.0):
    """Delay of ``act`` behind ``sp`` (ms, positive = actual lags) from the normalised
    cross-correlation on a uniform grid, searched within +-max_ms. None if not determinable."""
    try:
        tu, spu, fs = _uniform(t, sp)
    except ValueError:
        return None
    actu = np.interp(tu, t, act)
    dt = 1.0 / fs
    L = int(max_ms / 1000.0 / dt)
    if L < 1 or len(tu) < 4 * L + 8:
        return None
    a = spu - spu.mean()
    b = actu - actu.mean()
    if a.std() < 1e-9 or b.std() < 1e-9:
        return None
    n = len(a)
    lags = np.arange(-L, L + 1)
    c = np.empty(len(lags))
    for i, k in enumerate(lags):      # act[i+k] vs sp[i]  -> k > 0: actual lags setpoint
        if k >= 0:
            x, y = a[:n - k], b[k:]
        else:
            x, y = a[-k:], b[:n + k]
        c[i] = np.dot(x, y) / (np.linalg.norm(x) * np.linalg.norm(y) + 1e-12)
    j = int(np.argmax(c))
    if c[j] < 0.2 or j in (0, len(c) - 1):      # no clear correlation peak inside the search range
        return None
    frac = 0.0
    if 0 < j < len(c) - 1:
        d = c[j - 1] - 2 * c[j] + c[j + 1]
        if d < 0:
            frac = 0.5 * (c[j - 1] - c[j + 1]) / d
    return float((lags[j] + frac) * dt * 1000.0)


def _step_stats(t, sp, act, hold_s: float = 1.5):
    """Detect step-like setpoint changes and measure the response of ``act``."""
    rng = float(np.ptp(sp))
    if rng <= 0 or len(t) < 10:
        return {"count": 0}
    dt = float(np.median(np.diff(t)))
    w = max(1, int(round(0.15 / dt)))
    thr = 0.25 * rng
    d = sp[w:] - sp[:-w]
    cand = np.flatnonzero(np.abs(d) > thr)
    starts = []
    for i in cand:
        if not starts or t[i] - t[starts[-1]] > 1.0:
            starts.append(int(i))
    over, rise = [], []
    for s in starts:
        before = sp[s]
        a_idx = np.searchsorted(t, t[s] + 0.15)
        b_idx = np.searchsorted(t, t[s] + 0.45)
        if b_idx <= a_idx or b_idx > len(t):
            continue
        after = float(np.median(sp[a_idx:b_idx]))
        amp = after - before
        if abs(amp) < thr:
            continue
        e_idx = min(np.searchsorted(t, t[s] + hold_s), len(t))
        nxt = [x for x in starts if x > s]
        if nxt:
            e_idx = min(e_idx, nxt[0])
        r = np.sign(amp) * (act[s:e_idx] - before)
        if len(r) < 3:
            continue
        over.append(max(0.0, (r.max() - abs(amp)) / abs(amp) * 100.0))
        i10 = np.flatnonzero(r >= 0.1 * abs(amp))
        i90 = np.flatnonzero(r >= 0.9 * abs(amp))
        if len(i10) and len(i90) and i90[0] >= i10[0]:
            rise.append((t[s + i90[0]] - t[s + i10[0]]) * 1000.0)
    if not over:
        return {"count": 0}
    out = {"count": len(over), "median_overshoot_pct": float(np.median(over)),
           "max_overshoot_pct": float(np.max(over)),
           "step_threshold": float(thr)}
    if rise:
        out["median_rise_time_ms"] = float(np.median(rise))
    return out


def axis_tracking(log, axis: str, level: str = "rate", t_start=None, t_end=None,
                  max_points: int = 200) -> dict:
    """Setpoint vs. actual for one axis (roll|pitch|yaw) at rate or attitude level.

    The actual signal is interpolated onto the setpoint timestamps inside the window. Error is
    actual - setpoint (yaw attitude wrapped to +-180 deg). ``estimated_delay_ms`` > 0 means the
    actual lags the setpoint (None when there is no clear correlation peak within +-200 ms,
    e.g. in a steady hover). Step statistics cover setpoint jumps larger than 25 % of the
    setpoint range within 0.15 s; overshoot is relative to the step size."""
    axis = axis.lower()
    level = level.lower()
    if axis not in AXES:
        raise ValueError(f"axis must be one of {AXES}, got {axis!r}")
    if level not in ("rate", "attitude"):
        raise ValueError("level must be 'rate' or 'attitude'")
    if level == "rate":
        sp_key = f"vehicle_rates_setpoint:0/{axis}_rate_deg"
        ac_key = f"vehicle_angular_velocity:0/{axis}_rate_deg"
        unit = "deg/s"
    else:
        sp_key = f"vehicle_attitude_setpoint:0/{axis}_deg"
        ac_key = f"vehicle_attitude:0/{axis}_deg"
        unit = "deg"
    ts, sp = _get(log, sp_key)
    ta, ac = _get(log, ac_key)
    t0, t1 = flight_window(log, t_start, t_end)
    ts, sp = _win(ts, sp, t0, t1)
    if len(ts) < 10:
        raise ValueError(f"Only {len(ts)} setpoint samples in [{t0:.1f}, {t1:.1f}] s")
    wrap = level == "attitude" and axis == "yaw"
    if wrap:
        ac_i = np.interp(ts, ta, np.unwrap(np.radians(ac)))
        ac_i = np.degrees(ac_i)
        err = _wrap180(ac_i - sp)
        sp_u = np.degrees(np.unwrap(np.radians(sp)))
        ac_u = sp_u + err           # actual unwrapped relative to the setpoint
    else:
        ac_i = np.interp(ts, ta, ac)
        err = ac_i - sp
        sp_u, ac_u = sp, ac_i
    ok = np.isfinite(err)
    ts, sp_u, ac_u, err = ts[ok], sp_u[ok], ac_u[ok], err[ok]
    if len(ts) < 10:
        raise ValueError("Not enough finite samples")
    ipk = int(np.argmax(np.abs(err)))
    idx = _decimate_idx(len(ts), max(2, int(max_points)))
    sp_o, ac_o = (_wrap180(sp_u[idx]), _wrap180(ac_u[idx])) if wrap else (sp_u[idx], ac_u[idx])
    return _clean({
        "axis": axis, "level": level, "units": unit,
        "setpoint_key": sp_key, "actual_key": ac_key,
        "window": {"t_start": t0, "t_end": t1}, "n_samples": len(ts),
        "rms_error": np.sqrt(np.mean(err ** 2)), "mean_error": err.mean(),
        "peak_abs_error": abs(err[ipk]), "peak_abs_error_t": ts[ipk],
        "setpoint": {"std": sp_u.std(), "min": sp_u.min(), "max": sp_u.max()},
        "actual": {"std": ac_u.std(), "min": ac_u.min(), "max": ac_u.max()},
        "estimated_delay_ms": _estimate_delay_ms(ts, sp_u, ac_u),
        "steps": _step_stats(ts, sp_u, ac_u),
        "series": {"t": ts[idx], "setpoint": sp_o, "actual": ac_o,
                   "note": f"{len(idx)} of {len(ts)} samples, evenly strided"},
    })


# --------------------------------------------------------------------------- spectrum

_BANDS = [(0, 20), (20, 50), (50, 100), (100, 200), (200, math.inf)]


def _spectrum_arrays(t, x, n_peaks: int = 8, min_freq: float = 2.0) -> dict:
    """Welch PSD summary of (t, x): resample uniformly, detrend, peaks and band fractions."""
    tu, xu, fs = _uniform(t, x)
    if len(xu) < 64:
        raise ValueError(f"Only {len(xu)} samples in the window; need at least 64")
    xu = sps.detrend(xu)
    nperseg = int(min(len(xu), 1024))
    f, pxx = sps.welch(xu, fs=fs, nperseg=nperseg, window="hann")
    nyq = fs / 2.0
    db = 10.0 * np.log10(pxx + 1e-30)
    peaks = []
    sel = f >= min_freq
    if sel.sum() > 3:
        fs_, db_ = f[sel], db[sel]
        pk, props = sps.find_peaks(db_, prominence=3.0)
        order = np.argsort(db_[pk])[::-1][:n_peaks]
        peaks = [{"freq_hz": fs_[pk[i]], "amplitude_db": db_[pk[i]],
                  "prominence_db": props["prominences"][i]} for i in order]
    total = _trapz(pxx, f)
    bands = {}
    for lo, hi in _BANDS:
        if lo >= nyq:
            break
        top = min(hi, nyq)
        m = (f >= lo) & (f <= top)
        e = _trapz(pxx[m], f[m]) if m.sum() > 1 else 0.0
        label = f"{lo}-{hi}" if math.isfinite(hi) else f">{lo}"
        bands[label] = e / total if total > 0 else None
    return {"sample_rate_hz": fs, "nyquist_hz": nyq, "n_samples": len(xu),
            "freq_resolution_hz": f[1] - f[0] if len(f) > 1 else None,
            "psd_unit": "dB re (signal unit)^2/Hz", "peaks": peaks,
            "band_energy_fraction": bands, "total_variance": total}


def _spectrum_key(log, signal: str) -> str:
    s = signal.strip()
    m = re.fullmatch(r"(gyro|rates_sp)_(roll|pitch|yaw)", s)
    if m:
        topic = "vehicle_angular_velocity" if m.group(1) == "gyro" else "vehicle_rates_setpoint"
        return f"{topic}:0/{m.group(2)}_rate_deg"
    m = re.fullmatch(r"gyro_raw_(x|y|z)", s)
    if m:        # raw gyro at the sensor_combined rate (rad/s), usually well above the rates topic
        return f"sensor_combined:0/gyro_rad[{'xyz'.index(m.group(1))}]"
    m = re.fullmatch(r"accel_([xyz])", s)
    if m:
        i = "xyz".index(m.group(1))
        k = _first_available(log, [f"sensor_combined:0/accelerometer_m_s2[{i}]",
                                   f"sensor_accel:0/{m.group(1)}"])
        if k:
            return k
        raise ValueError(f"No accelerometer data for {s!r} (need sensor_combined or sensor_accel)")
    return s


def spectrum(log, signal: str, t_start=None, t_end=None, n_peaks: int = 8) -> dict:
    """Spectral summary of a signal in the flight window.

    ``signal``: gyro_roll|gyro_pitch|gyro_yaw (vehicle_angular_velocity, deg/s),
    gyro_raw_x|y|z (sensor_combined gyro, rad/s, often a higher rate than the rates topic),
    rates_sp_roll|pitch|yaw (rate setpoints), accel_x|y|z (sensor_combined, m/s^2) or any
    'topic:inst/field' key. The effective sample rate is 1/median dt of the logged topic, so
    frequencies above its Nyquist are not visible (check ``nyquist_hz``). PSD in dB."""
    key = _spectrum_key(log, signal)
    t, y = _get(log, key)
    t0, t1 = flight_window(log, t_start, t_end)
    t, y = _win(t, y, t0, t1)
    res = _spectrum_arrays(t, y, n_peaks)
    return _clean({"signal": signal, "key": key, "window": {"t_start": t0, "t_end": t1}, **res})


# --------------------------------------------------------------------------- actuators

def _channel_stats(y, lo, hi, tol_frac=0.01):
    y = np.asarray(y, float)
    y = y[np.isfinite(y)]
    span = hi - lo
    tol = tol_frac * span if span > 0 else 0.0
    return {"mean": y.mean(), "std": y.std(), "min": y.min(), "max": y.max(),
            "pct_time_at_max": 100.0 * np.mean(y >= hi - tol),
            "pct_time_at_min": 100.0 * np.mean(y <= lo + tol),
            "limit_min": lo, "limit_max": hi}


def _imbalance(means):
    means = np.asarray(means, float)
    if len(means) < 2 or np.mean(means) <= 0:
        return None
    return {"channel_means": means, "spread_pct_of_mean":
            100.0 * (means.max() - means.min()) / np.mean(means)}


def actuators(log, t_start=None, t_end=None) -> dict:
    """Per-channel actuator output statistics and saturation.

    ``outputs``: one entry per actuator_outputs instance that has varying channels. Channels
    whose value never changes are listed under ``constant_channels``. Saturation uses the PWM
    limits PWM_MAIN_MIN/MAX<n> for instance 0 when output looks like PWM (values > 500),
    otherwise the observed min/max (then pct_time_at_max/min only show how long the extremes
    were held). Values within 1 % of the span of a limit count as at the limit.
    ``motors``: actuator_motors (normalised 0..1; NaN = unused channel), saturation at >= 0.99
    and <= 0.01. ``imbalance`` is the spread of channel means as a percentage of their average;
    it is only meaningful if the channels are all motors."""
    t0, t1 = flight_window(log, t_start, t_end)
    p = log.params
    notes = ["Channel numbers are 0-based (output[0] = channel 1)."]
    outputs = []
    for inst in log.instances("actuator_outputs"):
        ds = log.dataset("actuator_outputs", inst)
        n = max((int(m.group(1)) + 1 for k in ds.data
                 if (m := re.fullmatch(r"output\[(\d+)\]", k))), default=0)
        t = log.times("actuator_outputs", inst)
        m = (t >= t0) & (t <= t1)
        if m.sum() < 2:
            continue
        chans, const, means = {}, {}, []
        for c in range(n):
            y = ds.data[f"output[{c}]"][m].astype(float)
            if not np.any(np.isfinite(y)):
                continue
            if np.ptp(y[np.isfinite(y)]) == 0:
                const[str(c)] = y[np.isfinite(y)][0]
                continue
            lo, hi, src = float(np.nanmin(y)), float(np.nanmax(y)), "observed"
            if inst == 0 and hi > 500 and f"PWM_MAIN_MAX{c + 1}" in p and f"PWM_MAIN_MIN{c + 1}" in p:
                lo, hi, src = float(p[f"PWM_MAIN_MIN{c + 1}"]), float(p[f"PWM_MAIN_MAX{c + 1}"]), "params"
            s = _channel_stats(y, lo, hi)
            s["limits_source"] = src
            chans[str(c)] = s
            means.append(s["mean"])
        if chans:
            outputs.append({"instance": inst, "channels": chans, "constant_channels": const,
                            "imbalance": _imbalance(means)})
    motors = None
    if log.has("actuator_motors"):
        ds = log.dataset("actuator_motors")
        t = log.times("actuator_motors")
        m = (t >= t0) & (t <= t1)
        chans, means = {}, []
        for c in range(12):
            k = f"control[{c}]"
            if k not in ds.data or m.sum() < 2:
                continue
            y = ds.data[k][m].astype(float)
            if not np.any(np.isfinite(y)):
                continue
            chans[str(c)] = _channel_stats(y, 0.0, 1.0)
            means.append(chans[str(c)]["mean"])
        if chans:
            motors = {"channels": chans, "imbalance": _imbalance(means)}
    if not outputs and motors is None:
        raise ValueError("No actuator_outputs or actuator_motors data in this log"
                         + _similar(log, "actuator_outputs:0/output[0]"))
    if outputs:
        notes.append("outputs: units are as logged (PWM microseconds or DShot-style values). "
                     "Instance numbers follow PX4's output driver order; instance 0 is "
                     "treated as the MAIN PWM group for limits.")
    if motors:
        notes.append("motors: normalised 0..1 commands from the control allocator.")
    return _clean({"window": {"t_start": t0, "t_end": t1}, "outputs": outputs,
                   "motors": motors, "notes": notes})


# --------------------------------------------------------------------------- vibration

def _hf_noise(t, x, cutoff_hz: float = 5.0):
    """Std of x after removing content below cutoff_hz (zero-phase Butterworth); None if the
    sample rate is too low (< 4x cutoff)."""
    try:
        _, xu, fs = _uniform(t, x)
    except ValueError:
        return None
    if fs < 4 * cutoff_hz or len(xu) < 50:
        return None
    sos = sps.butter(2, cutoff_hz / (fs / 2), btype="low", output="sos")
    return float(np.std(xu - sps.sosfiltfilt(sos, xu)))


def vibration(log, t_start=None, t_end=None) -> dict:
    """High-frequency noise of accelerometer and gyro plus PX4's own vibration metrics.

    ``accel_noise_m_s2`` / ``gyro_noise_*`` = std of the signal after removing everything below
    5 Hz (so manoeuvres are excluded). ``imu_status`` holds vehicle_imu_status accel/gyro
    vibration metrics (mean/max in the window) and clipping counter increases;
    ``sensor_clipping`` the same for sensor_accel clip_counter."""
    t0, t1 = flight_window(log, t_start, t_end)
    notes = []
    out: dict = {"window": {"t_start": t0, "t_end": t1}, "notes": notes}
    got = False
    if log.has("sensor_combined"):
        accel, gyro_r, src = {}, {}, "sensor_combined"
        fs = None
        for i, ax in enumerate("xyz"):
            ta, ya = _win(*log.get(f"sensor_combined:0/accelerometer_m_s2[{i}]"), t0, t1)
            tg, yg = _win(*log.get(f"sensor_combined:0/gyro_rad[{i}]"), t0, t1)
            accel[ax], gyro_r[ax] = _hf_noise(ta, ya), _hf_noise(tg, yg)
            if fs is None and len(ta) > 1:
                fs = 1.0 / float(np.median(np.diff(ta)))
        out["source"] = src
        out["sample_rate_hz"] = fs
        out["accel_noise_m_s2"] = accel
        out["gyro_noise_rad_s"] = gyro_r
        out["gyro_noise_deg_s"] = {k: None if v is None else math.degrees(v) for k, v in gyro_r.items()}
        got = True
        if all(v is None for v in accel.values()):
            notes.append("sensor_combined rate is below 20 Hz: noise cannot be estimated.")
    elif log.has("vehicle_angular_velocity"):
        gyro_r = {}
        for i, ax in enumerate("xyz"):
            tg, yg = _win(*log.get(f"vehicle_angular_velocity:0/xyz[{i}]"), t0, t1)
            gyro_r[ax] = _hf_noise(tg, yg)
        out["source"] = "vehicle_angular_velocity (filtered, no sensor_combined in log)"
        out["gyro_noise_rad_s"] = gyro_r
        out["gyro_noise_deg_s"] = {k: None if v is None else math.degrees(v) for k, v in gyro_r.items()}
        got = True
    imu = []
    for inst in log.instances("vehicle_imu_status"):
        d = log.dataset("vehicle_imu_status", inst).data
        t = log.times("vehicle_imu_status", inst)
        m = (t >= t0) & (t <= t1)
        if m.sum() < 1:
            continue
        e = {"instance": inst}
        for k in ("accel_vibration_metric", "gyro_vibration_metric", "delta_angle_coning_metric"):
            if k in d:
                e[k] = {"mean": float(np.nanmean(d[k][m])), "max": float(np.nanmax(d[k][m]))}
        for kind in ("accel", "gyro"):
            inc = {}
            for a in range(3):
                k = f"{kind}_clipping[{a}]"
                if k in d:
                    inc["xyz"[a]] = int(d[k][m][-1]) - int(d[k][m][0])
            if inc:
                e[f"{kind}_clipping_increase"] = inc
        imu.append(e)
    if imu:
        out["imu_status"] = imu
        got = True
    clip = []
    for inst in log.instances("sensor_accel"):
        d = log.dataset("sensor_accel", inst).data
        t = log.times("sensor_accel", inst)
        m = (t >= t0) & (t <= t1)
        if m.sum() < 1 or "clip_counter[0]" not in d:
            continue
        clip.append({"instance": inst, "clip_increase": {
            "xyz"[a]: int(d[f"clip_counter[{a}]"][m][-1]) - int(d[f"clip_counter[{a}]"][m][0])
            for a in range(3) if f"clip_counter[{a}]" in d}})
    if clip:
        out["sensor_clipping"] = clip
        got = True
    if not got:
        raise ValueError("No IMU data (sensor_combined, vehicle_imu_status, sensor_accel) in this log"
                         + _similar(log, "sensor_combined:0/accelerometer_m_s2[0]"))
    notes.append("vibration metrics are in m/s^2 (accel) and rad/s (gyro) as computed by PX4.")
    return _clean(out)


# --------------------------------------------------------------------------- params

def _short_desc(name: str):
    e = param_meta.lookup(name)
    if not e:
        return None
    return (e.get("short") or e.get("long") or None)


def params(log, pattern: str = "*", only_changed: bool = False) -> dict:
    """Parameters matching a case-insensitive fnmatch pattern (e.g. 'MC_ROLLRATE_*'), with value,
    default (None if the log has no defaults), changed flag and short description. At most 200
    entries are returned (``total_matches`` has the real count); ``changes_in_flight`` lists
    parameter changes made while logging that match the pattern."""
    pat = pattern.upper()
    p = log.params
    defaults = log.default_params()
    entries = []
    for name in sorted(p):
        if not fnmatch.fnmatchcase(name.upper(), pat):
            continue
        d = None if defaults is None else defaults.get(name)
        changed = d is not None and abs(float(d) - float(p[name])) > 1e-5
        if only_changed and not changed:
            continue
        entries.append({"name": name, "value": p[name], "default": d, "changed": changed,
                        "description": _short_desc(name)})
    inflight = [{"t": t, "name": n, "value": v} for t, n, v in log.param_changes()
                if fnmatch.fnmatchcase(n.upper(), pat)]
    return _clean({"pattern": pattern, "defaults_in_log": defaults is not None,
                   "total_matches": len(entries), "returned": min(len(entries), 200),
                   "params": entries[:200], "changes_in_flight": inflight[:200]})


# --------------------------------------------------------------------------- topics / signal

def list_topics(log) -> list[dict]:
    """Every topic instance: name, instance, fields (plus derived_fields), rate_hz, n_samples."""
    return _clean([{"name": t.name, "instance": t.instance, "fields": t.fields,
                    "derived_fields": t.derived, "rate_hz": round(t.rate_hz, 2),
                    "n_samples": t.n_samples} for t in log.topics()])


def signal(log, key: str, t_start=None, t_end=None, max_points: int = 500) -> dict:
    """One signal in a window with basic statistics.

    Decimation is min/max preserving: when there are more than ``max_points`` samples the window
    is cut into max_points/2 equal bins and each bin contributes its minimum and maximum (in time
    order), so peaks survive. Otherwise all samples are returned. The default window is the
    whole log (not the flight window) unless t_start/t_end are given."""
    t, y = _get(log, key)
    t0 = 0.0 if t_start is None else max(0.0, float(t_start))
    t1 = float(log.duration) if t_end is None else min(float(log.duration), float(t_end))
    if not t1 > t0:
        raise ValueError(f"Empty time window [{t0:.2f}, {t1:.2f}] s")
    t, y = _win(t, y, t0, t1)
    if not len(t):
        raise ValueError(f"No samples of {key!r} in [{t0:.2f}, {t1:.2f}] s")
    st = _stats(y)
    st["first"], st["last"] = y[0], y[-1]
    st["rate_hz"] = (len(t) - 1) / (t[-1] - t[0]) if len(t) > 1 and t[-1] > t[0] else None
    max_points = max(4, int(max_points))
    if len(t) <= max_points:
        idx, how = np.arange(len(t)), "all samples"
    else:
        nb = max_points // 2
        edges = np.linspace(0, len(t), nb + 1).astype(int)
        sel = []
        for a, b in zip(edges[:-1], edges[1:]):
            if b <= a:
                continue
            seg = np.nan_to_num(y[a:b], nan=0.0)
            i, j = a + int(np.argmin(seg)), a + int(np.argmax(seg))
            sel.extend(sorted({i, j}))
        idx, how = np.array(sorted(set(sel))), f"min/max per bin ({nb} bins)"
    return _clean({"key": key, "window": {"t_start": t0, "t_end": t1}, "stats": st,
                   "decimation": how, "t": t[idx], "values": y[idx]})
