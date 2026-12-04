"""Local, atomic recovery records. No hardware or cloud access."""

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile

from gelp.cloud.firestore.sequence_run import parse_sequence_run_id

AXIS_LIMITS = {"X": (0.0, 14.0), "Y": (0.0, 37.0), "Z": (0.0, 18.0)}


def checked_position(position):
    if not isinstance(position, dict):
        raise ValueError("No verified XYZ position was recorded for this step")
    result = {}
    for axis, (low, high) in AXIS_LIMITS.items():
        value = float(position[axis])
        if not math.isfinite(value) or not low <= value <= high:
            raise ValueError(f"Invalid recovery position {axis}={value}")
        result[axis] = value
    return result


def atomic_write(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


class ScheduleRecovery:
    def __init__(self, path, data):
        self.path = Path(path)
        self.data = data

    @property
    def dark_directory(self):
        return self.path.parent / (self.path.stem + "_darks")

    @classmethod
    def create(cls, directory, run_id, blocks, position):
        identity = parse_sequence_run_id(run_id)
        stamp = datetime.fromtimestamp(
            identity["sequence_started_at"] / 1000, timezone.utc
        ).strftime("%Y%m%dT%H%M%SZ")
        name = "".join(c if c.isalnum() or c in "_-" else "_"
                       for c in identity["sequence_name"])
        path = Path(directory) / f"{stamp}_{name}_{run_id.split('|')[-1]}.json"
        if path.exists():
            raise FileExistsError(f"Recovery already exists: {path}")
        record = cls(path, {
            "version": 1, "sequence_run_id": run_id,
            "blocks": deepcopy(blocks), "next_index": 0,
            "position": position, "steps": {}, "darks": {}, "status": "running",
        })
        record.save()
        return record

    @classmethod
    def load(cls, path, *, verify_darks=True):
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        parse_sequence_run_id(data["sequence_run_id"])
        if data.get("version") != 1 or not data.get("blocks"):
            raise ValueError("Unsupported or empty recovery record")
        if not all(isinstance(block, dict) for block in data["blocks"]):
            raise ValueError("Invalid recovery blocks")
        index = data["next_index"]
        if type(index) is not int or not 0 <= index <= len(data["blocks"]):
            raise ValueError("Invalid recovery step")
        record = cls(path, data)
        if verify_darks:
            record.verify_darks()
        return record

    def save(self):
        atomic_write(self.path, (json.dumps(self.data, indent=2, ensure_ascii=False,
                                           allow_nan=False) + "\n").encode("utf-8"))

    def position_at(self, index):
        if not 0 <= index < len(self.data["blocks"]):
            raise ValueError("Recovery step is outside the sequence")
        if index == self.data["next_index"]:
            position = self.data["position"]
        else:
            position = self.data["steps"].get(str(index), {}).get("position")
        return checked_position(position)

    def begin_step(self, index, position):
        previous = self.data["steps"].get(str(index), {})
        self.data["steps"][str(index)] = {
            "position": position, "completed": False,
            "spectra_saved": previous.get("spectra_saved", 0),
            "attempts": previous.get("attempts", 0) + 1,
            "cloud_spectra": previous.get("cloud_spectra", []),
        }
        self.data.update(next_index=index, position=position, status="running")
        self.save()

    def spectrum_saved(self, index, configuration_id=None, timestamp=None,
                       measurement_id=None, path=None, point_count=None,
                       point_digest=None, frame_index=None, stage_index=None):
        if stage_index is not None and (type(stage_index) is not int or stage_index < 0):
            raise ValueError("Invalid chronogram stage index")
        step = self.data["steps"][str(index)]
        step["spectra_saved"] += 1
        if configuration_id is not None and timestamp is not None:
            capture = {
                "configuration_id": configuration_id, "timestamp": timestamp,
                "measurement_id": measurement_id, "path": path,
                "point_count": point_count, "point_digest": point_digest,
                "attempt": step.get("attempts"),
            }
            if frame_index is not None:
                capture["frame_index"] = frame_index
            if stage_index is not None:
                capture["stage_index"] = stage_index
            step.setdefault("cloud_spectra", []).append(capture)
        self.save()

    def finish_step(self, index, position):
        self.data["steps"][str(index)]["completed"] = True
        self.data.update(next_index=index + 1, position=position)
        self.save()

    def advance_past_verified_step(self, index, position):
        """Advance a replay checkpoint without modifying the verified attempt."""
        step = self.data["steps"].get(str(index), {})
        if not step.get("completed") or self.data.get("next_index") != index:
            raise ValueError("Cannot skip an uncompleted or unexpected recovery step")
        self.data.update(next_index=index + 1, position=position, status="running")
        self.save()

    def finish(self, status):
        self.data["status"] = status
        self.save()

    def verify_darks(self):
        for filename, digest in self.data["darks"].items():
            if Path(filename).name != filename:
                raise ValueError("Invalid dark reference filename")
            path = self.dark_directory / filename
            if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise ValueError(f"Saved dark has changed: {filename}")

    def archive_dark_before_segment(self, index):
        self.verify_darks()
        step = self.data["steps"][str(index)]
        archive = self.dark_directory / f"attempt_{step['attempts']}"
        archive.mkdir(exist_ok=True)
        for name in self.data["darks"]:
            path = archive / name
            if not path.exists():
                atomic_write(path, (self.dark_directory / name).read_bytes())

    def preserve_dark(self, settings, source=None):
        from gelp.hardware.spectrometers.stellar_spectrometer import (
            dark_reference_path, select_dark_reference,
        )
        destination = dark_reference_path(settings, self.dark_directory)
        if source is None and destination.name in self.data["darks"]:
            self.verify_darks()
            return destination
        source = Path(source) if source is not None else select_dark_reference(settings)
        payload = source.read_bytes()
        atomic_write(destination, payload)
        self.data["darks"][destination.name] = hashlib.sha256(payload).hexdigest()
        self.save()
        return destination
