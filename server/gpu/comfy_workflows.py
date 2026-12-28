"""Bind inputs to server-owned ComfyUI graphs and stage referenced images."""
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from media_refs import EXTENSIONS


def input_directory():
    return Path.home() / "comfyui/app/input/Steelbloom"


def stage_image(source, name):
    directory = input_directory()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    filename = name + EXTENSIONS[source["media_type"]]
    with NamedTemporaryFile(dir=directory, delete=False) as temporary:
        path = Path(temporary.name)
        try:
            temporary.write(source["payload"])
            temporary.close()
            os.replace(path, directory / filename)
        finally:
            path.unlink(missing_ok=True)
    return f"Steelbloom/{filename}"


def build(db, job, kind, profile):
    job_id = job["id"]
    graph = json.loads(Path(__file__).with_name(profile["graph"]).read_text())
    values = {"prompt": job["prompt"], "seed": job["seed"],
              "filename_prefix": f"Steelbloom/{job_id}/{kind}"}
    if profile.get("reference"):
        source = db.execute("""
            SELECT i.duration_seconds, r.media_type, r.payload FROM job_inputs i
            JOIN image_refs r ON r.id=i.reference_id WHERE i.job_id=?
        """, (job_id,)).fetchone()
        if source is None:
            raise RuntimeError("The queued image reference is unavailable")
        values["reference_image"] = stage_image(source, job_id)
        duration = profile["duration"]
        values["frames"] = source["duration_seconds"] * duration["fps"] + duration["first_frame"]
    if binding := profile.get("reference_inputs"):
        sources = db.execute("""
            SELECT i.position, r.media_type, r.payload FROM job_reference_images i
            LEFT JOIN image_refs r ON r.id=i.reference_id WHERE i.job_id=? ORDER BY i.position
        """, (job_id,))
        for source in sources:
            if source["payload"] is None:
                raise RuntimeError("A queued image reference is unavailable")
            index = source["position"]
            slot = index + binding.get("index_offset", 0)
            reference_node = f"ref_{index}"
            graph[reference_node] = {"class_type": "LoadImage",
                                     "inputs": {"image": stage_image(source, f"{job_id}.{index}")}}
            graph[binding["node"]]["inputs"][f"{binding['input_prefix']}{slot}"] = [reference_node, 0]
    for field, bindings in profile["bindings"].items():
        for node, name in bindings:
            graph[node]["inputs"][name] = values[field]
    return graph


def cleanup(job_id, reference_count=0):
    names = [f"{job_id}.{index}" for index in range(reference_count)] if reference_count else [job_id]
    for name in names:
        for suffix in EXTENSIONS.values():
            (input_directory() / (name + suffix)).unlink(missing_ok=True)
