"""Consumer of the v1 wiki audit record: checks wiki-linked evidence of a step result against it (#1037)."""

import datetime
import json
import re
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, model_validator
from typing import Literal


class StrictRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def _utc(value: str) -> bool:
    try:
        datetime.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
        return bool(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value))
    except ValueError:
        return False


class WikiHit(StrictRecord):
    rel_path: StrictStr
    title: StrictStr = Field(max_length=300)
    heading: StrictStr
    line_start: StrictInt = Field(ge=1)
    line_end: StrictInt = Field(ge=1)
    sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    mtime: StrictStr
    origin: dict[StrictStr, StrictStr] | None
    access_level: Literal["wiki_summary"]
    source_level: Literal["tertiary"]
    verified_against_primary: StrictBool
    freshness: Literal["ok", "stale", "source_missing", "disputed"]
    snippet_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    snippet_chars: StrictInt = Field(ge=0, le=20000)

    @model_validator(mode="after")
    def validate_hit(self):
        path = self.rel_path
        if (not path or "\\" in path or PurePosixPath(path).is_absolute()
                or any(part in {"", ".", ".."} for part in path.split("/"))
                or re.match(r"^[A-Za-z]:", path)):
            raise ValueError("invalid wiki relative path")
        if self.line_end < self.line_start or not _utc(self.mtime) or self.verified_against_primary:
            raise ValueError("invalid wiki range, mtime, or verification")
        if self.origin is not None:
            if len(self.origin) != 1:
                raise ValueError("invalid origin")
            key, value = next(iter(self.origin.items()))
            valid = (key == "doi" and bool(re.fullmatch(r"10\.\d{4,9}/\S+", value)) and value == value.lower()
                     or key == "pmid" and bool(re.fullmatch(r"[0-9]+", value))
                     or key == "url" and urlsplit(value).scheme == "https" and bool(urlsplit(value).netloc))
            if not valid:
                raise ValueError("invalid origin")
        if (self.origin is None) != (self.freshness == "source_missing") and self.freshness != "disputed":
            raise ValueError("origin and freshness disagree")
        return self

    @property
    def locator(self):
        return f"wiki:{self.rel_path}#L{self.line_start}-L{self.line_end}@{self.sha256[:12]}"


class WikiCall(StrictRecord):
    v: StrictInt
    ts: StrictStr
    tool: Literal["search", "read"]
    query_sha256: StrictStr | None
    hits: list[WikiHit] = Field(max_length=10)
    error: Literal["wiki_disabled", "root_problem", "index_failed", "not_found", "range_invalid"] | None = None

    @model_validator(mode="after")
    def validate_call(self):
        if self.v != 1 or not _utc(self.ts):
            raise ValueError("invalid version or timestamp")
        if self.tool == "search":
            if not self.query_sha256 or not re.fullmatch(r"[0-9a-f]{64}", self.query_sha256):
                raise ValueError("invalid search hash")
        elif self.query_sha256 is not None:
            raise ValueError("read query hash must be null")
        if self.tool == "search" and any(hit.snippet_chars > 600 for hit in self.hits):
            raise ValueError("search snippet exceeds producer limit")
        if self.error and self.hits or self.tool == "read" and not self.error and len(self.hits) != 1:
            raise ValueError("invalid hits for call")
        return self


def read_wiki_jsonl(text: str) -> list[WikiCall]:
    """Reject the whole record on malformed or unrecognized lines."""
    def unique_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    calls = []
    for line in text.splitlines():
        if not line.strip():
            continue
        raw = json.loads(line, object_pairs_hook=unique_pairs)
        if isinstance(raw, dict) and "error" in raw and raw["error"] is None:
            raise ValueError("error must be a string when present")
        calls.append(WikiCall.model_validate(raw))
    return calls


def resolve_locator(calls: list[WikiCall], locator: str) -> WikiHit:
    matches = [hit for call in calls for hit in call.hits if hit.locator == locator]
    if not matches:
        raise ValueError("wiki locator has no recorded hit")
    # A short hash collision or conflicting provenance is not a trustworthy match.
    if any(hit != matches[0] for hit in matches[1:]):
        raise ValueError("wiki locator has conflicting hits")
    return matches[0]
