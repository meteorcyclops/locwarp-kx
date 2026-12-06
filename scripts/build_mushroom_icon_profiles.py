"""Build compact five-element reference profiles for mushroom_icons.py.

This development-time builder reads the five labelled screenshots and writes
only downsampled HSV features.  Runtime detection accepts image bytes and has
no path-based image API.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from PIL import Image, ImageOps

from core.mushroom_icons import (
    REFERENCE_MODEL_VERSION,
    ELECTRIC_REFERENCE_BBOX_PX,
    ENABLED_TYPES,
    MAIN_TYPES,
    PATCH_HEIGHT,
    PATCH_WIDTH,
    REFERENCE_BBOX_PX,
    _electric_patch_for_image,
    _patch_for_image,
)


DEFAULT_REFERENCES = {
    "fire": Path("/Users/USER/Downloads/S__32776197_0.jpg"),
    "crystal": Path("/Users/USER/Downloads/S__32776198_0.jpg"),
    "water": Path("/Users/USER/Downloads/S__32776195_0.jpg"),
    "poison": Path("/Users/USER/Downloads/S__32776196_0.jpg"),
    "electric": Path("/Users/USER/Downloads/S__32849922.jpg"),
}

# Guard the development asset build against accidentally pointing the profile
# generator at a different screenshot with the same dimensions.  These are
# hashes only; the generated runtime asset never contains the source files.
EXPECTED_REFERENCE_SHA256 = {
    "fire": "65faa2626d3c546dde78c447371010a04da5fc977a14c39c3af1fb0b8e1585c2",
    "crystal": "8652eeff9e86d7724facfae358bb2a13da6450742ee6ca108cc8d27520af1a90",
    "water": "d954824ccac45ce3b9e648b2fc99afaac7537fd7ea9eb6c314ca241bf95ecab9",
    "poison": "62480828001df12d50ca1d664907415c9c5202ac49ec3e25fc6576fc88de75f7",
    "electric": "d302350cab91994014a114b874dffda1321ac7fa3ef3c98a856d631065d0b36a",
}

REFERENCE_CROPS = {
    **{icon_type: REFERENCE_BBOX_PX for icon_type in MAIN_TYPES},
    "electric": ELECTRIC_REFERENCE_BBOX_PX,
}


def build_profiles(references: dict[str, Path], *, allow_unverified: bool = False) -> dict:
    profiles = []
    for icon_type in ENABLED_TYPES:
        path = references[icon_type]
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if not allow_unverified and digest != EXPECTED_REFERENCE_SHA256[icon_type]:
            raise ValueError(
                f"{icon_type} reference hash mismatch for {path}; "
                "pass --allow-unverified only for an intentional new reference set"
            )
        with Image.open(path) as opened:
            image = ImageOps.exif_transpose(opened).convert("RGB")
            image.load()
        extractor = _patch_for_image if icon_type in MAIN_TYPES else _electric_patch_for_image
        width, height, _left, _top, patch, summary = extractor(image)
        if (width, height) != (869, 1884):
            raise ValueError(f"{path} must be the 869x1884 reference (got {width}x{height})")
        profiles.append(
            {
                "type": icon_type,
                "template_id": f"{icon_type}-reference-{path.stem.replace('S__', '').replace('_0', '')}",
                "source_dimensions": [width, height],
                "source_crop": list(REFERENCE_CROPS[icon_type]),
                "patch_dimensions": [PATCH_WIDTH, PATCH_HEIGHT],
                "patch": list(patch),
                "summary": summary,
            }
        )
    return {
        "schema_version": 1,
        "model_version": REFERENCE_MODEL_VERSION,
        "reference_only": True,
        "description": "Compact HSV/chroma patches derived from five labelled map screenshots; no raw screenshots.",
        "profiles": profiles,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("backend/data/mushroom_icons/profiles.json"))
    parser.add_argument(
        "--allow-unverified",
        action="store_true",
        help="permit explicitly supplied references whose hashes differ from the five labelled inputs",
    )
    for icon_type in ENABLED_TYPES:
        parser.add_argument(f"--{icon_type}", type=Path, default=DEFAULT_REFERENCES[icon_type])
    args = parser.parse_args()
    payload = build_profiles(
        {kind: getattr(args, kind) for kind in DEFAULT_REFERENCES},
        allow_unverified=args.allow_unverified,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    print(f"wrote {args.output} ({len(payload['profiles'])} profiles)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
