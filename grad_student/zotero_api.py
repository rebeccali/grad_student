"""Optional Zotero Web API v3 client for enriching attachment titles and metadata."""

from __future__ import annotations

import email.utils
import json
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

DEFAULT_ZOTERO_ENV_PATH = Path.home() / ".config" / "grad_student" / "zotero.env"
ZOTERO_API_BASE = "https://api.zotero.org"
MAX_BATCH_KEYS = 50
MAX_DELAY_SECONDS = 300.0
_CITEKEY_RE = re.compile(r"^\s*Citation\s+Key\s*:\s*(.+?)\s*$", re.IGNORECASE)
_YEAR_RE = re.compile(r"\b(1[0-9]{3}|2[0-9]{3})\b")


@dataclass(frozen=True)
class ZoteroConfig:
    api_key: str = field(repr=False)
    user_id: Optional[str] = None


@dataclass(frozen=True)
class ZoteroMetadata:
    title: Optional[str] = None
    creators: List[str] = field(default_factory=list)
    year: Optional[str] = None
    doi: Optional[str] = None
    citekey: Optional[str] = None
    parent_key: Optional[str] = None
    sort_creators: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def parse_env_file(path: Path) -> Dict[str, str]:
    """Parse a simple KEY=VALUE .env file."""
    values: Dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def load_zotero_config(
    env: Optional[Mapping[str, str]] = None,
    env_file: Optional[Path] = None,
) -> Optional[ZoteroConfig]:
    """Load Zotero API credentials from environment variables or zotero.env.

    Environment variables take precedence over values in *env_file*.
    Returns None if no ``ZOTERO_API_KEY`` is configured.
    """
    environ = os.environ if env is None else env
    file_path = DEFAULT_ZOTERO_ENV_PATH if env_file is None else env_file
    file_values = parse_env_file(file_path)

    api_key = (environ.get("ZOTERO_API_KEY") or file_values.get("ZOTERO_API_KEY") or "").strip()
    if not api_key:
        return None

    user_id = (environ.get("ZOTERO_USER_ID") or file_values.get("ZOTERO_USER_ID") or "").strip()
    return ZoteroConfig(api_key=api_key, user_id=user_id or None)


def parse_citekey(extra: str) -> Optional[str]:
    """Extract a Better BibTeX ``Citation Key:`` value from a Zotero ``extra`` field."""
    if not extra:
        return None
    for line in extra.splitlines():
        match = _CITEKEY_RE.match(line)
        if match:
            value = match.group(1).strip()
            if value:
                return value
    return None


def parse_year(date_str: str, parsed_date: str = "") -> Optional[str]:
    """Extract a four-digit year from Zotero ``parsedDate`` or ``date`` strings."""
    for candidate in (parsed_date, date_str):
        if not candidate:
            continue
        match = _YEAR_RE.search(candidate)
        if match:
            return match.group(1)
    return None


def format_creators(creators: Any, *, surname_first: bool = False) -> List[str]:
    """Format Zotero creator objects into clean display names."""
    if not isinstance(creators, list):
        return []
    result: List[str] = []
    for creator in creators:
        if not isinstance(creator, dict):
            continue
        single_name = (creator.get("name") or "").strip()
        if single_name:
            result.append(single_name)
            continue
        first = (creator.get("firstName") or "").strip()
        last = (creator.get("lastName") or "").strip()
        names = (last, first) if surname_first else (first, last)
        separator = ", " if surname_first else " "
        full = separator.join(part for part in names if part)
        if full:
            result.append(full)
    return result


def extract_metadata_from_item(
    item_payload: Mapping[str, Any],
    parent_key: Optional[str] = None,
) -> ZoteroMetadata:
    """Extract structured paper metadata from a Zotero API item JSON object."""
    data = item_payload.get("data") or {}
    meta = item_payload.get("meta") or {}
    if not isinstance(data, Mapping):
        data = {}
    if not isinstance(meta, Mapping):
        meta = {}

    title = (data.get("title") or "").strip() or None
    creators = format_creators(data.get("creators"))
    year = parse_year(
        str(data.get("date") or ""),
        str(meta.get("parsedDate") or ""),
    )
    doi = (data.get("DOI") or "").strip() or None
    citekey = parse_citekey(str(data.get("extra") or ""))
    resolved_parent = parent_key or (data.get("key") if parent_key is not None else None)
    return ZoteroMetadata(
        title=title,
        creators=creators,
        year=year,
        doi=doi,
        citekey=citekey,
        parent_key=resolved_parent,
        sort_creators=format_creators(data.get("creators"), surname_first=True),
    )


def _parse_delay_seconds(raw_value: Optional[str]) -> Optional[float]:
    """Parse a Zotero ``Backoff`` or HTTP ``Retry-After`` header value into seconds."""
    if not raw_value:
        return None
    text = str(raw_value).strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        try:
            dt = email.utils.parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        seconds = (dt - datetime.now(timezone.utc)).total_seconds()
    return min(max(0.0, seconds), MAX_DELAY_SECONDS)


def _header_value(headers: Any, name: str) -> Optional[str]:
    if headers is None:
        return None
    getter = getattr(headers, "get", None)
    if callable(getter):
        val = getter(name)
        if val is not None:
            return str(val)
        # Fallback for plain dicts with non-canonical casing.
        lower = name.lower()
        items = getattr(headers, "items", None)
        if callable(items):
            for k, v in items():
                if str(k).lower() == lower:
                    return str(v)
    return None


class ZoteroAPIError(RuntimeError):
    """Raised when a Zotero API lookup fails unexpectedly."""


class ZoteroClient:
    """Minimal read-only Zotero Web API v3 client using urllib.

    Respects Zotero ``Backoff`` and ``Retry-After`` headers, supports batched
    ``itemKey`` prefetching, and redacts API keys from all error messages.
    """

    def __init__(
        self,
        config: ZoteroConfig,
        base_url: str = ZOTERO_API_BASE,
        timeout: float = 15.0,
        max_retries: int = 4,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._api_key = config.api_key
        self._user_id = config.user_id
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._max_retries = max(0, max_retries)
        self._sleep = sleep_fn
        self._monotonic = monotonic_fn
        self._backoff_until: float = 0.0
        self._item_cache: Dict[str, Optional[Dict[str, Any]]] = {}
        self._batch_misses: set[str] = set()

    def _redact(self, message: str) -> str:
        if self._api_key and self._api_key in message:
            return message.replace(self._api_key, "[REDACTED]")
        return message

    def _wait_for_backoff(self) -> None:
        remaining = self._backoff_until - self._monotonic()
        if remaining > 0:
            self._sleep(remaining)

    def _record_backoff(self, headers: Any) -> Optional[float]:
        backoff_s = _parse_delay_seconds(_header_value(headers, "Backoff"))
        if backoff_s is not None and backoff_s > 0:
            self._backoff_until = max(self._backoff_until, self._monotonic() + backoff_s)
        return backoff_s

    def _request_json(self, path: str) -> Any:
        url = f"{self._base_url}{path}"
        attempt = 0
        while True:
            self._wait_for_backoff()
            request = urllib.request.Request(
                url,
                headers={
                    "Zotero-API-Key": self._api_key,
                    "Zotero-API-Version": "3",
                    "Accept": "application/json",
                    "User-Agent": "grad_student/0.1",
                },
                method="GET",
            )
            try:
                with urllib.request.urlopen(request, timeout=self._timeout) as response:
                    self._record_backoff(getattr(response, "headers", None))
                    raw = response.read()
                break
            except urllib.error.HTTPError as exc:
                headers = getattr(exc, "headers", None)
                backoff_s = self._record_backoff(headers)
                if exc.code == 404:
                    return None
                if exc.code in (429, 503) and attempt < self._max_retries:
                    retry_after_s = _parse_delay_seconds(_header_value(headers, "Retry-After"))
                    delay = max(retry_after_s or 0.0, backoff_s or 0.0)
                    if delay <= 0.0:
                        delay = min(float(2**attempt), MAX_DELAY_SECONDS)
                    self._sleep(delay)
                    attempt += 1
                    continue
                raise ZoteroAPIError(
                    self._redact(f"Zotero API HTTP {exc.code} for {path}: {exc.reason}")
                ) from None
            except urllib.error.URLError as exc:
                raise ZoteroAPIError(
                    self._redact(f"Zotero API request failed for {path}: {exc.reason}")
                ) from None

        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ZoteroAPIError(
                self._redact(f"Invalid JSON from Zotero API for {path}: {exc}")
            ) from None

    def _get_json(self, path: str) -> Optional[Dict[str, Any]]:
        payload = self._request_json(path)
        if payload is None:
            return None
        if not isinstance(payload, dict):
            raise ZoteroAPIError(f"Unexpected Zotero API payload type for {path}")
        return payload

    def _ensure_user_id(self) -> str:
        if self._user_id:
            return self._user_id
        payload = self._get_json("/keys/current")
        if payload and payload.get("userID") is not None:
            self._user_id = str(payload["userID"])
            return self._user_id
        raise ZoteroAPIError("ZOTERO_USER_ID is not set and /keys/current did not return userID")

    def prefetch_items(
        self,
        item_keys: Sequence[str],
        batch_size: int = MAX_BATCH_KEYS,
    ) -> None:
        """Batch-fetch uncached item keys via ``/users/<id>/items?itemKey=...``."""
        uncached: List[str] = []
        seen: set[str] = set()
        for key in item_keys:
            if key and key not in self._item_cache and key not in seen:
                seen.add(key)
                uncached.append(key)
        if not uncached:
            return

        user_id = self._ensure_user_id()
        safe_user = urllib.parse.quote(user_id, safe="")
        step = max(1, min(batch_size, MAX_BATCH_KEYS))

        for start in range(0, len(uncached), step):
            chunk = uncached[start : start + step]
            query = urllib.parse.urlencode(
                {"itemKey": ",".join(chunk), "limit": str(len(chunk))}
            )
            payload = self._request_json(f"/users/{safe_user}/items?{query}")
            if not isinstance(payload, list):
                raise ZoteroAPIError("Unexpected Zotero batch items payload type")

            found_keys: set[str] = set()
            for item in payload:
                if not isinstance(item, dict):
                    continue
                item_key = item.get("key") or (item.get("data") or {}).get("key")
                if isinstance(item_key, str) and item_key:
                    self._item_cache[item_key] = item
                    found_keys.add(item_key)

            for key in chunk:
                if key not in found_keys:
                    self._item_cache[key] = None
                    self._batch_misses.add(key)

    def prefetch_attachments(
        self,
        attachment_keys: Sequence[str],
        batch_size: int = MAX_BATCH_KEYS,
    ) -> None:
        """Batch-fetch attachments and then their parent items to minimize API calls."""
        self.prefetch_items(attachment_keys, batch_size=batch_size)
        parent_keys: List[str] = []
        for key in attachment_keys:
            attachment = self._item_cache.get(key)
            if not attachment:
                continue
            data = attachment.get("data") or {}
            if isinstance(data, Mapping):
                parent_key = (data.get("parentItem") or "").strip()
                if parent_key:
                    parent_keys.append(parent_key)
        if parent_keys:
            self.prefetch_items(parent_keys, batch_size=batch_size)

    def get_item(self, item_key: str, *, retry_batch_miss: bool = False) -> Optional[Dict[str, Any]]:
        if retry_batch_miss and item_key in self._batch_misses:
            self._batch_misses.remove(item_key)
            self._item_cache.pop(item_key, None)
        if item_key in self._item_cache:
            return self._item_cache[item_key]
        user_id = self._ensure_user_id()
        safe_user = urllib.parse.quote(user_id, safe="")
        safe_key = urllib.parse.quote(item_key, safe="")
        payload = self._get_json(f"/users/{safe_user}/items/{safe_key}")
        self._item_cache[item_key] = payload
        return payload

    def attachment_item_data(self, key: str) -> Optional[Mapping[str, Any]]:
        """Read the attachment's parent item, using the existing batch cache."""
        attachment = self.get_item(key, retry_batch_miss=True)
        if attachment is None:
            return None
        data = attachment.get("data") or {}
        parent_key = data.get("parentItem")
        if parent_key:
            parent = self.get_item(parent_key, retry_batch_miss=True)
            if parent is None:
                return None
            data = parent.get("data") or {}
        return data if isinstance(data, Mapping) else None

    def collection_paths(self, keys: set[str]) -> Dict[str, str]:
        if not keys:
            return {}
        user_id = urllib.parse.quote(self._ensure_user_id(), safe="")
        collections = {}
        limit = 100
        start = 0
        while True:
            page = self._request_json(f"/users/{user_id}/collections?limit={limit}&start={start}")
            if not isinstance(page, list):
                raise ZoteroAPIError("Unexpected Zotero collections payload")
            previous_count = len(collections)
            for item in page:
                if not isinstance(item, dict) or not isinstance(item.get("data"), dict):
                    raise ZoteroAPIError("Unexpected Zotero collection payload")
                data = item["data"]
                key = item.get("key") or data.get("key")
                if isinstance(key, str) and isinstance(data.get("name"), str):
                    collections[key] = data
            if len(page) < limit:
                break
            if len(collections) == previous_count:
                raise ZoteroAPIError("Zotero collection pagination stopped advancing")
            start += len(page)

        paths = {}
        for key in keys:
            names, seen = [], set()
            current = key
            while current and current in collections and current not in seen:
                seen.add(current)
                data = collections[current]
                names.append(data["name"])
                current = data.get("parentCollection")
            if not current:
                paths[key] = unicodedata.normalize("NFC", "/".join(reversed(names)))
        return paths

    def lookup_attachment_metadata(self, attachment_key: str) -> Optional[ZoteroMetadata]:
        """Look up an attachment KEY and, if present, its parentItem metadata."""
        attachment = self.get_item(attachment_key)
        if not attachment:
            return None
        data = attachment.get("data") or {}
        if not isinstance(data, Mapping):
            return None

        parent_key = (data.get("parentItem") or "").strip() or None
        if parent_key:
            parent = self.get_item(parent_key)
            if parent:
                return extract_metadata_from_item(parent, parent_key=parent_key)

        # Standalone attachment (no parentItem, or parent missing): use attachment metadata.
        meta = extract_metadata_from_item(attachment, parent_key=None)
        if meta.title and meta.title.lower().endswith(".pdf"):
            meta = replace(meta, title=meta.title[:-4].strip() or None)
        return meta
