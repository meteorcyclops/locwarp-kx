"""Flight recorder: every captured frame and every scan step, for offline replay.

A device run used to leave one failure screenshot behind, so each bug cost a
new run.  The recorder keeps each distinct frame (content addressed by its
hash) and a JSON-lines event log with timing, so a whole run can be replayed
offline through the same gates (``scripts/mushroom_replay.py``).

Local only, bounded, and never on the action path: a recorder error is
swallowed and disables recording for the rest of the run.  It stores what
the scan already saw; it never captures, taps or writes GPS itself.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import time
from pathlib import Path
from typing import Any, Mapping

LOGGER = logging.getLogger(__name__)

# A full-resolution frame is ~4 MB; dense polling stores ~80 decision
# changes per 10 minutes.
MAX_SESSION_BYTES = 600 * 1024 * 1024
MAX_TOTAL_BYTES = 1536 * 1024 * 1024
KEEP_SESSIONS = 5


def _summary(frame: Mapping[str, Any]) -> dict[str, Any]:
    """Small, JSON-safe digest of what the scan decided about a frame."""
    detection = frame.get("icon_detection") if isinstance(frame.get("icon_detection"), Mapping) else {}
    diagnostics = detection.get("diagnostics") if isinstance(detection.get("diagnostics"), Mapping) else {}
    gate = diagnostics.get("map_frame") if isinstance(diagnostics.get("map_frame"), Mapping) else {}
    channel = diagnostics.get("marker_channel") if isinstance(diagnostics.get("marker_channel"), Mapping) else {}
    candidates = detection.get("candidates") if isinstance(detection.get("candidates"), list) else []
    view = frame.get("map_view_evidence") if isinstance(frame.get("map_view_evidence"), Mapping) else {}
    return {
        "screen_state": frame.get("screen_state"),
        "detector_reason": detection.get("reason"),
        "map_rejection": gate.get("rejection"),
        "road_style": gate.get("road_style"),
        "map_view": view.get("mode"),
        "anchors": channel.get("object_count"),
        "labels": channel.get("labels"),
        "candidates": [{"type": c.get("type"), "score": c.get("score"), "bbox": c.get("bbox")}
                       for c in candidates[:12] if isinstance(c, Mapping)],
    }


class FlightRecorder:
    def __init__(self, root: Path | str, session_id: str, *, clock=time.time,
                 max_session_bytes: int = MAX_SESSION_BYTES, max_total_bytes: int = MAX_TOTAL_BYTES,
                 keep_sessions: int = KEEP_SESSIONS) -> None:
        self.root = Path(root)
        self.session_id = session_id
        self.clock = clock
        self.max_session_bytes = max_session_bytes
        self.dir = self.root / session_id
        self.frames_dir = self.dir / "frames"
        self.enabled = True
        self.bytes_written = 0
        self.frames_skipped = 0
        self.frames_repeated = 0
        self._last_decision: tuple | None = None
        try:
            self.frames_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(self.root, 0o700)
            self._prune(keep_sessions, max_total_bytes)
            self._log = open(self.dir / "events.jsonl", "a", encoding="utf-8")
        except OSError as exc:
            LOGGER.warning("Mushroom flight recorder disabled reason=%s", type(exc).__name__)
            self.enabled = False

    def _prune(self, keep_sessions: int, max_total_bytes: int) -> None:
        """Drop the oldest recordings beyond the count or total-size budget."""
        sessions = sorted((p for p in self.root.iterdir() if p.is_dir() and p != self.dir),
                          key=lambda p: p.stat().st_mtime, reverse=True)

        def size(path: Path) -> int:
            return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())

        total = 0
        for index, path in enumerate(sessions):
            total += size(path)
            if index >= keep_sessions - 1 or total > max_total_bytes - self.max_session_bytes:
                shutil.rmtree(path, ignore_errors=True)

    def event(self, kind: str, **fields: Any) -> None:
        if not self.enabled:
            return
        try:
            record = {"t": self.clock(), "kind": kind, **fields}
            self._log.write(json.dumps(record, ensure_ascii=False, default=str, separators=(",", ":")) + "\n")
            self._log.flush()
        except (OSError, TypeError, ValueError) as exc:
            LOGGER.warning("Mushroom flight recorder disabled reason=%s", type(exc).__name__)
            self.enabled = False

    def frame(self, frame: Mapping[str, Any], *, mode: str, point: Any = None, epoch: Any = None) -> None:
        """Keep one captured frame (once per hash) and log its decision digest."""
        if not self.enabled:
            return
        frame_hash = frame.get("frame_hash")
        image = frame.get("image_bytes")
        stored = False
        summary = _summary(frame)
        point_id = point.get("id") if isinstance(point, Mapping) else None
        # Polls of a settled map repeat the same decision; keep the image only
        # when what the gates concluded changed (old map, loading, objects).
        decision = (point_id, mode, summary["screen_state"], summary["map_rejection"], summary["anchors"],
                    tuple(c["type"] for c in summary["candidates"]))
        repeated = decision == self._last_decision
        self._last_decision = decision
        if repeated:
            self.frames_repeated += 1
        elif isinstance(frame_hash, str) and isinstance(image, (bytes, bytearray)):
            target = self.frames_dir / f"{frame_hash}.png"
            try:
                if target.exists():
                    stored = True
                elif self.bytes_written + len(image) <= self.max_session_bytes:
                    temporary = target.with_suffix(".pending")
                    temporary.write_bytes(bytes(image))
                    os.replace(temporary, target)
                    self.bytes_written += len(image)
                    stored = True
                else:
                    self.frames_skipped += 1
            except OSError as exc:
                LOGGER.warning("Mushroom flight recorder frame not saved reason=%s", type(exc).__name__)
        self.event("capture", mode=mode, frame_hash=frame_hash, stored=stored, repeated=repeated,
                   point_id=point_id, epoch=epoch, capture_started_at=frame.get("capture_started_at"),
                   captured_at=frame.get("captured_at"), analysis_finished_at=frame.get("analysis_finished_at"),
                   **summary)

    def keep_image(self, frame_hash: Any, image: Any) -> None:
        """Always keep the frame an observation was recorded from."""
        if not self.enabled or not isinstance(frame_hash, str) or not isinstance(image, (bytes, bytearray)):
            return
        target = self.frames_dir / f"{frame_hash}.png"
        try:
            if not target.exists() and self.bytes_written + len(image) <= self.max_session_bytes:
                temporary = target.with_suffix(".pending")
                temporary.write_bytes(bytes(image))
                os.replace(temporary, target)
                self.bytes_written += len(image)
        except OSError as exc:
            LOGGER.warning("Mushroom flight recorder frame not saved reason=%s", type(exc).__name__)

    def close(self) -> None:
        if self.enabled:
            self.event("recorder_closed", bytes_written=self.bytes_written, frames_skipped=self.frames_skipped,
                       frames_repeated=self.frames_repeated)
            try:
                self._log.close()
            except OSError:
                pass
        self.enabled = False


__all__ = ["FlightRecorder"]
