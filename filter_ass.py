"""Parse Downkyi-style ASS danmaku and filter by on-screen density."""

from __future__ import annotations

import heapq
import random
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

TIME_RE = re.compile(
    r"^(-?\d+):(\d{1,2}):(\d{1,2})(?:\.(\d{1,2}))?$"
)
MOVE_OR_POS_RE = re.compile(r"\\(?:move|pos)\s*\(", re.IGNORECASE)


@dataclass
class AssEvent:
    """One Events line (Dialogue / Comment / other)."""

    kind: str  # Dialogue, Comment, ...
    start_cs: int  # centiseconds
    end_cs: int
    style: str
    raw_line: str
    is_danmaku: bool
    keep: bool = True


def parse_ass_time(value: str) -> int:
    """Convert ASS time H:MM:SS.cc to centiseconds."""
    value = value.strip()
    m = TIME_RE.match(value)
    if not m:
        raise ValueError(f"Invalid ASS time: {value!r}")
    hours = int(m.group(1))
    minutes = int(m.group(2))
    seconds = int(m.group(3))
    frac = m.group(4) or "0"
    # ASS uses centiseconds (1–2 digits); pad/truncate to 2
    if len(frac) == 1:
        frac = frac + "0"
    elif len(frac) > 2:
        frac = frac[:2]
    cs = int(frac)
    sign = -1 if hours < 0 else 1
    hours = abs(hours)
    total = ((hours * 3600) + (minutes * 60) + seconds) * 100 + cs
    return sign * total


def format_ass_time(cs: int) -> str:
    sign = "-" if cs < 0 else ""
    cs = abs(cs)
    hours, rem = divmod(cs, 3600 * 100)
    minutes, rem = divmod(rem, 60 * 100)
    seconds, centi = divmod(rem, 100)
    return f"{sign}{hours}:{minutes:02d}:{seconds:02d}.{centi:02d}"


def _split_event_fields(payload: str) -> Optional[List[str]]:
    """
    Split ASS event payload into 9 fields + text.
    Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
    """
    parts: List[str] = []
    current: List[str] = []
    for ch in payload:
        if ch == "," and len(parts) < 9:
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
    parts.append("".join(current))
    if len(parts) < 10:
        return None
    return parts


def is_danmaku_event(style: str, text: str) -> bool:
    style_l = style.strip().lower()
    if style_l == "danmaku":
        return True
    if MOVE_OR_POS_RE.search(text):
        return True
    return False


def parse_event_line(line: str) -> Optional[AssEvent]:
    stripped = line.rstrip("\r\n")
    if not stripped or stripped.lstrip().startswith(";"):
        return None

    # Match Dialogue: / Comment: / etc.
    if ":" not in stripped:
        return None
    kind, payload = stripped.split(":", 1)
    kind = kind.strip()
    if kind not in ("Dialogue", "Comment"):
        return None

    fields = _split_event_fields(payload.lstrip())
    if fields is None:
        return None

    try:
        start_cs = parse_ass_time(fields[1].strip())
        end_cs = parse_ass_time(fields[2].strip())
    except ValueError:
        return None

    style = fields[3].strip()
    text = fields[9]
    danmaku = is_danmaku_event(style, text)
    return AssEvent(
        kind=kind,
        start_cs=start_cs,
        end_cs=end_cs,
        style=style,
        raw_line=stripped,
        is_danmaku=danmaku,
        keep=True,
    )


@dataclass
class AssDocument:
    header_lines: List[str]
    events: List[AssEvent]
    # Lines inside [Events] that are not Dialogue/Comment (Format:, blank, etc.)
    events_preamble: List[str]
    encoding: str
    source_path: Optional[Path] = None

    @property
    def danmaku_events(self) -> List[AssEvent]:
        return [e for e in self.events if e.is_danmaku and e.kind == "Dialogue"]

    def count_danmaku(self) -> int:
        return len(self.danmaku_events)


def detect_encoding(path: Path) -> str:
    raw = path.read_bytes()
    if raw.startswith(b"\xff\xfe"):
        return "utf-16-le"
    if raw.startswith(b"\xfe\xff"):
        return "utf-16-be"
    if raw.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            raw.decode(enc)
            return enc
        except UnicodeDecodeError:
            continue
    return "utf-8"


def load_ass(path: Path | str) -> AssDocument:
    path = Path(path)
    encoding = detect_encoding(path)
    text = path.read_text(encoding=encoding, errors="replace")
    lines = text.splitlines()

    header_lines: List[str] = []
    events_preamble: List[str] = []
    events: List[AssEvent] = []
    in_events = False
    seen_format = False

    for line in lines:
        if not in_events:
            if line.strip().lower() == "[events]":
                in_events = True
                header_lines.append(line)
            else:
                header_lines.append(line)
            continue

        # Inside [Events]
        stripped = line.strip()
        if stripped.lower().startswith("[") and stripped.lower().endswith("]"):
            # Unexpected new section after Events — treat as header append
            header_lines.append(line)
            continue

        if not seen_format and (
            stripped.lower().startswith("format:") or stripped == ""
        ):
            events_preamble.append(line)
            if stripped.lower().startswith("format:"):
                seen_format = True
            continue

        event = parse_event_line(line)
        if event is not None:
            events.append(event)
        else:
            # Keep unknown lines in preamble-ish bucket attached after format
            events_preamble.append(line)

    return AssDocument(
        header_lines=header_lines,
        events=events,
        events_preamble=events_preamble,
        encoding=encoding,
        source_path=path,
    )


def filter_by_max_concurrent(
    events: Sequence[AssEvent],
    max_concurrent: int,
    *,
    comment_dropped: bool = True,
) -> Tuple[List[AssEvent], int, int]:
    """
    Keep at most `max_concurrent` overlapping danmaku Dialogue events.

    Non-danmaku events are always kept. Dropped danmaku become Comment lines
    when comment_dropped is True (still present in output for recovery).

    Returns (new_events, kept_count, dropped_count).
    """
    if max_concurrent < 0:
        raise ValueError("max_concurrent must be >= 0")

    # Work on copies so we don't mutate caller's keep flags unexpectedly
    result: List[AssEvent] = []
    danmaku = [e for e in events if e.is_danmaku and e.kind == "Dialogue"]
    others = [e for e in events if not (e.is_danmaku and e.kind == "Dialogue")]

    # Sort by start, then end for stable decisions
    ordered = sorted(danmaku, key=lambda e: (e.start_cs, e.end_cs, e.raw_line))

    # Min-heap of end times of currently active kept danmaku
    active_ends: List[int] = []
    kept = 0
    dropped = 0
    decisions: dict[int, bool] = {}  # id(event) -> keep

    for ev in ordered:
        # Expire finished
        while active_ends and active_ends[0] <= ev.start_cs:
            heapq.heappop(active_ends)

        if max_concurrent == 0 or len(active_ends) >= max_concurrent:
            decisions[id(ev)] = False
            dropped += 1
        else:
            decisions[id(ev)] = True
            heapq.heappush(active_ends, ev.end_cs)
            kept += 1

    # Rebuild in original order
    for ev in events:
        if not (ev.is_danmaku and ev.kind == "Dialogue"):
            result.append(
                AssEvent(
                    kind=ev.kind,
                    start_cs=ev.start_cs,
                    end_cs=ev.end_cs,
                    style=ev.style,
                    raw_line=ev.raw_line,
                    is_danmaku=ev.is_danmaku,
                    keep=True,
                )
            )
            continue

        keep = decisions.get(id(ev), True)
        if keep:
            result.append(
                AssEvent(
                    kind="Dialogue",
                    start_cs=ev.start_cs,
                    end_cs=ev.end_cs,
                    style=ev.style,
                    raw_line=ev.raw_line,
                    is_danmaku=True,
                    keep=True,
                )
            )
        else:
            if comment_dropped:
                # Dialogue: -> Comment:
                if ev.raw_line.startswith("Dialogue:"):
                    new_line = "Comment:" + ev.raw_line[len("Dialogue:") :]
                else:
                    new_line = "Comment: " + ev.raw_line
                result.append(
                    AssEvent(
                        kind="Comment",
                        start_cs=ev.start_cs,
                        end_cs=ev.end_cs,
                        style=ev.style,
                        raw_line=new_line,
                        is_danmaku=True,
                        keep=False,
                    )
                )
            # else: omit entirely
            # when comment_dropped=False we skip appending

    # silence unused
    _ = others
    return result, kept, dropped


def filter_by_keep_ratio(
    events: Sequence[AssEvent],
    keep_ratio: float,
    *,
    seed: int = 42,
    comment_dropped: bool = True,
) -> Tuple[List[AssEvent], int, int]:
    """Uniformly sample danmaku by keep_ratio in [0, 1]."""
    if not 0.0 <= keep_ratio <= 1.0:
        raise ValueError("keep_ratio must be in [0, 1]")

    rng = random.Random(seed)
    danmaku_idxs = [
        i
        for i, e in enumerate(events)
        if e.is_danmaku and e.kind == "Dialogue"
    ]
    n = len(danmaku_idxs)
    keep_n = int(round(n * keep_ratio))
    keep_set = set(rng.sample(danmaku_idxs, keep_n)) if keep_n < n else set(danmaku_idxs)

    result: List[AssEvent] = []
    kept = 0
    dropped = 0
    for i, ev in enumerate(events):
        if not (ev.is_danmaku and ev.kind == "Dialogue"):
            result.append(ev)
            continue
        if i in keep_set:
            kept += 1
            result.append(ev)
        else:
            dropped += 1
            if comment_dropped:
                if ev.raw_line.startswith("Dialogue:"):
                    new_line = "Comment:" + ev.raw_line[len("Dialogue:") :]
                else:
                    new_line = "Comment: " + ev.raw_line
                result.append(
                    AssEvent(
                        kind="Comment",
                        start_cs=ev.start_cs,
                        end_cs=ev.end_cs,
                        style=ev.style,
                        raw_line=new_line,
                        is_danmaku=True,
                        keep=False,
                    )
                )
    return result, kept, dropped


def preview_stats(
    events: Sequence[AssEvent],
    max_concurrent: int,
) -> dict:
    """Run density filter without building output; return counts."""
    _, kept, dropped = filter_by_max_concurrent(
        events, max_concurrent, comment_dropped=True
    )
    total = kept + dropped
    return {
        "total": total,
        "kept": kept,
        "dropped": dropped,
        "drop_ratio": (dropped / total) if total else 0.0,
        "max_concurrent": max_concurrent,
    }


def build_ass_text(doc: AssDocument, events: Iterable[AssEvent]) -> str:
    lines: List[str] = []
    lines.extend(doc.header_lines)
    # Ensure [Events] is present
    if not any(l.strip().lower() == "[events]" for l in doc.header_lines):
        lines.append("[Events]")
    lines.extend(doc.events_preamble)
    for ev in events:
        lines.append(ev.raw_line)
    # ASS files typically end with newline
    return "\n".join(lines) + "\n"


def default_output_path(source: Path, max_concurrent: int) -> Path:
    return source.with_name(f"{source.stem}_density{max_concurrent}{source.suffix}")


def export_filtered(
    doc: AssDocument,
    max_concurrent: int,
    output_path: Path | str | None = None,
    *,
    comment_dropped: bool = True,
    keep_ratio: Optional[float] = None,
) -> Tuple[Path, dict]:
    """
    Filter and write ASS. If keep_ratio is set, apply ratio filter instead
    of (or after) concurrent filter — plan says both modes; concurrent is primary.
    When keep_ratio is provided, it is applied instead of max_concurrent.
    """
    if keep_ratio is not None:
        new_events, kept, dropped = filter_by_keep_ratio(
            doc.events, keep_ratio, comment_dropped=comment_dropped
        )
        tag = f"ratio{int(round(keep_ratio * 100))}"
        default_name = (
            doc.source_path.with_name(
                f"{doc.source_path.stem}_{tag}{doc.source_path.suffix}"
            )
            if doc.source_path
            else Path(f"output_{tag}.ass")
        )
    else:
        new_events, kept, dropped = filter_by_max_concurrent(
            doc.events, max_concurrent, comment_dropped=comment_dropped
        )
        default_name = (
            default_output_path(doc.source_path, max_concurrent)
            if doc.source_path
            else Path(f"output_density{max_concurrent}.ass")
        )

    out = Path(output_path) if output_path else default_name
    text = build_ass_text(doc, new_events)
    # Prefer utf-8-sig for broad player compatibility
    out.write_text(text, encoding="utf-8-sig", newline="\n")
    total = kept + dropped
    stats = {
        "total": total,
        "kept": kept,
        "dropped": dropped,
        "drop_ratio": (dropped / total) if total else 0.0,
        "output": str(out),
        "max_concurrent": max_concurrent,
        "keep_ratio": keep_ratio,
    }
    return out, stats


def find_sibling_video(ass_path: Path) -> Optional[Path]:
    stem = ass_path.stem
    # Strip _densityN / _ratioN suffixes for matching
    base = re.sub(r"_(?:density\d+|ratio\d+)$", "", stem)
    parent = ass_path.parent
    for ext in (".mp4", ".mkv", ".avi", ".flv", ".webm", ".ts", ".mov"):
        candidate = parent / f"{base}{ext}"
        if candidate.is_file():
            return candidate
        # Also try exact stem
        candidate2 = parent / f"{stem}{ext}"
        if candidate2.is_file():
            return candidate2
    return None


def find_sibling_ass(video_path: Path) -> Optional[Path]:
    """Find the best (most danmaku) ASS file matching a video in the same folder."""
    stem = video_path.stem
    parent = video_path.parent
    candidates = [
        p
        for p in parent.glob("*.ass")
        if p.stem == stem or p.stem.startswith(stem + "_")
    ]
    if not candidates:
        candidates = list(parent.glob("*.ass"))
    best: Optional[Path] = None
    best_count = -1
    for path in candidates:
        if "_density" in path.stem or "_ratio" in path.stem:
            continue
        try:
            count = load_ass(path).count_danmaku()
        except Exception:
            continue
        if count > best_count:
            best_count = count
            best = path
    return best if best_count > 0 else None


@dataclass
class AssScanResult:
    path: Path
    size: int
    danmaku_count: int
    error: Optional[str] = None

    @property
    def is_empty(self) -> bool:
        return self.error is None and self.danmaku_count == 0


def scan_folder_for_ass(folder: Path | str) -> List[AssScanResult]:
    """Scan a folder for .ass files and count danmaku in each."""
    folder = Path(folder)
    results: List[AssScanResult] = []
    if not folder.is_dir():
        return results
    for path in sorted(folder.glob("*.ass")):
        if "_density" in path.stem or "_ratio" in path.stem:
            continue
        size = path.stat().st_size
        try:
            count = load_ass(path).count_danmaku()
            results.append(AssScanResult(path=path, size=size, danmaku_count=count))
        except Exception as exc:  # noqa: BLE001
            results.append(
                AssScanResult(path=path, size=size, danmaku_count=0, error=str(exc))
            )
    return results
