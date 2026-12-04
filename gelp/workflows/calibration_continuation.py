"""Build the remaining hydraulic stages from a verified spectral decision."""
from copy import deepcopy
import json

from gelp.cloud.firestore.sequence_run import parse_sequence_run_id


def interrupted_calibration(data):
    if data.get("status") == "completed":
        return False
    if parse_sequence_run_id(data["sequence_run_id"])["sequence_name"] != "CALIBRATION_CHRONOGRAM":
        return False
    index = data["next_index"]
    if not 0 <= index < len(data["blocks"]):
        return False
    step = data["steps"].get(str(index), {})
    block = data["blocks"][index]
    if block["type"] != "chronogram" or not step.get("spectra_saved"):
        return False
    plan = block.get("chronogram_plan")
    plan = json.loads(plan) if isinstance(plan, str) else plan
    return bool(plan and "duration_s" in plan[0])


def remaining_stages(data):
    if not interrupted_calibration(data):
        raise ValueError("No interrupted calibration chronogram")
    index = data["next_index"]
    decision = data.get("partial_calibration") or {}
    if decision.get("protocol_version") != 2:
        raise ValueError("Waiting for the spectral analysis to identify the next pattern.")
    if (not decision.get("request_id") or decision.get("block_index") != index
            or decision.get("attempt") != data["steps"][str(index)]["attempts"]):
        raise ValueError("The recovery decision belongs to another block or attempt.")
    plan = data["blocks"][index]["chronogram_plan"]
    if isinstance(plan, str):
        plan = json.loads(plan)
    if decision.get("status") == "no_remaining_pattern" and decision.get("resume_stage_index") is None:
        return len(plan), []
    if decision.get("status") != "identified":
        raise ValueError("Waiting for a confirmed pattern followed by blank in the spectral analysis.")
    first = decision.get("resume_stage_index")
    if (type(first) is not int or not 2 <= first < len(plan) - 1 or first % 2
            or plan[first].get("role") != "pattern" or plan[first + 1].get("role") != "blank"):
        raise ValueError("Invalid pattern stage in the recovery decision.")
    return first, deepcopy(plan[first:])


def accepted_segment_frames(step, segments):
    """Select one contiguous plan prefix per attempt and number accepted frames."""
    selected = []
    for attempt in range(1, step["attempts"] + 1):
        segment = segments.get(str(attempt))
        current = [item for item in step["cloud_spectra"] if item["attempt"] == attempt]
        if segment is None:
            selected = current
            continue
        first = segment["analysis_from"]
        selected = [item for item in selected if item["stage_index"] < first]
        selected.extend(item for item in current if item["stage_index"] >= first)
    return [dict(item, frame_index=index) for index, item in enumerate(selected, 1)]
