# SPDX-License-Identifier: AGPL-3.0-or-later
"""What the server and the app helper say to each other about apps.

An app is a program in any supported language that Lynewright builds and runs in its own container.
Languages are data (``AppRecipe``), so a new one is a new file and not new code. The server decides
and records; the helper only carries out an order that a person approved. See docs/architecture/apps.md.
"""
from __future__ import annotations

import hashlib
import posixpath
import re
from typing import Any, Literal

from pydantic import Field, StrictBool, StrictInt, StrictStr, field_validator, model_validator

from .models import ContractModel, canonical_json, validate_relative_path

APP_ID = r"^app_[a-f0-9]{24}$"
VERSION_ID = r"^apv_[a-f0-9]{24}$"
ORDER_ID = r"^apo_[a-f0-9]{24}$"
CALL_ID = r"^apc_[a-f0-9]{24}$"
HELPER_ID = r"^dw_[a-f0-9]{32}$"
SHA256 = r"^[a-f0-9]{64}$"
SLUG = r"^[a-z][a-z0-9-]{1,38}[a-z0-9]$"
HOST = r"^(?:\*\.)?[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$"
ENV_NAME = r"^[A-Z][A-Z0-9_]{0,79}$"
IMAGE = r"^[a-z0-9][a-z0-9.:-]*/[a-z0-9][a-z0-9/._-]*(?::[A-Za-z0-9_.-]{1,128})?(?:@sha256:[a-f0-9]{64})?$"
PACKAGE = r"^[a-z0-9][a-z0-9+.-]{0,99}$"
_SECRET_NAME = re.compile(r"TOKEN|SECRET|PASSWORD|CREDENTIAL|BEARER|(^|_)KEY($|_)")
_FORBIDDEN_ENV = re.compile(r"^(PATH|HOME|LD_.*|HTTPS?_PROXY|ALL_PROXY|NO_PROXY|LYNEWRIGHT_.*)$")
MAX_CALL_BYTES = 20_000_000


def _argv(values: list[str]) -> list[str]:
    if any(not value or len(value) > 4096 or "\x00" in value for value in values):
        raise ValueError("A command is a list of non-empty words.")
    return values


class AppStep(ContractModel):
    """One command of a build. ``argv`` is a list of words and never passes through a shell by itself."""

    argv: list[StrictStr] = Field(min_length=1, max_length=64)
    environment: dict[StrictStr, StrictStr] = Field(default_factory=dict, max_length=32)
    optional: StrictBool = False

    _words = field_validator("argv")(classmethod(lambda cls, value: _argv(value)))


class AppLimits(ContractModel):
    cpu_millis: StrictInt = Field(default=1000, ge=100, le=16_000)
    memory_mb: StrictInt = Field(default=512, ge=64, le=65_536)
    pids: StrictInt = Field(default=256, ge=16, le=4096)
    data_mb: StrictInt = Field(default=1024, ge=0, le=1_048_576)
    temporary_mb: StrictInt = Field(default=256, ge=16, le=65_536)
    build_memory_mb: StrictInt = Field(default=1536, ge=256, le=65_536)
    build_disk_mb: StrictInt = Field(default=4096, ge=256, le=1_048_576)
    build_minutes: StrictInt = Field(default=20, ge=1, le=240)


class AppSecret(ContractModel):
    """A stored credential that the program receives under ``name``. Only the reference is ever recorded."""

    name: StrictStr = Field(pattern=ENV_NAME)
    credential_ref: StrictStr = Field(min_length=1, max_length=160)


class AppHealth(ContractModel):
    path: StrictStr = Field(default="", max_length=256)
    every_seconds: StrictInt = Field(default=30, ge=5, le=3600)
    start_seconds: StrictInt = Field(default=60, ge=5, le=3600)
    failures: StrictInt = Field(default=3, ge=1, le=100)


class AppRestart(ContractModel):
    """What happens when the program ends or stops answering. ``limit`` 0 means: never give up."""

    when: Literal["always", "on_failure", "never"] = "always"
    limit: StrictInt = Field(default=0, ge=0, le=1000)
    first_pause_seconds: StrictInt = Field(default=5, ge=1, le=3600)
    longest_pause_seconds: StrictInt = Field(default=300, ge=1, le=86_400)


class AppPlan(ContractModel):
    """Everything a person approves: how the program is built, what it may reach and how it runs."""

    schema_version: Literal[1] = 1
    language: StrictStr = Field(pattern=r"^[a-z][a-z0-9-]{0,39}$")
    recipe_sha256: StrictStr = Field(pattern=SHA256)
    mode: Literal["recipe", "containerfile"] = "recipe"
    root: StrictStr = Field(default=".", max_length=1024)
    containerfile: StrictStr = Field(default="", max_length=1024)
    build_image: StrictStr = Field(default="", max_length=2048)
    run_image: StrictStr = Field(default="", max_length=2048)
    system_packages: list[StrictStr] = Field(default_factory=list, max_length=64)
    # "fetch" may reach only build_hosts and gets no secret. "build" has no network at all.
    fetch: list[AppStep] = Field(default_factory=list, max_length=16)
    build: list[AppStep] = Field(default_factory=list, max_length=16)
    build_hosts: list[StrictStr] = Field(default_factory=list, max_length=64)

    kind: Literal["service", "command", "background"] = "service"
    argv: list[StrictStr] = Field(default_factory=list, max_length=64)
    port: StrictInt = Field(default=8080, ge=1024, le=65_535)
    speaks: Literal["web", "openapi", "mcp", "none"] = "web"
    speaks_path: StrictStr = Field(default="", max_length=256)
    # Only for kind "command": words that make the program describe itself, tried without network.
    help_words: list[StrictStr] = Field(default_factory=lambda: ["--help"], max_length=8)
    environment: dict[StrictStr, StrictStr] = Field(default_factory=dict, max_length=64)
    secrets: list[AppSecret] = Field(default_factory=list, max_length=32)
    hosts: list[StrictStr] = Field(default_factory=list, max_length=64)
    data_path: StrictStr = Field(default="", max_length=256)
    health: AppHealth = Field(default_factory=AppHealth)
    restart: AppRestart = Field(default_factory=AppRestart)
    limits: AppLimits = Field(default_factory=AppLimits)

    _words = field_validator("argv")(classmethod(lambda cls, value: _argv(value)))

    @field_validator("root", "containerfile")
    @classmethod
    def inside_the_source(cls, value: str) -> str:
        return value if value in {"", "."} else validate_relative_path(value)

    @field_validator("build_image", "run_image")
    @classmethod
    def full_image_names(cls, value: str) -> str:
        if value and not re.fullmatch(IMAGE, value):
            raise ValueError("An image needs its full name, for example docker.io/library/python:3.13-slim.")
        return value

    @field_validator("build_hosts", "hosts")
    @classmethod
    def host_names(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)) or any(not re.fullmatch(HOST, value) for value in values):
            raise ValueError("Allowed hosts are different lowercase names, for example api.example.com or *.example.com.")
        return values

    @field_validator("system_packages")
    @classmethod
    def package_names(cls, values: list[str]) -> list[str]:
        if any(not re.fullmatch(PACKAGE, value) for value in values):
            raise ValueError("System packages are plain package names.")
        return values

    @field_validator("environment")
    @classmethod
    def plain_settings(cls, values: dict[str, str]) -> dict[str, str]:
        for name, value in values.items():
            if not re.fullmatch(ENV_NAME, name) or _FORBIDDEN_ENV.match(name) or len(value) > 4096 or "\x00" in value:
                raise ValueError(f"The setting {name} is not allowed.")
            if _SECRET_NAME.search(name):
                raise ValueError(f"{name} looks like a password or key. Store it under Credentials and add it as a secret.")
        return values

    @field_validator("speaks_path")
    @classmethod
    def request_path(cls, value: str) -> str:
        if value and not re.fullmatch(r"/[A-Za-z0-9._~/-]*", value):
            raise ValueError("A path starts with / and has no query.")
        return value

    @field_validator("data_path")
    @classmethod
    def data_folder(cls, value: str) -> str:
        if value and (not re.fullmatch(r"/[A-Za-z0-9._/-]+", value) or value.startswith("//") or ".." in value.split("/")
                      or posixpath.normpath(value).split("/")[1] in {"", "proc", "sys", "dev", "etc", "bin", "usr", "lib", "run"}):
            raise ValueError("The data folder must be its own folder, for example /data.")
        return value

    @model_validator(mode="after")
    def complete(self) -> "AppPlan":
        if self.mode == "containerfile" and not self.containerfile:
            raise ValueError("Name the container file to build from.")
        if self.mode == "recipe" and not (self.build_image and self.run_image):
            raise ValueError("A recipe names the image to build with and the image to run on.")
        if (self.kind == "command" or self.mode == "recipe") and not self.argv:
            raise ValueError("Say how the program is started.")
        names = [item.name for item in self.secrets]
        if len(names) != len(set(names)) or set(names) & set(self.environment):
            raise ValueError("Every setting and secret needs its own name.")
        return self


def plan_sha256(plan: AppPlan) -> str:
    return hashlib.sha256(canonical_json(plan).encode()).hexdigest()


class AppOrder(ContractModel):
    """One piece of approved work for one helper."""

    schema_version: Literal[1] = 1
    order_id: StrictStr = Field(pattern=ORDER_ID)
    action: Literal["build", "start", "stop", "restart", "remove"]
    app_id: StrictStr = Field(pattern=APP_ID)
    version_id: StrictStr = Field(pattern=VERSION_ID)
    project_id: StrictStr = Field(min_length=1, max_length=256)
    slug: StrictStr = Field(pattern=SLUG)
    plan: AppPlan
    plan_sha256: StrictStr = Field(pattern=SHA256)
    source_sha256: StrictStr = Field(pattern=SHA256)
    source_bytes: StrictInt = Field(ge=1, le=250_000_000)
    # After a build the exact image is known; every start names it.
    image_id: StrictStr = Field(default="", pattern=r"^(sha256:[a-f0-9]{64})?$")
    remove_data: StrictBool = False

    @model_validator(mode="after")
    def same_plan(self) -> "AppOrder":
        if plan_sha256(self.plan) != self.plan_sha256:
            raise ValueError("The order does not carry the approved plan.")
        if self.action in {"start", "restart"} and not self.image_id:
            raise ValueError("Only a finished build can be started.")
        return self


class AppReport(ContractModel):
    """What the helper saw. The server never guesses a state that was not reported."""

    app_id: StrictStr = Field(pattern=APP_ID)
    version_id: StrictStr = Field(pattern=VERSION_ID)
    order_id: StrictStr = Field(default="", max_length=64)
    state: Literal["building", "built", "starting", "running", "unhealthy", "waiting_to_restart",
                   "stopped", "failed", "removed"]
    step: StrictStr = Field(default="", max_length=80)
    image_id: StrictStr = Field(default="", pattern=r"^(sha256:[a-f0-9]{64})?$")
    error_code: StrictStr = Field(default="", pattern=r"^([a-z][a-z0-9_]{0,79})?$")
    error: StrictStr = Field(default="", max_length=4000)
    log_tail: StrictStr = Field(default="", max_length=16_000)
    # What a command-line program said about itself after its build.
    help_text: StrictStr = Field(default="", max_length=60_000)
    restarts: StrictInt = Field(default=0, ge=0)
    memory_mb: StrictInt | None = Field(default=None, ge=0)
    cpu_percent: float | None = Field(default=None, ge=0)
    observed_at: float = Field(ge=0)


class AppCommand(ContractModel):
    """One use of a command-line program as an operation. Every placeholder fills a whole word of ``argv``.

    ``params``, ``inputs``, ``outputs`` and ``limits`` have the meaning they have in the command file of
    the wrapper template (templates/cli-wrapper/command.yaml). ``argv`` comes after the program itself.
    """

    id: StrictStr = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
    description: StrictStr = Field(default="", max_length=1000)
    argv: list[StrictStr] = Field(default_factory=list, max_length=128)
    params: dict[StrictStr, dict[str, Any]] = Field(default_factory=dict, max_length=128)
    inputs: dict[StrictStr, dict[str, Any]] = Field(default_factory=dict, max_length=16)
    outputs: dict[str, Any] = Field(default_factory=dict)
    limits: dict[str, Any] = Field(default_factory=dict)
    enabled: StrictBool = True


class AppCall(ContractModel):
    """A request for a running app. The body travels separately when it is larger than 256 KB."""

    call_id: StrictStr = Field(pattern=CALL_ID)
    app_id: StrictStr = Field(pattern=APP_ID)
    # "http" goes to a running service, or to the job service of a command app (then with its commands).
    # "help" runs the program once with ``words`` and without network.
    action: Literal["http", "logs", "help"] = "http"
    commands: list[AppCommand] = Field(default_factory=list, max_length=64)
    words: list[StrictStr] = Field(default_factory=list, max_length=16)
    method: Literal["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"] = "GET"
    path: StrictStr = Field(default="/", max_length=8192, pattern=r"^/")
    headers: dict[StrictStr, StrictStr] = Field(default_factory=dict, max_length=32)
    body_base64: StrictStr = Field(default="", max_length=400_000)
    body_bytes: StrictInt = Field(default=0, ge=0, le=MAX_CALL_BYTES)
    lines: StrictInt = Field(default=200, ge=1, le=2000)
    timeout_seconds: StrictInt = Field(default=30, ge=1, le=300)


class AppAnswer(ContractModel):
    call_id: StrictStr = Field(pattern=CALL_ID)
    status: StrictInt = Field(ge=100, le=599)
    headers: dict[StrictStr, StrictStr] = Field(default_factory=dict, max_length=32)
    body_base64: StrictStr = Field(default="", max_length=400_000)
    body_bytes: StrictInt = Field(default=0, ge=0, le=MAX_CALL_BYTES)
    error_code: StrictStr = Field(default="", pattern=r"^([a-z][a-z0-9_]{0,79})?$")


class AppHelperCapabilities(ContractModel):
    schema_version: Literal[1] = 1
    helper_id: StrictStr = Field(pattern=HELPER_ID)
    observed_at: float = Field(ge=0)
    platform: Literal["linux/amd64", "linux/arm64"]
    # Each is proven by a test container when the helper starts, never assumed.
    rootless: StrictBool
    limits_enforced: StrictBool
    network_closed: StrictBool
    allow_list_works: StrictBool
    max_apps: StrictInt = Field(ge=1, le=1000)
    running_apps: StrictInt = Field(default=0, ge=0)
    memory_mb: StrictInt = Field(ge=0)
    memory_used_mb: StrictInt = Field(default=0, ge=0)
    cpu_millis: StrictInt = Field(ge=0)
    disk_free_mb: StrictInt = Field(ge=0)
    # Where a browser opens an app: http://<slug>.<base>. Empty when the helper opens none.
    open_base: StrictStr = Field(default="", max_length=253)
    problems: list[StrictStr] = Field(default_factory=list, max_length=16)

    @property
    def ready(self) -> bool:
        return self.rootless and self.limits_enforced and self.network_closed and self.allow_list_works


class AppWantedRequest(ContractModel):
    """``visitors`` are people with an open browser session at this helper, in the words of the ticket answer (``person``)."""

    visitors: list[StrictStr] = Field(default_factory=list, max_length=1000)


class AppWanted(ContractModel):
    """One app that the server knows on this computer. Older servers do not say ``open_mode``."""

    app_id: StrictStr = Field(pattern=APP_ID)
    version_id: StrictStr = Field(pattern=VERSION_ID)
    image_id: StrictStr
    plan_sha256: StrictStr
    desired: Literal["running", "stopped"]
    slug: StrictStr
    keep_images: list[StrictStr] = Field(default_factory=list)
    open_mode: Literal["", "private", "public", "closed"] = ""


class AppWantedAnswer(ContractModel):
    """``gone`` are those of the visitors who may not open private apps any more."""

    apps: list[AppWanted] = Field(default_factory=list)
    gone: list[StrictStr] = Field(default_factory=list)


class AppRecipeStart(ContractModel):
    """One way to find how a program of this language is started. The first that fits is used."""

    when_file: StrictStr = Field(default="", max_length=256)
    when_text: StrictStr = Field(default="", max_length=256)
    argv: list[StrictStr] = Field(min_length=1, max_length=32)
    kind: Literal["service", "command", "background"] = "service"
    port: StrictInt = Field(default=8080, ge=1024, le=65_535)
    environment: dict[StrictStr, StrictStr] = Field(default_factory=dict, max_length=16)


class AppRecipeVariant(ContractModel):
    """The same language with another package tool, for example npm, pnpm or yarn."""

    id: StrictStr = Field(pattern=r"^[a-z][a-z0-9-]{0,39}$")
    when_files: list[StrictStr] = Field(default_factory=list, max_length=16)
    fetch: list[AppStep] = Field(default_factory=list, max_length=16)
    build: list[AppStep] = Field(default_factory=list, max_length=16)
    build_hosts: list[StrictStr] = Field(default_factory=list, max_length=64)


class AppRecipe(ContractModel):
    """A language as data: backend/app/resources/app_recipes/<id>.yaml, or a file in the folder of the owner."""

    format: Literal["lynewright-app-recipe/1"]
    id: StrictStr = Field(pattern=r"^[a-z][a-z0-9-]{0,39}$")
    name: StrictStr = Field(min_length=1, max_length=80)
    priority: StrictInt = Field(default=100, ge=0, le=1000)
    detect_files: list[StrictStr] = Field(min_length=1, max_length=32)
    build_image: StrictStr = Field(pattern=IMAGE)
    run_image: StrictStr = Field(pattern=IMAGE)
    versions: dict[StrictStr, dict[StrictStr, StrictStr]] = Field(default_factory=dict, max_length=32)
    version_files: dict[StrictStr, StrictStr] = Field(default_factory=dict, max_length=16)
    default_version: StrictStr = Field(default="", max_length=40)
    environment: dict[StrictStr, StrictStr] = Field(default_factory=dict, max_length=32)
    variants: list[AppRecipeVariant] = Field(min_length=1, max_length=16)
    starts: list[AppRecipeStart] = Field(default_factory=list, max_length=32)
    limits: AppLimits = Field(default_factory=AppLimits)
    notes: StrictStr = Field(default="", max_length=2000)
