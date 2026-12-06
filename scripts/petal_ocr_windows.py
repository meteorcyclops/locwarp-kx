"""Windows petal OCR with the same JSON contract as macos/petal-ocr.

The macOS helper is a one-shot Swift/Vision process.  On Windows the petal
worker calls this module in-process (no helper process per frame) through
``petal_probe.run_ocr`` when the OCR path is :data:`BUILTIN_OCR`.  It uses the
Windows.Media.Ocr engine for Traditional Chinese, which needs the Windows
"Chinese (Traditional)" OCR language feature.

Contract (identical to the Swift helper):
- coordinates are normalized to the ORIGINAL screenshot, top-left origin, even
  for an ROI crop;
- an ROI is enlarged 3x with 20 px of white padding before recognition, as
  the Swift helper does for small badges;
- ``--batch-roi`` returns ``{"batch": [...]}`` aligned with the ROIs.

Windows.Media.Ocr reports no per-line confidence.  Lines are reported with
confidence 1.0; the callers' exact-pattern gates (for example a 1-4 digit
badge) still apply, but low-confidence Vision reads that macOS would reject
are accepted here.

Run directly for diagnostics: ``python petal_ocr_windows.py shot.png
[--roi x y w h | --batch-roi ...]``.
"""
from __future__ import annotations

import asyncio
import json
import math
import sys
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterable, Sequence

BUILTIN_OCR = "builtin-windows-ocr"
LANGUAGE_TAGS = ("zh-Hant-TW", "zh-TW", "zh-Hant", "zh-Hant-HK", "zh-HK")
ROI_SCALE = 3
ROI_PADDING = 20
METHOD = "windows_media_ocr"


def is_builtin(helper: Any) -> bool:
    return str(helper) == BUILTIN_OCR


@dataclass(frozen=True)
class Roi:
    x: float
    y: float
    width: float
    height: float

    @classmethod
    def parse(cls, values: Sequence[Any]) -> "Roi":
        if len(values) != 4:
            raise ValueError("ROI requires x y width height")
        try:
            numbers = [float(value) for value in values]
        except (TypeError, ValueError) as exc:
            raise ValueError("ROI values must be finite numbers") from exc
        if not all(math.isfinite(value) for value in numbers):
            raise ValueError("ROI values must be finite numbers")
        x, y, width, height = numbers
        if x < 0 or y < 0 or width <= 0 or height <= 0 or x + width > 1 or y + height > 1:
            raise ValueError("ROI must be inside normalized image bounds")
        return cls(x, y, width, height)


@dataclass(frozen=True)
class Region:
    """An image to recognize and where it sits in the original screenshot."""

    image: Any
    x: float
    y: float
    width: float
    height: float


@dataclass(frozen=True)
class Word:
    text: str
    left: float
    top: float
    width: float
    height: float


# A recognizer receives a PIL RGB image and returns lines, each a list of
# words with pixel boxes in that image.
Recognizer = Callable[[Any], Awaitable[list[list[Word]]]]


def make_region(image: Any, roi: Roi | None, *, scale: int = ROI_SCALE,
                padding: int = ROI_PADDING) -> Region:
    """Crop/enlarge exactly like the Swift helper (floor/ceil pixel edges)."""
    from PIL import Image

    if roi is None:
        return Region(image, 0.0, 0.0, 1.0, 1.0)
    width, height = image.size
    left = math.floor(roi.x * width)
    top = math.floor(roi.y * height)
    right = math.ceil((roi.x + roi.width) * width)
    bottom = math.ceil((roi.y + roi.height) * height)
    pixel_width, pixel_height = right - left, bottom - top
    if pixel_width < 1 or pixel_height < 1:
        raise ValueError("ROI is smaller than one pixel")
    cropped = image.crop((left, top, right, bottom))
    if scale != 1:
        cropped = cropped.resize((pixel_width * scale, pixel_height * scale), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (pixel_width * scale + 2 * padding,
                               pixel_height * scale + 2 * padding), "white")
    canvas.paste(cropped, (padding, padding))
    pad = padding / scale
    return Region(canvas,
                  (left - pad) / width,
                  (top - pad) / height,
                  (pixel_width + 2 * pad) / width,
                  (pixel_height + 2 * pad) / height)


def _is_ascii_word_char(char: str) -> bool:
    return char.isascii() and char.isalnum()


def join_words(words: Iterable[str]) -> str:
    """Windows OCR splits CJK text into one word per character; rejoin it.

    A space is kept only between two Latin/digit runs (``Lv 12``), never
    inside Chinese (``白色花瓣``) or between Chinese and a number.
    """
    text = ""
    for word in words:
        word = word.strip()
        if not word:
            continue
        if text and _is_ascii_word_char(text[-1]) and _is_ascii_word_char(word[0]):
            text += " "
        text += word
    return text


def region_lines(region: Region, lines: list[list[Word]]) -> list[dict[str, Any]]:
    """Map recognizer lines (pixel boxes in the region image) to the contract."""
    image_width, image_height = region.image.size
    result = []
    for words in lines:
        words = [word for word in words if word.text.strip()]
        if not words:
            continue
        left = min(word.left for word in words)
        top = min(word.top for word in words)
        right = max(word.left + word.width for word in words)
        bottom = max(word.top + word.height for word in words)
        result.append({
            "text": join_words(word.text for word in words),
            "confidence": 1.0,
            "x": region.x + left / image_width * region.width,
            "y": region.y + top / image_height * region.height,
            "width": (right - left) / image_width * region.width,
            "height": (bottom - top) / image_height * region.height,
        })
    return result


@dataclass(frozen=True)
class Fallback:
    """An extra ROI attempt when the primary read finds nothing.

    Mirrors the Swift helper's ``fast_fallback``: Windows OCR, like Vision,
    can miss an isolated digit on a small badge.  A fallback only ever adds
    text that an engine actually read; missing text never becomes zero.
    """

    method: str
    recognizer: Recognizer
    scale: int = ROI_SCALE
    padding: int = ROI_PADDING
    tile: bool = False


@dataclass(frozen=True)
class Tiled:
    """Two copies of a region's ink columns; ``offset`` maps copy 1 back."""

    image: Any
    offset: float  # region x of the first copy's left edge
    span: float    # tiled x where the second copy begins


INK_THRESHOLD = 40


def tile_image(image: Any) -> Tiled:
    """The region's ink twice, side by side with a narrow gap.

    Windows.Media.Ocr never reports a lone character (a one-digit badge reads
    as nothing at any scale or language).  Two copies close together read as
    one line; :func:`untile_lines` accepts it only if both copies agree.
    """
    from PIL import Image

    gray = image.convert("L")
    width, height = gray.size
    pixels = gray.load()
    border = [pixels[x, 0] for x in range(width)] + [pixels[x, height - 1] for x in range(width)]
    border += [pixels[0, y] for y in range(height)] + [pixels[width - 1, y] for y in range(height)]
    background = sorted(border)[len(border) // 2]
    columns = [x for x in range(width)
               if any(abs(pixels[x, y] - background) > INK_THRESHOLD for y in range(height))]
    rows = [y for y in range(height)
            if any(abs(pixels[x, y] - background) > INK_THRESHOLD for x in range(width))]
    fill = image.convert("RGB").getpixel((0, 0))
    if not columns or not rows:
        left, right, gap = 0, width, 0
    else:
        ink_height = rows[-1] - rows[0] + 1
        margin = max(2, ink_height // 8)
        left, right = max(0, columns[0] - margin), min(width, columns[-1] + 1 + margin)
        gap = max(6, ink_height // 3)
    copy = image.convert("RGB").crop((left, 0, right, height))
    canvas = Image.new("RGB", (copy.width * 2 + gap, height), fill)
    canvas.paste(copy, (0, 0))
    canvas.paste(copy, (copy.width + gap, 0))
    return Tiled(canvas, float(left), float(copy.width + gap / 2))


def untile_lines(tiled: Tiled, lines: list[list[Word]]) -> list[list[Word]]:
    """Accept a tiled read only when both copies read exactly the same text.

    A word that straddles the copies must itself be a doubled string and is
    split in half.  Anything else (``71``, one copy unread, stray marks) is
    discarded, so the fallback only confirms what both copies show.
    """
    first: list[Word] = []
    second: list[Word] = []
    for words in lines:
        for word in words:
            text = word.text.strip()
            if not text:
                continue
            right = word.left + word.width
            if word.left < tiled.span < right:
                half = len(text) // 2
                if len(text) < 2 or len(text) % 2 or text[:half] != text[half:]:
                    return []
                first.append(Word(text[:half], word.left, word.top, tiled.span - word.left, word.height))
                second.append(Word(text[half:], tiled.span, word.top, right - tiled.span, word.height))
            elif word.left + word.width / 2 < tiled.span:
                first.append(Word(text, word.left, word.top, word.width, word.height))
            else:
                second.append(Word(text, word.left, word.top, word.width, word.height))
    one = join_words(word.text for word in first).replace(" ", "")
    two = join_words(word.text for word in second).replace(" ", "")
    if not one or one != two:
        return []
    left = min(word.left for word in first)
    top = min(word.top for word in first)
    right = max(word.left + word.width for word in first)
    bottom = max(word.top + word.height for word in first)
    return [[Word(one, left + tiled.offset, top, right - left, bottom - top)]]


async def recognize_image(image: Any, rois: Sequence[Roi | None], recognizer: Recognizer,
                          *, batch: bool, fallbacks: Sequence[Fallback] = ()) -> dict[str, Any]:
    width, height = image.size
    started = time.perf_counter()
    results = []
    for roi in rois:
        region_started = time.perf_counter()
        region = make_region(image, roi)
        lines = region_lines(region, await recognizer(region.image))
        method = METHOD
        if not lines and roi is not None:
            for fallback in fallbacks:
                retry = make_region(image, roi, scale=fallback.scale, padding=fallback.padding)
                if fallback.tile:
                    tiled = tile_image(retry.image)
                    raw = await fallback.recognizer(tiled.image)
                    lines = region_lines(retry, untile_lines(tiled, raw))
                else:
                    lines = region_lines(retry, await fallback.recognizer(retry.image))
                if lines:
                    method = fallback.method
                    break
        results.append({
            "width": width, "height": height, "roi_supported": True,
            "method": method, "compute": "cpu",
            "elapsed_ms": (time.perf_counter() - region_started) * 1000,
            "lines": lines,
        })
    if not batch:
        return results[0]
    return {"width": width, "height": height, "roi_supported": True, "compute": "cpu",
            "batch_elapsed_ms": (time.perf_counter() - started) * 1000, "batch": results}


# --- Windows.Media.Ocr ------------------------------------------------------

_engines: dict[str, Any] = {}
ENGLISH_TAGS = ("en-US", "en-GB", "en")


def _create_english_engine():
    from winrt.windows.globalization import Language
    from winrt.windows.media.ocr import OcrEngine

    for tag in ENGLISH_TAGS:
        language = Language(tag)
        if OcrEngine.is_language_supported(language):
            engine = OcrEngine.try_create_from_language(language)
            if engine is not None:
                return engine
    return None


def _create_engine():
    from winrt.windows.globalization import Language
    from winrt.windows.media.ocr import OcrEngine

    for tag in LANGUAGE_TAGS:
        language = Language(tag)
        if OcrEngine.is_language_supported(language):
            engine = OcrEngine.try_create_from_language(language)
            if engine is not None:
                return engine
    for language in OcrEngine.available_recognizer_languages:
        tag = str(language.language_tag)
        if tag.lower().startswith(("zh-hant", "zh-tw", "zh-hk")):
            engine = OcrEngine.try_create_from_language(language)
            if engine is not None:
                return engine
    return None


def availability() -> tuple[bool, str | None]:
    """Whether this Windows host can read Traditional Chinese petal text."""
    if sys.platform != "win32":
        return False, "windows_required"
    try:
        engine = _get_engine()
    except ImportError:
        return False, "ocr_helper_missing"
    except Exception:
        return False, "ocr_unavailable"
    if engine is None:
        return False, "ocr_language_missing"
    return True, None


def _get_engine(kind: str = "zh"):
    if kind not in _engines:
        _engines[kind] = _create_engine() if kind == "zh" else _create_english_engine()
    return _engines[kind]


async def windows_recognizer(image: Any, kind: str = "zh") -> list[list[Word]]:
    from winrt.windows.graphics.imaging import BitmapPixelFormat, SoftwareBitmap
    from winrt.windows.storage.streams import DataWriter

    engine = _get_engine(kind)
    if engine is None:
        if kind != "zh":
            return []  # an optional fallback engine that is not installed reads nothing
        raise RuntimeError("ocr_language_missing")
    rgba = image.convert("RGBA")
    writer = DataWriter()
    writer.write_bytes(rgba.tobytes("raw", "BGRA"))
    # pywinrt binds the 4-argument overload (premultiplied alpha); a
    # screenshot is opaque, so premultiplied and straight alpha are identical.
    bitmap = SoftwareBitmap.create_copy_from_buffer(
        writer.detach_buffer(), BitmapPixelFormat.BGRA8, rgba.width, rgba.height)
    result = await engine.recognize_async(bitmap)
    lines = []
    for line in result.lines:
        words = []
        for word in line.words:
            box = word.bounding_rect
            words.append(Word(str(word.text), float(box.x), float(box.y),
                              float(box.width), float(box.height)))
        lines.append(words)
    return lines


async def english_recognizer(image: Any) -> list[list[Word]]:
    return await windows_recognizer(image, "en")


async def chinese_recognizer(image: Any) -> list[list[Word]]:
    return await windows_recognizer(image, "zh")


# Tried in order for an ROI that read nothing.  The CI strategy matrix
# (tests/test_petal_ocr_windows.py) showed rescaling or switching to the
# English engine never recovers a lone digit, while every engine reads
# multi-digit numbers; only the tiled read does.
WINDOWS_FALLBACKS = (
    Fallback("tiled_en", english_recognizer, tile=True),
    Fallback("tiled_zh", chinese_recognizer, tile=True),
)


async def run(path: Any, roi: Sequence[Any] | None = None,
              rois: Sequence[Sequence[Any]] | None = None,
              recognizer: Recognizer | None = None,
              fallbacks: Sequence[Fallback] | None = None) -> dict[str, Any] | list[dict[str, Any]]:
    """In-process equivalent of ``run_ocr(helper, path, roi, rois)``.

    A test recognizer gets no fallbacks unless they are passed explicitly."""
    from PIL import Image

    if roi is not None and rois is not None:
        raise ValueError("choose one OCR ROI mode")
    with Image.open(path) as opened:
        image = opened.convert("RGB")
    reader = recognizer or chinese_recognizer
    extra = fallbacks if fallbacks is not None else (() if recognizer else WINDOWS_FALLBACKS)
    if rois is not None:
        if not rois:
            return []
        result = await recognize_image(image, [Roi.parse(item) for item in rois], reader,
                                       batch=True, fallbacks=extra)
        return result["batch"]
    return await recognize_image(image, [Roi.parse(roi) if roi is not None else None],
                                 reader, batch=False, fallbacks=extra)


def main(argv: Sequence[str] | None = None, recognizer: Recognizer | None = None) -> int:
    from PIL import Image

    args = list(sys.argv[1:] if argv is None else argv)
    usage = "Usage: petal_ocr_windows.py screenshot.png [--roi x y width height] or --batch-roi ..."
    try:
        if not args:
            raise ValueError(usage)
        path, rest = args[0], args[1:]
        batch = False
        if not rest:
            rois: list[Roi | None] = [None]
        elif len(rest) == 5 and rest[0] == "--roi":
            rois = [Roi.parse(rest[1:])]
        elif len(rest) >= 5 and rest[0] == "--batch-roi" and (len(rest) - 1) % 4 == 0:
            batch = True
            rois = [Roi.parse(rest[i:i + 4]) for i in range(1, len(rest), 4)]
        else:
            raise ValueError(usage)
        with Image.open(path) as opened:
            image = opened.convert("RGB")
        result = asyncio.run(recognize_image(image, rois, recognizer or chinese_recognizer,
                                             batch=batch,
                                             fallbacks=() if recognizer else WINDOWS_FALLBACKS))
    except Exception as exc:
        sys.stderr.write(f"petal-ocr: {exc}\n")
        return 1
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False, sort_keys=True).encode("utf-8") + b"\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
