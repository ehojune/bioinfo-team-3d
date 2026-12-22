"""Local settings. Unknown top-level v1 sections are ignored."""
import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

from .test_guard import guard_test_path

_load_config = yaml.safe_load
DEFAULT_CONFIG = "~/.labhq/labhq.yaml"


class CodexSettings(BaseModel):
    bin: str = "auto"
    model: str | None = None
    effort: str | None = None
    extra_args: list[str] = []
    env: dict[str, str] = {}
    timeout_s: int = Field(default=7200, gt=0)


class Paths(BaseModel):
    workspace_root: str = "~/.labhq/runs"
    state_dir: str = "~/.labhq/state"


class HarnessSettings(Paths):
    max_repairs: int = Field(default=1, ge=0, le=3)
    audit: bool = True


class RunnerSettings(Paths):
    reference_roots: list[str] = []
    reference_scan_max_entries: int = Field(default=20000, ge=1)
    reference_scan_max_depth: int = Field(default=16, ge=0)


class Budget(BaseModel):
    per_request_usd: float | None = Field(None, ge=0, allow_inf_nan=False)
    per_task_usd: float | None = Field(None, ge=0, allow_inf_nan=False)


class PolicySettings(BaseModel):
    private_paths: list[str] | None = None
    data_zones: list[dict] = []
    budget: Budget = Budget()

    @field_validator("data_zones")
    @classmethod
    def validate_zones(cls, zones):
        for zone in zones:
            if not isinstance(zone.get("path"), str) or not zone["path"].strip():
                raise ValueError("Missing data zone path")
            if zone.get("level", "restricted") not in ("public", "internal", "restricted"):
                raise ValueError("Unknown data zone level")
        return zones


class WikiSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    root: str | None = None
    external_model_allowed: bool = False
    extensions: list[Literal[".md", ".txt"]] = [".md", ".txt"]
    stale_days: int = Field(default=180, ge=1)
    max_files: int = Field(default=5000, ge=1, le=100000)
    max_file_bytes: int = Field(default=2_000_000, ge=1, le=16 * 1024 * 1024)

    @model_validator(mode="after")
    def enabled_needs_a_root(self) -> "WikiSettings":
        if self.enabled and not (self.root and self.root.strip()):
            raise ValueError("wiki.enabled needs wiki.root")
        return self


class Settings(BaseModel):
    model_config = ConfigDict(extra="ignore")
    codex: CodexSettings = CodexSettings()
    harness: HarnessSettings = HarnessSettings()
    runner: RunnerSettings = RunnerSettings()
    wiki: WikiSettings = WikiSettings()
    policy: PolicySettings = PolicySettings()
    config_path: str | None = Field(None, exclude=True)
    _legacy_private: list[str] = PrivateAttr(default_factory=list)

    def protect_legacy_paths(self, data):
        """Ignore old services but retain their configured secret and state locations."""
        locations = [
            ("gateway", "state_dir"),
            ("annot", "alphagenome_key_file"),
            ("github", "token_file"),
            ("literature", "institution_profile"),
            ("engines", "codex", "env", "CODEX_HOME"),
            ("engines", "claude_code", "env", "CLAUDE_CONFIG_DIR"),
        ]
        for keys in locations:
            value = data
            for key in keys:
                if not isinstance(value, dict):
                    break
                value = value.get(key)
            else:
                if isinstance(value, str) and value.strip():
                    self._legacy_private.append(value)

    @model_validator(mode="after")
    def legacy_paths(self):
        for key in ("workspace_root", "state_dir"):
            if key in self.harness.model_fields_set:
                setattr(self.runner, key, getattr(self.harness, key))
            elif key in self.runner.model_fields_set:
                setattr(self.harness, key, getattr(self.runner, key))
        return self

    def base_dir(self) -> Path:
        return Path(self.config_path).parent if self.config_path else Path.cwd()

    def path(self, p: str) -> Path:
        """Expand ~ and $VARS; relative paths are relative to the config file (or cwd)."""
        q = Path(os.path.expandvars(os.path.expanduser(p)))
        guard_test_path(q if q.is_absolute() else self.base_dir() / q)
        if q.is_absolute():
            return q
        return (self.base_dir() / q).resolve()

    @classmethod
    def load(cls, path: str | None = None) -> "Settings":
        path = path or os.environ.get("LABHQ_CONFIG")
        if not path:
            default = Path(DEFAULT_CONFIG).expanduser()
            guard_test_path(default)
            if default.exists():
                path = str(default)
        data: dict = {}
        if path:
            guard_test_path(Path(path))
        if path and not Path(path).is_file():
            raise FileNotFoundError(f"설정 파일이 없습니다: {path}")
        if path:
            data = _load_config(Path(path).read_text(encoding="utf-8")) or {}
        if not isinstance(data, dict):
            raise ValueError("Expected a YAML mapping")
        data.pop("config_path", None)
        s = cls.model_validate(data)
        s.protect_legacy_paths(data)
        if path:
            s.config_path = str(Path(path).resolve())
        return s
