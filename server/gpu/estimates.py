"""Estimate active render time from nearby successful runs of the same workflow."""
from functools import lru_cache
import hashlib
from itertools import combinations
import json
from math import log, log1p
from pathlib import Path
from statistics import median
import time


@lru_cache
def graph_metadata(name):
    raw = Path(__file__).with_name(name).read_bytes()
    return json.loads(raw), hashlib.sha256(raw).hexdigest()


def elapsed_seconds(render, timeout, now):
    end = render["paused_at"] if render["paused_at"] is not None else now
    return max(0, end - (render["deadline"] - timeout))


def record(db, job, profile, now):
    render = db.execute("SELECT deadline,paused_at FROM renders WHERE job_id=?", (job["id"],)).fetchone()
    if render is not None:
        _, revision = graph_metadata(profile["graph"])
        db.execute("INSERT OR REPLACE INTO render_timings VALUES (?,?,?)",
                   (job["id"], revision, elapsed_seconds(render, job["timeout"], now)))


def pixel_count(value):
    width, height = value.get("width"), value.get("height")
    return width * height if type(width) is int and type(height) is int and min(width, height) > 0 else None


def nearest(target_pixels, target_frames, refs, samples):
    def elasticity(axis, constant_axis):
        slopes = []
        for first, second in combinations(samples, 2):
            a, b = first[axis], second[axis]
            if not (a and b and first[constant_axis] == second[constant_axis]
                    and first[2] == second[2] and min(first[3], second[3]) > 0):
                continue
            variation = log(b / a)
            if abs(variation) >= 0.13:
                slopes.append(log(second[3] / first[3]) / variation)
        return min(2, max(0, median(slopes))) if len(slopes) >= 3 else 0.5

    pixel_slope = elasticity(0, 1)
    frame_slope = elasticity(1, 0) if target_frames is not None else 0
    candidates = []
    for pixels, frames, count, seconds, measured in samples:
        if seconds <= 0:
            continue
        pixel_ratio = target_pixels / pixels if target_pixels and pixels else 1
        frame_ratio = target_frames / frames if target_frames and frames else 1
        if not 0.25 <= pixel_ratio <= 4 or not 0.25 <= frame_ratio <= 4:
            continue
        distance = abs(log(pixel_ratio)) + abs(log(frame_ratio))
        if target_frames is None:
            distance += abs(log1p(refs) - log1p(count))
        scaled = seconds * pixel_ratio**pixel_slope * frame_ratio**frame_slope
        candidates.append((distance, not measured, scaled))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    closest = candidates[0][0]
    neighbors = [row for row in candidates[:5] if row[0] <= closest + 0.15]
    total = median(seconds for _, _, seconds in neighbors)
    return total, len(neighbors), sum(not legacy for _, legacy, _ in neighbors), closest > 0.15


def for_job(db, job, kind, profile):
    settings = profile.get("estimate")
    if not settings:
        return None
    render = db.execute("SELECT deadline,paused_at FROM renders WHERE job_id=?", (job["id"],)).fetchone()
    if render is None:
        return None
    graph, revision = graph_metadata(profile["graph"])
    size = pixel_count(graph[settings["size_node"]]["inputs"])
    if size is not None:
        size *= settings.get("size_scale", 1) ** 2
    frames = graph[settings["frames_node"]]["inputs"]["length"] if "frames_node" in settings else None
    if profile.get("duration"):
        duration = profile["duration"]
        row = db.execute("SELECT duration_seconds FROM job_inputs WHERE job_id=?", (job["id"],)).fetchone()
        if row is not None:
            frames = row["duration_seconds"] * duration["fps"] + duration["first_frame"]
    refs = db.execute("SELECT COUNT(*) FROM job_reference_images WHERE job_id=?", (job["id"],)).fetchone()[0]
    samples = []
    for row in db.execute("""
        SELECT j.output, t.seconds, j.updated-(r.deadline-j.timeout) AS legacy_seconds,
            (SELECT COUNT(*) FROM job_reference_images i WHERE i.job_id=j.id) AS refs,
            i.duration_seconds
        FROM jobs j JOIN job_media m ON m.job_id=j.id JOIN renders r ON r.job_id=j.id
        LEFT JOIN render_timings t ON t.job_id=j.id
        LEFT JOIN job_inputs i ON i.job_id=j.id
        WHERE j.state='succeeded' AND m.kind=? AND (t.revision=? OR t.revision IS NULL)
        ORDER BY j.updated DESC LIMIT 50
    """, (kind, revision)):
        try:
            meta = json.loads(row["output"])[0].get("metadata", {})
            observed_frames = meta.get("frame_count")
            if not observed_frames and row["duration_seconds"] is not None and profile.get("duration"):
                duration = profile["duration"]
                observed_frames = row["duration_seconds"] * duration["fps"] + duration["first_frame"]
            measured = row["seconds"] is not None
            seconds = row["seconds"] if measured else row["legacy_seconds"]
            if seconds is not None and (frames is None or type(observed_frames) is int and observed_frames > 0):
                samples.append((pixel_count(meta), observed_frames, row["refs"], seconds, measured))
        except (ValueError, TypeError, IndexError, KeyError, AttributeError):
            continue
    guess = nearest(size, frames, refs, samples)
    elapsed = elapsed_seconds(render, job["timeout"], time.time())
    result = {"elapsed_seconds": int(elapsed)}
    if guess is not None:
        total, count, measured, extrapolated = guess
        result.update(total_seconds=round(total), remaining_seconds=max(0, round(total - elapsed)),
                      samples=count, measured_samples=measured, extrapolated=extrapolated,
                      size_known=size is not None,
                      exceeded=elapsed >= total)
    return result
