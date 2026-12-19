"""Shot-relative dialogue timing shared by the compiler and Media post stage."""
from __future__ import annotations

from difflib import SequenceMatcher
from pathlib import Path
import re
from typing import Any

from .shot_compiler import _subtitle_turns, _strip_multiline_speaker_prefixes


MAX_SUBTITLES = 4096
MAX_SHOT_TURNS = 1024


def _extend_subtitles(target, entries):
    if len(target) + len(entries) > MAX_SUBTITLES:
        raise ValueError("字幕条数超出合片处理上限，请分段处理")
    target.extend(entries)


def _check_subtitle_entries(entries):
    if not isinstance(entries, list) or len(entries) > MAX_SUBTITLES:
        raise ValueError("字幕格式错误或条数超出合片处理上限，请分段处理")
    total, counts = 0, {}
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("text"), str):
            raise ValueError("每条字幕必须提供文本")
        sid = entry.get("shot_id")
        if sid is not None and not isinstance(sid, str):
            raise ValueError("字幕镜头编号必须是字符串")
        count = len(_subtitle_turns(entry["text"]))
        total += count
        if total > MAX_SUBTITLES:
            raise ValueError("字幕条数超出合片处理上限，请分段处理")
        if sid:
            counts[sid] = counts.get(sid, 0) + count
            if counts[sid] > MAX_SHOT_TURNS:
                raise ValueError("镜头内字幕条数过多，请分段处理")


def _checked_beats(beats):
    if not beats:
        return ()
    if not isinstance(beats, list) or len(beats) > MAX_SHOT_TURNS:
        raise ValueError("镜头节拍格式错误或数量过多，请分段处理")
    return beats


def _build_shot_subtitle_entries(shot_id, dialogue_lines_or_text, win_start_ms, win_end_ms, beats=None):
    raw = dialogue_lines_or_text
    if isinstance(raw, list):
        if len(raw) > MAX_SHOT_TURNS:
            raise ValueError("镜头内字幕条数过多，请分段处理")
        lines = []
        length = 0
        for row in raw:
            if isinstance(row, dict):
                text = next((str(row[k]).strip() for k in ("text", "line", "content", "dialogue")
                             if row.get(k) and str(row[k]).strip()), "")
                if not text:
                    raise ValueError("台词缺少有效文本")
                name = row.get("speaker") or row.get("role")
                lines.append(f"{name}：{text}" if name else text)
            else:
                lines.append(str(row))
            length += len(lines[-1]) + int(len(lines) > 1)
            if length > 16384:
                raise ValueError("镜头内字幕内容过长，请分段处理")
        raw = "\n".join(lines)
    raw = str(raw or "")
    if len(raw) > 16384 or raw.count("\n") >= MAX_SHOT_TURNS:
        raise ValueError("镜头内字幕内容过长，请分段处理")
    turns = [turn for line in raw.splitlines() for turn in _subtitle_turns(line)]
    duration = win_end_ms - win_start_ms
    if not turns or duration <= 0:
        return []

    if len(turns) > min(1024, duration):
        raise ValueError("镜头内字幕条数过多，无法保留每句时间")
    # Beat times are shot-relative seconds. The subtitle window has a 250 ms lead-in.
    starts = []
    for beat in _checked_beats(beats):
        if not isinstance(beat, dict) or len(starts) == len(turns):
            continue
        dialogue = _strip_multiline_speaker_prefixes(beat.get("dialogue"))
        match = re.match(r"\s*(\d+(?:\.\d+)?)", str(beat.get("t", "")))
        if match and len(match[1]) <= 16 and dialogue == turns[len(starts)]:
            starts.append(max(0, win_start_ms - 250) + round(float(match[1]) * 1000))

    timed = len(starts) == len(turns) and all(a < b for a, b in zip(starts, starts[1:]))
    boundaries = [win_start_ms]
    minimum = min(400, duration // len(turns))
    remaining_chars = sum(map(len, turns))
    for i, text in enumerate(turns[:-1], 1):
        start = boundaries[-1]
        if timed:
            end = starts[i]
        else:
            end = start + round((win_end_ms - start) * len(text) / remaining_chars)
        boundaries.append(max(start + minimum, min(end, win_end_ms - minimum * (len(turns) - i))))
        remaining_chars -= len(text)
    boundaries.append(win_end_ms)
    return [
        {"shot_id": shot_id, "start_ms": start, "end_ms": end, "text": text}
        for text, start, end in zip(turns, boundaries, boundaries[1:])
    ]


def _strip_subtitle_speaker_prefix(text: str) -> str:
    """Remove speaker labels from every turn, preserving spoken colons."""
    return "\n".join(_subtitle_turns(text))


def _split_and_clean_subtitle_entries(entries: list[dict[str, Any]], *, limit: int = MAX_SUBTITLES) -> list[dict[str, Any]]:
    """Split within each remapped window, allowing shorter turns when 400 ms cannot fit."""
    cues: list[dict[str, Any]] = []
    if len(entries) > limit:
        raise ValueError("字幕条数超出合片处理上限，请分段处理")
    for entry in entries:
        turns = _subtitle_turns(str(entry.get("text") or ""))
        if len(cues) + len(turns) > limit:
            raise ValueError("字幕条数超出合片处理上限，请分段处理")
        if not turns:
            continue
        start, end = int(entry["start_ms"]), int(entry["end_ms"])
        duration = end - start
        if duration <= 0:
            continue
        if len(turns) == 1 or duration < len(turns):
            cues.append({**entry, "text": "\n".join(turns), "start_ms": start, "end_ms": end})
            continue
        minimum = min(400, duration // len(turns))
        total = sum(map(len, turns))
        consumed = 0
        cursor = start
        for index, turn in enumerate(turns, 1):
            consumed += len(turn)
            target = start + round(duration * consumed / total)
            latest = end - minimum * (len(turns) - index)
            boundary = min(latest, max(cursor + minimum, target))
            cues.append({**entry, "text": turn, "start_ms": cursor, "end_ms": boundary})
            cursor = boundary
    return cues


def _subtitle_key(text: str) -> str:
    return re.sub(r"[\W_]+", "", text).casefold()


def _same_take(left, right, run_id):
    """Media jobs stage identical run files under different private workspace roots."""
    if not left or not right:
        return False
    a, b = Path(left), Path(right)
    if a == b:
        return True
    anchor = f"/runs/{run_id}/"
    if not run_id or anchor not in a.as_posix() or anchor not in b.as_posix():
        return False
    return a.as_posix().split(anchor, 1)[1] == b.as_posix().split(anchor, 1)[1]


def _shot_asr_cues(reports: list[dict], sr: dict, expected: str, *, run_id=None, digest=None) -> list[dict]:
    """Only use the latest QC for this take. ASR times are source seconds, before speed changes."""
    from .video_read import _sanitize_whisper_segments
    if sr.get("shot_state") == "reuse_clean" or sr.get("source_fallback"):
        return []
    for report in reversed(reports):
        if not isinstance(report, dict) or report.get("target_kind") != "shot_generated":
            continue
        if report.get("shot_id") != sr["shot_id"]:
            continue
        if run_id and report.get("run_id") not in (None, run_id):
            continue
        if (sr.get("src") or report.get("video_path")) and not _same_take(
            report.get("video_path"), sr.get("src"), run_id
        ):
            continue
        audio = report.get("audio_and_lipsync") or {}
        segments = audio.get("asr_segments") if isinstance(audio, dict) else None
        if not isinstance(segments, list) or len(segments) > 1024:
            return []
        audit = report.get("tech_checks") or {}
        if not isinstance(audit, dict):
            return []
        if audit.get("media_sha256") is not None:
            if not sr.get("src") or digest is None or digest(Path(sr["src"])) != audit["media_sha256"]:
                return []
        speed = max(0.5, float(sr.get("speed_factor") or 1))
        out_ms = round(sr["out_sec"] * 1000)
        clean, _ = _sanitize_whisper_segments(segments, sr.get("actual_sec") or sr["out_sec"] * speed, expected)
        cues = []
        for seg in clean:
            start = round(seg["start"] * 1000 / speed)
            end = min(out_ms, max(start + 300, round(seg["end"] * 1000 / speed)))
            if start < end and _subtitle_key(seg["text"]):
                cues.append({"shot_id": sr["shot_id"], "start_ms": start, "end_ms": end, "text": seg["text"]})
        return cues
    return []


def _beat_cues(shot: dict, out_ms: int) -> list[dict]:
    """Convert planned beat ranges to rendered shot-relative milliseconds."""
    if not shot.get("duration_sec"):
        return []
    scale = out_ms / float(shot["duration_sec"])
    cues = []
    for beat in _checked_beats(shot.get("beats") or (shot.get("shot_spec") or {}).get("beats")):
        if not isinstance(beat, dict) or not beat.get("dialogue"):
            continue
        match = re.fullmatch(
            r"\s*(\d+(?:\.\d+)?)\s*(?:s|秒)?\s*[-–—~～至到]\s*(\d+(?:\.\d+)?)\s*(?:s|秒)?\s*",
            str(beat.get("t") or beat.get("time_range") or beat.get("time") or ""), re.I,
        )
        if match and max(map(len, match.groups())) <= 16:
            start, end = (round(float(t) * scale) for t in match.groups())
            if 0 <= start < end <= out_ms:
                cues.append({"start_ms": start, "end_ms": end, "text": beat["dialogue"]})
    return _split_and_clean_subtitle_entries(cues, limit=MAX_SHOT_TURNS)


def _whole_shot_subtitles(group: list[dict], start: int, duration: int) -> bool:
    """Generated dialogue fills one continuous window, usually inset 250 ms on both sides."""
    return (
        0 <= int(group[0]["start_ms"]) - start <= 250
        and 0 <= start + duration - int(group[-1]["end_ms"]) <= 250
        and all(int(a["end_ms"]) == int(b["start_ms"]) for a, b in zip(group, group[1:]))
    )


def _subtitle_origin(group: list[dict], start: int, duration: int) -> int | None:
    """Recognize planned absolute or shot-relative timestamps before remapping."""
    for base in (start, 0):
        if all(base <= int(it["start_ms"]) < int(it["end_ms"]) <= base + duration for it in group):
            return base
    return None


def _match_subtitle_windows(turns: list[dict], anchors: list[dict]) -> list[tuple[int, int] | None]:
    """Match in speech order, allowing Whisper to split a single line across segments."""
    # A malformed long transcript cannot consume unbounded fuzzy matching
    # time. Exact matches still work after the approximate budget is spent.
    keys = [_subtitle_key(str(a["text"])) for a in anchors]
    comparisons = 4096
    work = 500000
    cursor = 0
    windows = []
    for turn in turns:
        wanted = _subtitle_key(turn["text"])
        best, window, next_cursor = 0.0, None, cursor
        for i in range(cursor, len(keys)):
            heard = ""
            for j in range(i, min(i + 16, len(keys))):
                if comparisons <= 0:
                    return windows + [None] * (len(turns) - len(windows))
                comparisons -= 1
                if j > i and anchors[j]["start_ms"] - anchors[j - 1]["end_ms"] > 1000:
                    break
                heard += keys[j]
                if not wanted or len(heard) > 1.4 * len(wanted):
                    break
                if wanted == heard:
                    score = 1.0
                else:
                    cost = len(wanted) * len(heard)
                    if len(wanted) < 4 or cost > work or max(len(wanted), len(heard)) > 256:
                        continue
                    work -= cost
                    score = SequenceMatcher(None, wanted, heard).ratio()
                if score > best and (score == 1 or (len(wanted) >= 4 and score >= 0.8)):
                    best, window, next_cursor = score, (anchors[i]["start_ms"], anchors[j]["end_ms"]), j + 1
            if best == 1:
                break
        windows.append(window)
        cursor = next_cursor
    return windows


def _align_subtitle_turns(turns: list[dict], shot: dict, asr: list[dict], start: int, duration: int) -> None:
    """Refine only generated or shot-wide windows, retaining the scripted subtitle text."""
    beats = _match_subtitle_windows(turns, _beat_cues(shot, duration))
    spoken = _match_subtitle_windows(turns, asr)
    windows = []
    for turn, beat, speech in zip(turns, beats, spoken):
        # Whisper sometimes assigns all the preceding silence to a two-character shout.
        limit = max(2000, 1200 + 400 * len(_subtitle_key(turn["text"])))
        if speech and beat and speech[1] - speech[0] > limit:
            speech = None
        windows.append((speech or beat, limit))

    # Leave room for unmatched lines before the next known speech window.
    minimum = min(300, duration // max(1, len(turns)))
    boundary = duration
    for index in reversed(range(len(turns))):
        turn = turns[index]
        window, limit = windows[index]
        left, right = window or (turn["start_ms"] - start, turn["end_ms"] - start)
        left = max(index * minimum, min(left, boundary - minimum))
        right = min(boundary, left + limit, max(left + minimum, right))
        turn.update(start_ms=start + left, end_ms=start + right)
        boundary = left
