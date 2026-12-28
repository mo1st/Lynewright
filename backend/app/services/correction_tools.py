"""Four assistant tools that correct a finished result of a line: open, words, change, look.

They are made for a small assistant with few calls: the answers are plain text, need no id that they
have not shown themselves, and end with the next sensible call. A run is found in every project the
connection may use. Nothing here publishes: a corrected version asks for approval like every run.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import math
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from app.services import clear_messages, correction_edits
from app.services.line_corrections import correction_of
from app.services.platform_services import (
    PlatformConflictError,
    PlatformNotFoundError,
    PlatformOperationError,
    PlatformStore,
    PlatformValidationError,
)
from app.services.tenant_schema import DEFAULT_TENANT_ID
from app.services.tool_models import ToolReply


_LISTED = 10
_LOOKED_THROUGH = 80
_WORD_LINES = 40
_MAX_TEXT_FILE = 2_000_000
_MAX_PICTURE = 20_000_000
_MAX_SUMMARY = 900
_MAX_REASONS = 4_000
_MAX_REASONS_BESIDE_FILE = 1_500
_MAX_GUIDE = 4_000
# Minutes until the next look when nothing says how long the rest takes.
_LOOK_AGAIN = 3
# Room beside the file for the guide, the links and the sentences around them.
_BESIDE_THE_FILE = 7_500
_WORKING = {"queued", "running"}
_STEP_KINDS = {"operation", "stepped_operation", "async_operation", "for_each"}


def _when(at: Any) -> str:
    return datetime.fromtimestamp(float(at), UTC).strftime("%d %b %H:%M")


def _sentence(text: str) -> str:
    return text if text.endswith((".", "!", "?", "…", "؟")) else f"{text}."


def _kind(correction: dict[str, Any]) -> str:
    if not correction:
        return "the first version"
    if correction.get("created"):
        return f"preview {correction.get('number')} of a new result" if correction.get("preview") else "a new result"
    return f"{'preview' if correction.get('preview') else 'correction'} {correction.get('number')}"


def _first_big(text: str) -> str:
    return text[:1].upper() + text[1:]


def _changed(correction: dict[str, Any], limit: int = _MAX_SUMMARY) -> str:
    """What makes this version different from the one before it, or what a new result is about."""
    said = clear_messages.short(correction.get("summary") or "see the file", limit)
    return f"{'content' if correction.get('created') else 'changed'}: {said}"


def _wire_length(text: str) -> int:
    return len(json.dumps(text, ensure_ascii=False))


class _Desk:
    """One call: the engine, the projects this connection may use, and what a run looks like to a person."""

    def __init__(self, store: PlatformStore, actor: Any) -> None:
        from app.config import get_settings
        from app.services.line_engine import ProductionLineEngine
        from app.services.tenancy import list_tenant_projects

        self.actor = actor
        self.store = store
        self.tenant_id = str(actor.tenant_id or DEFAULT_TENANT_ID)
        self.settings = get_settings()
        self.engine = ProductionLineEngine(store, tenant_id=self.tenant_id)
        allowed = {str(item) for item in actor.project_ids}
        self.projects = [str(item["project_id"]) for item in list_tenant_projects(self.tenant_id)
                         if str(item["project_id"]) in allowed]

    # ---- finding

    def _rows(self, where: str, values: list[Any], limit: int) -> list[dict[str, Any]]:
        if not self.projects:
            return []
        with self.engine.db._connection() as db:
            rows = db.execute(
                "SELECT id,line_id,project_id,status,current_stage,created_at,updated_at,held_at,hold_reason FROM line_runs "
                f"WHERE tenant_id=? AND project_id IN ({','.join('?' * len(self.projects))}) AND {where} "
                "ORDER BY rowid DESC LIMIT ?", [self.tenant_id, *self.projects, *values, limit]).fetchall()
        return [dict(row) for row in rows]

    def run(self, run_id: Any) -> dict[str, Any]:
        """The run with this id, or with an id that starts like this."""
        wanted = str(run_id or "").strip().lower()
        found = self._rows("(id=? OR (length(?)>=8 AND substr(id,1,length(?))=?))", [wanted] * 4, 2) if wanted else []
        exact = [row for row in found if row["id"] == wanted]
        if len(exact or found) != 1:
            raise PlatformNotFoundError(
                "No run with this run_id is open to this connection. "
                "Call corrections.open without run_id to see what can be corrected.")
        return (exact or found)[0]

    def newest(self) -> list[dict[str, Any]]:
        """The newest version of every result that can be corrected or is being made, newest first."""
        if not self.projects:
            return []
        with self.engine.db._connection() as db:
            lines = [str(row["id"]) for row in db.execute(
                f"SELECT id FROM production_lines WHERE tenant_id=? AND project_id IN ({','.join('?' * len(self.projects))}) "
                "AND instr(definition_json,'\"corrections\"')>0", [self.tenant_id, *self.projects])]
        lines = [line_id for line_id in lines if self.engine._corrections_block(line_id)]
        # Runs of earlier revisions of a line belong to it as well.
        starts = [line_id.rsplit("-", 1)[0] + "-" for line_id in lines if line_id.startswith("preview-")]
        if not lines:
            return []
        tests = [f"line_id IN ({','.join('?' * len(lines))})", *["substr(line_id,1,?)=?"] * len(starts)]
        values = [*lines, *[value for start in starts for value in (len(start), start)]]
        found: list[dict[str, Any]] = []
        seen: set[str] = set()
        for run in self._rows(f"archived_at IS NULL AND ({' OR '.join(tests)})", values, _LOOKED_THROUGH):
            first = str(correction_of(self.engine._run_context(run["id"])).get("first_run") or run["id"])
            if first in seen:
                continue
            if run["status"] not in _WORKING and self.base_file(run) is None:
                continue
            seen.add(first)
            found.append({**run, "first_run": first})
            if len(found) >= _LISTED:
                break
        return found

    def block(self, run: dict[str, Any]) -> dict[str, Any]:
        return self.line(run)["definition"]["corrections"]

    def line(self, run: dict[str, Any]) -> dict[str, Any]:
        return self.engine.correction_line(run["id"])

    def base_file(self, run: dict[str, Any]) -> dict[str, Any] | None:
        try:
            return self.engine.correction_file(run["id"], self.block(run))
        except PlatformConflictError:
            return None

    def _definition(self, run: dict[str, Any]) -> dict[str, Any]:
        try:
            return self.engine.db.get_line(run["line_id"])["definition"]
        except PlatformNotFoundError:
            return self.line(run)["definition"]

    # ---- in plain words

    def title(self, run: dict[str, Any]) -> str:
        """What the approval question calls this result, else its title or topic."""
        from app.services.line_engine import _resolve

        try:
            definition, context = self._definition(run), self.engine._run_context(run["id"])
        except PlatformConflictError:
            return "No title"
        for stage in definition["stages"]:
            items = stage.get("items_template") if stage["kind"] == "gate:review" else None
            first = items[0] if isinstance(items, list) and items else None
            label = (first.get("label") or first.get("title")) if isinstance(first, dict) else None
            try:
                text = str(_resolve(label, context) or "") if label else ""
            except PlatformValidationError:  # it names something this run has not made yet
                continue
            if text.strip():
                return clear_messages.short(text, 160)
        return clear_messages.run_subject(definition, context) or "No title yet"

    def asks(self, run: dict[str, Any]) -> bool:
        return self.engine._waits_for_a_person(run)

    def working(self, run: dict[str, Any]) -> bool:
        return run["status"] in _WORKING or (run["status"] == "waiting" and not self.asks(run))

    def published(self, run: dict[str, Any]) -> str:
        try:
            return clear_messages.published_so_far(self._definition(run), self.engine._stage_statuses(run["id"]))
        except PlatformConflictError:
            return ""

    def state(self, run: dict[str, Any]) -> str:
        correction = correction_of(self.engine._run_context(run["id"]))
        status = str(run["status"])
        if self.working(run):
            return "being made" + (" (on hold)" if run.get("held_at") is not None else "")
        if status == "waiting":
            review = self.engine._stage(run["id"], run["current_stage"])["kind"] == "gate:review"
            return "waits for approval" if review else "waits for an answer"
        if status == "failed":
            return "the change was refused" if self.engine.refused_change(run["id"]) else "failed"
        if status in {"cancelled", "canceled"}:
            return "replaced by a corrected version" if self.replaced_by(run) else "cancelled"
        if status == "rejected":
            return "rejected"
        if correction.get("preview"):
            return "preview is ready"
        public = self.published(run)
        return ("published" if public.startswith("yes") else "finished, publishing not certain"
                if public.startswith("not certain") else "finished, not published")

    def replaced_by(self, run: dict[str, Any]) -> str:
        with self.engine.db._connection() as db:
            row = db.execute(
                "SELECT detail_json FROM line_run_events WHERE tenant_id=? AND run_id=? AND event_type='run.replaced'"
                " ORDER BY id DESC LIMIT 1", (self.tenant_id, run["id"])).fetchone()
        return str(self.engine.db._object(row["detail_json"], {}).get("by") or "") if row is not None else ""

    def family(self, run: dict[str, Any]) -> list[dict[str, Any]]:
        return self.engine.correction_family(run["id"])

    def say(self, version: dict[str, Any]) -> str:
        """One version of a result in a few words."""
        correction = version["correction"]
        changed = f", {_changed(correction, 200)}" if correction else ""
        return f"run {version['id']} ({_kind(correction)}, {self.state(version)}{changed})"

    # ---- files

    def text(self, reference: Any, project_id: str) -> str:
        """A guide or word list of the line; empty when it is not there."""
        body = self.engine.read_file(str(reference["media_id"]), project_id, _MAX_TEXT_FILE) if isinstance(reference, dict) else None
        return body.decode("utf-8-sig", "replace").strip() if body else ""

    def times(self, run: dict[str, Any], block: dict[str, Any]) -> dict[str, Any]:
        for where in block.get("times") or []:
            file = self.engine.run_file(run["id"], where)
            body = self.engine.read_file(file["media_id"], run["project_id"], _MAX_TEXT_FILE) if file else None
            try:
                value = json.loads(body) if body else None
            except ValueError:
                value = None
            if isinstance(value, dict):
                return value
        return {}

    def sheets(self, run: dict[str, Any], block: dict[str, Any]) -> list[dict[str, Any]]:
        """The picture sheets of the first stage in the list that has some, none of them twice."""
        found: list[dict[str, Any]] = []
        for where in block.get("pictures") or []:
            if found and where["stage"] != found[0]["stage"]:
                break
            file = self.engine.run_file(run["id"], where)
            if file and file["sha256"] not in {item["sha256"] for item in found}:
                found.append({**file, "stage": where["stage"]})
        return found

    def link(self, media_id: str, run: dict[str, Any]) -> str:
        from app.services.media_links import MAX_TTL_SECONDS, MediaLinksService

        links = MediaLinksService(self.store, tenant_id=self.tenant_id)
        token = links.issue(media_id, ttl_seconds=min(self.settings.correction_link_seconds, MAX_TTL_SECONDS),
                            purpose="review-preview", actor=self.actor, project_id=run["project_id"], run_id=run["id"])
        return links.public_url(token, tenant_id=self.tenant_id)

    def answer(self, run: dict[str, Any], block: dict[str, Any], above: list[str], below: list[str], picture: Any) -> ToolReply:
        """The text of an answer with the links to all picture sheets and one of them as a real picture."""
        sheets = self.sheets(run, block)
        number = _whole(picture, 1, "picture")
        if number > len(sheets) and sheets:
            raise PlatformValidationError(f"There {_are(len(sheets), 'picture sheet')}; picture is a number from 1 to {len(sheets)}.")
        about: list[str] = []
        body: tuple[str, bytes] | None = None
        if not sheets:
            about = ["This run has made no pictures yet."] if block.get("pictures") else []
        else:
            links = [f"Sheet {index}: {self.link(sheet['media_id'], run)}" for index, sheet in enumerate(sheets, start=1)]
            minutes = max(1, self.settings.correction_link_seconds // 60)
            about = [f"PICTURES: {len(sheets)} sheet{'s' if len(sheets) > 1 else ''}",
                     f"Give the person these links; they open in a browser without a login for {minutes} minutes.", *links]
            text = "\n".join([*above, "", *about, "", *below])
            if number:
                room = self.settings.correction_answer_max_chars - _wire_length(text) - 600
                raw = self.engine.read_file(sheets[number - 1]["media_id"], run["project_id"], _MAX_PICTURE)
                body = _fitting_picture(raw, room // 4 * 3) if raw else None
                other = "" if len(sheets) == 1 else f" Call again with picture: {number % len(sheets) + 1} for another sheet."
                about.append((f"Sheet {number} is also attached to this answer." if body
                              else f"Sheet {number} cannot be attached; use its link.") + other)
        text = "\n".join([*above, "", *about, *([""] if about else []), *below])
        return ToolReply(text, pictures=[body] if body else [])


def _whole(value: Any, default: int, name: str) -> int:
    if value is None or value == "":
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = -1
    if number < 0 or isinstance(value, bool):
        raise PlatformValidationError(f"{name} must be a whole number.")
    return number


def _are(count: int, name: str) -> str:
    return f"is 1 {name}" if count == 1 else f"are {count} {name}s"


def _fitting_picture(body: bytes, limit: int) -> tuple[str, bytes] | None:
    """(format, bytes) of a picture with at most ``limit`` bytes, made a little smaller when needed."""
    kind = ("jpeg" if body.startswith(b"\xff\xd8") else "png" if body.startswith(b"\x89PNG")
            else "webp" if body[8:12] == b"WEBP" else "")
    if kind and len(body) <= limit:
        return kind, body
    # Far too large: a picture made that small could not be read any more.
    if not kind or limit <= 0 or len(body) > limit * 4:
        return None
    try:
        import io

        from app.services.safe_image import open_image

        with open_image(io.BytesIO(body), formats=(kind.upper(),)) as opened:
            picture = opened.convert("RGB")
        for scale, quality in ((1, 70), (1, 60), (1, 50), (0.85, 55), (0.75, 50), (0.65, 50)):
            size = (max(1, round(picture.width * scale)), max(1, round(picture.height * scale)))
            out = io.BytesIO()
            (picture if scale == 1 else picture.resize(size)).save(out, "JPEG", quality=quality, optimize=True)
            if out.tell() <= limit:
                return "jpeg", out.getvalue()
    except Exception:  # not a picture this server can read: the link still works
        return None
    return None


# ---- corrections.open


def _open_list(desk: _Desk) -> str:
    found = desk.newest()
    if not found:
        return ("Nothing can be corrected at the moment. A result can be corrected when its line has a corrections "
                "block and the run has written its file.")
    lines = [f"Newest results that can be corrected (times in UTC, now {_when(time.time())}):"]
    for number, run in enumerate(found, start=1):
        first = desk.engine._run_row(run["first_run"]) if run["first_run"] != run["id"] else run
        try:
            name = str(desk.line(run)["name"])
        except PlatformConflictError:
            name = "line switched off"
        state = desk.state(run)
        if run["first_run"] != run["id"]:
            state = f"corrected {_when(run['created_at'])}: {state}"
            waiting = next((item for item in desk.family(run) if item["id"] != run["id"] and desk.asks(item)), None)
            if waiting:
                state += "; the version before it waits for approval"
        lines.append(f"{number}. {desk.title(run)} | {name} | made {_when(first['created_at'])} | {state} | run_id {run['id']}")
    lines += ["", "Next: corrections.open with the run_id of the one the person means."]
    return "\n".join(lines)


def _open(desk: _Desk, run: dict[str, Any], args: dict[str, Any]) -> ToolReply:
    line = desk.line(run)
    block = line["definition"]["corrections"]
    base = desk.base_file(run)
    if base is None:
        if desk.working(run):
            raise PlatformConflictError("This run is still being made and has not written its file yet. "
                                        f"Call corrections.look with run_id {run['id']}.")
        raise PlatformConflictError("This run cannot be corrected: it has not written the file it was made from.")
    source = _source(desk, run, base)
    lines = correction_edits.file_lines(source, desk.times(run, block))
    parts = correction_edits.in_parts(lines, max(2_000, desk.settings.correction_text_max_chars - _BESIDE_THE_FILE))
    part = _whole(args.get("part"), 1, "part") or 1
    if part > len(parts):
        raise PlatformValidationError(f"The file has {len(parts)} part{'s' if len(parts) > 1 else ''}; part is a number from 1.")
    above = [f"{desk.title(run)} | {line['name']} | {_when(run['created_at'])} UTC",
             f"State: {desk.state(run)}. run_id {run['id']}"]
    correction = correction_of(desk.engine._run_context(run["id"]))
    if correction:
        source_run = f", made from run {correction['of_run']}" if correction["of_run"] else ""
        above.append(_sentence(f"It is {_kind(correction)}{source_run}. {_first_big(_changed(correction))}"))
    if desk.engine.refused_change(run["id"]):
        above.append(_reasons(desk, run, _MAX_REASONS_BESIDE_FILE))
    newer = _later(desk.family(run), run)
    if newer:
        above.append(f"Note: there is a newer version, {desk.say(newer[-1])}. Open that one unless the person means this one.")
    guide = desk.text(block.get("guide"), line["project_id"] or run["project_id"]) if part == 1 and args.get("guide") is not False else ""
    if guide:
        above += ["", "GUIDE", guide[:_MAX_GUIDE] + ("…" if len(guide) > _MAX_GUIDE else "")]
    above += ["", "FILE" + (f", part {part} of {len(parts)}" if len(parts) > 1 else "")
              + ". A line starts with its address, counted from 0, and when it is seen [minutes:seconds]."
              + (" “+ name (n) below”: this list of the element follows, one line each." if any(
                  item.endswith(") below") for item in lines) else ""), parts[part - 1]]
    if part < len(parts):
        return ToolReply("\n".join([*above, "", f"The file goes on: call corrections.open with run_id {run['id']} and part {part + 1}."]))
    if desk.working(run):
        below = [f"Next: this run is still being made, so call corrections.look with run_id {run['id']} and wait before a change."]
    else:
        below = [f"Next: corrections.change with run_id {run['id']}"
                 + (" (preview: true shows new pictures first)." if "preview_until" in block else ".")
                 + (" corrections.words finds the names that are allowed." if "words" in block else "")]
    return desk.answer(run, block, above, below, args.get("picture"))


def _source(desk: _Desk, run: dict[str, Any], base: dict[str, Any]) -> Any:
    body = desk.engine.read_file(base["media_id"], run["project_id"], _MAX_TEXT_FILE)
    try:
        return json.loads((body or b"").decode("utf-8-sig"))
    except ValueError as exc:
        raise PlatformOperationError("The file of this run cannot be read as JSON, so it cannot be changed here.") from exc


def _later(family: list[dict[str, Any]], run: dict[str, Any]) -> list[dict[str, Any]]:
    """The versions that were made after this one."""
    position = next((index for index, item in enumerate(family) if item["id"] == run["id"]), len(family))
    return family[position + 1:]


# ---- corrections.words


def _words(desk: _Desk, line: dict[str, Any], project_id: str, search: Any) -> str:
    text = desk.text((line["definition"].get("corrections") or {}).get("words"), project_id)
    entries = [entry.strip() for entry in text.splitlines() if entry.strip() and not entry.startswith("#")]
    if not entries:
        return "This line has no word list. The guide in corrections.open says what is allowed."
    plain = [_plain_words(entry) for entry in entries]
    wanted = _plain_words(str(search or "")).split()
    hits = [index for index, entry in enumerate(plain) if all(word in entry for word in wanted)] if wanted else []
    if hits:
        # The name itself first, then whole words, then parts of words; the list's own order otherwise.
        def fit(index: int) -> tuple[bool, int]:
            return _spaced(_named(entries[index])[1]) == _spaced(str(search)), sum(word in plain[index].split() for word in wanted)

        hits.sort(key=fit, reverse=True)
        shown = [entries[index] for index in hits[:_WORD_LINES]]
        more = f"\n{len(hits)} lines fit, {_WORD_LINES} are shown. Add a word to see fewer." if len(hits) > _WORD_LINES else ""
        return "\n".join(shown) + more
    kinds: dict[str, int] = {}
    names: dict[str, str] = {}
    for entry in entries:
        kind, name = _named(entry)
        kinds[kind] = kinds.get(kind, 0) + 1
        for word in _plain_words(f"{kind} {name}").split():
            names.setdefault(word, entry)
    near = [names[word] for part in wanted for word in difflib.get_close_matches(part, list(names), n=5, cutoff=0.6)]
    answer = [f"Nothing fits “{clear_messages.short(str(search), 80)}”."] if wanted else ["Give one or more words to search for."]
    letters = {char for word in wanted for char in word if char.isalpha()}
    if near:
        answer += ["Nearest:", *dict.fromkeys(near)]
    elif letters and not letters & set("".join(plain)):
        answer.append(f"The list is written in other letters. Search in its language; one of its lines: {entries[0]}")
    listed = ", ".join(f"{kind} ({count})" for kind, count in kinds.items())
    return "\n".join([*answer, f"Kinds in the list: {clear_messages.short(listed, 1500)}. Search a kind to see its names."])


def _named(entry: str) -> list[str]:
    """Kind and name of a line of the word list."""
    return ([part.strip() for part in entry.split("|")] + [""])[:2]


def _spaced(text: str) -> str:
    """Lower case without vowel marks, the parts of a name as words: ``sit_down`` reads ``sit down``."""
    from app.services.review_edits import _MARKS_RE

    return " ".join(_MARKS_RE.sub("", text).casefold().replace("_", " ").replace("-", " ").split())


def _plain_words(text: str) -> str:
    """What a search looks in: names as they are written and in parts."""
    from app.services.review_edits import _MARKS_RE

    text = " ".join(_MARKS_RE.sub("", text).casefold().split())
    return text if _spaced(text) == text else f"{text} {_spaced(text)}"


# ---- corrections.change


def _changes(value: Any) -> list[Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value or "[]")
        except ValueError as exc:
            raise PlatformValidationError('changes must be a JSON list such as [{"at": "...", "set": "..."}].') from exc
    if value is None:
        return []
    changes = value if isinstance(value, list) else [value]
    try:
        return [json.loads(item) if isinstance(item, str) and item.lstrip().startswith("{") else item for item in changes]
    except ValueError:
        return changes


def _change(desk: _Desk, run: dict[str, Any], args: dict[str, Any], label: str) -> str:
    changes, preview, again = _changes(args.get("changes")), args.get("preview") is True, args.get("again") is True
    engine = desk.engine
    request = hashlib.sha256(json.dumps([run["id"], changes, preview], ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:32]
    family = desk.family(run)
    if not again:
        same = next((item for item in reversed(family) if item["correction"].get("request") == request), None)
        if same:
            return (f"This was already asked: {desk.say(same)}. Nothing new was started.\n"
                    f"Next: corrections.look with run_id {same['id']}. To do it once more, send the same with again: true.")
    engine._check_correctable(engine._run_row(run["id"]))
    line = desk.line(run)
    block = line["definition"]["corrections"]
    base = engine.correction_file(run["id"], block)
    if base is None:
        raise PlatformConflictError("This run cannot be corrected: it has not written the file it was made from.")
    if not again:
        _refuse_conflict(desk, run, family)
    own = correction_of(engine._run_context(run["id"]))
    if changes:
        changed, said = correction_edits.apply_changes(_source(desk, run, base), changes)
        file, summary = _store(desk, run, block, changed), "; ".join(said) or "written again"
    else:
        _check_empty(desk, run, own, family, again)
        file, summary = base, ""
    if own and not _was_asked(desk, run):
        # The person has not seen the changes of a preview or of a run that stopped: they still count.
        summary = "; ".join(part for part in (str(own.get("summary") or ""), summary) if part)
    started = engine.start_correction(
        run["id"], file=file, preview=preview, summary=clear_messages.short(summary, _MAX_SUMMARY) or "made again",
        request=request, actor={"user_id": label, "name": label, "client_id": desk.actor.client_id})
    correction = correction_of(started["context"])
    minutes = _minutes(desk, run, block, line, preview)
    answer = [f"Started {_kind(correction)}, run_id {started['id']}. Nothing is published by this.",
              _sentence(_first_big(_changed(correction)))]
    if started["held"]:
        answer.append(f"The line is on hold ({started['hold_reason']}), so it waits until the hold is released.")
    elif started["status"] == "failed":
        answer.append("It could not start.")
    elif preview:
        answer.append(f"The check and the pictures take about {_minute_text(minutes)}.")
    else:
        waiting = any(desk.asks(item) for item in family)
        answer.append(f"It takes about {_minute_text(minutes)}. Then it asks for approval"
                      + (", and the version that waits now is closed. Until then that one stays as it is." if waiting else "."))
        if engine.published_version(started["id"]):
            answer.append("An earlier version is already published and stays there: if approved, this one goes out as a new post.")
    if any(isinstance(item, dict) and {"remove", "insert_after", "insert_before"} & set(item) for item in changes):
        answer.append("Elements were added or removed, so addresses have moved: open the new run before the next change.")
    forgotten = [item for item in _later(family, run) if item["correction"].get("request") != request]
    if forgotten:
        answer.append(f"Note: this starts from the version you named. The changes of the newer {desk.say(forgotten[-1])} "
                      "are not in it unless you sent them again.")
    answer.append(f"Next: tell the person. Call corrections.look with run_id {started['id']} "
                  + ("now." if started["status"] == "failed" else f"in about {_minute_text(minutes)}.")
                  + " Do not send the change again.")
    return "\n".join(answer)


def _refuse_conflict(desk: _Desk, run: dict[str, Any], family: list[dict[str, Any]]) -> None:
    """Two corrections of one result at a time, or one that forgets a newer version, are only made on request."""
    working = next((item for item in family if item["id"] != run["id"] and item["correction"] and desk.working(item)), None)
    if working:
        raise PlatformConflictError(
            f"Another change to this result is being made: {desk.say(working)}. "
            "Wait for it with corrections.look, or send again: true to make this one as well.")
    newer = [item for item in _later(family, run) if not item["correction"].get("preview")
             and item["status"] in {"waiting", "done", "done_with_errors"}]
    if newer:
        raise PlatformConflictError(
            f"There is a newer version with other changes: {desk.say(newer[-1])}. Use its run_id to keep them "
            "(open it first, addresses may have moved), or send again: true to start from the older version.")


def _check_empty(desk: _Desk, run: dict[str, Any], own: dict[str, Any], family: list[dict[str, Any]], again: bool) -> None:
    """An empty list means "make it now": after a preview, or after a correction that stopped on the way."""
    if own and desk.engine.refused_change(run["id"]):
        raise PlatformConflictError("This change was refused, so there is nothing to make yet. "
                                    + _reasons(desk, run) + " Send a further change that repairs it.")
    if own and not again and run["status"] == "failed" and _was_asked(desk, run):
        raise PlatformConflictError(
            "This version was already approved and stopped after that. The message about it in Telegram offers a retry of "
            "the step. To make the whole version once more, send again: true.")
    if own and (again or own.get("preview") or run["status"] in {"failed", "cancelled", "canceled"}):
        return
    preview = next((item for item in reversed(family) if item["correction"].get("preview") and item["status"] == "done"), None)
    raise PlatformValidationError(
        'There is nothing to change: give at least one change such as {"at": "...", "set": "..."}.'
        + (f" To make the version of the preview, use its run_id {preview['id']}." if preview else ""))


def _was_asked(desk: _Desk, run: dict[str, Any]) -> bool:
    try:
        line = desk.engine.db.get_line(run["line_id"])
        return bool(desk.engine._asked_stage(run["id"], line, desk.engine._run_row(run["id"]))) or bool(desk.replaced_by(run))
    except PlatformNotFoundError:
        return False


def _store(desk: _Desk, run: dict[str, Any], block: dict[str, Any], value: Any) -> dict[str, Any]:
    from app.services.integration_artifacts import materialize_artifact_bytes

    body = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    media = materialize_artifact_bytes(
        tenant_id=desk.tenant_id, project_id=run["project_id"], origin_url=f"correction://{uuid.uuid4().hex}", body=body,
        name=block["file"]["path"].rsplit("/", 1)[-1], content_type="application/json", store=desk.store)
    return {"media_id": str(media["id"]), "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}


def _path_steps(definition: dict[str, Any], run_block: dict[str, Any], correction: dict[str, Any]) -> list[str]:
    """The working steps of a run until it shows something: its preview end or its first question."""
    ids = [str(stage["id"]) for stage in definition["stages"]]
    first = ids.index(run_block["rerun_from"]) if correction.get("of_run") and run_block.get("rerun_from") in ids else 0
    steps: list[str] = []
    for stage in definition["stages"][first:]:
        if str(stage["kind"]).startswith("gate:") or (correction.get("preview") and stage["id"] == run_block.get("preview_until")):
            if steps:
                break
            continue
        if stage["kind"] in _STEP_KINDS:
            steps.append(str(stage["id"]))
    return steps


def _minutes(desk: _Desk, run: dict[str, Any], block: dict[str, Any], line: dict[str, Any], preview: bool) -> int:
    """About how long the new run takes: what the line says, else what its steps took last time.

    ``run`` has an empty id when there is no earlier version: then the newest runs of the line tell it.
    """
    if not preview and "minutes" in block:
        return max(1, math.ceil(float(block["minutes"])))
    steps = _path_steps(line["definition"], block, {"of_run": run["id"], "preview": preview})
    versions = ([str(item["id"]) for item in desk.family(run)] if run["id"] else [
        item["id"] for item in desk._rows("line_id=? AND status IN ('waiting','done')", [line["id"]], 5)])
    with desk.engine.db._connection() as db:
        took = {str(row["stage_id"]): float(row["seconds"] or 0) for row in db.execute(
            "SELECT stage_id,MAX(duration_s) AS seconds FROM line_stage_runs WHERE tenant_id=? "
            f"AND run_id IN ({','.join('?' * len(versions))}) GROUP BY stage_id", [desk.tenant_id, *versions])}
    return max(1, math.ceil(sum(took.get(step, 0) for step in steps) / 60))


def _minute_text(minutes: int) -> str:
    return "1 minute" if minutes == 1 else f"{minutes} minutes"


# ---- corrections.look


def _reasons(desk: _Desk, run: dict[str, Any], limit: int = _MAX_REASONS) -> str:
    """Why the first step refused the change, in the words of its program."""
    from app.services.run_failure_channel import readable_error

    error = desk.engine._stage_error(run["id"], run["current_stage"])
    try:
        said = clear_messages.job_findings(clear_messages.job_result(desk.store, desk.tenant_id, error), limit)
    except Exception:
        said = ""
    return "Reasons:\n" + (said or readable_error(error))


def _look(desk: _Desk, run: dict[str, Any], args: dict[str, Any]) -> ToolReply:
    correction = correction_of(desk.engine._run_context(run["id"]))
    try:
        line = desk.line(run)
    except PlatformConflictError:
        line = desk.engine.db.get_line(run["line_id"])
    block = line["definition"].get("corrections") or {}
    above = [f"{desk.title(run)} | {line['name']} | started {_when(run['created_at'])} UTC | run_id {run['id']}"]
    if correction:
        above.append(_sentence(f"{_first_big(_kind(correction))}. {_first_big(_changed(correction))}"))
    say, following, show = _where_it_is(desk, run, correction, line, block)
    above += say
    newer = _later(desk.family(run), run)
    if newer and newer[-1]["id"] not in " ".join(say):
        above.append(f"There is a newer version: {desk.say(newer[-1])}.")
    below = [f"Next: {following}"]
    if not show:
        return ToolReply("\n".join([*above, *below]))
    if correction.get("preview"):
        times = [f"{address} {correction_edits.clock(span[0])}-{correction_edits.clock(span[1])}"
                 for address, span in desk.times(run, block).items() if isinstance(span, list) and len(span) == 2]
        if times:
            above.append("Times: " + clear_messages.short(", ".join(times), 3_000))
    return desk.answer(run, block, above, below, args.get("picture"))


def _where_it_is(desk: _Desk, run: dict[str, Any], correction: dict[str, Any], line: dict[str, Any],
                 block: dict[str, Any]) -> tuple[list[str], str, bool]:
    """(what to tell the person, the next sensible call, whether there are pictures to show)."""
    run_id, status = run["id"], str(run["status"])
    before = next((item for item in desk.family(run) if item["id"] != run_id and desk.asks(item)), None) if correction else None
    still = " The version before it still waits for approval." if before else ""
    if desk.working(run):
        return _working(desk, run, correction, line, block)
    if status == "waiting":
        return ([_question(desk, run)],
                f"the person decides there. For another change: corrections.open with run_id {run_id}.", True)
    if status == "failed" and desk.engine.refused_change(run_id):
        return (["The change was refused, nothing was made." + still, _reasons(desk, run)],
                f"corrections.change with run_id {run_id} and only what repairs it; the changes sent before are kept.", False)
    if status == "failed":
        from app.services.run_failure_channel import explain_failure

        stage_id = str(run["current_stage"] or "")
        cause = explain_failure(desk.engine._stage_error(run_id, stage_id))[0] if stage_id else "The run stopped."
        step = f" at the step {clear_messages.words(stage_id)}" if stage_id else ""
        public = desk.published(run)
        return ([f"It stopped{step}: {cause}{still}", *([f"Published: {public}"] if public.startswith(("yes", "not certain")) else [])],
                f"corrections.change with run_id {run_id} and an empty list of changes tries it again."
                if correction and not _was_asked(desk, run) else "the message about it in Telegram offers a retry.", False)
    if status in {"cancelled", "canceled"}:
        by = desk.replaced_by(run)
        if by:
            return [f"It was replaced by a corrected version, run {by}."], f"corrections.look with run_id {by}.", False
        return ["It was cancelled." + still], f"corrections.open with run_id {run_id} to go on from it.", False
    if status == "rejected":
        return ["It was rejected, so it is not published."], f"corrections.open with run_id {run_id} to make a better version.", True
    if correction.get("preview"):
        return (["The preview is ready and the change was accepted. The full version is not made yet." + still],
                f"show it to the person. If it is right: corrections.change with run_id {run_id} and an empty list of changes "
                f"makes the full version. If not: corrections.change with run_id {run_id} and the next change.", True)
    public = desk.published(run)
    said = (f"Published: {public}" if public.startswith(("yes", "not certain"))
            else "Finished. Nothing was published by this run.")
    return ([said], f"corrections.open with run_id {run_id} for a change."
            + (" An approved correction goes out as a new post, the old one stays." if public.startswith("yes") else ""), True)


def _question(desk: _Desk, run: dict[str, Any]) -> str:
    stage = desk.engine._stage(run["id"], run["current_stage"])
    line = desk.engine.db.get_line(run["line_id"])
    row = desk.engine._run_row(run["id"])
    what = "It is ready" if stage["kind"] == "gate:review" else "It has a question"
    wait = "waits for Approve" if stage["kind"] == "gate:review" else "waits for the answer"
    if desk.engine._gate_channel(row, stage, [True]) != "chat":
        return f"{what} and {wait} in the dashboard."
    asked = desk.engine._asked_stage(run["id"], line, row)
    return (f"{what}, is in Telegram and {wait}." if asked == run["current_stage"]
            else f"{what}; it is on its way to Telegram.")


def _working(desk: _Desk, run: dict[str, Any], correction: dict[str, Any], line: dict[str, Any],
             block: dict[str, Any]) -> tuple[list[str], str, bool]:
    steps = _path_steps(line["definition"], block, correction)
    stage_id = str(run["current_stage"] or "")
    where = (f"step {steps.index(stage_id) + 1} of {len(steps)}, {clear_messages.words(stage_id)}" if stage_id in steps
             else clear_messages.words(stage_id) or "about to start")
    passed = max(0, int((time.time() - float(run["created_at"])) // 60))
    said = [f"It is being made: {where}. Started {_minute_text(passed) if passed else 'less than a minute'} ago."]
    if run.get("held_at") is not None:
        return ([*said, f"It is on hold: {run.get('hold_reason') or 'no reason given'}."],
                "nothing goes on until the hold is released.", False)
    with desk.engine.db._connection() as db:
        event = db.execute("SELECT event_type,detail_json FROM line_run_events WHERE tenant_id=? AND run_id=? AND"
                           " event_type LIKE 'stage.%' ORDER BY id DESC LIMIT 6", (desk.tenant_id, run["id"])).fetchall()
    later = max((float(desk.engine.db._object(item["detail_json"], {}).get("next_try_at") or 0)
                 for item in event if item["event_type"] == "stage.auto_retry"), default=0)
    if later > time.time():
        said.append(f"The step met a passing fault and is tried again at {_when(later)} UTC by itself.")
    left = _LOOK_AGAIN
    if correction and stage_id in steps:
        total = _minutes(desk, {"id": str(correction["of_run"])}, block, line, bool(correction.get("preview")))
        left = total - passed if total > passed else left
    return said, f"corrections.look with run_id {run['id']} again in about {_minute_text(left)}. Do not start it again.", False


# ---- registration


def register_correction_tools(runtime: Any) -> None:
    from app.services.assistant_tools import _actor_label, _tool

    def opened(actor: Any, args: dict[str, Any]) -> Any:
        desk = _Desk(runtime.store, actor)
        return _open(desk, desk.run(args["run_id"]), args) if args.get("run_id") else _open_list(desk)

    def words(actor: Any, args: dict[str, Any]) -> str:
        desk = _Desk(runtime.store, actor)
        if args.get("kind"):
            from app.services.creation_tools import _find

            kind = _find(desk, args["kind"])
            return _words(desk, kind.line, kind.project_id, args.get("search"))
        run = desk.run(args.get("run_id"))
        return _words(desk, desk.line(run), run["project_id"], args.get("search"))

    def change(actor: Any, args: dict[str, Any]) -> str:
        desk = _Desk(runtime.store, actor)
        return _change(desk, desk.run(args.get("run_id")), args, _actor_label(actor))

    def look(actor: Any, args: dict[str, Any]) -> Any:
        desk = _Desk(runtime.store, actor)
        return _look(desk, desk.run(args.get("run_id")), args)

    def schema(required: list[str], **properties: Any) -> dict[str, Any]:
        return {"type": "object", "additionalProperties": False, "required": required, "properties": properties}

    run_id = {"type": "string"}
    picture = {"type": "integer", "minimum": 0, "description": "Which picture sheet to attach; default 1, 0 for none."}
    _tool(runtime, "corrections.open", "runs:read",
          "Start here when a person wants to change a finished result (a document, picture, video, dataset or anything else). Without run_id: the newest results "
          "of all projects with title, time, state and run_id. With run_id: a short guide, the file the result was made "
          "from (one line per element, with its address and when it is seen) and one picture sheet, with links for the person.",
          opened, schema([], run_id=run_id, picture=picture,
                         guide={"type": "boolean", "description": "false leaves the guide out."},
                         part={"type": "integer", "minimum": 1, "description": "Part of a long file."}), read_only=True)
    _tool(runtime, "corrections.words", "runs:read",
          "Search the names that are allowed in the file (movements, places, things and so on). Several words must all fit. "
          "At most 40 lines.",
          words, schema(["search"], run_id=run_id, kind={"type": "string", "description": "For a new result: its kind, instead of run_id."},
                        search={"type": "string", "maxLength": 200}), read_only=True)
    _tool(runtime, "corrections.change", "runs:start",
          "Change the file and make a corrected version of the result. Nothing is published: the new version asks a person "
          "for approval and then replaces the old one. All addresses mean the file as corrections.open showed it. "
          "After a preview, or after a correction that stopped, an empty list makes the full version.",
          change, schema(
              ["run_id", "changes"], run_id=run_id,
              changes={"type": "array", "maxItems": 200, "items": {"type": "object"}, "description":
                       'Each one of: {"at": "items.7.text", "set": "..."}; {"at": "items.9", "remove": true}; '
                       '{"at": "items.4", "insert_after": [{...}]} or insert_before; {"find": "old words", "replace": '
                       '"new words"}, with "all": true for every place.'},
              preview={"type": "boolean", "description": "true: only check the change and make a new preview, which is quick."},
              again={"type": "boolean", "description": "true: do it even if it was already done or a newer version exists."}))
    _tool(runtime, "corrections.look", "runs:read",
          "Where a correction or any other run is: the step it is at, the reasons when a change was refused, the pictures of "
          "a preview, or that it waits for approval. It always says which call comes next.",
          look, schema(["run_id"], run_id=run_id, picture=picture), read_only=True)


__all__ = ["register_correction_tools"]
