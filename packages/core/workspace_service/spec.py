"""What a Workspace declares about its own service.

The declaration is what the platform trusts: which endpoints exist, what
calling each one does, and which files make up the service. The platform
decides who may call what, and what needs approval, from this alone; the
skeleton refuses to start a service whose code registers anything else.

Shape (``recipe.service`` in a Blueprint, stored on the Workspace's runtime)::

    {"files": {"handlers.py": "...", "pricing.py": "..."},
     "requirements": ["python-dateutil==2.9.0"],
     "endpoints": [{"name": "list_courses", "method": "GET", "path": "/courses",
                    "effect": "read", "summary": "Courses with seats left"}]}
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

EFFECTS = ("read", "write", "external")
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")

MAX_FILES = 40
MAX_FILE_CHARS = 200_000
MAX_TOTAL_CHARS = 1_000_000
MAX_ENDPOINTS = 60
MAX_REQUIREMENTS = 30
MAX_SCENARIOS = 50
MAX_OUTBOUND = 20

# The skeleton and its declaration are the platform's; a Workspace cannot ship its own.
RESERVED_FILES = frozenset({"manor_service.py", "manor_call.py", "service.json", "requirements.txt"})
REQUIRED_FILE = "handlers.py"

_FILE_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,60}\.(py|json|txt|sql|md)$")
_ENDPOINT_NAME = re.compile(r"^[a-z][a-z0-9_]{1,48}$")
_PATH = re.compile(r"^(/[A-Za-z0-9_\-]+|/\{[a-z_][a-z0-9_]*\})+$")
# One pinned package from the index: no URLs, paths, options or extras that run code from elsewhere.
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DOMAIN = re.compile(rf"^(?:\*\.)?(?:{_LABEL}\.)+[a-z]{{2,63}}$")
_INTERNAL_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa", ".intranet", ".corp")
_REQUIREMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,80}==[A-Za-z0-9][A-Za-z0-9.\-+!]{0,40}$")


class ServiceSpecError(ValueError):
    """The declaration is not one the platform can run."""


@dataclass(frozen=True)
class Endpoint:
    name: str
    method: str
    path: str
    effect: str
    summary: str

    def as_dict(self) -> dict[str, str]:
        return {"name": self.name, "method": self.method, "path": self.path,
                "effect": self.effect, "summary": self.summary}


@dataclass(frozen=True)
class Scenario:
    """One acceptance check a rehearsal runs, in order, against a copy of the data.

    ``expect_status`` is the status the answer must have; ``expect_body``
    names fields the answer's JSON object must hold with exactly these values.
    ``on_install`` marks a check that also holds on an empty database: only
    those run when a Blueprint carrying the service is installed (most
    checks are written against the Workspace's real rows).
    """

    name: str
    endpoint: str
    path_values: dict[str, Any]
    query: dict[str, Any]
    body: Any
    expect_status: int
    expect_body: dict[str, Any]
    on_install: bool = False

    def as_dict(self) -> dict[str, Any]:
        shown = {"name": self.name, "endpoint": self.endpoint, "path_values": self.path_values,
                 "query": self.query, "body": self.body, "expect_status": self.expect_status,
                 "expect_body": self.expect_body}
        # Written only when set, so services declared before it read back unchanged.
        return {**shown, "on_install": True} if self.on_install else shown


@dataclass(frozen=True)
class ServiceSpec:
    files: dict[str, str]
    requirements: tuple[str, ...]
    endpoints: tuple[Endpoint, ...]
    scenarios: tuple[Scenario, ...] = ()
    # The only internet domains the service's HTTP(S) may reach (a name or a
    # leading *. wildcard); everything else is refused at the network.
    outbound: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "files": dict(sorted(self.files.items())),
            "requirements": list(self.requirements),
            "endpoints": [endpoint.as_dict() for endpoint in self.endpoints],
            **({"scenarios": [scenario.as_dict() for scenario in self.scenarios]} if self.scenarios else {}),
            # Written only when set, so services declared before it read back unchanged.
            **({"outbound": list(self.outbound)} if self.outbound else {}),
        }

    def endpoint(self, name: str) -> Endpoint | None:
        return next((endpoint for endpoint in self.endpoints if endpoint.name == name), None)


def parse_service_spec(raw: Any) -> ServiceSpec | None:
    """Check a declaration and return it; None when there is no service."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ServiceSpecError("service must be an object")

    files = raw.get("files")
    if not isinstance(files, dict) or not files:
        raise ServiceSpecError("service.files must list the service's files")
    if len(files) > MAX_FILES:
        raise ServiceSpecError(f"service.files holds more than {MAX_FILES} files")
    total = 0
    for name, content in files.items():
        if not isinstance(name, str) or not _FILE_NAME.match(name):
            raise ServiceSpecError(f"service file name is not usable: {name!r}")
        if name in RESERVED_FILES:
            raise ServiceSpecError(f"{name} is supplied by Manor and cannot be part of a service")
        if not isinstance(content, str):
            raise ServiceSpecError(f"service file {name} must be text")
        if len(content) > MAX_FILE_CHARS:
            raise ServiceSpecError(f"service file {name} is too long")
        total += len(content)
    if total > MAX_TOTAL_CHARS:
        raise ServiceSpecError("the service's files are too large together")
    if REQUIRED_FILE not in files:
        raise ServiceSpecError(f"a service needs {REQUIRED_FILE}")

    requirements = raw.get("requirements") or []
    if not isinstance(requirements, list) or len(requirements) > MAX_REQUIREMENTS:
        raise ServiceSpecError("service.requirements must be a short list")
    for requirement in requirements:
        if not isinstance(requirement, str) or not _REQUIREMENT.match(requirement):
            raise ServiceSpecError(
                f"requirement {requirement!r} must be one pinned package, like name==1.2.3"
            )

    declared = raw.get("endpoints")
    if not isinstance(declared, list) or not declared:
        raise ServiceSpecError("service.endpoints must declare at least one endpoint")
    if len(declared) > MAX_ENDPOINTS:
        raise ServiceSpecError(f"a service declares at most {MAX_ENDPOINTS} endpoints")
    endpoints: list[Endpoint] = []
    names: set[str] = set()
    routes: set[tuple[str, str]] = set()
    for index, entry in enumerate(declared):
        if not isinstance(entry, dict):
            raise ServiceSpecError(f"service.endpoints[{index}] must be an object")
        name = str(entry.get("name") or "")
        method = str(entry.get("method") or "").upper()
        path = str(entry.get("path") or "")
        effect = str(entry.get("effect") or "")
        summary = str(entry.get("summary") or "").strip()
        if not _ENDPOINT_NAME.match(name):
            raise ServiceSpecError(f"endpoint name is not usable: {name!r}")
        if name in names:
            raise ServiceSpecError(f"endpoint {name} is declared twice")
        if method not in METHODS:
            raise ServiceSpecError(f"endpoint {name}: method must be one of {', '.join(METHODS)}")
        if not _PATH.match(path) or path == "/healthz":
            raise ServiceSpecError(f"endpoint {name}: path is not usable: {path!r}")
        if effect not in EFFECTS:
            raise ServiceSpecError(f"endpoint {name}: effect must be one of {', '.join(EFFECTS)}")
        if method == "GET" and effect != "read":
            raise ServiceSpecError(f"endpoint {name}: a GET endpoint only reads; use POST for one that changes anything")
        if not summary or len(summary) > 300:
            raise ServiceSpecError(f"endpoint {name} needs a one-line summary of what it does")
        # Two endpoints may share a path only under different methods.
        shape = (method, re.sub(r"\{[^}]+\}", "{}", path))
        if shape in routes:
            raise ServiceSpecError(f"endpoint {name} repeats the route of another endpoint")
        names.add(name)
        routes.add(shape)
        endpoints.append(Endpoint(name, method, path, effect, summary))

    raw_scenarios = raw.get("scenarios") or []
    if not isinstance(raw_scenarios, list) or len(raw_scenarios) > MAX_SCENARIOS:
        raise ServiceSpecError(f"service.scenarios must be a list of at most {MAX_SCENARIOS}")
    scenarios: list[Scenario] = []
    for index, entry in enumerate(raw_scenarios):
        if not isinstance(entry, dict):
            raise ServiceSpecError(f"service.scenarios[{index}] must be an object")
        label = str(entry.get("name") or "").strip()
        endpoint_name = str(entry.get("endpoint") or "")
        if not label or len(label) > 120:
            raise ServiceSpecError(f"service.scenarios[{index}] needs a short name")
        if endpoint_name not in names:
            raise ServiceSpecError(f"scenario {label!r} calls {endpoint_name!r}, which is not declared")
        status = entry.get("expect_status")
        if isinstance(status, bool) or not isinstance(status, int) or not 100 <= status <= 599:
            raise ServiceSpecError(f"scenario {label!r} needs expect_status, the HTTP status it must get")
        for key in ("path_values", "query", "expect_body"):
            if entry.get(key) is not None and not isinstance(entry.get(key), dict):
                raise ServiceSpecError(f"scenario {label!r}: {key} must be an object")
        on_install = entry.get("on_install", False)
        if not isinstance(on_install, bool):
            raise ServiceSpecError(f"scenario {label!r}: on_install must be true or false")
        scenarios.append(Scenario(
            label, endpoint_name, dict(entry.get("path_values") or {}), dict(entry.get("query") or {}),
            entry.get("body"), status, dict(entry.get("expect_body") or {}), on_install,
        ))

    raw_outbound = raw.get("outbound") or []
    if not isinstance(raw_outbound, list) or len(raw_outbound) > MAX_OUTBOUND:
        raise ServiceSpecError(f"service.outbound must be a list of at most {MAX_OUTBOUND} domains")
    try:
        outbound = tuple(sorted({normalize_domain(domain) for domain in raw_outbound}))
    except ValueError as exc:
        raise ServiceSpecError(f"service.outbound: {exc}") from None

    return ServiceSpec(
        files={name: files[name] for name in sorted(files)},
        requirements=tuple(requirements),
        endpoints=tuple(endpoints),
        scenarios=tuple(scenarios),
        outbound=outbound,
    )


def normalize_domain(raw: Any) -> str:
    """A declared outbound domain, lowercased; ValueError when Manor would not let it through.

    The same rule as the sandbox runner's (sandbox-service/sandbox/channels.py):
    a name or a leading ``*.`` wildcard, never an address, port, path or
    internal name.
    """
    domain = str(raw or "").strip().lower().rstrip(".")
    if not _DOMAIN.match(domain):
        raise ValueError(f"{raw!r} is not a domain name (a wildcard may only lead: *.example.com)")
    bare = domain[2:] if domain.startswith("*.") else domain
    if bare == "localhost" or bare.endswith(_INTERNAL_SUFFIXES):
        raise ValueError(f"{raw!r} is an internal name")
    return domain
