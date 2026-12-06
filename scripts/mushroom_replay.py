"""Replay a flight recording (or a folder of frames) through today's gates.

Run from ``backend`` (``PYTHONPATH=.``).  Read-only: it never touches a
phone, GPS or the observation database.

    python ../scripts/mushroom_replay.py                 # latest recording
    python ../scripts/mushroom_replay.py --session <id>  # one recording
    python ../scripts/mushroom_replay.py --frames DIR    # any *.bin/*.png frames

For a recording it prints:
* timing per point (GPS dispatch -> ACK -> first capture -> observation),
* where and why the run ended,
* every frame re-run through map recognition, the detector and the radar
  clear-map gate, with the frames whose decision differs from the recording.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import statistics
import sys
from collections import Counter
from pathlib import Path

from PIL import Image

from core.mushroom_clear_map import radar_map_evidence
from core.mushroom_icons import detect_element_icons
from core.mushroom_map_view import map_view_evidence

DEFAULT_ROOT = Path(os.path.expanduser("~/.locwarp/mushrooms/recordings"))


def evidence_frames(directory: Path) -> dict:
    """screenshot_hash -> evidence path for this recording's observations.

    Observation images live in the store's evidence folder, not the
    recording.  The database is opened read-only (copied first when the
    live file cannot be opened that way).
    """
    import shutil
    import sqlite3
    import tempfile

    store = directory.parent.parent
    database = store / "observations.sqlite3"
    events = [json.loads(line) for line in (directory / "events.jsonl").read_text(encoding="utf-8").splitlines()
              if line.strip()]
    wanted = {e.get("record_id"): e.get("screenshot_hash") for e in events
              if e.get("kind") == "observation" and e.get("record_id")}
    if not wanted or not database.exists():
        return {}
    with tempfile.TemporaryDirectory() as scratch:
        for suffix in ("", "-wal", "-shm"):
            source = Path(str(database) + suffix)
            if source.exists():
                shutil.copy2(source, Path(scratch) / ("observations.sqlite3" + suffix))
        connection = sqlite3.connect(Path(scratch) / "observations.sqlite3")
        try:
            rows = connection.execute(
                f"SELECT record_id, evidence_name FROM observations WHERE record_id IN ({','.join('?' * len(wanted))})",
                list(wanted)).fetchall()
        finally:
            connection.close()
    return {wanted[record]: store / "evidence" / name for record, name in rows if name}


def gates(data: bytes) -> dict:
    """Today's decisions for one frame, in the recorder's summary shape."""
    detection = detect_element_icons(data, legacy=False)  # what radar runs
    image = Image.open(io.BytesIO(data)).convert("RGB")
    view = map_view_evidence(image)
    diagnostics = detection.get("diagnostics") or {}
    gate = diagnostics.get("map_frame") or {}
    clear = radar_map_evidence({"image_bytes": data, "screen_state": detection.get("screen_state"),
                                "map_view_evidence": view, "ocr": {"lines": []}, "icon_detection": detection})
    return {
        "screen_state": detection.get("screen_state"),
        "map_rejection": gate.get("rejection"),
        "road_style": gate.get("road_style"),
        "map_view": view.get("mode"),
        "anchors": (diagnostics.get("marker_channel") or {}).get("object_count"),
        "candidates": sorted(c.get("type") for c in detection.get("candidates", [])),
        "radar_clear": clear.get("valid"),
        "radar_clear_reason": clear.get("reason"),
        "sparse": gate.get("rejection") in ("road_network_missing", "map_texture_missing")
                  and view.get("mode") == "birdseye",
    }


def quantiles(values):
    values = [v for v in values if isinstance(v, (int, float))]
    if not values:
        return "n/a"
    if len(values) < 4:
        return " / ".join(f"{v:.1f}" for v in sorted(values))
    q = statistics.quantiles(values, n=4)
    return f"median {statistics.median(values):.1f}s (p25 {q[0]:.1f}, p75 {q[2]:.1f}, max {max(values):.1f})"


def replay_recording(directory: Path) -> dict:
    events = [json.loads(line) for line in (directory / "events.jsonl").read_text(encoding="utf-8").splitlines()
              if line.strip()]
    traces = [e["trace"] for e in events if e.get("kind") == "trace"]
    observations = [e for e in events if e.get("kind") == "observation"]
    captures = [e for e in events if e.get("kind") == "capture"]
    started = next((e for e in events if e.get("kind") == "session_started"), {})

    # Timing per point from the trace stream and captures.
    dispatch = [t for t in traces if t.get("event") == "gps_dispatch"]
    acks = [t for t in traces if t.get("event") == "gps_ack"]
    gaps = [b["at"] - a["at"] for a, b in zip(dispatch, dispatch[1:])]
    first_capture, observed = [], []
    for obs in observations:
        ack = obs.get("gps_ack_at")
        if not isinstance(ack, (int, float)):
            continue
        firsts = [c["captured_at"] for c in captures if c.get("mode") == "map"
                  and isinstance(c.get("captured_at"), (int, float)) and c["captured_at"] >= ack
                  and c.get("point_id") == obs.get("point_id")]
        if firsts:
            first_capture.append(min(firsts) - ack)
        if isinstance(obs.get("observed_at"), (int, float)):
            observed.append(obs["observed_at"] - ack)
    terminal = next((t for t in reversed(traces) if t.get("event") == "terminal"), traces[-1] if traces else {})

    # Re-run every stored frame through today's gates.
    differences, decisions = [], Counter()
    evidence = evidence_frames(directory)
    for capture in captures:
        path = directory / "frames" / f'{capture.get("frame_hash")}.png'
        if not path.exists():
            path = evidence.get(capture.get("frame_hash"))
        if path is None or not path.exists():
            continue
        now = gates(path.read_bytes())
        decisions[(capture.get("mode"), now["screen_state"], now["radar_clear_reason"])] += 1
        then = {"screen_state": capture.get("screen_state"), "map_rejection": capture.get("map_rejection"),
                "candidates": sorted(c.get("type") for c in capture.get("candidates") or [])}
        changed = {k: (then[k], now[k]) for k in then if then[k] != now[k]}
        if changed:
            differences.append({"frame": capture.get("frame_hash", "")[:12], "point": capture.get("point_id"),
                                "changed": changed})
    return {
        "session": directory.name,
        "mode": started.get("search_mode"),
        "points_observed": len(observations),
        "gps_writes": len(dispatch),
        "acks": len(acks),
        "ended": {"state": terminal.get("state"), "reason": terminal.get("reason"),
                  "elapsed_seconds": terminal.get("elapsed_seconds"), "read_stage": terminal.get("read_stage")},
        "timing": {"dispatch_to_dispatch": quantiles(gaps), "ack_to_first_capture": quantiles(first_capture),
                   "ack_to_observation": quantiles(observed)},
        "outcomes": Counter(o.get("reason") for o in observations).most_common(),
        "wait_modes": Counter(o.get("candidate_wait_mode") for o in observations).most_common(),
        "element_candidates": sum(len(o.get("observed_icon_candidates") or []) for o in observations),
        "frames_replayed": sum(decisions.values()),
        "replay_decisions": [[*k, v] for k, v in decisions.most_common()],
        "decision_changes": differences,
    }


def replay_frames(folder: Path) -> dict:
    tally, flagged = Counter(), []
    for path in sorted(list(folder.glob("*.bin")) + list(folder.glob("*.png"))):
        now = gates(path.read_bytes())
        tally[(now["screen_state"], now["road_style"], now["radar_clear_reason"])] += 1
        if now["radar_clear"] is False and now["screen_state"] == "map":
            flagged.append({"frame": path.name, "reason": now["radar_clear_reason"]})
    return {"frames": sum(tally.values()), "decisions": [[*k, v] for k, v in tally.most_common()],
            "map_frames_blocked_by_radar_gate": flagged}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--session")
    parser.add_argument("--frames", type=Path)
    parser.add_argument("--json")
    args = parser.parse_args(argv)
    if args.frames:
        report = replay_frames(args.frames)
    else:
        if args.session:
            directory = args.root / args.session
        else:
            sessions = sorted((p for p in args.root.glob("*") if (p / "events.jsonl").exists()),
                              key=lambda p: p.stat().st_mtime)
            if not sessions:
                print(f"no recordings under {args.root}", file=sys.stderr)
                return 2
            directory = sessions[-1]
        report = replay_recording(directory)
    text = json.dumps(report, indent=2, ensure_ascii=False, default=str)
    print(text)
    if args.json:
        Path(args.json).write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
