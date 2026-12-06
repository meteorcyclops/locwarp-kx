"""Conservative iPhone ordinary-petal zero glyph check, not an OCR alias.

Only an isolated dark glyph on the white count badge can match. The template
is the actual numeric 0 in the user-confirmed iPhone 1179x2556 petal menu, not
an inferred empty bottle. Missing pixels, letters, multiple digits and clipped
glyphs remain unknown. This recognizer can never manufacture positive stock.
"""
from PIL import Image

ZERO = (
    ".......#####........", ".....#########......", "....###########.....",
    "...#############....", "..######....#####...", "..#####......####...",
    ".#####.......#####..", ".####.........####..", ".####.........####..",
    ".####.........#####.", "#####.........#####.", "#####.........#####.",
    "#####..........####.", "#####..........####.", "#####.........#####.",
    ".####.........#####.", ".####.........####..", ".####.........####..",
    ".#####.......#####..", "..####.......#####..", "..#####.....#####...",
    "...######.######....", "....############....", ".....##########.....",
    "......#######.......",
)
# Same confirmed zero after the inventory sheet scrolls (subpixel raster phase).
ZERO_SCROLLED = (
    ".........##........", "......#######......", "....###########....",
    "...#############...", "...#####...######..", "..#####.....#####..",
    "..####.......#####.", ".#####........####.", ".####.........####.",
    ".####.........#####", "#####.........#####", "#####.........#####",
    "#####..........####", "#####..........####", "#####.........#####",
    "#####.........#####", ".####.........#####", ".####.........####.",
    ".#####........####.", ".#####.......#####.", "..#####......####..",
    "...#####...######..", "...#############...", "....###########....",
    "......#######......",
)

# Zero glyphs visually verified in iPhone run19/page030 and run20/page057.
# Subpixel rasterization differs across columns. Only the wide catalog field
# uses these variants; the .94 shape threshold and single-component checks stay.
ZERO_CATALOG = (
    (".......#####.......", ".....#########.....", "....###########....",
     "...#############...", "..#####.....#####..", ".#####......#####..",
     ".#####.......#####.", ".####.........####.", ".####.........####.",
     "#####.........####.", "#####.........#####", "####..........#####",
     "####..........#####", "####..........#####", "#####.........#####",
     "#####.........####.", "#####.........####.", ".####.........####.",
     ".#####.......#####.", ".#####.......####..", "..#####.....#####..",
     "...#############...", "...############....", "....##########.....",
     "......######......."),
    ("......#######......", "....###########....", "...#############...",
     "..###############..", "..#####.....#####..", ".#####.......#####.",
     ".####.........####.", ".####.........#####", "####...........####",
     "####...........####", "####...........####", "####...........####",
     "####...........####", "####...........####", "####...........####",
     "####...........####", "####...........####", ".####.........#####",
     ".####.........####.", ".#####.......#####.", "..#####.....#####..",
     "...##############..", "...#############...", ".....##########....",
     "......#######......"),
    (".......#####.......", ".....#########.....", "....###########....",
     "...#############...", "..#####.....#####..", ".#####.......####..",
     ".#####.......#####.", ".####.........####.", "#####.........####.",
     "#####.........####.", "#####.........#####", "####..........#####",
     "####..........#####", "####..........#####", "#####.........####.",
     "#####.........####.", ".####.........####.", ".####.........####.",
     ".#####.......#####.", ".#####.......####..", "..#####.....#####..",
     "...#############...", "....###########....", ".....#########.....",
     ".......#####......."),
    (".......######......", ".....##########....", "....############...",
     "...##############..", "..#####.....#####..", ".#####.......#####.",
     ".####.........####.", ".####.........#####", "#####..........####",
     "#####..........####", "####...........####", "####...........####",
     "####...........####", "####...........####", "####...........####",
     "####...........####", "#####..........####", ".####..........####",
     ".####.........#####", ".#####........####.", "..#####......#####.",
     "..#######..######..", "...#############...", "....###########....",
     "......########....."),
)


def _catalog_zero_shape_score(actual, templates):
    """Tolerate subpixel edges only for a closed, centred single-hole zero.

    This is not a missing-OCR fallback or a lower template threshold. Require
    the same glyph topology, close pixel overlap and bidirectional one-pixel
    edge agreement. A bar (8), open loop, off-centre hole (6/9) or solid glyph
    fails independently of any edge match.
    """
    width, height = 19, 25
    empty = {(x,y) for y in range(height) for x in range(width)} - actual
    holes = []
    while empty:
        seed = empty.pop()
        pending, component = [seed], {seed}
        while pending:
            x,y = pending.pop()
            for p in ((x-1,y),(x+1,y),(x,y-1),(x,y+1)):
                if p in empty:
                    empty.remove(p); component.add(p); pending.append(p)
        if not any(x in (0,width-1) or y in (0,height-1) for x,y in component):
            holes.append(component)
    if len(holes) != 1:
        return None
    hole = holes[0]
    left,right = min(x for x,y in hole),max(x for x,y in hole)
    top,bottom = min(y for x,y in hole),max(y for x,y in hole)
    if not (.35 <= (right-left+1)/width <= .65
            and .55 <= (bottom-top+1)/height <= .80
            and .42 <= (left+right)/(2*(width-1)) <= .58
            and .42 <= (top+bottom)/(2*(height-1)) <= .58
            and .20 <= len(hole)/(width*height) <= .40):
        return None
    def expand(points):
        return {(x+dx,y+dy) for x,y in points
                for dx in (-1,0,1) for dy in (-1,0,1)}
    expanded_actual = expand(actual)
    scores = []
    for expected in templates:
        if len(actual & expected)/len(actual | expected) < .90:
            continue
        score = min(len(actual & expand(expected))/len(actual),
                    len(expected & expanded_actual)/len(expected))
        if score >= .99:
            scores.append(score)
    return min(scores) if scores else None


def zero_badge(image_path, point, *, catalog_badge=False):
    """Return shape similarity only for an unambiguous zero, otherwise None."""
    x, y = point
    # Fully visible first catalog labels can be at y=.466 after a scroll.
    # Ordinary-card calibration and the header exclusion remain unchanged.
    minimum_y = .44 if catalog_badge else .50
    if not (.12 < x < .85 and minimum_y < y < .94):
        return None
    with Image.open(image_path) as raw:
        if raw.size != (1179, 2556):
            return None
        # Include the entire 1-3 digit field, excluding the orange '+' button
        # and nectar. Scan connected ink components, never just the last digit.
        # Catalog badges can sit farther right than the ordinary selected-card
        # badge. Include the entire 1-3 digit field, never shift a narrow crop
        # onto just the trailing zero of a positive count.
        left_offset, right_offset = (.005, .145) if catalog_badge else (.006, .077)
        im = raw.convert("RGB").crop((round((x+left_offset)*1179), round((y-.062)*2556),
                                       round((x+right_offset)*1179), round((y-.037)*2556)))
    pixels = im.load()
    ink = {(i,j) for j in range(im.height) for i in range(im.width)
           if max(pixels[i,j]) < 110}
    components = []
    while ink:
        seed = ink.pop()
        pending, component = [seed], {seed}
        while pending:
            a,b = pending.pop()
            for p in ((a-1,b), (a+1,b), (a,b-1), (a,b+1)):
                if p in ink:
                    ink.remove(p)
                    component.add(p)
                    pending.append(p)
        if len(component) >= 4:
            # The bottle edge enters the left of this calibrated ROI. It is
            # connected to the top/left boundary, unlike badge numerals, and
            # must end before the right-aligned single-digit field.
            left_edge = min(p[0] for p in component) == 0
            before_number = max(p[0] for p in component) < im.width * .55
            bottle = (len(component) > 500 and min(p[1] for p in component) == 0)
            if left_edge and before_number and (bottle or len(component) < 12):
                continue
            components.append(component)
    if len(components) != 1:
        return None
    glyph = components[0]
    left, right = min(p[0] for p in glyph), max(p[0] for p in glyph)
    top, bottom = min(p[1] for p in glyph), max(p[1] for p in glyph)
    width, height = right-left+1, bottom-top+1
    if (left < 2 or top < 2 or right >= im.width-2 or bottom >= im.height-2
            or not 17 <= width <= 25 or not 22 <= height <= 32):
        return None
    # The immediate background must be white. Dark bottle edges cannot count.
    # Do not mistake antialiased edge pixels for non-white background.
    antialias_margin = 1 if catalog_badge else 0
    border = [(i,j) for j in range(top-2,bottom+3) for i in range(left-2,right+3)
              if (i < left-antialias_margin or i > right+antialias_margin
                  or j < top-antialias_margin or j > bottom+antialias_margin)]
    if sum(min(pixels[i,j]) >= 220 for i,j in border) / len(border) < .90:
        return None
    mask = Image.new("1", (width,height))
    for i,j in glyph:
        mask.putpixel((i-left,j-top), 1)
    scaled = mask.resize((19,25), Image.Resampling.NEAREST)
    actual = {(i,j) for j in range(25) for i in range(19) if scaled.getpixel((i,j))}
    variants = (ZERO, ZERO_SCROLLED) + (ZERO_CATALOG if catalog_badge else ())
    templates = [{(i,j) for j,row in enumerate(template) for i,v in enumerate(row) if v == "#"}
                 for template in variants]
    score = max(len(actual & expected) / len(actual | expected) for expected in templates)
    if score >= .94:
        return score
    return _catalog_zero_shape_score(actual, templates) if catalog_badge else None
