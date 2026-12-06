"""Build marker-classifier prototypes and evaluate the mushroom detector.

Run from ``backend`` (``PYTHONPATH=.``).  Screenshots are read from the local
evidence store (default ``~/.locwarp/mushrooms/evidence``) read-only; only
feature vectors and metrics leave this script, never images.

    python ../scripts/mushroom_marker_dataset.py import-labels
    python ../scripts/mushroom_marker_dataset.py build-prototypes
    python ../scripts/mushroom_marker_dataset.py evaluate [--json out.json]

``import-labels`` reads label-collection observations (a read-only copy of
the observation database) and keeps every card title confirmed twice by the
game, with the anchor geometry it belonged to.

``evaluate`` reports three independent numbers:

* anchor localization: every hand-reviewed mushroom vs. marked_object_clues;
* element classification, holding out whole places (location_group) so the
  same mushroom seen on another day cannot leak into its own prediction;
* the full ``detect_element_icons`` output: element recall, type accuracy and
  the share of candidates that land on an element mushroom.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import sys
from collections import Counter, defaultdict
from pathlib import Path

from PIL import Image

from core import mushroom_marker_classifier as classifier
from core.mushroom_marker_objects import marked_object_clues

REPO = Path(__file__).resolve().parents[1]
DEFAULT_GT = REPO / "tools" / "mushroom_eval" / "ground_truth_v1.json"
DEFAULT_EVIDENCE = Path(os.path.expanduser("~/.locwarp/mushrooms/evidence"))
DEFAULT_OUT = REPO / "backend" / "data" / "mushroom_icons" / "marker_prototypes.json"
DEFAULT_CARD_LABELS = REPO / "tools" / "mushroom_eval" / "card_labels_v1.json"
DEFAULT_STORE = Path(os.path.expanduser("~/.locwarp/mushrooms"))
ELEMENTS = ("fire", "crystal", "water", "poison", "electric")


def _centre(box):
    return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2


def _inside(point, box, pad=.015):
    return (box["x"] - pad <= point[0] <= box["x"] + box["width"] + pad
            and box["y"] - pad <= point[1] <= box["y"] + box["height"] + pad)


def _load(gt_path: Path, evidence: Path):
    payload = json.loads(gt_path.read_text(encoding="utf-8"))
    for image_entry in payload["images"]:
        path = evidence / image_entry["evidence_name"]
        if not path.exists():
            continue
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != image_entry["evidence_sha256"]:
            continue  # the store changed; never evaluate against another frame
        yield image_entry, data


def _match(objects, clues):
    """Greedy one-to-one match of reviewed objects to detector clues."""
    used, pairs = set(), []
    for obj in objects:
        hit = next((j for j, clue in enumerate(clues)
                    if j not in used and _inside(_centre(clue["bbox"]), obj["bbox"])), None)
        if hit is not None:
            used.add(hit)
        pairs.append((obj, None if hit is None else clues[hit]))
    unmatched = [clue for j, clue in enumerate(clues) if j not in used]
    return pairs, unmatched


def _labelled_features(gt_path, evidence):
    rows = []
    for entry, data in _load(gt_path, evidence):
        image = Image.open(io.BytesIO(data)).convert("RGB")
        pairs, _ = _match(entry["objects"], marked_object_clues(image))
        for obj, clue in pairs:
            if clue is None or obj.get("occluded"):
                continue
            rows.append({
                "label": obj["label"],
                "group": entry["location_group"],
                "features": classifier.window_features(image, clue["marker_bbox"]),
            })
    return rows


def _card_label_features(path: Path, labels_dir: Path):
    """Features of objects whose type the game's own card confirmed."""
    if not path.exists():
        return []
    rows = []
    for entry in json.loads(path.read_text(encoding="utf-8"))["images"]:
        image_path = labels_dir / f'{entry["frame_hash"]}.bin'
        if not image_path.exists():
            continue
        data = image_path.read_bytes()
        if hashlib.sha256(data).hexdigest() != entry["frame_hash"]:
            continue
        image = Image.open(io.BytesIO(data)).convert("RGB")
        for obj in entry["objects"]:
            rows.append({"label": obj["label"], "group": entry["frame_hash"],
                         "features": classifier.window_features(image, obj["marker_bbox"])})
    return rows


def import_labels(args) -> int:
    import shutil
    import sqlite3
    import tempfile
    from core.mushroom_label_collection import LABEL_TYPES

    images: dict[str, dict] = {}
    with tempfile.TemporaryDirectory() as scratch:
        # Never open the live database: copy it (and its WAL) first.
        for suffix in ("", "-wal", "-shm"):
            source = args.store / f"observations.sqlite3{suffix}"
            if source.exists():
                shutil.copy2(source, Path(scratch) / source.name)
        db = sqlite3.connect(Path(scratch) / "observations.sqlite3")
        for (payload,) in db.execute("select payload_json from observations"):
            record = json.loads(payload)
            if record.get("search_mode") != "label" or record.get("simulated"):
                continue
            for item in record.get("label_records") or []:
                if (item.get("title_confirmed") is not True or item.get("card_type") not in LABEL_TYPES
                        or not isinstance(item.get("marker_bbox"), dict)):
                    continue
                entry = images.setdefault(item["overview_frame_hash"], {
                    "frame_hash": item["overview_frame_hash"], "session_id": record.get("session_id"),
                    "objects": []})
                entry["objects"].append({"bbox": item["bbox"], "marker_bbox": item["marker_bbox"],
                                         "label": item["card_type"], "size": item.get("card_size"),
                                         "title": item.get("card_title"), "predicted": item.get("predicted")})
        db.close()
    payload = {"schema": "locwarp-mushroom-card-labels-v1",
               "description": "Anchored objects whose game card title was read twice and agreed.",
               "images": sorted(images.values(), key=lambda entry: entry["frame_hash"])}
    args.card_labels.write_text(json.dumps(payload, ensure_ascii=False, indent=0) + "\n", encoding="utf-8")
    counts = Counter(obj["label"] for entry in images.values() for obj in entry["objects"])
    agree = sum(obj["label"] == obj["predicted"] for entry in images.values() for obj in entry["objects"])
    total = sum(counts.values())
    print(f"{len(images)} overview images, {total} card labels {dict(counts)}; "
          f"classifier agreed on {agree}/{total} -> {args.card_labels}")
    return 0


def build_prototypes(args) -> int:
    rows = _labelled_features(args.ground_truth, args.evidence)
    rows += _card_label_features(args.card_labels, args.store / "labels")
    counts = Counter(row["label"] for row in rows)
    payload = {
        "feature_version": classifier.FEATURE_VERSION,
        "description": "Feature vectors of hand-reviewed anchored map objects; no images.",
        "ground_truth_sha256": hashlib.sha256(args.ground_truth.read_bytes()).hexdigest(),
        "label_counts": dict(sorted(counts.items())),
        "prototypes": [[row["label"], [round(v, 5) for v in row["features"]]] for row in rows],
    }
    args.out.write_text(json.dumps(payload, separators=(",", ":")) + "\n", encoding="utf-8")
    print(f"wrote {len(rows)} prototypes {dict(counts)} -> {args.out}")
    return 0


def _knn(features, train):
    nearest = sorted((classifier._distance(features, proto), label) for label, proto in train)[:classifier.K]
    weights = defaultdict(float)
    for distance, label in nearest:
        weights[label] += 1.0 / (distance + 1e-3)
    label, weight = max(weights.items(), key=lambda pair: pair[1])
    if label != "regular" and weight / sum(weights.values()) < classifier.MIN_ELEMENT_SCORE:
        label = "regular"
    return label


def _rates(confusion):
    result = {}
    for label in ELEMENTS:
        positives = sum(v for (truth, _), v in confusion.items() if truth == label)
        predicted = sum(v for (_, guess), v in confusion.items() if guess == label)
        correct = confusion[(label, label)]
        result[label] = {"n": positives, "recall": correct / positives if positives else None,
                         "precision": correct / predicted if predicted else None}
    return result


def evaluate(args) -> int:
    from core.mushroom_icons import MODEL_VERSION, detect_element_icons

    anchor = Counter()
    detector = Counter()
    detector_types = Counter()
    per_type = Counter()
    rows = []
    for entry, data in _load(args.ground_truth, args.evidence):
        image = Image.open(io.BytesIO(data)).convert("RGB")
        clues = marked_object_clues(image)
        pairs, unmatched = _match(entry["objects"], clues)
        for obj, clue in pairs:
            key = "occluded" if obj.get("occluded") else "visible"
            anchor[f"{key}_total"] += 1
            anchor[f"{key}_found"] += clue is not None
            if clue is not None and not obj.get("occluded"):
                rows.append((obj["label"], entry["location_group"],
                             classifier.window_features(image, clue["marker_bbox"])))
        anchor["unmatched_clues"] += len(unmatched)

        result = detect_element_icons(data)
        candidates = result.get("candidates", [])
        detector["candidates"] += len(candidates)
        for candidate in candidates:
            hits = [obj for obj in entry["objects"] if _inside(_centre(candidate["bbox"]), obj["bbox"], .02)]
            if not hits:
                detector["candidate_on_nothing"] += 1
            elif any(obj["label"] != "regular" for obj in hits):
                detector["candidate_on_element"] += 1
            else:
                detector["candidate_on_regular"] += 1
        for obj in entry["objects"]:
            if obj["label"] == "regular":
                continue
            per_type[obj["label"]] += 1
            hits = [c for c in candidates if _inside(_centre(c["bbox"]), obj["bbox"], .02)]
            detector["elements"] += 1
            detector["elements_localized"] += bool(hits)
            if any(c["type"] == obj["label"] for c in hits):
                detector["elements_typed"] += 1
                detector_types[obj["label"]] += 1

    rows += [(row["label"], row["group"], row["features"])
             for row in _card_label_features(args.card_labels, args.store / "labels")]
    confusion = Counter()
    for index, (label, group, features) in enumerate(rows):
        train = [(other[0], other[2]) for other in rows if other[1] != group]
        confusion[(label, _knn(features, train))] += 1
    element_rows = [(t, g) for (t, g) in confusion.elements() if t in ELEMENTS]
    flagged = sum(v for (t, g), v in confusion.items() if g in ELEMENTS)
    flagged_correct = sum(v for (t, g), v in confusion.items() if g in ELEMENTS and t == g)

    report = {
        "detector_model_version": MODEL_VERSION,
        "anchor": {
            "visible_recall": anchor["visible_found"] / max(1, anchor["visible_total"]),
            "visible_total": anchor["visible_total"],
            "occluded_found": f'{anchor["occluded_found"]}/{anchor["occluded_total"]}',
            "clues_without_reviewed_object": anchor["unmatched_clues"],
        },
        "classifier_location_held_out": {
            "objects": len(rows),
            "element_recall": sum(1 for t, g in element_rows if t == g) / max(1, len(element_rows)),
            "element_precision": flagged_correct / max(1, flagged),
            "per_type": _rates(confusion),
        },
        "detector": {
            "candidates": detector["candidates"],
            "candidate_precision": detector["candidate_on_element"] / max(1, detector["candidates"]),
            "candidate_on_regular": detector["candidate_on_regular"],
            "candidate_on_nothing": detector["candidate_on_nothing"],
            "element_recall": detector["elements_localized"] / max(1, detector["elements"]),
            "element_typed": detector["elements_typed"] / max(1, detector["elements"]),
            "per_type_typed": {k: f"{detector_types[k]}/{v}" for k, v in sorted(per_type.items())},
        },
    }
    text = json.dumps(report, indent=2, ensure_ascii=False)
    print(text)
    if args.json:
        Path(args.json).write_text(text + "\n", encoding="utf-8")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=("import-labels", "build-prototypes", "evaluate"))
    parser.add_argument("--ground-truth", type=Path, default=DEFAULT_GT)
    parser.add_argument("--evidence", type=Path, default=DEFAULT_EVIDENCE)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--json")
    parser.add_argument("--card-labels", type=Path, default=DEFAULT_CARD_LABELS)
    parser.add_argument("--store", type=Path, default=DEFAULT_STORE)
    args = parser.parse_args(argv)
    if not args.evidence.is_dir():
        print(f"evidence store not found: {args.evidence}", file=sys.stderr)
        return 2
    if args.command == "import-labels":
        return import_labels(args)
    return build_prototypes(args) if args.command == "build-prototypes" else evaluate(args)


if __name__ == "__main__":
    raise SystemExit(main())
