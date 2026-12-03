"""Static-site publish pipeline.

Publishable: any folder whose root contains ``index.html``, or a single
``.html`` file — judged by content, never by folder name or a marker
attribute. The published snapshot contains whitelisted static files only;
exclusions are reported, never silent; a page that references an excluded or
missing file fails the publish (spec: keep the live site complete, keep
sources and secrets off the public internet).
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Iterable

from packages.core.services.entity_fs import get_entity_root

if TYPE_CHECKING:
    from packages.core.models import Site

MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_TOTAL_BYTES = 20 * 1024 * 1024
MAX_FILES = 200

ALLOWED_EXTENSIONS = frozenset({
    ".html", ".htm", ".css", ".js", ".mjs", ".map", ".json", ".webmanifest",
    ".txt", ".xml", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif",
    ".ico", ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".mp3", ".mp4", ".webm", ".pdf",
})
_SENSITIVE_RE = re.compile(r"(^\.env(\..*)?$|\.pem$|\.key$|credential|secret)", re.I)
_JUNK_BASENAMES = frozenset({".DS_Store", "Thumbs.db"})

_SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


class SitePublishError(ValueError):
    """Publish rejected — message is agent-readable and actionable."""


@dataclass
class PublishTarget:
    kind: str      # "folder" | "file"
    root_rel: str  # entity-relative path of the folder (or the single file)
    entry: str     # entry file relative to root
    # A code project with no index.html gets its front page from Manor:
    # "entry" serves the project's own page at the site's address, "listing"
    # is a page that shows the project's files. "" publishes the folder as it is.
    index: str = ""
    # The source file that stands for the target when the front page is
    # generated (the page, or the first file): what access and the Workspace
    # of origin are read from.
    anchor: str = ""
    title: str = ""


@dataclass
class SiteBridgeFeatures:
    """Declarative Manor capabilities discovered in publishable HTML."""

    lead_forms: int = 0
    subscription_forms: int = 0
    tracked_interactions: int = 0

    def as_dict(self) -> dict[str, int | bool]:
        return {
            "customer_service": True,
            "lead_forms": self.lead_forms,
            "subscription_forms": self.subscription_forms,
            "tracked_interactions": self.tracked_interactions,
            "analytics": True,
        }


@dataclass
class SnapshotFile:
    rel: str
    size: int
    sensitive: bool = False


@dataclass
class Snapshot:
    included: list[SnapshotFile] = field(default_factory=list)
    excluded: list[SnapshotFile] = field(default_factory=list)
    # Pages Manor wrote into the snapshot (a project's generated front page):
    # published and hashed, but not source files.
    generated: list[SnapshotFile] = field(default_factory=list)


@dataclass
class PreparedPublication:
    """Private immutable copy used for both authorization and publication."""

    entity_id: str
    target: PublishTarget
    snapshot: Snapshot
    stage_dir: str
    content_hash: str

    @property
    def included_source_paths(self) -> set[str]:
        if self.target.kind == "file":
            return {self.target.root_rel}
        root_rel = self.target.root_rel.rstrip("/")
        return {
            f"{root_rel}/{item.rel.replace(os.sep, '/')}"
            for item in self.snapshot.included
        }

    def cleanup(self) -> None:
        if self.stage_dir:
            shutil.rmtree(self.stage_dir, ignore_errors=True)
            self.stage_dir = ""

    def promote_to(self, destination: str) -> None:
        if not self.stage_dir:
            raise SitePublishError("prepared site snapshot is no longer available")
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        shutil.rmtree(destination, ignore_errors=True)
        os.replace(self.stage_dir, destination)
        self.stage_dir = ""


def _entity_abs(entity_id: str, rel: str) -> str:
    root = os.path.realpath(get_entity_root(entity_id))
    full = os.path.realpath(os.path.join(root, rel.strip("/")))
    if not (full == root or full.startswith(root + os.sep)):
        raise SitePublishError(f"path escapes entity filesystem: {rel!r}")
    return full


def resolve_publish_target(entity_id: str, rel_path: str) -> PublishTarget | None:
    """Judge publishability by content: folder with root index.html, or .html file."""
    rel = (rel_path or "").strip().strip("/")
    if not rel:
        return None
    full = _entity_abs(entity_id, rel)
    if os.path.isdir(full):
        if os.path.isfile(os.path.join(full, "index.html")):
            return PublishTarget(kind="folder", root_rel=rel, entry="index.html")
        return None
    if not os.path.isfile(full) or not rel.lower().endswith((".html", ".htm")):
        return None
    parent_rel = os.path.dirname(rel)
    if parent_rel and os.path.isfile(os.path.join(os.path.dirname(full), "index.html")):
        return PublishTarget(kind="folder", root_rel=parent_rel, entry="index.html")
    return PublishTarget(kind="file", root_rel=rel, entry="index.html")


def _visible_files(root_abs: str) -> list[str]:
    """Root-relative paths of a folder's visible files, sorted."""
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root_abs):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and not os.path.islink(os.path.join(dirpath, d)))
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            if name.startswith(".") or name in _JUNK_BASENAMES or os.path.islink(full):
                continue
            found.append(os.path.relpath(full, root_abs).replace(os.sep, "/"))
    return sorted(found)


def resolve_project_publish_target(
    entity_id: str,
    root_path: str,
    *,
    entry: str | None = None,
    title: str = "",
) -> PublishTarget | None:
    """How a code project is published: any project with a file in it can be.

    With an ``index.html`` it is the site it already is. Without one, its own
    page (the project's ``entry``, else its only page) is served at the
    site's address; a project with no page of its own gets one that shows
    its files.
    """
    rel = (root_path or "").strip().strip("/")
    if not rel:
        return None
    full = _entity_abs(entity_id, rel)
    if not os.path.isdir(full):
        return None
    if os.path.isfile(os.path.join(full, "index.html")):
        return PublishTarget(kind="folder", root_rel=rel, entry="index.html")
    files = [path for path in _visible_files(full) if not _SENSITIVE_RE.search(os.path.basename(path))]
    if not files:
        return None
    pages = [path for path in files if path.lower().endswith((".html", ".htm"))]
    page = (entry or "").strip().strip("/")
    if page not in pages:
        top = [path for path in pages if "/" not in path]
        page = top[0] if len(top) == 1 else pages[0] if len(pages) == 1 else ""
    return PublishTarget(
        kind="folder", root_rel=rel, entry="index.html", title=title,
        index="entry" if page else "listing", anchor=page or files[0],
    )


def collect_snapshot(root_abs: str, *, every_file: bool = False) -> Snapshot:
    """The files of a folder that get published.

    A site serves browser-ready files only; ``every_file`` (a project shown
    as a list of its files) takes every file that is not sensitive.
    """
    snap = Snapshot()
    total = 0
    count = 0
    for dirpath, dirnames, filenames in os.walk(root_abs):
        for d in list(dirnames):
            if os.path.islink(os.path.join(dirpath, d)):
                raise SitePublishError(
                    f"symlink not allowed: {os.path.relpath(os.path.join(dirpath, d), root_abs)}"
                )
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for name in filenames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root_abs)
            if os.path.islink(full):
                raise SitePublishError(f"symlink not allowed: {rel}")
            if name.startswith(".") or name in _JUNK_BASENAMES:
                if _SENSITIVE_RE.search(name):
                    snap.excluded.append(SnapshotFile(rel=rel, size=0, sensitive=True))
                continue
            size = os.path.getsize(full)
            if _SENSITIVE_RE.search(name):
                snap.excluded.append(SnapshotFile(rel=rel, size=size, sensitive=True))
                continue
            ext = os.path.splitext(name)[1].lower()
            if ext not in ALLOWED_EXTENSIONS and not every_file:
                snap.excluded.append(SnapshotFile(rel=rel, size=size))
                continue
            if size > MAX_FILE_BYTES:
                raise SitePublishError(
                    f"file too large ({size} bytes > {MAX_FILE_BYTES} limit): {rel}"
                )
            count += 1
            total += size
            if count > MAX_FILES:
                raise SitePublishError(f"file count exceeds limit of {MAX_FILES}")
            if total > MAX_TOTAL_BYTES:
                raise SitePublishError(f"total size exceeds limit of {MAX_TOTAL_BYTES} bytes")
            snap.included.append(SnapshotFile(rel=rel, size=size))
    return snap


def _copy_snapshot_file(source: str, destination: str, *, expected_size: int) -> None:
    if os.path.islink(source):
        raise SitePublishError(f"symlink not allowed: {source}")
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    with open(source, "rb") as src, open(destination, "xb") as dst:
        shutil.copyfileobj(src, dst)
        dst.flush()
        os.fsync(dst.fileno())
    actual_size = os.path.getsize(destination)
    if actual_size != expected_size:
        raise SitePublishError(
            "source changed while preparing the site snapshot; save and publish again"
        )


def _snapshot_content_hash(stage_dir: str, snapshot: Snapshot) -> str:
    """Return a deterministic digest for the exact staged public snapshot."""
    digest = hashlib.sha256()
    for item in sorted([*snapshot.included, *snapshot.generated], key=lambda candidate: candidate.rel):
        rel = item.rel.replace(os.sep, "/")
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        with open(os.path.join(stage_dir, item.rel), "rb") as staged_file:
            while chunk := staged_file.read(1024 * 1024):
                digest.update(chunk)
        digest.update(b"\0")
    return digest.hexdigest()


_FRONT_PAGE_TEXT_BYTES = 200 * 1024
_FRONT_PAGE_TEXT_EXTENSIONS = frozenset({
    ".md", ".markdown", ".txt", ".csv", ".tsv", ".json", ".yaml", ".yml", ".toml", ".ini", ".xml",
    ".py", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".css", ".sh", ".sql",
})
_FRONT_PAGE_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".svg"})
_FRONT_PAGE_STYLE = (
    ":root{color-scheme:light dark}"
    "body{margin:0;font:16px/1.6 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'Helvetica Neue',sans-serif;"
    "background:Canvas;color:CanvasText}"
    "main{max-width:760px;margin:0 auto;padding:48px 20px 72px}"
    "h1{font-size:28px;line-height:1.25;margin:0 0 32px;font-weight:600}"
    "section{margin:0 0 28px}"
    "h2{font-size:15px;font-weight:600;margin:0 0 8px;display:flex;gap:12px;align-items:baseline;flex-wrap:wrap}"
    "h2 a{color:inherit;text-decoration:none}h2 a:hover{text-decoration:underline}"
    "h2 small{font-weight:400;font-size:13px;opacity:.6;font-variant-numeric:tabular-nums}"
    "pre{margin:0;padding:16px;border-radius:12px;background:color-mix(in srgb,CanvasText 6%,Canvas);"
    "overflow:auto;white-space:pre-wrap;word-break:break-word;font:14px/1.6 ui-monospace,SFMono-Regular,Menlo,monospace}"
    "img{max-width:100%;height:auto;border-radius:12px;display:block}"
)


def _readable_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def _project_front_page(stage_dir: str, target: PublishTarget, snapshot: Snapshot) -> bytes:
    """The front page Manor gives a project that has no ``index.html``.

    A project with a page of its own serves that page at the site's address:
    a copy when the page sits at the project root (its links then resolve
    unchanged), a redirect when it sits in a subfolder. Any other project
    gets a page that shows its files: text is shown in place, images are
    shown, everything else is a link to the file.
    """
    from html import escape
    from urllib.parse import quote

    if target.index == "entry":
        if "/" not in target.anchor:
            with open(os.path.join(stage_dir, target.anchor), "rb") as page:
                return page.read()
        address = quote(target.anchor)
        return (
            '<!doctype html><html><head><meta charset="utf-8">'
            f'<meta http-equiv="refresh" content="0; url={address}"><title>{escape(target.title)}</title></head>'
            f'<body><a href="{address}">{escape(target.title or target.anchor)}</a></body></html>'
        ).encode("utf-8")

    title = target.title or os.path.basename(target.root_rel.rstrip("/"))
    parts: list[str] = []
    for item in sorted(snapshot.included, key=lambda candidate: candidate.rel):
        rel = item.rel.replace(os.sep, "/")
        ext = os.path.splitext(rel)[1].lower()
        link = quote(rel)
        body = ""
        if ext in _FRONT_PAGE_IMAGE_EXTENSIONS:
            body = f'<a href="{link}"><img src="{link}" alt="{escape(rel)}" loading="lazy"></a>'
        elif ext in _FRONT_PAGE_TEXT_EXTENSIONS and item.size <= _FRONT_PAGE_TEXT_BYTES:
            with open(os.path.join(stage_dir, item.rel), "rb") as source:
                body = f"<pre>{escape(source.read().decode('utf-8', errors='replace'))}</pre>"
        parts.append(
            f'<section><h2><a href="{link}">{escape(rel)}</a><small>{_readable_size(item.size)}</small></h2>{body}</section>'
        )
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{escape(title)}</title><style>{_FRONT_PAGE_STYLE}</style></head>"
        f"<body><main><h1>{escape(title)}</h1>{''.join(parts)}</main></body></html>"
    ).encode("utf-8")


def prepare_publication(
    entity_id: str,
    target: PublishTarget,
) -> PreparedPublication:
    """Copy one source version privately, then validate that exact copy."""
    entity_root = get_entity_root(entity_id)
    source_abs = _entity_abs(entity_id, target.root_rel)
    staging_root = os.path.join(entity_root, ".sites", ".staging")
    os.makedirs(staging_root, exist_ok=True)
    stage_dir = tempfile.mkdtemp(prefix="publish-", dir=staging_root)
    try:
        if target.kind == "folder":
            snapshot = collect_snapshot(source_abs, every_file=target.index == "listing")
            has_index = any(item.rel == "index.html" for item in snapshot.included)
            if target.index and has_index:
                raise SitePublishError("the project changed while preparing the site; publish again")
            if not target.index and not has_index:
                raise SitePublishError("index.html missing from folder root")
            if target.index and not snapshot.included:
                raise SitePublishError("this project has no files that can be shown on a public page yet")
            for item in snapshot.included:
                _copy_snapshot_file(
                    os.path.join(source_abs, item.rel),
                    os.path.join(stage_dir, item.rel),
                    expected_size=item.size,
                )
            if target.index:
                front = _project_front_page(stage_dir, target, snapshot)
                with open(os.path.join(stage_dir, "index.html"), "xb") as page:
                    page.write(front)
                snapshot.generated.append(SnapshotFile(rel="index.html", size=len(front)))
        else:
            size = os.path.getsize(source_abs)
            if size > MAX_FILE_BYTES:
                raise SitePublishError(
                    f"file too large ({size} bytes > {MAX_FILE_BYTES} limit)"
                )
            snapshot = Snapshot(included=[SnapshotFile(rel="index.html", size=size)])
            _copy_snapshot_file(
                source_abs,
                os.path.join(stage_dir, "index.html"),
                expected_size=size,
            )

        errors = check_links(stage_dir, snapshot)
        if errors:
            raise SitePublishError("link check failed:\n" + "\n".join(errors[:20]))
        return PreparedPublication(
            entity_id=entity_id,
            target=target,
            snapshot=snapshot,
            stage_dir=stage_dir,
            content_hash=_snapshot_content_hash(stage_dir, snapshot),
        )
    except Exception:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise


def generate_site_slug(entity_id: str) -> str:
    """System-generated subdomain label: entity id + random suffix.

    Slugs are deliberately NOT user-chosen (no vanity-name collisions, no
    reserved-word policing, no squatting). The platform subdomain is a
    machine address; the human-facing address is the user's own custom
    domain. Entity participation in the label keeps it traceable in logs.
    """
    import secrets

    base = re.sub(r"[^a-z0-9]", "", (entity_id or "").lower())[:20] or "site"
    return f"{base}-{secrets.token_hex(4)}"


_EXTERNAL_PREFIXES = (
    "http://", "https://", "//", "mailto:", "tel:", "data:", "blob:",
)
_PLACEHOLDER_HREFS = frozenset({"", "#", "javascript:", "javascript:void(0)", "javascript:void(0);"})
_MANOR_FORM_ACTIONS = frozenset({"lead", "subscription"})
_CSS_REF_RE = re.compile(
    r"url\(\s*['\"]?([^'\")]+)|@import\s+(?:url\(\s*)?['\"]([^'\"]+)",
    re.I,
)
_CSS_QUOTED_DATA_URL_RE = re.compile(
    r"url\(\s*(?P<quote>['\"])data:.*?(?P=quote)\s*\)",
    re.I | re.S,
)
_JS_CALL_REF_RE = re.compile(r"\b(?:fetch|import)\s*\(\s*['\"]([^'\"]+)['\"]", re.I)
_JS_IMPORT_REF_RE = re.compile(
    r"\bimport\s+(?:[^;\n]*?\s+from\s+)?['\"]([^'\"]+)['\"]",
    re.I,
)


@dataclass
class _HtmlControl:
    tag: str
    attrs: dict[str, str]
    line: int
    form_index: int | None = None


class _SiteHTMLParser(HTMLParser):
    """Collect browser references and controls without executing the page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.refs: list[tuple[str, str, int]] = []
        self.anchors: list[_HtmlControl] = []
        self.buttons: list[_HtmlControl] = []
        self.forms: list[_HtmlControl] = []
        self.targets: set[str] = set()
        self.inline_scripts: list[str] = []
        self.inline_styles: list[str] = []
        self.tracked_interactions = 0
        self._form_stack: list[int] = []
        self._capture_script = False
        self._capture_style = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._handle_tag(tag, attrs)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._handle_tag(tag, attrs)

    def _handle_tag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        values = {key.lower(): value or "" for key, value in attrs}
        if values.get("data-manor-event"):
            self.tracked_interactions += 1
        line = self.getpos()[0]
        for target_attr in ("id", "name"):
            if values.get(target_attr):
                self.targets.add(values[target_attr])
        for attr in ("href", "src", "poster", "data", "action", "formaction"):
            if attr in values:
                self.refs.append((attr, values[attr], line))
        if "srcset" in values:
            for ref in _srcset_refs(values["srcset"]):
                self.refs.append(("srcset", ref, line))
        if "style" in values:
            self.inline_styles.append(values["style"])
        if tag == "a":
            self.anchors.append(_HtmlControl(tag, values, line))
        elif tag == "form":
            self.forms.append(_HtmlControl(tag, values, line))
            self._form_stack.append(len(self.forms) - 1)
        elif tag == "button":
            form_index = self._form_stack[-1] if self._form_stack else None
            self.buttons.append(_HtmlControl(tag, values, line, form_index))
        if tag == "script" and "src" not in values:
            self._capture_script = True
        elif tag == "style":
            self._capture_style = True

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "form" and self._form_stack:
            self._form_stack.pop()
        elif tag == "script":
            self._capture_script = False
        elif tag == "style":
            self._capture_style = False

    def handle_data(self, data: str) -> None:
        if self._capture_script:
            self.inline_scripts.append(data)
        elif self._capture_style:
            self.inline_styles.append(data)


def _srcset_refs(value: str) -> Iterable[str]:
    if value.lstrip().lower().startswith("data:"):
        return ()
    return tuple(part.strip().split()[0] for part in value.split(",") if part.strip())


def inspect_site_bridge(entity_id: str, target: PublishTarget) -> SiteBridgeFeatures:
    """Inspect publishable HTML without executing it.

    The result powers the pre-publish confirmation and determines which
    Workspace resources need to be provisioned. Only explicit
    ``data-manor-*`` declarations are treated as application actions.
    """
    source_abs = _entity_abs(entity_id, target.root_rel)
    sources: list[str]
    if target.kind == "folder":
        snapshot = collect_snapshot(source_abs)
        sources = [
            os.path.join(source_abs, item.rel)
            for item in snapshot.included
            if item.rel.lower().endswith((".html", ".htm"))
        ]
    else:
        sources = [source_abs]

    return _inspect_site_bridge_sources(sources)


def inspect_prepared_site_bridge(prepared: PreparedPublication) -> SiteBridgeFeatures:
    sources = [
        os.path.join(prepared.stage_dir, item.rel)
        for item in prepared.snapshot.included
        if item.rel.lower().endswith((".html", ".htm"))
    ]
    return _inspect_site_bridge_sources(sources)


def _inspect_site_bridge_sources(sources: Iterable[str]) -> SiteBridgeFeatures:
    features = SiteBridgeFeatures()
    for source in sources:
        with open(source, encoding="utf-8", errors="replace") as html_file:
            parser = _SiteHTMLParser()
            parser.feed(html_file.read())
        for form in parser.forms:
            action = form.attrs.get("data-manor-action", "").strip().lower()
            if action == "lead":
                features.lead_forms += 1
            elif action == "subscription":
                features.subscription_forms += 1
        features.tracked_interactions += parser.tracked_interactions
    return features


def _css_refs(value: str) -> Iterable[str]:
    sanitized = _CSS_QUOTED_DATA_URL_RE.sub("", value)
    for match in _CSS_REF_RE.finditer(sanitized):
        ref = (match.group(1) or match.group(2) or "").strip()
        if ref:
            yield ref


def _script_refs(value: str) -> Iterable[str]:
    for pattern in (_JS_CALL_REF_RE, _JS_IMPORT_REF_RE):
        for match in pattern.finditer(value):
            yield match.group(1).strip()


def _control_has_script_hook(control: _HtmlControl, script_source: str) -> bool:
    attrs = control.attrs
    if attrs.get("data-manor-event"):
        return True
    if any(attrs.get(name) for name in ("onclick", "onchange", "oninput", "onpointerdown")):
        return True
    if attrs.get("popovertarget") or attrs.get("commandfor"):
        return True
    control_id = attrs.get("id", "")
    if control_id and (
        f"#{control_id}" in script_source
        or re.search(rf"getElementById\(\s*['\"]{re.escape(control_id)}['\"]", script_source)
        or f"'{control_id}'" in script_source
        or f'"{control_id}"' in script_source
    ):
        return True
    for class_name in attrs.get("class", "").split():
        if f".{class_name}" in script_source:
            return True
    for name, value in attrs.items():
        if not name.startswith("data-"):
            continue
        dataset_name = re.sub(r"-([a-z])", lambda m: m.group(1).upper(), name[5:])
        if f"[{name}" in script_source or f"dataset.{dataset_name}" in script_source:
            return True
        if value and (f"'{value}'" in script_source or f'"{value}"' in script_source):
            return True
    return False


def site_path_candidates(resolved: str) -> tuple[str, ...]:
    """Files a site-relative path can serve, in the order the site host tries them.

    ``/`` and ``dir/`` serve ``index.html``; a clean URL ``/about`` serves
    ``about.html`` when there is no ``about`` file or folder.
    """
    path = os.path.normpath(resolved or ".").replace(os.sep, "/")
    if path == ".":
        return ("index.html",)
    return (path, f"{path}/index.html", f"{path}.html")


def _add_reference_error(
    *,
    source_rel: str,
    ref: str,
    line: int | None,
    included: set[str],
    excluded: set[str],
    errors: list[str],
) -> None:
    value = ref.strip()
    location = f"{source_rel}:{line}" if line else source_rel
    lower = value.lower()
    if not value or lower.startswith(_EXTERNAL_PREFIXES):
        return
    if lower.startswith("javascript:"):
        errors.append(f"{location}: uses JavaScript URL {value!r}; use a real link or button handler")
        return
    if value.startswith("#"):
        return
    if lower.startswith("/api/"):
        errors.append(
            f"{location}: references platform-internal path {value!r}; use a bundled relative path instead"
        )
        return
    path_only = value.split("#", 1)[0].split("?", 1)[0]
    if not path_only:
        return
    base = "" if path_only.startswith("/") else os.path.dirname(source_rel)
    resolved = os.path.normpath(os.path.join(base, path_only.lstrip("/")))
    if resolved.startswith(".."):
        errors.append(f"{location}: reference escapes site root: {value!r}")
        return
    candidates = site_path_candidates(resolved)
    if any(candidate in included for candidate in candidates):
        return
    if any(candidate in excluded for candidate in candidates):
        errors.append(
            f"{location}: references {value!r} which is excluded from publishing "
            f"(not a browser-ready static asset)"
        )
    else:
        errors.append(f"{location}: broken internal reference {value!r} (file not found)")


def check_links(
    root_abs: str,
    snap: Snapshot,
    *,
    source_overrides: dict[str, str] | None = None,
) -> list[str]:
    """Validate static references, fragment links, forms, and detectable controls."""
    included = {f.rel for f in snap.included}
    excluded = {f.rel for f in snap.excluded}
    errors: list[str] = []
    inspections: dict[str, _SiteHTMLParser] = {}
    script_chunks: list[str] = []
    source_overrides = source_overrides or {}

    for f in snap.included:
        source_path = source_overrides.get(f.rel, os.path.join(root_abs, f.rel))
        suffix = os.path.splitext(f.rel)[1].lower()
        if suffix not in {".html", ".htm", ".css", ".js", ".mjs"}:
            continue
        with open(source_path, encoding="utf-8", errors="replace") as fh:
            content = fh.read()
        if suffix in {".js", ".mjs"}:
            script_chunks.append(content)
            for ref in _script_refs(content):
                _add_reference_error(
                    source_rel=f.rel, ref=ref, line=None, included=included,
                    excluded=excluded, errors=errors,
                )
        elif suffix == ".css":
            for ref in _css_refs(content):
                _add_reference_error(
                    source_rel=f.rel, ref=ref, line=None, included=included,
                    excluded=excluded, errors=errors,
                )
        else:
            parser = _SiteHTMLParser()
            parser.feed(content)
            inspections[f.rel] = parser
            script_chunks.extend(parser.inline_scripts)
            for attr, ref, line in parser.refs:
                _add_reference_error(
                    source_rel=f.rel, ref=ref, line=line, included=included,
                    excluded=excluded, errors=errors,
                )
            for style in parser.inline_styles:
                for ref in _css_refs(style):
                    _add_reference_error(
                        source_rel=f.rel, ref=ref, line=None, included=included,
                        excluded=excluded, errors=errors,
                    )

    script_source = "\n".join(script_chunks)
    for source_rel, parser in inspections.items():
        for anchor in parser.anchors:
            href = anchor.attrs.get("href")
            normalized = (href or "").strip().lower()
            if href is None or normalized in _PLACEHOLDER_HREFS:
                errors.append(
                    f"{source_rel}:{anchor.line}: anchor has no real destination; "
                    f"use a valid href or a button with a handler"
                )
                continue
            if href.startswith("#") and href[1:] not in parser.targets:
                errors.append(
                    f"{source_rel}:{anchor.line}: fragment target {href!r} does not exist"
                )

        form_valid: dict[int, bool] = {}
        for index, form in enumerate(parser.forms):
            action = form.attrs.get("action", "").strip()
            manor_action = form.attrs.get("data-manor-action", "").strip().lower()
            valid = (
                bool(action and action != "#")
                or manor_action in _MANOR_FORM_ACTIONS
                or _control_has_script_hook(form, script_source)
            )
            form_valid[index] = valid
            if not valid:
                errors.append(
                    f"{source_rel}:{form.line}: form has no action or detectable submit handler"
                )

        for button in parser.buttons:
            if "disabled" in button.attrs:
                continue
            button_type = button.attrs.get("type", "submit" if button.form_index is not None else "button")
            native_form_control = button.form_index is not None and button_type in {"submit", "reset"}
            if native_form_control and form_valid.get(button.form_index, False):
                continue
            if _control_has_script_hook(button, script_source):
                continue
            errors.append(
                f"{source_rel}:{button.line}: button has no detectable behavior or event hook"
            )
    return errors


KEEP_REVISIONS = 3


@dataclass
class PublishResult:
    site: "Site"
    included: list[SnapshotFile]
    excluded: list[SnapshotFile]


async def _unique_slug(session, base: str) -> str:
    from sqlalchemy import select

    from packages.core.models import Site

    slug = base
    n = 2
    while True:
        existing = await session.scalar(select(Site.id).where(Site.slug == slug))
        if existing is None:
            return slug
        slug = f"{base[:60]}-{n}"
        n += 1


async def publish(
    session,
    *,
    entity_id: str,
    rel_path: str,
    name: str,
    created_by_user_id: str | None = None,
    manage_as_user=None,
    workspace_id: str | None = None,
    connections: dict | None = None,
    prepared: PreparedPublication | None = None,
    project_id: str | None = None,
) -> PublishResult:
    """Snapshot-publish a folder or single HTML file. Creates or updates the
    Site row for (entity_id, source_path); each publish bumps the revision and
    prunes snapshots older than the last KEEP_REVISIONS. The subdomain slug is
    system-generated (entity id + random) and never user-chosen."""
    from datetime import datetime, timezone

    from sqlalchemy import select, text

    from packages.core.models import Site

    if prepared is None:
        target = resolve_publish_target(entity_id, rel_path)
        if target is None:
            raise SitePublishError(
                f"{rel_path!r} is not publishable: publish a folder whose root contains "
                f"index.html, or a single .html file"
            )
        prepared = prepare_publication(entity_id, target)
    else:
        target = prepared.target
        requested_path = (rel_path or "").strip().strip("/")
        if prepared.entity_id != entity_id or requested_path != target.root_rel:
            raise SitePublishError("prepared site snapshot does not match the publish target")

    entity_root = get_entity_root(entity_id)
    snap = prepared.snapshot
    rev_dir = ""
    try:
        # Serialize revision allocation across API workers/pods for one source
        # path. The lock is transaction-scoped and is released by commit or
        # rollback, so a confirmed prepared snapshot can never be promoted to
        # a revision another publisher is concurrently replacing.
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:publish_key, 0))"),
            {"publish_key": f"site-publish:{entity_id}:{target.root_rel}"},
        )
        site = await session.scalar(
            select(Site)
            .where(Site.entity_id == entity_id, Site.source_path == target.root_rel)
            .execution_options(populate_existing=True)
        )
        if site is not None and manage_as_user is not None:
            # Re-check after the per-source advisory lock. Two first-publish
            # requests can both observe no row before the lock; only the winner
            # may create it, and the loser must not overwrite the winner's site.
            from packages.core.services.site_access import (
                SitePublishAccessDenied,
                user_can_manage_site,
            )

            if not await user_can_manage_site(
                session,
                user=manage_as_user,
                site=site,
            ):
                raise SitePublishAccessDenied(
                    "Site management access is required to republish this site"
                )
        if site is None:
            chosen = await _unique_slug(session, generate_site_slug(entity_id))
            site = Site(
                entity_id=entity_id, name=name, slug=chosen,
                source_path=target.root_rel, entry=target.entry,
                created_by_user_id=created_by_user_id,
            )
            session.add(site)
            await session.flush()
        elif site.created_by_user_id is None and created_by_user_id:
            # Claim only a legacy unowned row after the caller has authorized
            # management of that existing site.
            site.created_by_user_id = created_by_user_id

        next_rev = site.revision + 1
        site_dir = os.path.join(entity_root, ".sites", site.id)
        rev_dir = os.path.join(site_dir, f"rev{next_rev}")
        prepared.promote_to(rev_dir)

        site.revision = next_rev
        site.status = "active"
        site.published_at = datetime.now(timezone.utc)
        workspace_changed = workspace_id is not None and workspace_id != site.workspace_id
        if workspace_id is not None:
            site.workspace_id = workspace_id
        if connections is not None:
            site.connections = dict(connections)
        elif workspace_changed:
            site.connections = {}
        if project_id is not None:
            site.project_id = project_id
        try:
            await session.commit()
        except Exception:
            shutil.rmtree(rev_dir, ignore_errors=True)
            raise
    finally:
        prepared.cleanup()

    for old in os.listdir(site_dir):
        if not old.startswith("rev") or old == f"rev{next_rev}":
            continue
        try:
            old_n = int(old[3:])
        except ValueError:
            continue
        if old_n <= next_rev - KEEP_REVISIONS:
            shutil.rmtree(os.path.join(site_dir, old), ignore_errors=True)

    return PublishResult(site=site, included=snap.included, excluded=snap.excluded)


def site_serving_root(entity_id: str, site) -> str:
    """Absolute path of the currently-live snapshot for a site."""
    return os.path.join(get_entity_root(entity_id), ".sites", site.id, f"rev{site.revision}")


# ── public addresses ───────────────────────────────────────────────────────
# The single builder of a site's address. Host routing (``{slug}.{domain}`` or
# the custom domain, port ignored) lives in the sites router.

def sites_domain() -> str:
    from packages.core.config import get_settings

    return (get_settings().MANOR_SITES_DOMAIN or "").strip().lower().rstrip(".")


def site_platform_url(site) -> str:
    """``{scheme}://{slug}.{MANOR_SITES_DOMAIN}[:port]``; empty when hosting is off."""
    from packages.core.config import get_settings

    domain = sites_domain()
    slug = str(getattr(site, "slug", "") or "").strip().lower()
    if not domain or not slug:
        return ""
    settings = get_settings()
    scheme = (settings.MANOR_SITES_PUBLIC_SCHEME or "").strip().lower()
    if scheme not in {"http", "https"}:
        scheme = "https"
    port = str(settings.MANOR_SITES_PUBLIC_PORT or "").strip()
    default_port = "443" if scheme == "https" else "80"
    suffix = f":{port}" if port.isdigit() and port != default_port else ""
    return f"{scheme}://{slug}.{domain}{suffix}"


def site_public_url(site) -> str:
    """The address visitors use: an active custom domain, else the platform address."""
    custom = str(getattr(site, "custom_domain", "") or "").strip().lower()
    if custom and getattr(site, "domain_status", None) == "active":
        return f"https://{custom}"
    return site_platform_url(site)


async def _resolve_ips(host: str) -> set[str]:
    import asyncio
    import socket

    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
        return {info[4][0] for info in infos}
    except socket.gaierror:
        return set()


async def dns_points_at_us(domain: str, expected_target: str) -> bool:
    """True if `domain` resolves to the same IPs as the sites domain, or is
    Cloudflare-proxied (orange cloud + SSL Full also reaches our origin)."""
    import asyncio

    if not domain or not expected_target:
        return False
    ours, theirs = await asyncio.gather(
        _resolve_ips(expected_target), _resolve_ips(domain)
    )
    if theirs and ours & theirs:
        return True
    if theirs:
        from packages.core.services.cloudflare_ips import is_cloudflare_ip

        return all(is_cloudflare_ip(ip) for ip in theirs)
    return False
