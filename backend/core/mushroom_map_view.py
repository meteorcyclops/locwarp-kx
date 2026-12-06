"""Read the selected map-view tile; never infer bird's-eye from green scenery.

Only the verified portrait layout is supported. The white selection border
must be present on both horizontal edges of exactly one tile. This evidence
is for non-consuming view navigation, not geographic position verification.
"""
from PIL import Image


def map_view_evidence(image: Image.Image) -> dict:
    width, height = image.size
    if width < 300 or height < 650 or not .43 <= width / height <= .50:
        return {"mode": "unknown", "reason": "unsupported_map_view_layout"}
    image = image.convert("RGB")

    def edge_score(x0, x1, y0, y1):
        left, right = round(width * x0), round(width * x1)
        scores = []
        for y in range(round(height * y0), round(height * y1) + 1):
            pixels = [image.getpixel((x, y)) for x in range(left, right)]
            scores.append(sum(min(p) > 225 and max(p) - min(p) < 35 for p in pixels) / max(1, len(pixels)))
        return max(scores, default=0.)

    scores = {}
    for mode, x0, x1 in (("walking", .426, .470), ("birdseye", .527, .570)):
        scores[mode] = [edge_score(x0, x1, .893, .897), edge_score(x0, x1, .929, .933)]
    selected = [mode for mode, values in scores.items() if min(values) >= .70]
    mode = "unknown"
    if len(selected) == 1:
        other = "walking" if selected[0] == "birdseye" else "birdseye"
        if max(scores[other]) < .40:
            mode = selected[0]
    return {"mode": mode, "selection_edges": scores, "model_version": "map-view-portrait-v1"}
