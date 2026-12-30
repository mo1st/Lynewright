"""From files to a running app to a step of a line, on the whole server, with a computer that only pretends to run programs."""
from __future__ import annotations

from email import message_from_bytes
import json
import os
from pathlib import Path
import sys
import time
from urllib.parse import urlsplit

from starlette.testclient import TestClient

BACKEND = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND))

from app.tests.apps_support import FakeHelper, approve, look, make_app
from app.tests.cli_wrapper_scenario import _png_1px, _wait

TOOL = {"main.py": "import argparse\np = argparse.ArgumentParser()\np.add_argument('size')\np.add_argument('picture')\np.add_argument('result')\np.parse_args()\n"}
COMMANDS = [{
    "id": "shrink", "description": "Makes a picture smaller.", "argv": ["{size}", "{picture}", "{output}"],
    "params": {"size": {"type": "integer", "minimum": 1, "maximum": 4000, "required": True}},
    "inputs": {"picture": {"extensions": [".png"], "max_bytes": 200_000, "required": True}}, "outputs": {"glob": "*.png"},
}]


class Jobs:
    """What the helper offers for a command app: every job answers with the picture it got."""

    def __init__(self) -> None:
        self.jobs: dict[str, tuple[dict, bytes]] = {}

    def __call__(self, call: dict, body: bytes) -> tuple[int, dict, bytes]:
        parts, answer = call["path"].strip("/").split("/"), {"content-type": "application/json"}
        if call["method"] == "POST" and parts == ["jobs", "shrink"]:
            assert [item["id"] for item in call["commands"]] == ["shrink"]
            form = message_from_bytes(b"Content-Type: " + call["headers"]["content-type"].encode() + b"\r\n\r\n" + body)
            fields = {part.get_param("name", header="content-disposition"): part.get_payload(decode=True) for part in form.get_payload()}
            name = f"job{len(self.jobs)}"
            self.jobs[name] = {"size": int(fields["size"])}, fields["picture"]
            return 202, answer, json.dumps({"job_id": name}).encode()
        _, picture = self.jobs[parts[1]]
        if len(parts) == 4:
            return 200, {"content-type": "image/png"}, picture
        return 200, answer, json.dumps({
            "job_id": parts[1], "status": "done", "progress": [], "outputs": ["small.png"], "error": "", "artifacts": [{
                "name": "small.png", "content_type": "image/png", "url": f"lynewright-app://{call['app_id']}/jobs/{parts[1]}/files/small.png"}]}).encode()


def run() -> None:
    from app.main import app as application
    from app.services.platform_services import MediaService, PlatformStore
    from app.services.tenancy import create_tenant_project
    from app.services.tenant_schema import DEFAULT_TENANT_ID

    project_id = str(create_tenant_project(tenant_id=DEFAULT_TENANT_ID, name="Apps", project_id="apps-line")["project_id"])
    folder = Path(os.environ["LYNEWRIGHT_MANAGED_MEDIA_DIR"])
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "source.stored").write_bytes(_png_1px())
    media = MediaService(PlatformStore(), tenant_id=DEFAULT_TENANT_ID).create_managed(
        name="tiny.png", content_type="image/png", metadata={"stored_as": "source.stored", "storage_kind": "managed_file"}, project_id=project_id)
    with TestClient(application) as client:
        login = client.post("/api/auth/login", json={
            "email": os.environ["LYNEWRIGHT_BOOTSTRAP_EMAIL"], "password": os.environ["LYNEWRIGHT_BOOTSTRAP_PASSWORD"]})
        assert login.status_code == 200, login.text
        token = login.json()["token"]
        client.headers.update({"Authorization": f"Bearer {token}", "X-Lynewright-Project-ID": project_id})
        setup, jobs = {"client": client, "application": application}, Jobs()
        assert "Connect a computer" in client.get("/api/apps/helpers").json()["message"]
        helper = FakeHelper.join(setup, program=jobs)
        app = make_app(setup, "Picture tool", TOOL)
        changed = client.put(f"/api/apps/{app['id']}/plan", json={"answers": {"kind": "command"}, "commands": COMMANDS})
        assert changed.status_code == 200, changed.text
        app = approve(setup, changed.json())
        assert helper.work() == ["build", "start"]
        app = look(setup, app)
        assert app["state"] == "running" and app["kind"] == "command", app
        with helper:
            made = client.post(f"/api/apps/{app['id']}/connect")
            assert made.status_code == 200, made.text
            integration, connection = made.json()["integration_id"], made.json()["connection_id"]

            def offered() -> dict[str, dict]:
                answer = client.get("/api/production-lines/operations", params={"project_id": project_id})
                assert answer.status_code == 200, answer.text
                return {item["operation"]: item for item in answer.json()["items"] if item.get("integration_id") == integration}

            assert not any(item.get("available", True) and item.get("approved", True) for item in offered().values()), offered()
            submit = next(item["id"] for item in made.json()["operations"] if item["id"] not in {"getJob", "getJobFile", "deleteJob"})
            approved = client.post(f"/api/integration-management/{integration}/connections/{connection}/openapi/approve",
                                   json={"operation_ids": [submit, "getJob"]})
            assert approved.status_code == 200, approved.text
            step = offered()[submit]
            assert step["async"]["status_operation_id"] == "getJob", step
            # The form can offer what a finished job gives.
            assert offered()["getJob"]["output_schema"]["properties"]["artifacts"]["items"]["properties"]["url"] == {"type": "string"}
            definition = {"stages": [
                {"id": "shrink", "kind": "async_operation", "contract": step["contract"], "operation": step["operation"], "operation_id": step["operation_id"],
                 "args_template": {"body": {"size": 10, "picture": "{{run.vars.picture}}"}}},
                {"id": "review", "kind": "gate:review", "items_template": [
                    {"id": "small", "label": "Small picture", "media_refs": "{{stages.shrink.output.media_refs}}"}]}]}
            saved = client.post("/api/production-lines", json={"id": "app-line", "name": "App line", "project_id": project_id, "definition": definition})
            assert saved.status_code == 201, saved.text
            started = client.post("/api/production-lines/app-line/runs", json={"project_id": project_id, "vars": {"picture": {
                "media_id": str(media["id"]), "url": f"managed://{media['id']}", "name": media["name"], "content_type": media["content_type"]}}})
            assert started.status_code == 202, started.text
            # A person picks a stored file by its id: at the start, or once for all in the step.
            for place, given in (("{{run.vars.picture}}", {"picture": str(media["id"])}), (str(media["id"]), {})):
                definition["stages"][0]["args_template"]["body"]["picture"] = place
                definition["stages"][1]["items_template"] = [{"label": "Is this right?", "media_refs": "{{stages.shrink.output.artifacts}}"}]
                line = "by-id" if given else "always"
                saved = client.post("/api/production-lines", json={"id": line, "name": line, "project_id": project_id, "definition": definition})
                assert saved.status_code == 201, saved.text
                by_id = client.post(f"/api/production-lines/{line}/runs", json={"project_id": project_id, "vars": given})
                assert by_id.status_code == 202, by_id.text
                asked = _wait(client, token, by_id.json()["id"], {"waiting", "failed", "rejected"}, "the review")
                assert asked["status"] == "waiting", asked
                shown = next(item for item in asked["stages"] if item["stage_id"] == "review")["output"]["items"][0]
                assert shown["media_previews"][0]["url"], shown
            waiting = _wait(client, token, started.json()["id"], {"waiting", "failed", "rejected"}, "the review")
            assert waiting["status"] == "waiting", waiting
            result = waiting["stages"][0]["output"]["media_refs"][0]
            assert result["media_id"] and result["media_id"] != str(media["id"]) and result["url"].startswith("managed://"), result
            review = next(item for item in waiting["stages"] if item["stage_id"] == "review")
            preview = urlsplit(review["output"]["items"][0]["media_previews"][0]["url"])
            picture = client.get(preview.path + "?" + preview.query)
            assert picture.status_code == 200 and picture.content == _png_1px()
            assert list(jobs.jobs.values()) == [({"size": 10}, _png_1px())] * 3
            # Deleting the app switches its integration off, so the next run stops with a clear reason.
            assert client.delete(f"/api/apps/{app['id']}").status_code == 200
            again = client.post("/api/production-lines/app-line/runs", json={"project_id": project_id, "vars": {"picture": {
                "media_id": str(media["id"]), "url": f"managed://{media['id']}", "name": media["name"], "content_type": media["content_type"]}}})
            if again.status_code == 202:
                assert _wait(client, token, again.json()["id"], {"waiting", "failed", "rejected"}, "the failure")["status"] == "failed"
            assert len(jobs.jobs) == 3
        time.sleep(0.1)
    print("App line: files -> plan -> approval -> build -> start -> connect -> async_operation with a file -> managed result -> review")


if __name__ == "__main__":
    run()
