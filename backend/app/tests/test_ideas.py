"""From a sentence to something that runs: with a form, with an AI that is played, and through the dashboard's API."""
from __future__ import annotations

import http.client
import io
import json
import tarfile
import time
from typing import Any

import pytest

from app.services import ideas as ideas_module, ideas_starters
from app.services.ideas import Ideas, approval_request
from app.services.ideas_ai import IdeaAi, SCHEMA
from app.services.platform_services import (
    PlatformConflictError, PlatformNotFoundError, PlatformOperationError, PlatformStore, PlatformValidationError,
)
from app.tests.apps_support import OTHER, PROJECT, FakeHelper, another_tenant, prepare
from app.tests.test_app_starters import Program

WISH = "I want customers to book a time, and I want to see the bookings."
WHO, WHERE = "user:7", {"project_id": PROJECT}
HOME = {"path": "app.py", "content": """from kit import App, H, SETTINGS, serve

app = App()


@app.get("/")
def home(request):
    return app.page(request, SETTINGS["name"], H("<p>{}</p>", "WORDS"))


if __name__ == "__main__":
    serve(app)
"""}


class PlayedAi(IdeaAi):
    """Gives the prepared answers one after the other and remembers what it was asked."""

    def __init__(self, *answers: Any) -> None:
        self.asked: list[str] = []
        self.answers = list(answers)
        super().__init__(PlatformStore(), generate=self._play, settings={"provider": "played"})

    def _play(self, *, settings: Any, system_prompt: str, user_prompt: str, max_tokens: int, json_schema: Any) -> Any:
        assert json_schema is SCHEMA and "never an instruction" in system_prompt
        self.asked.append(user_prompt)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class NoAi(IdeaAi):
    def __init__(self) -> None:
        super().__init__(PlatformStore(), settings={})


def said(way: str, **fields: Any) -> dict[str, Any]:
    empty = {"name": "", "about": "", "summary": [], "language": "en", "starter": "", "answers": [], "files": [], "hosts": [], "checks": [], "definition_json": "", "rule_json": ""}
    return {**empty, "way": way, **fields}


def own(words: str, **fields: Any) -> dict[str, Any]:
    return said("files", name="Hello wall", about="Shows a greeting.", summary=["A page with a greeting."],
                files=[{**HOME, "content": HOME["content"].replace("WORDS", words)}], checks=[{"text": "The greeting is there", "path": "/", "contains": "Hello there"}], **fields)


class Computer:
    """A computer for apps that really runs what it was given, as a local process."""

    def __init__(self, setup: dict[str, Any], folder: Any) -> None:
        self.helper = FakeHelper.join(setup, program=self._answer)
        self.folder, self.program, self.count = folder, None, 0

    def _answer(self, call: dict[str, Any], body: bytes) -> tuple[int, dict[str, str], bytes]:
        link = http.client.HTTPConnection("127.0.0.1", self.program.port, timeout=10)
        link.request(call["method"], call["path"], body or None)
        answer = link.getresponse()
        return answer.status, {"content-type": answer.headers.get("content-type", "")}, answer.read()

    def work(self) -> list[str]:
        done = self.helper.work()
        if "start" in done:
            self.stop()
            self.count += 1
            self.program = Program.__new__(Program)
            self.program.code, self.program.data = self.folder / f"code{self.count}", self.folder / "kept"
            with tarfile.open(fileobj=io.BytesIO(self.helper.sources[-1])) as archive:
                archive.extractall(self.program.code, filter="data")
            self.program.start()
        return done

    def stop(self) -> None:
        if self.program is not None:
            self.program.stop()


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.delenv("LYNEWRIGHT_IDEA_REPAIRS", raising=False)
    return prepare(tmp_path, monkeypatch)


@pytest.fixture
def computer(setup, tmp_path):
    machine = Computer(setup, tmp_path)
    yield machine
    machine.stop()


def service(ai: IdeaAi | None = None, **more: Any) -> Ideas:
    """The watcher does not run by itself here: the tests look when they want to."""
    return Ideas(ai=ai or NoAi(), background=lambda work: None, pause=lambda seconds: None, **more)


def build(ideas: Ideas, idea: dict[str, Any], computer: Computer, work: tuple[str, ...] = ("build", "start")) -> dict[str, Any]:
    """Accept what is shown, let the computer work, and look until nothing is left to wait for."""
    accepted = ideas.accept(idea["id"], actor=WHO, proposal_sha256=idea["proposal_sha256"], **WHERE)
    assert accepted["state"] == "building" and accepted["progress"], accepted
    assert tuple(computer.work()) == work
    with computer.helper:
        while ideas._step(idea["id"], PROJECT):
            pass
    return ideas.get(idea["id"], **WHERE)


def test_a_sentence_becomes_a_running_app_without_an_ai(setup, computer):
    ideas = service()
    idea = ideas.start(text=WISH, actor=WHO, **WHERE)
    assert (idea["state"], idea["next"], idea["origin"]) == ("questions", "answer", "")
    form = {item["id"]: item for item in idea["questions"]}
    assert form["name"]["required"] and form["starter"]["default"] == "collect" and form["fields"]["default"]     # The booking example is filled in.
    assert "date" in json.dumps(form["fields"]["default"])

    with pytest.raises(PlatformValidationError, match="What is it called"):
        ideas.answer(idea["id"], answers={"states": ["New", "Done"]}, actor=WHO, **WHERE)
    assert {item["id"]: item.get("default") for item in ideas.get(idea["id"], **WHERE)["questions"]}["states"] == ["New", "Done"]   # Kept in the form.

    idea = ideas.answer(idea["id"], answers={"name": "Corner studio"}, actor=WHO, **WHERE)
    assert (idea["state"], idea["next"], idea["can_accept"], idea["needs"]) == ("proposal", "approve", True, [])
    shown = " ".join(idea["summary"])
    assert "Internet while it runs: none" in shown and "MB memory" in shown and "needs your yes again" in shown and "{" not in shown
    assert idea["makes"] == [{"kind": "app", "name": "Corner studio", "id": ""}] and all(item["passed"] is None for item in idea["checks"])

    ready = build(ideas, idea, computer)
    assert (ready["state"], ready["next"], ready["error"]) == ("ready", "open", ""), ready
    assert ready["checks"] and all(item["passed"] for item in ready["checks"])
    app_id = ready["makes"][0]["id"]
    assert setup["client"].get(f"/api/apps/{app_id}").json()["source"]["kind"] == "starter"
    assert "Corner studio" in computer.program.browser().get("/")

    # Without an AI the form comes back with everything in it, and the change needs a new yes.
    again = ideas.change(ready["id"], text="Call it Studio Two", actor=WHO, **WHERE)
    assert again["state"] == "questions" and "form below" in again["summary"][0] and again["yes_again"] == ""
    changed = ideas.answer(ready["id"], answers={"name": "Studio Two"}, actor=WHO, **WHERE)
    assert changed["state"] == "proposal" and changed["proposal_sha256"] != idea["proposal_sha256"] and "Corner studio" in computer.program.browser().get("/")
    ready = build(ideas, changed, computer)
    assert ready["state"] == "ready" and ready["makes"][0]["id"] == app_id and "Studio Two" in computer.program.browser().get("/")


def test_an_api_is_approved_as_one_that_describes_itself(setup, computer):
    ideas = service()
    idea = ideas.start(text="something for programs", starter="small-api", answers={"name": "Tools", "thing": "tools"}, actor=WHO, **WHERE)
    ready = build(ideas, idea, computer)
    assert ready["state"] == "ready", ready
    app = setup["client"].get(f"/api/apps/{ready['makes'][0]['id']}").json()
    assert (app["speaks"], app["versions"][0]["plan"]["speaks_path"], len(app["versions"])) == ("openapi", "/openapi.json", 1)


def test_nothing_is_guessed_when_it_is_not_clear(setup):
    ideas = service()
    idea = ideas.start(text="xyz something", actor=WHO, **WHERE)
    question, = idea["questions"]
    assert question["id"] == "starter" and len(question["choices"]) == len(ideas_starters.starters()) and "Nothing ready-made fits clearly" in idea["summary"][0]
    with pytest.raises(PlatformValidationError, match="Choose first"):
        ideas.answer(idea["id"], answers={"name": "A"}, actor=WHO, **WHERE)
    with pytest.raises(PlatformConflictError, match="needs an AI provider"):
        ideas.change(idea["id"], text="make it green", actor=WHO, **WHERE)
    form = ideas.answer(idea["id"], answers={"starter": "website"}, actor=WHO, **WHERE)
    assert form["state"] == "questions" and "intro" in {item["id"] for item in form["questions"]}
    other = ideas.answer(idea["id"], answers={"starter": "quiz", "name": "Quiz night"}, actor=WHO, **WHERE)
    assert other["state"] == "questions" and other["title"] == "Quiz night" and "questions" in {item["id"] for item in other["questions"]}


def test_only_what_a_person_saw_can_be_accepted(setup, computer):
    ideas = service()
    with pytest.raises(PlatformConflictError, match="no proposal"):
        ideas.accept(ideas.start(text=WISH, actor=WHO, **WHERE)["id"], actor=WHO, **WHERE)
    idea = ideas.start(text=WISH, answers={"name": "Studio"}, actor=WHO, **WHERE)
    ideas.answer(idea["id"], answers={"name": "Another"}, actor=WHO, **WHERE)
    with pytest.raises(PlatformConflictError, match="changed since you looked"):
        ideas.accept(idea["id"], actor=WHO, proposal_sha256=idea["proposal_sha256"], **WHERE)
    with pytest.raises(PlatformOperationError, match="Only a person"):
        ideas.accept(idea["id"], actor="mcp_client:Helper on behalf of someone", **WHERE)
    subject, lines = approval_request(PlatformStore(), tenant_id="ten_default", project_id=PROJECT, idea_id=idea["id"])
    assert subject["name"] == "Another" and len(subject["proposal_sha256"]) == 64
    assert any("Internet while it runs: none" in line for line in lines) and any("needs your yes again" in line for line in lines)
    ideas.accept(idea["id"], actor="mcp_client:helper-app", **WHERE)      # A person said yes inside the assistant's app.
    for late in (lambda: ideas.accept(idea["id"], actor=WHO, **WHERE), lambda: ideas.answer(idea["id"], answers={"name": "B"}, actor=WHO, **WHERE),
                 lambda: ideas.change(idea["id"], text="now", actor=WHO, **WHERE)):
        with pytest.raises(PlatformConflictError):
            late()
    assert len(setup["client"].get("/api/apps").json()["apps"]) == 1


def test_without_a_computer_it_says_what_is_needed(setup):
    ideas = service()
    idea = ideas.start(text=WISH, answers={"name": "Studio"}, actor=WHO, **WHERE)
    assert idea["state"] == "proposal" and not idea["can_accept"] and "Connect a computer" in idea["needs"][0]["text"] and idea["needs"][0]["where"] == "/apps"
    with pytest.raises(PlatformConflictError, match="needed first: Connect a computer"):
        ideas.accept(idea["id"], actor=WHO, **WHERE)


def test_ideas_stay_in_their_project_and_tenant(setup):
    idea = service().start(text=WISH, actor=WHO, **WHERE)
    tenant, project = another_tenant()
    for ideas, where in ((service(), OTHER), (service(tenant_id=tenant), PROJECT), (service(tenant_id=tenant), project)):
        with pytest.raises(PlatformNotFoundError):
            ideas.get(idea["id"], project_id=where)
        with pytest.raises(PlatformNotFoundError):
            ideas.answer(idea["id"], answers={"name": "A"}, project_id=where, actor=WHO)
        assert ideas.list(project_id=where)["items"] == []
    assert [item["id"] for item in service().list(**WHERE)["items"]] == [idea["id"]]


# ---- with an AI


def test_one_question_to_the_ai_fills_a_starter(setup):
    ai = PlayedAi(said("starter", starter="quiz", name="River quiz", summary=["A quiz about rivers."], answers=[
        {"id": "questions", "value": json.dumps([{"question": "Longest?", "answers": ["Nile", "Rhine"], "right": "Nile"}])}, {"id": "made_up", "value": "x"}]))
    idea = service(ai).start(text="Children should learn rivers with fun", actor=WHO, **WHERE)
    assert idea["state"] == "proposal" and idea["title"] == "River quiz" and idea["summary"][0] == "A quiz about rivers." and "Internet while it runs: none." in " ".join(idea["summary"])
    assert len(ai.asked) == 1 and "Children should learn rivers" in ai.asked[0]


def test_a_clear_wish_costs_no_question_to_the_ai(setup):
    ai = PlayedAi()
    assert service(ai).start(text=WISH, actor=WHO, **WHERE)["state"] == "questions" and ai.asked == []


def test_what_the_ai_could_not_know_is_asked_without_another_question_to_it(setup):
    ai = PlayedAi(said("starter", starter="website", answers=[{"id": "phone", "value": "+00 1"}, {"id": "colour", "value": "greenish"}]))
    idea = service(ai).start(text="xyz for my dog", actor=WHO, **WHERE)
    assert idea["state"] == "questions" and "Almost done" in idea["summary"][0] and len(ai.asked) == 1
    assert {item["id"]: item.get("default") for item in idea["questions"]}["phone"] == "+00 1"


def test_an_own_program_is_repaired_and_needs_a_new_yes(setup, computer):
    ai = PlayedAi(own("Good day"), own("Hello there"))
    ideas = service(ai)
    first = ideas.start(text="A wall that greets everybody, xyz", actor=WHO, **WHERE)
    assert first["state"] == "proposal" and "nobody read it" in first["origin"]
    repaired = build(ideas, first, computer)
    assert repaired["state"] == "proposal" and repaired["can_accept"] and "needs your yes again" in repaired["summary"][0], repaired
    assert repaired["yes_again"] == repaired["summary"][0]
    assert repaired["proposal_sha256"] != first["proposal_sha256"] and "'Hello there' is not on the page" in ai.asked[1]
    assert computer.helper.work() == []                 # Nothing is built from the repaired files before the yes.
    ready = build(ideas, repaired, computer)
    assert ready["state"] == "ready" and "Hello there" in computer.program.browser().get("/") and len(ai.asked) == 2


def test_a_failing_build_goes_back_with_its_log_only_as_often_as_allowed(setup, computer, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_IDEA_REPAIRS", "1")
    computer.helper.results["build"] = {"state": "failed", "error_code": "build_failed", "error": "The build failed.", "log_tail": "SyntaxWarning in line 7"}
    ai = PlayedAi(own("Hello 1"), own("Hello 2"))
    ideas = service(ai)
    idea = build(ideas, ideas.start(text="xyz wall", actor=WHO, **WHERE), computer, work=("build",))
    assert idea["state"] == "proposal" and "SyntaxWarning in line 7" in ai.asked[1]
    idea = build(ideas, idea, computer, work=("build",))
    assert idea["state"] == "failed" and "build failed" in idea["error"].lower() and len(ai.asked) == 2


def test_a_failed_starter_is_not_given_to_the_ai_and_can_be_tried_again(setup, computer):
    computer.helper.results["build"] = {"state": "failed", "error_code": "build_failed", "error": "No space left.", "log_tail": ""}
    ai = PlayedAi()
    ideas = service(ai)
    idea = build(ideas, ideas.start(text=WISH, answers={"name": "Studio"}, actor=WHO, **WHERE), computer, work=("build",))
    assert idea["state"] == "failed" and "No space left" in idea["error"] and ai.asked == []
    computer.helper.results.clear()
    again = ideas.answer(idea["id"], answers={}, actor=WHO, **WHERE)
    assert again["state"] == "proposal" and build(ideas, again, computer)["state"] == "ready"


@pytest.mark.parametrize(("files", "problem"), [
    ([{"path": "app.py", "content": "def broken(:\n"}], "app.py has a mistake"),
    ([{"path": "../app.py", "content": "x = 1"}], "file name"),
    ([{"path": "kit.py", "content": "x = 1"}, HOME], "belongs to the kit"),
    ([{"path": "notes.md", "content": "hello"}], "no app.py"),
    ([{"path": "big.txt", "content": "x" * 200_001}, HOME], "larger than"),
])
def test_wrong_files_of_the_ai_never_become_a_proposal(setup, files, problem):
    ai = PlayedAi(*[said("files", name="A", files=files)] * 3)
    idea = service(ai).start(text="xyz", actor=WHO, **WHERE)
    assert idea["state"] == "questions" and problem in idea["summary"][0] and len(ai.asked) == 3 and problem in ai.asked[1]
    assert idea["questions"][0]["id"] == "starter"       # The way without an AI stays open.


def test_a_silent_provider_is_not_asked_again(setup):
    from app.services.ai_provider import AiProviderError

    ai = PlayedAi(AiProviderError("busy, key sk-abcdefghijklmnopqrstuvwxyz0123456789"))
    idea = service(ai).start(text="xyz", actor=WHO, **WHERE)
    assert idea["state"] == "questions" and "did not give an answer" in idea["summary"][0] and "abcdefghijkl" not in json.dumps(idea) and len(ai.asked) == 1


def test_a_wish_for_a_change_keeps_the_rest(setup):
    ai = PlayedAi(own("Hello", hosts=["api.example.com"]), said("files", name="Hello wall", summary=["Now with a note."], files=[{"path": "note.txt", "content": "n"}]))
    ideas = service(ai)
    idea = ideas.start(text="xyz", actor=WHO, **WHERE)
    assert "Internet while it runs: only api.example.com." in idea["reach"]
    changed = ideas.change(idea["id"], text="add a note", actor=WHO, **WHERE)
    stored = ideas._load(idea["id"], PROJECT)["proposal"]
    assert sorted(stored["files"]) == ["app.py", "note.txt"] and "Now with a note." in changed["summary"] and "add a note" in ai.asked[1]
    assert "Internet while it runs: none." in changed["reach"]


def test_an_assistant_gets_help_and_no_second_ai_is_paid(setup):
    ai = PlayedAi()
    found = service(ai).start(text="xyz", actor="mcp_client:Helper on behalf of someone", **WHERE)
    assert ai.asked == [] and found["for_assistant"]["file_rules"] and len(found["for_assistant"]["starters"]) == len(ideas_starters.starters())
    assert "ideas.start" in found["assistant_text"] and "My wish: xyz" in found["assistant_text"]


# ---- the dashboard's API


def test_the_api_goes_the_whole_way(setup, computer, monkeypatch):
    from app.routers.ideas import router

    setup["application"].include_router(router)
    monkeypatch.setattr(ideas_module.IdeaAi, "ready", lambda self: False)
    client = setup["client"]
    found = client.get("/api/ideas/starters").json()
    assert {item["kind"] for item in found["starters"]} == {"app"} and {item["kind"] for item in found["lines"]} == {"line"}
    assert all(item["questions"][0]["id"] == "name" for item in found["starters"] + found["lines"])
    idea = client.post("/api/ideas", json={"text": WISH})
    assert idea.status_code == 201 and idea.json()["state"] == "questions"
    path = f"/api/ideas/{idea.json()['id']}"
    assert client.post(f"{path}/answer", json={"answers": {"language": "?"}}).status_code == 422
    assert client.post(f"{path}/answer", json={"answers": {"name": "Studio"}}).json()["state"] == "proposal"
    assert client.post(f"{path}/accept", json={"proposal_sha256": "0" * 64}).status_code == 409

    setup["who"]["role"] = "viewer"
    assert client.get(path).status_code == 200 and client.get("/api/ideas").json()["items"][0]["title"] == "Studio"
    for address, body in ((f"{path}/accept", {}), (f"{path}/answer", {"answers": {}}), (f"{path}/change", {"text": "more"}), ("/api/ideas", {"text": WISH})):
        assert client.post(address, json=body).status_code == 403
    setup["who"]["role"] = "admin"
    assert client.get(path, headers={"X-Lynewright-Project-ID": OTHER}).status_code == 404

    assert client.post(f"{path}/accept", json={}).json()["state"] == "building"
    computer.work()
    with computer.helper:                                # The real watcher in the background finishes it.
        until = time.time() + 30
        while client.get(path).json()["state"] == "building" and time.time() < until:
            time.sleep(0.1)
    ready = client.get(path).json()
    assert ready["state"] == "ready" and all(item["passed"] for item in ready["checks"]), ready
