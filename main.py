"""Vibration trend classification and onset estimation.

Reads one JSON line per case from MAKEFUN_INPUT_DIR (default /input):
{"timestamps": [...elapsed days...], "values": [...amplitudes...]}
Writes one JSON line per case to MAKEFUN_OUTPUT_DIR (default /output),
same stem: {"label": <label>, "onset_time": <number or null>}.

Labels: sustained_rise, step_stable, spike_recovery, no_change,
insufficient_data. Pure Python 3.13 standard library, deterministic,
no network, no randomness.
"""
import json
import math
import os
import sys
from pathlib import Path

IN_DIR = Path(os.environ.get("MAKEFUN_INPUT_DIR", "/input"))
OUT_DIR = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))

LABELS_CHANGE = ("sustained_rise", "step_stable", "spike_recovery")


def robust_max(values):
    """95th percentile, robust against a few huge glitches."""
    ordered = sorted(values)
    idx = int(0.95 * (len(ordered) - 1))
    return ordered[idx]


def median_filter(xs, win=5):
    """Running median, window 5, edges shrunk. Kills single glitches."""
    n = len(xs)
    half = win // 2
    out = []
    for i in range(n):
        lo = max(0, i - half)
        hi = min(n, i + half + 1)
        part = sorted(xs[lo:hi])
        m = len(part)
        out.append(part[m // 2] if m % 2 else 0.5 * (part[m // 2 - 1] + part[m // 2]))
    return out


def best_split(logv):
    """Best changepoint by Welch t on prefix sums.

    Returns (index, t, mean_before, mean_after) or None.
    Split needs >= 6 points before and >= 7 after.
    """
    n = len(logv)
    if n < 13:
        return None
    pref = [0.0]
    pref2 = [0.0]
    for v in logv:
        pref.append(pref[-1] + v)
        pref2.append(pref2[-1] + v * v)
    best = None
    for k in range(6, n - 6):
        n1, n2 = k, n - k
        m1 = pref[k] / n1
        m2 = (pref[n] - pref[k]) / n2
        diff = m2 - m1
        if abs(diff) < 0.06:
            continue
        v1 = pref2[k] / n1 - m1 * m1
        v2 = (pref2[n] - pref2[k]) / n2 - m2 * m2
        if v1 < 0:
            v1 = 0.0
        if v2 < 0:
            v2 = 0.0
        se = math.sqrt(v1 / n1 + v2 / n2)
        if se <= 0:
            continue
        t = abs(diff) / se
        if t < 6.0:
            continue
        if best is None or t > best[1]:
            best = (k, t, m1, m2)
    return best


def classify(timestamps, values):
    n = len(timestamps)
    if n == 0:
        return "insufficient_data", None
    rmax = robust_max(values)
    if rmax <= 0:
        return "insufficient_data", None
    thresh = 0.10 * rmax
    act_t, act_v = [], []
    for t, v in zip(timestamps, values):
        if v > thresh:
            act_t.append(t)
            act_v.append(v)
    m = len(act_t)
    # Rule A: fewer than 15 active readings.
    if m < 15:
        return "insufficient_data", None
    # Rule B: active span under 14 days.
    if act_t[-1] - act_t[0] < 14.0:
        return "insufficient_data", None

    logv = [math.log10(v) for v in act_v]
    smooth = median_filter(logv, 5)
    split = best_split(smooth)
    if split is None:
        return "no_change", None
    k, _t, m1, m2 = split
    if m2 <= m1:
        return "no_change", None

    # Spike first: a genuine multi-reading elevation that peaks and
    # recovers toward the LOCAL baseline it rose from (recurring
    # operating levels can sit above the original baseline, so the
    # comparison must be local, not against the first baseline).
    peak_idx = max(range(m), key=lambda i: smooth[i])
    peak = smooth[peak_idx]
    w = 15
    pre_seg = smooth[max(0, peak_idx - w - 5):max(0, peak_idx - 5)]
    post_seg = smooth[peak_idx + 10:peak_idx + 10 + w]
    if pre_seg and post_seg:
        pre = sorted(pre_seg)[len(pre_seg) // 2]
        post_med = sorted(post_seg)[len(post_seg) // 2]
        if (peak - pre > 0.25 and peak - post_med > 0.15
                and abs(post_med - pre) < 0.20):
            level = pre + 0.5 * (peak - pre)
            onset_idx = peak_idx
            while onset_idx > 0 and smooth[onset_idx - 1] >= level:
                onset_idx -= 1
            onset = act_t[onset_idx]
            before = [t for t in act_t if t < onset]
            after = [t for t in act_t if t >= onset]
            if (len(before) >= 6 and len(after) >= 7
                    and before[-1] - before[0] >= 10.0
                    and after[-1] - after[0] >= 14.0):
                return "spike_recovery", onset

    # Onset: for a step, the first crossing of the mid level around the
    # split; for a rise, the first SUSTAINED crossing of the early
    # baseline plus 10% of the total rise (a lone noisy reading above
    # the level does not count).
    mid = 0.5 * (m1 + m2)
    post = smooth[k:]
    pthird = max(1, len(post) // 3)
    post_first = sum(post[:pthird]) / pthird
    post_last = sum(post[-pthird:]) / pthird
    still_rising = post_last - post_first > 0.15
    if still_rising:
        early = sorted(smooth[:max(6, m // 10)])
        base = early[len(early) // 2]
        late = sorted(smooth[-max(6, m // 10):])
        final = late[len(late) // 2]
        level = base + 0.10 * (final - base)
        onset_idx = None
        for i in range(m - 2):
            if (smooth[i] >= level and smooth[i + 1] >= level
                    and smooth[i + 2] >= level):
                onset_idx = i
                break
        if onset_idx is None:
            onset_idx = k
    else:
        onset_idx = None
        for i in range(max(0, k - 10), min(m, k + 11)):
            if smooth[i] >= mid:
                onset_idx = i
                break
        if onset_idx is None:
            onset_idx = k
    onset = act_t[onset_idx]

    # Confirmation: >= 6 active readings before onset spanning >= 10 days,
    # >= 7 at/after onset spanning >= 14 days.
    before = [t for t in act_t if t < onset]
    after = [t for t in act_t if t >= onset]
    if len(before) < 6 or len(after) < 7:
        return "insufficient_data", None
    if before[-1] - before[0] < 10.0 or after[-1] - after[0] < 14.0:
        return "insufficient_data", None

    # Rule C: a clear departure only at the very end, with 2-5 elevated
    # tail readings and a short tail, is insufficient data.
    tail = [i for i in range(m) if smooth[i] >= mid]
    if tail and len(tail) <= 5 and tail[0] >= m - 5:
        pre_last = tail[0] - 1
        if pre_last >= 0:
            gap = act_t[-1] - 0.5 * (act_t[pre_last] + act_t[tail[0]])
            if gap < 7.0:
                return "insufficient_data", None

    # Classification on the smoothed log series, judged on the segment
    # after the split (a step plateau is flat after the split, a rise
    # keeps climbing, a spike peaks and comes back down).
    peak = max(post)
    end_mean = post_last
    # Spike: peaks well above the end, and the end is back near baseline.
    if peak - end_mean > 0.25 and abs(end_mean - m1) < 0.15:
        return "spike_recovery", onset
    # Sustained rise: the post-split segment is still clearly climbing.
    if still_rising:
        return "sustained_rise", onset
    return "step_stable", onset


def process_file(in_path, out_path):
    data = json.loads(in_path.read_text(encoding="utf-8"))
    timestamps = [float(x) for x in data["timestamps"]]
    values = [float(x) for x in data["values"]]
    label, onset = classify(timestamps, values)
    out_path.write_text(
        json.dumps({"label": label, "onset_time": onset},
                   ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    inputs = sorted(IN_DIR.glob("*.in"))
    for in_path in inputs:
        out_path = OUT_DIR / (in_path.stem + ".out")
        process_file(in_path, out_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
