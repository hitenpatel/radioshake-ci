#!/usr/bin/env python3
"""App Store listing client for the asc-listing workflow (iOS early App Review).

The repository is public, so its Actions logs are public. This script never
prints listing text, review notes, the review phone, credentials or tokens. It
prints field names, unchanged/updated/created/deleted, lengths and short
SHA-256 prefixes only; error bodies are scrubbed and truncated first.

Modes (--src is a checkout of the private source repository)
  plan       Read-only. Compare the repo's listing with App Store Connect and print
             what `apply` would change, plus the attribute names App Store
             Connect returned (names only).
  preflight  Read-only. Exit 0 only when the submission is ready; otherwise print
             the failure reasons. Lists the owner checks it cannot read.
  apply      Writes the listing (text, What's New when whats_new_<version>.txt exists, review
             detail, build, screenshots, attachments) and prints only
             unchanged/updated/created/deleted per field. Idempotent. Refuses any version that
             is not in an editable state. When only the version on sale and older ones exist and
             the repo's version is newer, it opens that new version first; the version on sale is
             never written. Uploads go to Apple's reservation hosts only, with
             no credentials.
  iap-screenshots
             Creates or replaces each in-app purchase's App Review screenshot from the
             `iapReviewScreenshots` mapping in appstore.json (productId -> repo path).
             Idempotent: an identical file (same MD5) is left alone.
  submit     Needs --confirm SUBMIT. Checks the version is editable with the build and the
             review attachment in place, opens (or reuses) the app's review submission, adds
             the App Store version and every in-app purchase that is not yet approved, then
             submits it. Prints each step and the final state.

Never written by any mode: content rights, age rating, App Privacy, privacy
policy URL, price, availability, phased release, review phone. Only `submit` submits.

Environment: ASC_KEY_ID, ASC_ISSUER_ID, ASC_KEY_PATH (see asc_testflight.py),
ASC_BUNDLE_ID (default com.radioshake).
"""
from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import pathlib
import re
import sys
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from asc_testflight import (  # noqa: E402
    BUILD_RE, Asc, AscError, RequestsHttp, make_token_factory, scrub,
)

EDITABLE_STATES = frozenset({"PREPARE_FOR_SUBMISSION", "DEVELOPER_REJECTED", "REJECTED", "METADATA_REJECTED"})
# The version on sale, and the versions it replaced. A new version may be opened only beside these.
# App Store Connect keeps READY_FOR_SALE on released versions that a newer one followed (seen 2027-01-01:
# 1.1.0 and 1.0.0 both READY_FOR_SALE), so the live version is the on-sale one with the highest number.
ON_SALE_STATES = frozenset({"READY_FOR_SALE", "READY_FOR_DISTRIBUTION"})
REPLACED_STATES = frozenset({"REPLACED_WITH_NEW_VERSION"})
PAGE_HOSTS = frozenset({"radioshake.media"})
PRIVACY_URL = "https://radioshake.media/privacy"
TAKEDOWN_URL = "https://radioshake.media/stations-and-rights-holders/"
SCREENSHOTS_MIN = 6
SCREENSHOTS_MAX = 8
PAGE_TIMEOUT_SECONDS = 10
PAGE_MAX_REDIRECTS = 3
PAGE_MAX_CHARS = 2_000_000
CONTENT_RIGHTS_OK = "USES_THIRD_PARTY_CONTENT"
# Age-rating attributes that are legitimately null for this app (kids band, regional overrides and
# the free-text info URL are not questions the owner answers).
AGE_RATING_OPTIONAL = frozenset({"kidsAgeBand", "ageRatingOverride", "ageRatingOverrideV2",
                                 "koreaAgeRatingOverride", "developerAgeRatingInfoUrl",
                                 "gracRatingClassificationNumber"})
OWNER_CHECKS = (
    "App Privacy answers are not readable through the API: confirm them in the portal (re-confirm after 4b).",
    "EU DSA trader status (Business) is not readable through the API: confirm it in the portal.",
    "Review phone value is the owner's; only its presence is checked here.",
)
WHATS_NEW_MAX = 4000
PRODUCT_RE = re.compile(r"[A-Za-z0-9._-]{1,155}")
SUBMIT_CONFIRM = "SUBMIT"
# A submitted review submission reads one of these; READY_FOR_REVIEW is still the draft.
SUBMISSION_CONFIRMED = frozenset({"WAITING_FOR_REVIEW", "IN_REVIEW", "COMPLETING", "COMPLETE"})
SUBMIT_POLLS = 6
SUBMIT_POLL_SECONDS = 10
ERROR_LIMIT = 400
# Review submissions that still block a new one (READY_FOR_REVIEW is the open, unsubmitted draft).
SUBMISSION_OPEN = "READY_FOR_REVIEW"
SUBMISSION_IN_FLIGHT = ("WAITING_FOR_REVIEW", "IN_REVIEW", "UNRESOLVED_ISSUES", "CANCELING", "COMPLETING")
# In-app purchase states that go into the submission, that block it, and that are left alone.
IAP_SUBMIT_STATES = frozenset({"READY_TO_SUBMIT", "DEVELOPER_ACTION_NEEDED", "REJECTED"})
IAP_BLOCKING_STATES = frozenset({"MISSING_METADATA"})
IAP_VERSION_EDITABLE = frozenset({"PREPARE_FOR_SUBMISSION", "READY_FOR_REVIEW", "REJECTED", "DEVELOPER_REJECTED"})
LISTING_FIELDS = ("name", "subtitle", "keywords", "promotional_text", "description", "support_url")
SHOT_NAME_RE = re.compile(r"[0-9]{2}-[A-Za-z0-9._-]+\.jpe?g")
BUNDLE_RE = re.compile(r"[A-Za-z0-9.-]{1,155}")
MARKETING_VERSION_RE = re.compile(r'^[ \t]+MARKETING_VERSION:[ \t]*"([0-9]+\.[0-9]+(\.[0-9]+)?)"[ \t]*$', re.M)
SETTLE_POLLS = 60
SETTLE_SECONDS = 5
UPLOAD_HOST_SUFFIX = ".apple.com"
UPLOAD_OK_STATUSES = (200, 201, 204)
_ID = r"[A-Za-z0-9._-]+"
# The only writes `apply` may ever send: (method, path). Anything else is refused before it leaves.
_WRITE_RULES = tuple((method, re.compile(pattern)) for method, pattern in (
    ("POST", r"/v1/appStoreVersions"),
    ("PATCH", rf"/v1/appStoreVersions/{_ID}"),
    ("PATCH", rf"/v1/appStoreVersions/{_ID}/relationships/build"),
    ("POST", r"/v1/appStoreVersionLocalizations"),
    ("PATCH", rf"/v1/appStoreVersionLocalizations/{_ID}"),
    ("POST", r"/v1/appInfoLocalizations"),
    ("PATCH", rf"/v1/appInfoLocalizations/{_ID}"),
    ("PATCH", rf"/v1/appInfos/{_ID}"),
    ("POST", r"/v1/appStoreReviewDetails"),
    ("PATCH", rf"/v1/appStoreReviewDetails/{_ID}"),
    ("POST", r"/v1/appStoreReviewAttachments"),
    ("PATCH", rf"/v1/appStoreReviewAttachments/{_ID}"),
    ("DELETE", rf"/v1/appStoreReviewAttachments/{_ID}"),
    ("POST", r"/v1/appScreenshotSets"),
    ("PATCH", rf"/v1/appScreenshotSets/{_ID}/relationships/appScreenshots"),
    ("POST", r"/v1/appScreenshots"),
    ("PATCH", rf"/v1/appScreenshots/{_ID}"),
    ("DELETE", rf"/v1/appScreenshots/{_ID}"),
))
# `iap-screenshots` and `submit` each get their own allow-list; `apply` can never reach these paths.
_IAP_RULES = tuple((method, re.compile(pattern)) for method, pattern in (
    ("POST", r"/v1/inAppPurchaseAppStoreReviewScreenshots"),
    ("PATCH", rf"/v1/inAppPurchaseAppStoreReviewScreenshots/{_ID}"),
    ("DELETE", rf"/v1/inAppPurchaseAppStoreReviewScreenshots/{_ID}"),
))
_SUBMIT_RULES = tuple((method, re.compile(pattern)) for method, pattern in (
    ("POST", r"/v1/reviewSubmissions"),
    ("PATCH", rf"/v1/reviewSubmissions/{_ID}"),
    ("POST", r"/v1/reviewSubmissionItems"),
))
_RULES = {"listing": _WRITE_RULES, "iap": _IAP_RULES, "submit": _SUBMIT_RULES}
# JSON:API type -> (attributes, relationships) a write body may carry. Content rights, age rating,
# privacy URLs, the review phone, price, availability and phased release are deliberately absent.
_WRITE_TYPES = {
    "appStoreVersions": ({"platform", "versionString", "releaseType", "copyright"}, {"app"}),
    "appStoreVersionLocalizations": ({"locale", "description", "keywords", "promotionalText", "supportUrl",
                                      "whatsNew"}, {"appStoreVersion"}),
    "appInfoLocalizations": ({"locale", "name", "subtitle"}, {"appInfo"}),
    "appInfos": (set(), {"primaryCategory"}),
    "appStoreReviewDetails": ({"contactFirstName", "contactLastName", "contactEmail", "demoAccountRequired",
                               "notes"}, {"appStoreVersion"}),
    "appStoreReviewAttachments": ({"fileName", "fileSize", "uploaded", "sourceFileChecksum"},
                                  {"appStoreReviewDetail"}),
    "appScreenshotSets": ({"screenshotDisplayType"}, {"appStoreVersionLocalization"}),
    "appScreenshots": ({"fileName", "fileSize", "uploaded", "sourceFileChecksum"}, {"appScreenshotSet"}),
    "inAppPurchaseAppStoreReviewScreenshots": ({"fileName", "fileSize", "uploaded", "sourceFileChecksum"},
                                               {"inAppPurchaseV2"}),
    "reviewSubmissions": ({"platform", "submitted"}, {"app"}),
    "reviewSubmissionItems": (set(), {"reviewSubmission", "appStoreVersion", "inAppPurchaseVersion"}),
}
_HTTP_HEAD_RE = re.compile(r"^[A-Z]+ /[^ ]* -> HTTP [0-9]{3}")
_ERROR_CODE_RE = re.compile(r"[A-Z][A-Z0-9_]*(?:\.[A-Za-z0-9_]+)*")
LOCALIZATION_FIELDS = (("description", "description"), ("keywords", "keywords"),
                       ("promotionalText", "promotional_text"), ("supportUrl", "support_url"))


def loc_wanted(m: "Manifest") -> List[Tuple[str, str]]:
    """Version-localization attributes the repo owns; What's New only when this version has a file."""
    out = [(api, m.fields[key]) for api, key in LOCALIZATION_FIELDS]
    if m.whats_new is not None:
        out.append(("whatsNew", m.whats_new))
    return out


class PageError(Exception):
    """A public page could not be read safely. The message is log-safe (no URL, no body)."""


@dataclasses.dataclass(frozen=True)
class Manifest:
    version: str
    locale: str
    primary_category: str
    copyright: str
    release_type: str
    review_first_name: str
    review_last_name: str
    review_email: str
    notes: str
    attachments: Tuple[pathlib.Path, ...]
    display_type: str
    screenshots: Tuple[pathlib.Path, ...]
    fields: Dict[str, str]
    # The submitted source has song recognition (Phase 4b, `ios/App/SongId/`), so the privacy policy must name ShazamKit.
    recognition: bool = False
    # whats_new_<version>.txt next to the listing files; None for a first version (no file).
    whats_new: Optional[str] = None
    # (productId, screenshot path) from appstore.json `iapReviewScreenshots`, in file order.
    iap_screenshots: Tuple[Tuple[str, pathlib.Path], ...] = ()


@dataclasses.dataclass(frozen=True)
class Change:
    resource: str
    field: str
    action: str  # "unchanged" | "updated" | "created" | "deleted"


def marketing_version(project_yml: str) -> str:
    found = MARKETING_VERSION_RE.findall(project_yml)
    if len(found) != 1:
        raise ValueError(f"expected exactly one quoted MARKETING_VERSION in project.yml, found {len(found)}")
    return found[0][0]


def _file(root: pathlib.Path, rel: str, what: str) -> pathlib.Path:
    path = (root / rel).resolve()
    if root.resolve() not in path.parents:
        raise ValueError(f"{what} path leaves the source tree")
    return path


def _text(path: pathlib.Path, what: str) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        raise ValueError(f"cannot read {what}") from None


def _need(data: Any, *keys: str) -> Any:
    cur = data
    for key in keys:
        if not isinstance(cur, dict) or key not in cur or cur[key] in (None, ""):
            raise ValueError(f"appstore.json is missing {'.'.join(keys)}")
        cur = cur[key]
    return cur


def load_manifest(src_root: pathlib.Path) -> Manifest:
    root = pathlib.Path(src_root)
    try:
        version = marketing_version((root / "ios" / "project.yml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        raise ValueError("cannot read ios/project.yml") from None
    try:
        data = json.loads(_text(root / "ios" / "appstore" / "appstore.json", "ios/appstore/appstore.json"))
    except json.JSONDecodeError:
        raise ValueError("appstore.json is not valid JSON") from None
    listing_dir = _file(root, _need(data, "listingDir"), "listingDir")
    fields = {name: _text(listing_dir / f"{name}.txt", f"listing file {name}") for name in LISTING_FIELDS}
    attachments = _need(data, "review", "attachmentPaths")
    if not isinstance(attachments, list) or not attachments:
        raise ValueError("appstore.json review.attachmentPaths must be a non-empty list")
    attachment_paths = []
    for rel in attachments:
        path = _file(root, rel, "attachment")
        if not path.is_file():
            raise ValueError("a review attachment file is missing")
        attachment_paths.append(path)
    whats_new: Optional[str] = None
    whats_new_path = listing_dir / f"whats_new_{version}.txt"
    if whats_new_path.is_file():
        whats_new = _text(whats_new_path, "what's new text")
        if not whats_new:
            raise ValueError("the what's new text is empty")
        if len(whats_new) > WHATS_NEW_MAX:
            raise ValueError(f"the what's new text is {len(whats_new)} characters (limit {WHATS_NEW_MAX})")
    iap_raw = data.get("iapReviewScreenshots")
    iap_shots: List[Tuple[str, pathlib.Path]] = []
    if iap_raw is not None:
        if not isinstance(iap_raw, dict) or not iap_raw:
            raise ValueError("appstore.json iapReviewScreenshots must be a non-empty object")
        for product, rel in iap_raw.items():
            if not PRODUCT_RE.fullmatch(str(product)) or not isinstance(rel, str) or not rel:
                raise ValueError("appstore.json iapReviewScreenshots has a malformed entry")
            iap_shots.append((product, _file(root, rel, "iapReviewScreenshots")))
    shot_dir = _file(root, _need(data, "screenshots", "dir"), "screenshots.dir")
    shots = tuple(sorted(p for p in shot_dir.iterdir() if p.is_file() and SHOT_NAME_RE.fullmatch(p.name))) \
        if shot_dir.is_dir() else ()
    return Manifest(
        version=version, locale=_need(data, "locale"), primary_category=_need(data, "primaryCategory"),
        copyright=_need(data, "copyright"), release_type=_need(data, "releaseType"),
        review_first_name=_need(data, "review", "firstName"), review_last_name=_need(data, "review", "lastName"),
        review_email=_need(data, "review", "email"),
        notes=_text(_file(root, _need(data, "review", "notesPath"), "notesPath"), "review notes"),
        attachments=tuple(attachment_paths), display_type=_need(data, "screenshots", "displayType"),
        screenshots=shots, fields=fields, recognition=(root / "ios" / "App" / "SongId").is_dir(),
        whats_new=whats_new, iap_screenshots=tuple(iap_shots))


def md5_hex(path: pathlib.Path) -> str:
    return hashlib.md5(path.read_bytes()).hexdigest()


def _norm(text: Any) -> str:
    return str(text or "").replace("\r\n", "\n").strip()


def fetch_page(url: str, http: Any) -> str:
    """GET a public page: https only, host in PAGE_HOSTS, 10 s, redirects only to the same rules."""
    current = url
    for _ in range(PAGE_MAX_REDIRECTS + 1):
        parts = urlsplit(current)
        if parts.scheme != "https" or parts.hostname not in PAGE_HOSTS or parts.username or parts.password \
                or parts.port not in (None, 443):
            raise PageError("page URL is not an allowed https address")
        resp = http.get(current, timeout=PAGE_TIMEOUT_SECONDS, allow_redirects=False)
        status = resp.status_code
        if status in (301, 302, 303, 307, 308):
            location = (resp.headers or {}).get("Location")
            if not location:
                raise PageError("redirect without a location")
            current = urljoin(current, location)
            continue
        if status != 200:
            raise PageError(f"page returned HTTP {status}")
        return (resp.text or "")[:PAGE_MAX_CHARS]
    raise PageError("too many redirects")


_CFEMAIL_RE = re.compile(r"""data-cfemail\s*=\s*["']([0-9a-fA-F]*)["']""")


def _cf_emails(html: str) -> str:
    """Addresses hidden by Cloudflare Email Address Obfuscation: hex, first byte is the XOR key."""
    found: List[str] = []
    for token in _CFEMAIL_RE.findall(html):
        if len(token) < 4 or len(token) % 2:
            continue
        raw = bytes.fromhex(token)
        found.append(bytes(b ^ raw[0] for b in raw[1:]).decode("utf-8", "replace"))
    return "\n".join(found)


class RequestsPlainHttp:
    """Plain requests transport for public pages (and, later, Apple's upload hosts): no credentials."""

    def __init__(self) -> None:
        import requests

        self._session = requests.Session()

    def get(self, url: str, timeout: int = 10, allow_redirects: bool = False):
        return self._session.get(url, timeout=timeout, allow_redirects=allow_redirects)

    def put(self, url: str, headers: Dict[str, str], data: bytes, timeout: int = 120):
        # Never follow a redirect: the operation headers must only ever reach the vetted Apple host.
        return self._session.put(url, headers=headers, data=data, timeout=timeout, allow_redirects=False)


def _attrs(resource: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    return ((resource or {}).get("attributes")) or {}


def _prepare_upload(op: Any, size: int) -> Tuple[str, Dict[str, str], int, int]:
    """Validate one of Apple's upload operations; the messages never repeat the (signed) URL."""
    if not isinstance(op, dict) or op.get("method") != "PUT":
        raise AscError("refusing an upload operation that is not a PUT")
    url = op.get("url")
    if not isinstance(url, str):
        raise AscError("refusing an upload operation without a URL")
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme != "https" or not host.endswith(UPLOAD_HOST_SUFFIX) or parts.username or parts.password \
            or parts.port not in (None, 443):
        raise AscError("refusing an upload operation that is not https on an apple.com host")
    offset, length = op.get("offset"), op.get("length")
    if not all(isinstance(x, int) and not isinstance(x, bool) for x in (offset, length)) \
            or offset < 0 or length <= 0 or offset + length > size:
        raise AscError("refusing an upload operation with an invalid byte range")
    listed = op.get("requestHeaders")
    if not isinstance(listed, list):
        raise AscError("refusing an upload operation without a header list")
    headers: Dict[str, str] = {}
    for item in listed:
        name = item.get("name") if isinstance(item, dict) else None
        value = item.get("value") if isinstance(item, dict) else None
        if not isinstance(name, str) or not isinstance(value, str):
            raise AscError("refusing an upload operation with a malformed header")
        if name.lower() in ("authorization", "proxy-authorization"):
            raise AscError("refusing an upload operation that asks for credentials")
        headers[name] = value
    return url, headers, offset, offset + length


def upload_operations(ops: List[Dict[str, Any]], data: bytes, http: Any) -> None:
    """PUT each part of `data` as Apple's reservation says: https on *.apple.com only, the operation's
    own headers only, no Authorization. Every operation is validated before the first byte is sent."""
    if not isinstance(ops, list) or not ops:
        raise AscError("the reservation has no upload operations")
    prepared = [_prepare_upload(op, len(data)) for op in ops]
    for url, headers, start, end in prepared:
        try:
            resp = http.put(url, headers=headers, data=data[start:end], timeout=120)
        except Exception as exc:  # class name only: the message can carry the signed URL
            raise AscError(f"upload part failed ({type(exc).__name__})") from None
        if resp.status_code not in UPLOAD_OK_STATUSES:
            raise AscError(f"upload part failed (HTTP {resp.status_code})")


def _delivery(resource: Dict[str, Any]) -> str:
    state = _attrs(resource).get("assetDeliveryState") or {}
    return str(state.get("state") or "UNKNOWN")


class Snapshot:
    """Everything read from App Store Connect for one app (GET only)."""

    app: Dict[str, Any]
    versions: List[Dict[str, Any]]
    version: Optional[Dict[str, Any]] = None
    phased: Optional[Dict[str, Any]] = None
    loc: Optional[Dict[str, Any]] = None
    info: Optional[Dict[str, Any]] = None
    info_loc: Optional[Dict[str, Any]] = None
    category: Optional[Dict[str, Any]] = None
    age: Optional[Dict[str, Any]] = None
    detail: Optional[Dict[str, Any]] = None
    attachments: List[Dict[str, Any]]
    shot_set: Optional[Dict[str, Any]] = None
    set_types: List[str]
    shots: List[Dict[str, Any]]
    build: Optional[Dict[str, Any]] = None
    build_marketing: Optional[str] = None
    price: Optional[Dict[str, Any]] = None
    territories: Optional[List[Dict[str, Any]]] = None

    def __init__(self) -> None:
        self.versions, self.attachments, self.shots, self.set_types = [], [], [], []


def _state(resource: Optional[Dict[str, Any]]) -> str:
    a = _attrs(resource)
    return str(a.get("appStoreState") or a.get("appVersionState") or a.get("state") or "UNKNOWN")


def _version_key(text: Any) -> Optional[Tuple[int, ...]]:
    """1.10 as (1, 10, 0), so versions compare by number; None when it is not one to three numbers."""
    parts = str(text or "").split(".")
    if len(parts) > 3 or not all(re.fullmatch(r"[0-9]{1,9}", part) for part in parts):
        return None
    return tuple([int(part) for part in parts] + [0] * (3 - len(parts)))


def opens_next_version(versions: List[Dict[str, Any]], wanted: str) -> bool:
    """True when the store holds a version on sale, nothing else but released or replaced versions, and
    `wanted` is newer than all of them. Any version in review, pending or open makes this False."""
    states = [_state(v) for v in versions]
    if not any(state in ON_SALE_STATES for state in states):
        return False
    if any(state not in ON_SALE_STATES | REPLACED_STATES for state in states):
        return False
    key = _version_key(wanted)
    known = [_version_key(_attrs(v).get("versionString")) for v in versions]
    return key is not None and None not in known and all(key > other for other in known if other)


_ID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def _generic(exc: AscError) -> AscError:
    """Same error with resource ids blanked so scrub() keeps the request path readable in the log."""
    return AscError(_ID_RE.sub("{id}", str(exc)))


def _clear(exc: AscError) -> AscError:
    """A write failure with Apple's error code, title and detail (scrubbed and cut), for `submit`."""
    return AscError(scrub(str(exc), ERROR_LIMIT))


def _withheld(exc: AscError) -> AscError:
    """A write failure for the public log: method, path, status and Apple's error codes only.

    Apple's error detail can echo the rejected value (listing text, notes), so it is never printed."""
    text = _ID_RE.sub("{id}", str(exc))
    head = _HTTP_HEAD_RE.match(text)
    if not head:
        return AscError(scrub(text, 160))
    codes = []
    for part in text[head.end():].lstrip(": ").split("; "):
        token = part.split(" ", 1)[0]
        if len(token) <= 80 and _ERROR_CODE_RE.fullmatch(token):
            codes.append(token)
    return AscError(head.group(0) + (f" ({', '.join(codes[:3])}; details withheld)" if codes
                                     else " (details withheld)"))


class Listing:
    def __init__(self, asc: Asc, upload_http: Any, page_http: Any, bundle_id: str) -> None:
        self.asc = asc
        self.upload_http = upload_http
        self.page_http = page_http
        self.bundle_id = bundle_id

    # -- reads -----------------------------------------------------------
    def _one(self, path: str, params: Optional[Dict[str, str]] = None) -> Optional[Dict[str, Any]]:
        """GET a to-one relationship; absent (404 or null data) is None."""
        try:
            page = self.asc.request("GET", path, params=params) or {}
        except AscError as exc:
            if "HTTP 404" in str(exc):
                return None
            raise _generic(exc) from None
        return page.get("data") or None

    def _all(self, path: str, params: Optional[Dict[str, str]] = None) -> List[Dict[str, Any]]:
        """GET a list under a parent id that was just read: a 404 means a wrong path, so it raises."""
        out: List[Dict[str, Any]] = []
        try:
            for page in self.asc.paginate(path, {"limit": "200", **(params or {})}):
                out.extend(page.get("data") or [])
        except AscError as exc:
            raise _generic(exc) from None
        return out

    def _app(self) -> Dict[str, Any]:
        apps = [x for page in self.asc.paginate("/v1/apps", {"filter[bundleId]": self.bundle_id, "limit": "200"})
                for x in page.get("data", []) if _attrs(x).get("bundleId") == self.bundle_id]
        if len(apps) != 1:
            raise AscError(f"expected exactly one app record for {self.bundle_id}, found {len(apps)}")
        return apps[0]

    def snapshot(self, m: Manifest) -> Snapshot:
        s = Snapshot()
        s.app = self._app()
        app_id = s.app["id"]
        versions = self._all(f"/v1/apps/{app_id}/appStoreVersions", {"filter[platform]": "IOS"})
        s.versions = versions
        editable = [v for v in versions if _state(v) in EDITABLE_STATES]
        on_sale = sorted((v for v in versions if _state(v) in ON_SALE_STATES), reverse=True,
                         key=lambda v: _version_key(_attrs(v).get("versionString")) or ())
        s.version = (editable or on_sale or versions or [None])[0]
        infos = self._all(f"/v1/apps/{app_id}/appInfos")
        s.info = ([i for i in infos if _state(i) in EDITABLE_STATES]
                  or [i for i in infos if _state(i) in ON_SALE_STATES] or infos or [None])[0]
        if s.version:
            vid = s.version["id"]
            s.phased = self._one(f"/v1/appStoreVersions/{vid}/appStoreVersionPhasedRelease")
            s.loc = next((x for x in self._all(f"/v1/appStoreVersions/{vid}/appStoreVersionLocalizations")
                          if _attrs(x).get("locale") == m.locale), None)
            s.detail = self._one(f"/v1/appStoreVersions/{vid}/appStoreReviewDetail")
            # Apple rejects `include` on this request (HTTP 400): read the pre-release version separately.
            s.build = self._one(f"/v1/appStoreVersions/{vid}/build")
            if s.build:
                pre = self._one(f"/v1/builds/{s.build['id']}/preReleaseVersion")
                s.build_marketing = _attrs(pre).get("version")
        if s.detail:
            s.attachments = self._all(f"/v1/appStoreReviewDetails/{s.detail['id']}/appStoreReviewAttachments")
        if s.loc:
            sets = self._all(f"/v1/appStoreVersionLocalizations/{s.loc['id']}/appScreenshotSets")
            s.set_types = sorted(str(_attrs(x).get("screenshotDisplayType")) for x in sets)
            s.shot_set = next((x for x in sets if _attrs(x).get("screenshotDisplayType") == m.display_type), None)
            if s.shot_set:
                s.shots = self._all(f"/v1/appScreenshotSets/{s.shot_set['id']}/appScreenshots")
        if s.info:
            iid = s.info["id"]
            s.info_loc = next((x for x in self._all(f"/v1/appInfos/{iid}/appInfoLocalizations")
                               if _attrs(x).get("locale") == m.locale), None)
            s.category = self._one(f"/v1/appInfos/{iid}/primaryCategory")
            s.age = self._one(f"/v1/appInfos/{iid}/ageRatingDeclaration")
        s.price = self._one(f"/v1/apps/{app_id}/appPriceSchedule")
        availability = self._one(f"/v1/apps/{app_id}/appAvailabilityV2")
        if availability:
            s.territories = self._all(f"/v2/appAvailabilities/{availability['id']}/territoryAvailabilities",
                                      {"include": "territory"})
        return s

    # -- plan ------------------------------------------------------------
    def plan(self, m: Manifest, *, build: Optional[str] = None) -> List[Change]:
        return self._plan(m, self.snapshot(m), build)

    @staticmethod
    def _cmp(changes: List[Change], resource: str, field: str, present: bool, remote: Any, local: Any) -> None:
        if not present:
            action = "created"
        else:
            action = "unchanged" if _norm(remote) == _norm(local) else "updated"
        changes.append(Change(resource, field, action))

    def _plan(self, m: Manifest, s: Snapshot, build: Optional[str]) -> List[Change]:
        out: List[Change] = []
        v = _attrs(s.version)
        # A new version starts from the one on sale, so everything below is compared with that one.
        new = opens_next_version(s.versions, m.version)
        for field, local in (("versionString", m.version), ("releaseType", m.release_type),
                             ("copyright", m.copyright)):
            self._cmp(out, "appStoreVersion", field, bool(s.version) and not new, v.get(field), local)
        if new:
            out.append(Change("appStoreVersion", "build", "skipped" if build is None else "created"))
        elif not s.build:
            out.append(Change("appStoreVersion", "build", "created"))
        else:
            wrong = build is not None and _attrs(s.build).get("version") != build
            out.append(Change("appStoreVersion", "build", "updated" if wrong else "unchanged"))
        loc = _attrs(s.loc)
        for field, local in loc_wanted(m):
            # Apple leaves What's New empty on a new version.
            present = bool(s.loc) and not (new and field == "whatsNew")
            self._cmp(out, "appStoreVersionLocalization", field, present, loc.get(field), local)
        info_loc = _attrs(s.info_loc)
        for field in ("name", "subtitle"):
            self._cmp(out, "appInfoLocalization", field, bool(s.info_loc), info_loc.get(field), m.fields[field])
        self._cmp(out, "appInfo", "primaryCategory", bool(s.category), (s.category or {}).get("id"), m.primary_category)
        d = _attrs(s.detail)
        for field, local in (("contactFirstName", m.review_first_name), ("contactLastName", m.review_last_name),
                             ("contactEmail", m.review_email), ("notes", m.notes)):
            self._cmp(out, "appStoreReviewDetail", field, bool(s.detail), d.get(field), local)
        self._cmp(out, "appStoreReviewDetail", "demoAccountRequired", bool(s.detail),
                  str(d.get("demoAccountRequired")), "False")
        out.extend(self._asset_changes("appStoreReviewAttachment", m.attachments, s.attachments))
        out.append(Change("appScreenshotSet", "screenshotDisplayType", "unchanged" if s.shot_set else "created"))
        out.extend(self._asset_changes("appScreenshot", m.screenshots, s.shots))
        local_names = [p.name for p in m.screenshots]
        remote_common = [_attrs(x).get("fileName") for x in s.shots if _attrs(x).get("fileName") in local_names]
        local_common = [n for n in local_names if n in remote_common]
        out.append(Change("appScreenshotSet", "order", "unchanged" if remote_common == local_common else "updated"))
        return out

    @staticmethod
    def _asset_changes(resource: str, local: Tuple[pathlib.Path, ...], remote: List[Dict[str, Any]]) -> List[Change]:
        by_name = {_attrs(x).get("fileName"): x for x in remote}
        out = []
        for path in local:
            hit = by_name.get(path.name)
            if hit is None:
                out.append(Change(resource, path.name, "created"))
            elif _attrs(hit).get("sourceFileChecksum") == md5_hex(path):
                out.append(Change(resource, path.name, "unchanged"))
            else:
                out.append(Change(resource, path.name, "updated"))
        names = {p.name for p in local}
        out.extend(Change(resource, str(name), "deleted") for name in by_name if name not in names)
        return out

    @staticmethod
    def observed_fields(s: Snapshot) -> List[str]:
        """Attribute NAMES App Store Connect returned (never values), for the first live read."""
        def names(label: str, resource: Optional[Dict[str, Any]]) -> str:
            return f"{label}: " + (", ".join(sorted(_attrs(resource))) if resource else "(absent)")
        lines = [names("app", s.app), names("appStoreVersion", s.version), names("appStoreVersionLocalization", s.loc),
                 names("appInfo", s.info), names("appInfoLocalization", s.info_loc),
                 names("appStoreReviewDetail", s.detail), names("build", s.build),
                 names("appScreenshotSet", s.shot_set),
                 names("appScreenshot", s.shots[0] if s.shots else None),
                 names("appStoreReviewAttachment", s.attachments[0] if s.attachments else None)]
        age = _attrs(s.age)
        lines.append("ageRatingDeclaration: " + (", ".join(sorted(age)) if s.age else "(absent)"))
        lines.append("ageRatingDeclaration null: " + (", ".join(sorted(k for k, x in age.items() if x is None)) or "none"))
        lines.append("screenshotDisplayTypes present: " + (", ".join(s.set_types) or "none"))
        lines.append(f"appStoreState: {_state(s.version)}; territoryAvailabilities: "
                     f"{'(absent)' if s.territories is None else len(s.territories)}")
        lines.append("versions in the store: " + (", ".join(
            f"{scrub(str(_attrs(v).get('versionString')), 20)} {scrub(_state(v), 40)}" for v in s.versions) or "none"))
        return lines

    # -- preflight -------------------------------------------------------
    def preflight(self, m: Manifest, *, build: Optional[str] = None) -> List[str]:
        return self._preflight(m, self.snapshot(m), build)

    def _page(self, url: str) -> Tuple[Optional[str], Optional[str]]:
        try:
            return fetch_page(url, self.page_http), None
        except PageError as exc:
            return None, str(exc)
        except Exception as exc:  # network failure: class name only
            return None, f"read failed ({type(exc).__name__})"

    def _preflight(self, m: Manifest, s: Snapshot, requested_build: Optional[str]) -> List[str]:
        why: List[str] = []
        if not s.version:
            why.append("no App Store version exists for iOS")
        else:
            v = _attrs(s.version)
            state = _state(s.version)
            if state not in EDITABLE_STATES:
                why.append(f"version state {state} is not editable ({', '.join(sorted(EDITABLE_STATES))})")
            if v.get("versionString") != m.version:
                why.append(f"version string {v.get('versionString')} differs from MARKETING_VERSION {m.version}")
            if v.get("releaseType") != "MANUAL":
                why.append(f"release type {v.get('releaseType')} is not MANUAL")
            if _norm(v.get("copyright")) != _norm(m.copyright):
                why.append("copyright differs from the repo")
            if s.phased:
                why.append("a phased release is present (the first version has none)")
            if not s.build:
                why.append("no build is attached to the version")
            else:
                b = _attrs(s.build)
                if b.get("processingState") != "VALID":
                    why.append(f"build is {b.get('processingState')}, not VALID")
                if b.get("expired"):
                    why.append("build is expired")
                if s.build_marketing != m.version or s.build_marketing != v.get("versionString"):
                    why.append(f"build version {s.build_marketing} must equal the version string "
                               f"{v.get('versionString')} and MARKETING_VERSION {m.version}")
                if requested_build is not None and b.get("version") != requested_build:
                    why.append(f"attached build {b.get('version')} is not the requested build {requested_build}")
        why.extend(self._text_reasons(m, s))
        why.extend(self._asset_reasons(m, s))
        why.extend(self._account_reasons(m, s))
        why.extend(self._page_reasons(m))
        return why

    @staticmethod
    def _text_reasons(m: Manifest, s: Snapshot) -> List[str]:
        why: List[str] = []
        if not s.loc:
            why.append(f"no {m.locale} version localization")
        else:
            loc = _attrs(s.loc)
            for field, local in loc_wanted(m):
                if _norm(loc.get(field)) != _norm(local):
                    why.append(f"{field} differs from the repo")
        if not s.info_loc:
            why.append(f"no {m.locale} app information localization")
        else:
            il = _attrs(s.info_loc)
            for field in ("name", "subtitle"):
                if _norm(il.get(field)) != _norm(m.fields[field]):
                    why.append(f"{field} differs from the repo")
            if il.get("privacyPolicyUrl") != PRIVACY_URL:
                why.append("privacy policy URL is not the expected one")
        if (s.category or {}).get("id") != m.primary_category:
            why.append(f"primary category {(s.category or {}).get('id')} is not {m.primary_category}")
        if not s.detail:
            why.append("no review detail exists")
        else:
            d = _attrs(s.detail)
            for field, local in (("contactFirstName", m.review_first_name), ("contactLastName", m.review_last_name),
                                 ("contactEmail", m.review_email)):
                if _norm(d.get(field)) != _norm(local):
                    why.append(f"{field} differs from the repo")
            if _norm(d.get("notes")) != _norm(m.notes):
                why.append("review notes differ from the repo")
            if not _norm(d.get("contactPhone")):
                why.append("review contact phone is missing (enter it in the portal)")
            if d.get("demoAccountRequired") is not False:
                why.append("demoAccountRequired must be false")
        return why

    @staticmethod
    def _asset_reasons(m: Manifest, s: Snapshot) -> List[str]:
        why: List[str] = []
        remote = {_attrs(x).get("fileName"): x for x in s.attachments}
        for path in m.attachments:
            hit = remote.get(path.name)
            if hit is None:
                why.append(f"attachment {path.name} is missing")
            elif _delivery(hit) != "COMPLETE":
                why.append(f"attachment {path.name} is {_delivery(hit)}, not COMPLETE")
            elif _attrs(hit).get("sourceFileChecksum") != md5_hex(path):
                why.append(f"attachment {path.name} differs from the repo")
        if not s.shot_set:
            why.append(f"screenshots: no {m.display_type} set exists")
            return why
        count = len(s.shots)
        if not SCREENSHOTS_MIN <= count <= SCREENSHOTS_MAX:
            why.append(f"screenshots: {count} uploaded, expected {SCREENSHOTS_MIN} to {SCREENSHOTS_MAX}")
        for x in s.shots:
            if _delivery(x) != "COMPLETE":
                why.append(f"screenshots: {_attrs(x).get('fileName')} is {_delivery(x)}, not COMPLETE")
        want = [(p.name, md5_hex(p)) for p in m.screenshots]
        have = [(_attrs(x).get("fileName"), _attrs(x).get("sourceFileChecksum")) for x in s.shots]
        if want != have:
            why.append("screenshots: uploaded set or order differs from the repo files")
        return why

    @staticmethod
    def _account_reasons(m: Manifest, s: Snapshot) -> List[str]:
        why: List[str] = []
        if _attrs(s.app).get("contentRightsDeclaration") != CONTENT_RIGHTS_OK:
            why.append(f"content rights declaration is not {CONTENT_RIGHTS_OK} (owner answers it in the portal)")
        if not s.price:
            why.append("no price schedule exists")
        if not s.age:
            why.append("age rating declaration is missing")
        else:
            age = _attrs(s.age)
            optional = set(AGE_RATING_OPTIONAL)
            if age.get("socialMedia") is not True:
                optional.add("socialMediaAgeRestricted")  # a follow-up question, asked only for social media apps
            null = sorted(k for k, x in age.items() if x is None and k not in optional)
            if null:
                why.append("age rating has unanswered attributes: " + ", ".join(null))
        if s.territories is None:
            why.append("no availability is set")
        else:
            by_id = {(((x.get("relationships") or {}).get("territory") or {}).get("data") or {}).get("id"):
                     bool(_attrs(x).get("available")) for x in s.territories}
            if by_id.get("CHN", False):
                why.append("CHN is available (China mainland must be excluded)")
            if not any(av for tid, av in by_id.items() if tid != "CHN"):
                why.append("no territory other than CHN is available")
        return why

    def _page_reasons(self, m: Manifest) -> List[str]:
        why: List[str] = []
        text, err = self._page(m.fields["support_url"])
        if err:
            why.append(f"support page could not be read: {err}")
        elif m.review_email not in text and m.review_email not in _cf_emails(text):
            why.append("support page does not contain the contact email")
        text, err = self._page(PRIVACY_URL)
        if err:
            why.append(f"privacy policy page could not be read: {err}")
        elif m.recognition and "ShazamKit" not in text:
            why.append("privacy policy page does not mention ShazamKit")
        _, err = self._page(TAKEDOWN_URL)
        if err:
            why.append(f"takedown page is not reachable: {err}")
        return why

    # -- apply -----------------------------------------------------------
    def _settle(self, path: str, resource: Optional[Dict[str, Any]], name: str) -> None:
        """Wait for Apple to finish processing an uploaded asset; FAILED raises with codes only."""
        res: Dict[str, Any] = resource or {}
        for _ in range(SETTLE_POLLS + 1):
            state = _delivery(res)
            if state == "COMPLETE":
                return
            if state == "FAILED":
                errors = (_attrs(res).get("assetDeliveryState") or {}).get("errors") or []
                codes = [str(e.get("code")) for e in errors if isinstance(e, dict)
                         and re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", str(e.get("code")))][:3]
                raise AscError(scrub(f"{name} reached assetDeliveryState FAILED"
                                     + (f" ({', '.join(codes)})" if codes else ""), 200))
            self.asc.sleep(SETTLE_SECONDS)
            res = self._one(path) or {}
        raise AscError(scrub(f"{name} did not finish processing in time", 200))

    def _upload(self, kind: str, path: pathlib.Path, *, group: str = "listing",
                **parent: Tuple[str, str]) -> str:
        """Reserve, upload the parts, commit with the MD5 checksum, wait for COMPLETE. Returns the id."""
        data = path.read_bytes()
        created = self._write("POST", f"/v1/{kind}", self._body(
            kind, {"fileName": path.name, "fileSize": len(data)}, **parent), group=group)
        res = (created or {}).get("data") or {}
        rid = res.get("id")
        if not rid:
            raise AscError("the upload reservation has no id")
        upload_operations(_attrs(res).get("uploadOperations") or [], data, self.upload_http)
        done = self._write("PATCH", f"/v1/{kind}/{rid}", self._patch_body(
            kind, rid, {"uploaded": True, "sourceFileChecksum": hashlib.md5(data).hexdigest()}), group=group)
        self._settle(f"/v1/{kind}/{rid}", (done or {}).get("data"), path.name)
        return rid

    def _sync_assets(self, changes: List[Change], resource: str, kind: str, local: Tuple[pathlib.Path, ...],
                     remote: List[Dict[str, Any]], **parent: Tuple[str, str]) -> Tuple[Dict[str, str], bool]:
        """Keep remote assets whose checksum equals the repo file, replace the rest, delete the unknown.
        Returns (id by file name, whether anything was written)."""
        wanted = {p.name: p for p in local}
        keep: Dict[str, Dict[str, Any]] = {}
        doomed: List[Dict[str, Any]] = []
        for r in remote:
            at = _attrs(r)
            name = at.get("fileName")
            if name in wanted and name not in keep and at.get("sourceFileChecksum") == md5_hex(wanted[name]) \
                    and _delivery(r) in ("COMPLETE", "UPLOAD_COMPLETE"):
                keep[name] = r
            else:
                doomed.append(r)
        remote_names = {_attrs(r).get("fileName") for r in remote}
        for p in local:
            changes.append(Change(resource, p.name, "unchanged" if p.name in keep
                                  else ("updated" if p.name in remote_names else "created")))
        changes.extend(Change(resource, str(n), "deleted") for n in sorted(map(str, remote_names - set(wanted))))
        touched = bool(doomed)
        for r in doomed:
            self._write("DELETE", f"/v1/{kind}/{r['id']}")
        ids: Dict[str, str] = {}
        for p in local:
            if p.name in keep:
                r = keep[p.name]
                if _delivery(r) != "COMPLETE":
                    self._settle(f"/v1/{kind}/{r['id']}", r, p.name)
                ids[p.name] = r["id"]
            else:
                ids[p.name] = self._upload(kind, p, **parent)
                touched = True
        return ids, touched

    @staticmethod
    def _check_write(method: str, path: str, body: Any, group: str = "listing") -> None:
        if not any(m == method and rx.fullmatch(path) for m, rx in _RULES.get(group, ())):
            raise AscError(f"refusing a write outside the {group} allow-list")
        if method == "DELETE":
            if body is not None:
                raise AscError("refusing a DELETE with a body")
            return
        data = body.get("data") if isinstance(body, dict) else None
        if "/relationships/" in path:
            expected = "builds" if path.endswith("/build") else "appScreenshots"
            items = data if isinstance(data, list) else [data]
            if not items or not all(isinstance(i, dict) and i.get("type") == expected and set(i) <= {"type", "id"}
                                    for i in items):
                raise AscError("refusing a relationship write with an unexpected body")
            return
        kind = data.get("type") if isinstance(data, dict) else None
        if kind not in _WRITE_TYPES or path.split("/")[2] != kind:
            raise AscError("refusing a write whose body does not match its path")
        attrs_ok, rels_ok = _WRITE_TYPES[kind]
        if not set(data.get("attributes") or {}) <= attrs_ok or not set(data.get("relationships") or {}) <= rels_ok:
            raise AscError("refusing a write that carries a field outside the listing")

    def _write(self, method: str, path: str, body: Any = None, ok: tuple = (200, 201, 204),
               group: str = "listing") -> Optional[Dict[str, Any]]:
        self._check_write(method, path, body, group)
        try:
            return self.asc.request(method, path, body=body, ok=ok)
        except AscError as exc:
            # `submit` carries only ids, states and fixed attribute names, so Apple's error detail is safe
            # (and needed) in the log. Every other group may carry listing text and withholds it.
            raise (_clear(exc) if group == "submit" else _withheld(exc)) from None

    @staticmethod
    def _pending(current: Optional[Dict[str, Any]], wanted: List[Tuple[str, Any]]) -> Dict[str, Any]:
        """Attributes that differ (all of them when the resource does not exist yet)."""
        cur = _attrs(current)
        out: Dict[str, Any] = {}
        for key, value in wanted:
            if current is None:
                out[key] = value
            elif isinstance(value, bool):
                if cur.get(key) is not value:
                    out[key] = value
            elif _norm(cur.get(key)) != _norm(value):
                out[key] = value
        return out

    @staticmethod
    def _record(changes: List[Change], resource: str, current: Optional[Dict[str, Any]],
                wanted: List[Tuple[str, Any]], pending: Dict[str, Any]) -> None:
        for key, _ in wanted:
            action = "created" if current is None else ("updated" if key in pending else "unchanged")
            changes.append(Change(resource, key, action))

    @staticmethod
    def _body(kind: str, attrs: Dict[str, Any], **parents: Tuple[str, str]) -> Dict[str, Any]:
        data: Dict[str, Any] = {"type": kind, "attributes": attrs}
        if parents:
            data["relationships"] = {name: {"data": {"type": ptype, "id": pid}}
                                     for name, (ptype, pid) in parents.items()}
        return {"data": data}

    @staticmethod
    def _patch_body(kind: str, rid: str, attrs: Dict[str, Any]) -> Dict[str, Any]:
        return {"data": {"type": kind, "id": rid, "attributes": attrs}}

    def _choose_build(self, app_id: str, m: Manifest, number: Optional[str]) -> Optional[Dict[str, Any]]:
        """The build to attach, validated; None when no build number was asked for."""
        if number is None:
            return None
        try:
            found = [b for b in self.asc.builds(app_id, number)
                     if str(b["number"]) == number and b["platform"] in (None, "IOS")]
        except AscError as exc:
            raise _generic(exc) from None
        if not found:
            raise AscError(f"build {scrub(number, 12)} was not found for this app")
        matching = [b for b in found if b["marketing"] == m.version]
        if not matching:
            raise AscError(f"build {scrub(number, 12)} has version {scrub(str(found[0]['marketing']), 20)}, "
                           f"not MARKETING_VERSION {m.version}")
        build = matching[0]
        if build["state"] != "VALID":
            raise AscError(f"build {scrub(number, 12)} is {scrub(str(build['state']), 30)}, not VALID")
        if build["expired"]:
            raise AscError(f"build {scrub(number, 12)} is expired")
        return build

    def _require_editable_info(self, m: Manifest, s: Snapshot, info_wanted: List[Tuple[str, Any]]) -> None:
        """The name, subtitle and category live on the app information record; refuse when it is locked."""
        if (s.category or {}).get("id") == m.primary_category and not self._pending(s.info_loc, info_wanted):
            return
        if s.info is None:
            raise AscError("no app information record exists")
        if _state(s.info) not in EDITABLE_STATES:
            raise AscError(f"app information state {scrub(_state(s.info), 40)} is not editable")

    def apply(self, m: Manifest, build: Optional[str] = None) -> List[Change]:
        """Make App Store Connect match the repo. Refusals happen before the first write, except
        that a newly opened version is read back and checked before anything is written to it; a second
        run with nothing changed sends no write. Never touches the attestations, price, availability,
        phased release, the review phone or submission."""
        if not SCREENSHOTS_MIN <= len(m.screenshots) <= SCREENSHOTS_MAX:
            raise AscError(f"expected {SCREENSHOTS_MIN} to {SCREENSHOTS_MAX} screenshot files in the repo, "
                           f"found {len(m.screenshots)}")
        s = self.snapshot(m)
        app_id = s.app["id"]
        chosen = self._choose_build(app_id, m, build)
        opens_next = opens_next_version(s.versions, m.version)
        if s.version and _state(s.version) not in EDITABLE_STATES and not opens_next:
            raise AscError(f"version state {scrub(_state(s.version), 40)} is not editable "
                           f"({', '.join(sorted(EDITABLE_STATES))})")
        info_wanted = [("name", m.fields["name"]), ("subtitle", m.fields["subtitle"])]
        if not opens_next:  # Apple opens an editable app information record together with the new version
            self._require_editable_info(m, s, info_wanted)

        changes: List[Change] = []
        version_wanted = [("versionString", m.version), ("releaseType", m.release_type), ("copyright", m.copyright)]
        if s.version is None or opens_next:
            self._write("POST", "/v1/appStoreVersions", self._body(
                "appStoreVersions", {"platform": "IOS", **dict(version_wanted)}, app=("apps", app_id)))
            changes.extend(Change("appStoreVersion", key, "created") for key, _ in version_wanted)
            s = self.snapshot(m)  # a new version can arrive with children: compare against what is there now
            if s.version is None or _state(s.version) not in EDITABLE_STATES \
                    or _attrs(s.version).get("versionString") != m.version:
                raise AscError("the created App Store version was not found on re-read; run apply again")
            self._require_editable_info(m, s, info_wanted)
        else:
            pending = self._pending(s.version, version_wanted)
            if pending:
                self._write("PATCH", f"/v1/appStoreVersions/{s.version['id']}",
                            self._patch_body("appStoreVersions", s.version["id"], pending))
            self._record(changes, "appStoreVersion", s.version, version_wanted, pending)
        vid = s.version["id"]
        category_differs = (s.category or {}).get("id") != m.primary_category

        if chosen is None:
            changes.append(Change("appStoreVersion", "build", "unchanged" if s.build else "skipped"))
        elif s.build and s.build["id"] == chosen["id"]:
            changes.append(Change("appStoreVersion", "build", "unchanged"))
        else:
            self._write("PATCH", f"/v1/appStoreVersions/{vid}/relationships/build",
                        {"data": {"type": "builds", "id": chosen["id"]}})
            changes.append(Change("appStoreVersion", "build", "updated" if s.build else "created"))

        wanted_loc = loc_wanted(m)
        pending = self._pending(s.loc, wanted_loc)
        if s.loc is None:
            created = self._write("POST", "/v1/appStoreVersionLocalizations", self._body(
                "appStoreVersionLocalizations", {"locale": m.locale, **pending},
                appStoreVersion=("appStoreVersions", vid)))
            loc_id = ((created or {}).get("data") or {}).get("id")
            if not loc_id:
                raise AscError("the created version localization has no id")
        else:
            loc_id = s.loc["id"]
            if pending:
                self._write("PATCH", f"/v1/appStoreVersionLocalizations/{loc_id}",
                            self._patch_body("appStoreVersionLocalizations", loc_id, pending))
        self._record(changes, "appStoreVersionLocalization", s.loc, wanted_loc, pending)

        pending = self._pending(s.info_loc, info_wanted)
        if s.info_loc is None:
            self._write("POST", "/v1/appInfoLocalizations", self._body(
                "appInfoLocalizations", {"locale": m.locale, **pending}, appInfo=("appInfos", s.info["id"])))
        elif pending:
            self._write("PATCH", f"/v1/appInfoLocalizations/{s.info_loc['id']}",
                        self._patch_body("appInfoLocalizations", s.info_loc["id"], pending))
        self._record(changes, "appInfoLocalization", s.info_loc, info_wanted, pending)

        if category_differs:
            self._write("PATCH", f"/v1/appInfos/{s.info['id']}", {"data": {
                "type": "appInfos", "id": s.info["id"], "relationships": {
                    "primaryCategory": {"data": {"type": "appCategories", "id": m.primary_category}}}}})
        changes.append(Change("appInfo", "primaryCategory",
                              ("created" if not s.category else "updated") if category_differs else "unchanged"))

        detail_wanted = [("contactFirstName", m.review_first_name), ("contactLastName", m.review_last_name),
                         ("contactEmail", m.review_email), ("notes", m.notes), ("demoAccountRequired", False)]
        pending = self._pending(s.detail, detail_wanted)
        if s.detail is None:
            created = self._write("POST", "/v1/appStoreReviewDetails", self._body(
                "appStoreReviewDetails", pending, appStoreVersion=("appStoreVersions", vid)))
            detail_id = ((created or {}).get("data") or {}).get("id")
            if not detail_id:
                raise AscError("the created review detail has no id")
        else:
            detail_id = s.detail["id"]
            if pending:
                self._write("PATCH", f"/v1/appStoreReviewDetails/{detail_id}",
                            self._patch_body("appStoreReviewDetails", detail_id, pending))
        self._record(changes, "appStoreReviewDetail", s.detail, detail_wanted, pending)

        self._sync_assets(changes, "appStoreReviewAttachment", "appStoreReviewAttachments", m.attachments,
                          s.attachments, appStoreReviewDetail=("appStoreReviewDetails", detail_id))

        if s.shot_set is None:
            created = self._write("POST", "/v1/appScreenshotSets", self._body(
                "appScreenshotSets", {"screenshotDisplayType": m.display_type},
                appStoreVersionLocalization=("appStoreVersionLocalizations", loc_id)))
            set_id = ((created or {}).get("data") or {}).get("id")
            if not set_id:
                raise AscError("the created screenshot set has no id")
            changes.append(Change("appScreenshotSet", "screenshotDisplayType", "created"))
        else:
            set_id = s.shot_set["id"]
            changes.append(Change("appScreenshotSet", "screenshotDisplayType", "unchanged"))
        ids, touched = self._sync_assets(changes, "appScreenshot", "appScreenshots", m.screenshots, s.shots,
                                         appScreenshotSet=("appScreenshotSets", set_id))
        current = [x["id"] for x in (self._all(f"/v1/appScreenshotSets/{set_id}/appScreenshots") if touched
                                     else s.shots)]
        order = [ids[p.name] for p in m.screenshots]
        if current != order:
            self._write("PATCH", f"/v1/appScreenshotSets/{set_id}/relationships/appScreenshots",
                        {"data": [{"type": "appScreenshots", "id": i} for i in order]})
        changes.append(Change("appScreenshotSet", "order", "unchanged" if current == order else "updated"))
        return changes

    # -- in-app purchase review screenshots --------------------------------
    def _iaps(self, app_id: str) -> List[Dict[str, Any]]:
        return self._all(f"/v1/apps/{app_id}/inAppPurchasesV2")

    def iap_screenshots(self, m: Manifest) -> List[Change]:
        """Create or replace each mapped in-app purchase's App Review screenshot. An identical file
        (same MD5, delivery COMPLETE) is left alone, so a second run writes nothing."""
        if not m.iap_screenshots:
            raise AscError("appstore.json has no iapReviewScreenshots mapping")
        for product, path in m.iap_screenshots:
            if not path.is_file():
                raise AscError(f"the review screenshot file for {scrub(product, 80)} is missing")
        app_id = self._app()["id"]
        by_product = {_attrs(x).get("productId"): x for x in self._iaps(app_id)}
        absent = [product for product, _ in m.iap_screenshots if product not in by_product]
        if absent:
            raise AscError("no in-app purchase for product id(s): " + scrub(", ".join(absent), 200))
        kind = "inAppPurchaseAppStoreReviewScreenshots"
        changes: List[Change] = []
        for product, path in m.iap_screenshots:
            iid = by_product[product]["id"]
            current = self._one(f"/v2/inAppPurchases/{iid}/appStoreReviewScreenshot")
            if current and _attrs(current).get("sourceFileChecksum") == md5_hex(path) \
                    and _delivery(current) in ("COMPLETE", "UPLOAD_COMPLETE"):
                if _delivery(current) != "COMPLETE":
                    self._settle(f"/v1/{kind}/{current['id']}", current, path.name)
                changes.append(Change("inAppPurchaseReviewScreenshot", product, "unchanged"))
                continue
            if current:
                self._write("DELETE", f"/v1/{kind}/{current['id']}", group="iap")
            self._upload(kind, path, group="iap", inAppPurchaseV2=("inAppPurchases", iid))
            changes.append(Change("inAppPurchaseReviewScreenshot", product, "updated" if current else "created"))
        return changes

    # -- submit for review -------------------------------------------------
    def _submit_blockers(self, m: Manifest, s: Snapshot, build: Optional[str],
                         open_submission: bool = False) -> List[str]:
        why: List[str] = []
        if not s.version:
            return ["no App Store version exists for iOS"]
        state = _state(s.version)
        # A version already attached to an open draft submission reads READY_FOR_REVIEW (a retry after a
        # failed final PATCH), so that state is accepted only while such a submission exists.
        allowed = EDITABLE_STATES | ({"READY_FOR_REVIEW"} if open_submission else set())
        if state not in allowed:
            why.append(f"version state {scrub(state, 40)} is not editable ({', '.join(sorted(allowed))})")
        if _attrs(s.version).get("versionString") != m.version:
            why.append(f"version string {scrub(str(_attrs(s.version).get('versionString')), 20)} "
                       f"differs from MARKETING_VERSION {m.version}")
        if not s.build:
            why.append("no build is attached to the version")
        else:
            b = _attrs(s.build)
            if b.get("processingState") != "VALID":
                why.append(f"the attached build is {scrub(str(b.get('processingState')), 30)}, not VALID")
            if build is not None and b.get("version") != build:
                why.append(f"the attached build {scrub(str(b.get('version')), 12)} is not the requested build "
                           f"{scrub(build, 12)}")
        remote = {_attrs(x).get("fileName"): x for x in s.attachments}
        for path in m.attachments:
            hit = remote.get(path.name)
            if hit is None:
                why.append(f"review attachment {path.name} is missing")
            elif _delivery(hit) != "COMPLETE":
                why.append(f"review attachment {path.name} is {_delivery(hit)}, not COMPLETE")
        return why

    def _iap_plan(self, app_id: str, say: Any) -> Tuple[List[Tuple[str, str]], List[str]]:
        """(productId, in-app purchase version id) to add to the submission, and blocking reasons."""
        todo: List[Tuple[str, str]] = []
        why: List[str] = []
        for iap in sorted(self._iaps(app_id), key=lambda x: str(_attrs(x).get("productId"))):
            product, state = str(_attrs(iap).get("productId")), str(_attrs(iap).get("state"))
            if state in IAP_BLOCKING_STATES:
                why.append(f"in-app purchase {scrub(product, 80)} is {scrub(state, 40)}")
            elif state not in IAP_SUBMIT_STATES:
                say(f"in-app purchase {scrub(product, 80)}: {scrub(state, 40)}, not added")
                continue
            else:
                versions = [v for v in self._all(f"/v2/inAppPurchases/{iap['id']}/versions")
                            if _attrs(v).get("state") in IAP_VERSION_EDITABLE]
                versions.sort(key=lambda v: int(_attrs(v).get("version") or 0), reverse=True)
                if not versions:
                    why.append(f"in-app purchase {scrub(product, 80)} has no editable version")
                else:
                    todo.append((product, versions[0]["id"]))
        return todo, why

    def _audit_items(self, submission_id: str, version_id: str, skip_iap: bool) -> Tuple[set, set]:
        """Read the open submission's items before any write. Returns (App Store version ids, in-app
        purchase version ids) already on it; raises on anything the run did not intend."""
        versions, iaps, odd = set(), set(), []
        for item in self._all(f"/v1/reviewSubmissions/{submission_id}/items",
                              {"include": "appStoreVersion,inAppPurchaseVersion"}):
            if _attrs(item).get("state") == "REMOVED":
                continue
            linked = {name: ((rel or {}).get("data") or {}).get("id")
                      for name, rel in (item.get("relationships") or {}).items()}
            linked = {k: v for k, v in linked.items() if v}
            if list(linked) == ["appStoreVersion"] and linked["appStoreVersion"] == version_id:
                versions.add(version_id)
            elif list(linked) == ["inAppPurchaseVersion"]:
                if skip_iap:
                    odd.append(f"in-app purchase version {scrub(linked['inAppPurchaseVersion'], 60)}")
                else:
                    iaps.add(linked["inAppPurchaseVersion"])
            else:
                kind = ", ".join(sorted(scrub(k, 40) for k in linked)) or "unidentified"
                odd.append(f"item {scrub(str(item.get('id')), 60)} ({kind})")
        if odd:
            hint = ("; remove it in the portal and run again" if skip_iap else "; remove it in the portal")
            raise AscError(f"review submission {submission_id} holds items this run did not intend: "
                           + ", ".join(odd) + hint + "; nothing was written")
        return versions, iaps

    def submit(self, m: Manifest, build: Optional[str] = None, *, confirm: Optional[str] = None,
               skip_iap: bool = False, say: Any = print) -> str:
        """Put the version (and the unapproved in-app purchases) into a review submission and submit it.
        Every refusal happens before the first write. Returns the final review submission state."""
        if confirm != SUBMIT_CONFIRM:
            raise AscError(f"refusing to submit: pass confirm={SUBMIT_CONFIRM}")
        s = self.snapshot(m)
        app_id = s.app["id"]
        found = self._all("/v1/reviewSubmissions", {
            "filter[app]": app_id, "filter[platform]": "IOS",
            "filter[state]": ",".join((SUBMISSION_OPEN,) + SUBMISSION_IN_FLIGHT)})
        busy = [x for x in found if _attrs(x).get("state") in SUBMISSION_IN_FLIGHT]
        if busy:
            raise AscError(f"a review submission is already {scrub(str(_attrs(busy[0]).get('state')), 40)}; "
                           "nothing was written")
        open_ones = [x for x in found if _attrs(x).get("state") == SUBMISSION_OPEN]
        why = self._submit_blockers(m, s, build, bool(open_ones))
        todo: List[Tuple[str, str]] = []
        if skip_iap:
            say("in-app purchases: skipped (skip_iap)")
        elif s.version:
            todo, iap_why = self._iap_plan(app_id, say)
            why.extend(iap_why)
        if why:
            raise AscError("not ready to submit: " + "; ".join(why))
        have_versions: set = set()
        have_iaps: set = set()
        if open_ones:
            sid = open_ones[0]["id"]
            have_versions, have_iaps = self._audit_items(sid, s.version["id"], skip_iap)
        say(f"checks passed: version {m.version} {_state(s.version)}, build "
            f"{_attrs(s.build).get('version')}, {len(m.attachments)} review attachment(s)")
        if open_ones:
            say(f"review submission {sid}: reusing the open one")
        else:
            created = self._write("POST", "/v1/reviewSubmissions", self._body(
                "reviewSubmissions", {"platform": "IOS"}, app=("apps", app_id)), group="submit")
            sid = ((created or {}).get("data") or {}).get("id")
            if not sid:
                raise AscError("the created review submission has no id")
            say(f"review submission {sid}: created")

        def add(label: str, relation: str, rtype: str, rid: str, present: set) -> None:
            if rid in present:
                say(f"item {label}: already on the submission")
                return
            self._write("POST", "/v1/reviewSubmissionItems", {"data": {
                "type": "reviewSubmissionItems", "relationships": {
                    "reviewSubmission": {"data": {"type": "reviewSubmissions", "id": sid}},
                    relation: {"data": {"type": rtype, "id": rid}}}}}, group="submit")
            say(f"item {label}: added")

        add(f"appStoreVersion {m.version}", "appStoreVersion", "appStoreVersions", s.version["id"], have_versions)
        for product, version_id in todo:
            add(f"inAppPurchase {scrub(product, 80)}", "inAppPurchaseVersion", "inAppPurchaseVersions",
                version_id, have_iaps)
        done = self._write("PATCH", f"/v1/reviewSubmissions/{sid}", {"data": {
            "type": "reviewSubmissions", "id": sid, "attributes": {"submitted": True}}}, group="submit")
        state = _attrs((done or {}).get("data")).get("state")
        for attempt in range(SUBMIT_POLLS + 1):
            if state and state != SUBMISSION_OPEN:
                break
            if attempt == SUBMIT_POLLS:
                break
            self.asc.sleep(SUBMIT_POLL_SECONDS)
            state = _attrs(self._one(f"/v1/reviewSubmissions/{sid}")).get("state")
        shown = scrub(str(state or "UNKNOWN"), 40)
        if state not in SUBMISSION_CONFIRMED:
            say(f"review submission {sid}: submission not confirmed, state {shown}")
            raise AscError(f"submission not confirmed, state {shown}")
        say(f"review submission {sid}: submitted, state {shown}")
        return str(state)


def build_listing(bundle_id: str) -> Listing:
    def need(name: str) -> str:
        value = os.environ.get(name, "")
        if not value:
            raise AscError(f"{name} is not set")
        return value

    factory = make_token_factory(need("ASC_KEY_ID"), need("ASC_ISSUER_ID"), need("ASC_KEY_PATH"))
    return Listing(Asc(RequestsHttp(), factory), RequestsPlainHttp(), RequestsPlainHttp(), bundle_id)


def _summary(m: Manifest) -> List[str]:
    lines = []
    for name in LISTING_FIELDS:
        value = m.fields[name]
        lines.append(f"{name}: {len(value)} chars sha256:{hashlib.sha256(value.encode()).hexdigest()[:8]}")
    if m.whats_new is not None:
        lines.append(f"whats_new: {len(m.whats_new)} chars sha256:{hashlib.sha256(m.whats_new.encode()).hexdigest()[:8]}")
    lines.append(f"notes: {len(m.notes)} chars sha256:{hashlib.sha256(m.notes.encode()).hexdigest()[:8]}")
    lines.append(f"version {m.version}; {len(m.screenshots)} screenshots; {len(m.attachments)} attachments")
    return lines


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", choices=["plan", "preflight", "apply", "iap-screenshots", "submit"])
    parser.add_argument("--src", required=True)
    parser.add_argument("--build")
    parser.add_argument("--confirm", default="", help="submit only: must be SUBMIT")
    parser.add_argument("--skip-iap", action="store_true",
                        help="submit only: leave the in-app purchases out of the review submission")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code in (0, None) else 2
    if args.build is not None and not BUILD_RE.fullmatch(args.build):
        print("invalid --build", file=sys.stderr)
        return 2
    if args.mode == "submit" and args.confirm != SUBMIT_CONFIRM:
        print(f"refusing to submit: pass --confirm {SUBMIT_CONFIRM}", file=sys.stderr)
        return 2
    src = pathlib.Path(args.src)
    if not src.is_dir():
        print("--src is not a directory", file=sys.stderr)
        return 2
    bundle_id = os.environ.get("ASC_BUNDLE_ID", "com.radioshake")
    if not BUNDLE_RE.fullmatch(bundle_id):
        print("invalid ASC_BUNDLE_ID", file=sys.stderr)
        return 2
    try:
        manifest = load_manifest(src)
    except ValueError as exc:
        print(f"error: manifest: {scrub(str(exc))}", file=sys.stderr)
        return 1
    try:
        listing = build_listing(bundle_id)
        for line in _summary(manifest):
            print(line)
        if args.mode == "apply":
            for change in listing.apply(manifest, args.build):
                print(f"{change.resource}.{change.field}: {change.action}")
            return 0
        if args.mode == "iap-screenshots":
            for change in listing.iap_screenshots(manifest):
                print(f"{change.resource}.{change.field}: {change.action}")
            return 0
        if args.mode == "submit":
            listing.submit(manifest, args.build, confirm=args.confirm, skip_iap=args.skip_iap)
            return 0
        snap = listing.snapshot(manifest)
        if args.mode == "plan":
            for change in listing._plan(manifest, snap, args.build):
                print(f"{change.resource}.{change.field}: {change.action}")
            print("-- attribute names returned by App Store Connect (names only)")
            for line in listing.observed_fields(snap):
                print(line)
            return 0
        reasons = listing._preflight(manifest, snap, args.build)
        for reason in reasons:
            print(f"FAIL: {scrub(reason, 400)}")
        for check in OWNER_CHECKS:
            print(f"OWNER CHECK: {check}")
        print("preflight: ready" if not reasons else f"preflight: {len(reasons)} problem(s)")
        return 0 if not reasons else 1
    except AscError as exc:
        print(f"error: {scrub(str(exc))}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
