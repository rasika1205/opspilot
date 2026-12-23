"""The files for Docker and Kubernetes: what gets into an image, who knows which secret, and what can be
reached from where. These tests need neither of the two, so they cannot tell whether a container starts.
"""

import inspect
import json
import re
import shutil
import subprocess
import sys
import tomllib
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import yaml
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from sqlalchemy import make_url

import main
from backend.api import create_app
from backend.db import open_engine
from tests.test_services import free_port

ROOT = Path(__file__).resolve().parents[1]
OURS = {"mcp": "mcp_server.server", "agents": "agents.service", "backend": "main"}

COMPOSE = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
SERVICES = COMPOSE["services"]
CLUSTER = [
    document
    for file in sorted((ROOT / "k8s").glob("*.yaml"))
    for document in yaml.safe_load_all(file.read_text(encoding="utf-8"))
]
PODS = {
    d["metadata"]["name"]: d["spec"]["template"]["spec"] for d in CLUSTER if "template" in d.get("spec", {})
}
CONTAINERS = {name: pod["containers"][0] for name, pod in PODS.items()}


def dockerfile(name: str) -> str:
    return (ROOT / "docker" / f"{name}.Dockerfile").read_text(encoding="utf-8")


def copied(text: str) -> list[list[str]]:
    """The files that every COPY line takes from this project, and where it puts them."""
    lines = re.findall(r"^COPY (.+)$", text, re.MULTILINE)
    return [line.split() for line in lines if not line.startswith("--from")]


# ---- secrets ---------------------------------------------------------------------------------------


def test_every_service_knows_only_its_own_secrets():
    compose = {n: set(re.findall(r"\$\{(\w+)", str(s.get("environment")))) for n, s in SERVICES.items()}
    kubernetes = {
        name: {e["valueFrom"]["secretKeyRef"]["key"] for e in container.get("env", []) if "valueFrom" in e}
        for name, container in CONTAINERS.items()
    }
    model = {"OPSPILOT_MODEL", "GROQ_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY"}
    expected = {
        "postgres": {"POSTGRES_PASSWORD"},
        "redis": set(),
        "mcp": {"GITHUB_TOKEN", "GITHUB_REPO", "APPROVAL_SECRET"},
        "agents": {"POSTGRES_PASSWORD"} | model,
        "backend": {"POSTGRES_PASSWORD", "APPROVAL_SECRET", "GITHUB_REPO", "OPSPILOT_API_KEY"},
    }
    assert compose == expected
    assert kubernetes == expected
    # No service gets everything at once.
    assert not any("env_file" in service for service in SERVICES.values())
    assert all(set(e) == {"configMapRef"} for c in CONTAINERS.values() for e in c.get("envFrom", []))


def test_no_env_file_can_get_into_an_image():
    rules = [r for r in (ROOT / ".dockerignore").read_text().splitlines() if r and not r.startswith("#")]
    allowed = [rule for rule in rules if rule.startswith("!")]
    assert rules[0] == "*"
    assert rules.index("**/.env") > rules.index(allowed[-1])  # the last rule that fits decides
    for name in OURS:
        for *sources, _ in copied(dockerfile(name)):
            for source in sources:
                assert (ROOT / source).exists()
                assert {f"!{source}", f"!{source.split('/')[0]}/"} & set(allowed), source


def test_every_setting_is_explained():
    used = set(re.findall(r"\$\{(\w+)", (ROOT / "docker-compose.yml").read_text(encoding="utf-8")))
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    other_models = {"GEMINI_API_KEY", "OPENAI_API_KEY"}
    assert {n for n in used if not re.search(rf"^(# )?{n}=", example, re.MULTILINE)} <= other_models


# ---- who can reach what ----------------------------------------------------------------------------


def test_only_the_page_can_be_reached_and_only_from_this_computer():
    published = {name: service["ports"] for name, service in SERVICES.items() if "ports" in service}
    assert list(published) == ["backend"]
    assert all(port.startswith("127.0.0.1:") for port in published["backend"])
    assert SERVICES["postgres"]["networks"] == SERVICES["redis"]["networks"] == ["inside"]
    assert COMPOSE["networks"]["inside"]["internal"] is True
    kinds = {d["kind"] for d in CLUSTER}
    assert not kinds & {"Ingress", "Gateway", "HTTPRoute"} and "NetworkPolicy" in kinds
    assert all(d["spec"].get("type", "ClusterIP") == "ClusterIP" for d in CLUSTER if d["kind"] == "Service")


def test_the_services_find_each_other():
    ports = {d["metadata"]["name"]: d["spec"]["ports"][0]["port"] for d in CLUSTER if d["kind"] == "Service"}
    for name, port in ports.items():
        assert CONTAINERS[name]["ports"] == [{"containerPort": port}]
    settings = next(d["data"] for d in CLUSTER if d["kind"] == "ConfigMap")
    for name in ("DATABASE_URL", "REDIS_URL", "MCP_SERVER_URL"):
        address = urlsplit(settings[name])
        assert ports[address.hostname] == address.port
        assert address.hostname in SERVICES
    assert settings["MCP_ALLOWED_HOSTS"] == urlsplit(settings["MCP_SERVER_URL"]).hostname
    # Both ways to run it use the same settings.
    for name in OURS:
        for key, value in SERVICES[name]["environment"].items():
            assert settings.get(key, value) == value


# ---- images ----------------------------------------------------------------------------------------


def test_both_run_the_same_images():
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    assert {n: s["image"] for n, s in SERVICES.items()} == {n: c["image"] for n, c in CONTAINERS.items()}
    assert {SERVICES[name]["image"] for name in OURS} == {f"opspilot-{name}:{version}" for name in OURS}


@pytest.mark.parametrize("name", OURS)
def test_a_container_may_do_as_little_as_possible(name):
    text = dockerfile(name)
    assert int(re.findall(r"^USER (.+)$", text, re.MULTILINE)[-1]) > 0  # not root
    # As a list, the program itself gets the signal to stop, and not a shell around it.
    assert json.loads(re.search(r"^CMD (.+)$", text, re.MULTILINE)[1])[0] == "python"
    service, pod, container = SERVICES[name], PODS[name], CONTAINERS[name]
    assert service["init"] and service["read_only"] and service["cap_drop"] == ["ALL"]
    assert service["security_opt"] == ["no-new-privileges:true"]
    assert container["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "capabilities": {"drop": ["ALL"]},
    }
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["automountServiceAccountToken"] is False


def test_kubernetes_does_not_overwrite_our_settings():
    """For a Service called "mcp" it would set MCP_PORT, to something that is not a number."""
    assert all(pod["enableServiceLinks"] is False for pod in PODS.values())


def installed_by(extra: str) -> set[str]:
    """Every package that `pip install .[extra]` brings along, the way it is installed here."""
    found: set[tuple[str, str]] = set()
    todo = [("opspilot", extra)]
    while todo:
        name, extra = todo.pop()
        for requirement in map(Requirement, metadata.requires(name) or []):
            if requirement.marker and not requirement.marker.evaluate({"extra": extra}):
                continue
            for wanted in {"", *requirement.extras}:
                entry = (canonicalize_name(requirement.name), wanted)
                if entry not in found:
                    found.add(entry)
                    todo.append(entry)
    return {name for name, _ in found}


@pytest.mark.parametrize(("name", "module"), OURS.items())
def test_an_image_has_everything_that_its_program_imports(name, module, tmp_path):
    """Copy only what the Dockerfile copies, hide all other packages, and load the program."""
    for *sources, target in copied(dockerfile(name).split("\nFROM ")[-1]):
        for source in sources:
            place = tmp_path / target / (Path(source).name if target.endswith("/") else "")
            if (ROOT / source).is_dir():
                shutil.copytree(ROOT / source, place, ignore=shutil.ignore_patterns(".env", "__pycache__"))
            else:
                place.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(ROOT / source, place)
    in_image = installed_by(name) | {"opspilot"}
    others = [
        package
        for package, owners in metadata.packages_distributions().items()
        if not in_image & {canonicalize_name(owner) for owner in owners}
    ]
    code = (
        f"import json, sys; sys.modules.update(dict.fromkeys({others})); import {module}\n"
        "print(json.dumps([m.__file__ for m in sys.modules.values() if getattr(m, '__file__', None)]))"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path, capture_output=True, text=True, timeout=100
    )
    assert done.returncode == 0, done.stderr
    # What the Dockerfile forgot was found here instead, because this project is installed.
    loaded = map(Path, json.loads(done.stdout.strip().splitlines()[-1]))
    assert [f for f in loaded if f.is_relative_to(ROOT) and not f.is_relative_to(sys.prefix)] == []


def test_the_images_get_the_versions_that_are_tested_here():
    pinned = dict(re.findall(r"^([\w.-]+)==(\S+)$", (ROOT / "constraints.txt").read_text(), re.MULTILINE))
    pinned = {canonicalize_name(name): version for name, version in pinned.items()}
    for package in set().union(*(installed_by(name) for name in OURS)):
        assert pinned[package] == metadata.version(package), "run `pip install -e .[dev] -c constraints.txt`"


# ---- health checks ---------------------------------------------------------------------------------


def test_nobody_starts_before_what_it_needs():
    assert all("test" in service["healthcheck"] for service in SERVICES.values())
    waits = {n: s["depends_on"] for n, s in SERVICES.items() if "depends_on" in s}
    assert {n: set(w) for n, w in waits.items()} == {
        "agents": {"postgres", "redis", "mcp"},
        "backend": {"postgres", "redis"},
    }
    assert all(w == {"condition": "service_healthy"} for wait in waits.values() for w in wait.values())


@pytest.mark.parametrize("name", ["mcp", "backend"])
def test_the_health_checks_of_compose_notice_a_server(name, mcp_url):
    command = [sys.executable, *SERVICES[name]["healthcheck"]["test"][2:]]
    for port, code in ((urlsplit(mcp_url).port, 0), (free_port(), 1)):
        check = [re.sub(r":81\d\d/", f":{port}/", part) for part in command]
        assert check != command
        assert subprocess.run(check, stderr=subprocess.DEVNULL, timeout=30).returncode == code


def test_kubernetes_gives_the_backend_time():
    """The first start still downloads PostgreSQL. Later, no update may lose a request."""
    probe = CONTAINERS["backend"]["startupProbe"]
    waits = inspect.signature(main.prepare_database).parameters["seconds"].default
    assert probe["periodSeconds"] * probe["failureThreshold"] > waits >= 300
    for name in ("backend", "mcp"):
        assert CONTAINERS[name]["lifecycle"]["preStop"]["sleep"]["seconds"] >= 5


def test_the_probes_of_kubernetes_reach_the_api():
    """The API answers to none but its own names, and a probe uses the address of the pod."""
    nothing = open_engine(make_url("postgresql://nobody@127.0.0.1:9/nothing"))
    api = create_app(SimpleNamespace(engine=nothing)).test_client()
    answers = {}
    for kind in ("startupProbe", "readinessProbe", "livenessProbe"):
        probe = CONTAINERS["backend"][kind]["httpGet"]
        headers = {header["name"]: header["value"] for header in probe["httpHeaders"]}
        answers[kind] = api.get(probe["path"], headers=headers).status_code
    # Without the database, it gets no requests, but it does not start again either.
    assert answers == {"startupProbe": 200, "readinessProbe": 503, "livenessProbe": 200}
    assert api.get("/health/live", headers={"Host": "10.244.0.7:8100"}).status_code == 400
