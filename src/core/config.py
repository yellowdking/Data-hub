"""Application configuration management for Data Hub.

Handles persistent JSON settings, recent database history, theme preferences,
companion-file extension filters, and custom rule paths.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .io_utils import DEFAULT_COMPANION_EXTENSIONS_LIST

APP_NAME = "Data Hub"
APP_DIR_NAME = "data-hub"

DEFAULT_COMPANION_EXTENSIONS: List[str] = list(DEFAULT_COMPANION_EXTENSIONS_LIST)

_VALID_THEMES = {"light", "dark", "system"}
_VALID_TABLE_DENSITIES = {"comfortable", "compact"}
_VALID_DUPLICATES_VIEW_MODES = {"flat", "grouped"}
_VALID_DEDUP_STRATEGIES = {
    "keep_earliest",
    "keep_latest",
    "keep_highest_tag_score",
    "keep_longest_name",
}
_DB_FILE_SUFFIXES = (".sqlite3", ".sqlite", ".db")
_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_INVALID_DB_FILENAME_CHARS = frozenset('<>:"/\\|?*')
_PATH_FIELDS = (
    "current_db_path",
    "custom_rules_path",
    "default_import_dir",
    "default_export_dir",
)


def get_app_base_dir() -> Path:
    """Return the application base directory (repository/container root)."""
    return Path(__file__).resolve().parent.parent.parent


def get_user_data_dir(app_dir_name: str = APP_DIR_NAME) -> Path:
    """Return a writable per-user data directory for configs, rules, and databases."""
    if os.name == "nt":
        appdata = os.environ.get("APPDATA") or os.environ.get("LOCALAPPDATA")
        if appdata:
            data_dir = Path(appdata) / app_dir_name
        else:
            data_dir = Path.home() / "AppData" / "Roaming" / app_dir_name
    else:
        xdg = os.environ.get("XDG_DATA_HOME")
        if xdg:
            data_dir = Path(xdg) / app_dir_name
        else:
            data_dir = Path.home() / ".local" / "share" / app_dir_name

    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def get_default_config_path(data_dir: Optional[Path] = None) -> Path:
    """Return the default ``config.json`` path."""
    root = Path(data_dir) if data_dir is not None else get_user_data_dir()
    return root / "config.json"


def get_default_db_path(data_dir: Optional[Path] = None) -> Path:
    """Return the default SQLite database file path."""
    root = Path(data_dir) if data_dir is not None else get_user_data_dir()
    db_dir = root / "databases"
    db_dir.mkdir(parents=True, exist_ok=True)
    return db_dir / "default.db"


def get_default_rules_path(data_dir: Optional[Path] = None) -> Path:
    """Return the default custom rules JSON file path."""
    root = Path(data_dir) if data_dir is not None else get_user_data_dir()
    root.mkdir(parents=True, exist_ok=True)
    return root / "custom_rules.json"


def normalize_extension(ext: str) -> str:
    """Normalize a file extension to lowercase with a leading dot."""
    cleaned = ext.strip().lower()
    if not cleaned:
        return ""
    if not cleaned.startswith("."):
        cleaned = f".{cleaned}"
    return cleaned


def _safe_int(
    value: Any,
    default: int,
    *,
    min_val: Optional[int] = None,
    max_val: Optional[int] = None,
) -> int:
    """Safely parse an integer field, rejecting booleans and non-finite values."""
    if value is None or isinstance(value, bool):
        parsed = default
    elif isinstance(value, float) and not math.isfinite(value):
        parsed = default
    else:
        try:
            parsed = int(value)
        except (TypeError, ValueError, OverflowError):
            parsed = default
    if min_val is not None and parsed < min_val:
        parsed = min_val
    if max_val is not None and parsed > max_val:
        parsed = max_val
    return parsed


def _safe_bool(value: Any, default: bool) -> bool:
    """Safely parse a boolean field with sensible string/numeric handling."""
    if isinstance(value, bool):
        return value
    if isinstance(value, float) and not math.isfinite(value):
        return default
    if isinstance(value, (int, float)):
        try:
            return bool(value)
        except (TypeError, ValueError, OverflowError):
            return default
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    return default


def _safe_str(value: Any, default: str = "") -> str:
    if isinstance(value, str):
        return value.strip()
    return default


@dataclass
class AppConfig:
    """Persistent application settings."""

    current_db_path: str = ""
    recent_db_paths: List[str] = field(default_factory=list)
    max_recent_dbs: int = 10
    theme: str = "light"
    table_density: str = "comfortable"
    ignore_companion_files: bool = True
    companion_extensions: List[str] = field(
        default_factory=lambda: list(DEFAULT_COMPANION_EXTENSIONS)
    )
    custom_rules_path: str = ""
    auto_backup: bool = True
    backup_keep_count: int = 5
    default_dedup_strategy: str = "keep_highest_tag_score"
    default_import_dir: str = ""
    default_export_dir: str = ""
    db_display_names: Dict[str, str] = field(default_factory=dict)
    duplicates_view_mode: str = "flat"
    show_advanced_fields: bool = False
    cd2_url: str = ""
    cd2_token: str = ""
    cd2_pending_dir: str = ""
    cd2_library_dir: str = ""
    cd2_library_synced_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        """Serialize configuration to a plain JSON-compatible dictionary."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AppConfig":
        """Create an ``AppConfig`` from a parsed JSON dictionary with per-field fallbacks."""
        if not isinstance(data, dict):
            return cls()

        raw_theme = _safe_str(data.get("theme"), "light").lower()
        theme = raw_theme if raw_theme in _VALID_THEMES else "light"

        raw_density = _safe_str(data.get("table_density"), "comfortable").lower()
        table_density = raw_density if raw_density in _VALID_TABLE_DENSITIES else "comfortable"

        raw_exts = data.get("companion_extensions")
        if isinstance(raw_exts, list):
            normalized_exts: List[str] = []
            seen: set[str] = set()
            for item in raw_exts:
                if not isinstance(item, str):
                    continue
                ext = normalize_extension(item)
                if ext and ext not in seen:
                    seen.add(ext)
                    normalized_exts.append(ext)
        else:
            normalized_exts = list(DEFAULT_COMPANION_EXTENSIONS)

        raw_recent = data.get("recent_db_paths")
        recent: List[str] = []
        if isinstance(raw_recent, list):
            seen_paths: set[str] = set()
            for item in raw_recent:
                if not isinstance(item, str):
                    continue
                path_str = item.strip()
                if path_str and path_str not in seen_paths:
                    seen_paths.add(path_str)
                    recent.append(path_str)

        max_recent = _safe_int(data.get("max_recent_dbs"), 10, min_val=1, max_val=50)
        backup_keep = _safe_int(data.get("backup_keep_count"), 5, min_val=1, max_val=50)

        raw_strategy = _safe_str(
            data.get("default_dedup_strategy"), "keep_highest_tag_score"
        )
        strategy = (
            raw_strategy
            if raw_strategy in _VALID_DEDUP_STRATEGIES
            else "keep_highest_tag_score"
        )

        raw_display_names = data.get("db_display_names")
        db_display_names: Dict[str, str] = {}
        if isinstance(raw_display_names, dict):
            for raw_path, raw_alias in raw_display_names.items():
                if not isinstance(raw_path, str) or not isinstance(raw_alias, str):
                    continue
                p_key = raw_path.strip()
                alias = raw_alias.strip()[:120]
                if p_key and alias:
                    db_display_names[p_key] = alias

        raw_dup_mode = _safe_str(data.get("duplicates_view_mode"), "flat").lower()
        dup_mode = (
            raw_dup_mode if raw_dup_mode in _VALID_DUPLICATES_VIEW_MODES else "flat"
        )

        return cls(
            current_db_path=_safe_str(data.get("current_db_path"), ""),
            recent_db_paths=recent[:max_recent],
            max_recent_dbs=max_recent,
            theme=theme,
            table_density=table_density,
            ignore_companion_files=_safe_bool(data.get("ignore_companion_files"), True),
            companion_extensions=normalized_exts,
            custom_rules_path=_safe_str(data.get("custom_rules_path"), ""),
            auto_backup=_safe_bool(data.get("auto_backup"), True),
            backup_keep_count=backup_keep,
            default_dedup_strategy=strategy,
            default_import_dir=_safe_str(data.get("default_import_dir"), ""),
            default_export_dir=_safe_str(data.get("default_export_dir"), ""),
            db_display_names=db_display_names,
            duplicates_view_mode=dup_mode,
            show_advanced_fields=_safe_bool(data.get("show_advanced_fields"), False),
            cd2_url=_safe_str(data.get("cd2_url"), ""),
            cd2_token=_safe_str(data.get("cd2_token"), ""),
            cd2_pending_dir=_safe_str(data.get("cd2_pending_dir"), ""),
            cd2_library_dir=_safe_str(data.get("cd2_library_dir"), ""),
            cd2_library_synced_at=_safe_str(data.get("cd2_library_synced_at"), ""),
        )


class ConfigManager:
    """Loads, updates, and atomically persists ``AppConfig`` as JSON."""

    def __init__(
        self,
        config_path: Optional[str | Path] = None,
        data_dir: Optional[str | Path] = None,
    ) -> None:
        if data_dir is not None:
            self._data_dir = Path(data_dir).expanduser().resolve()
            self._data_dir.mkdir(parents=True, exist_ok=True)
            self.config_path = (
                Path(config_path).expanduser().resolve()
                if config_path is not None
                else get_default_config_path(self._data_dir)
            )
        elif config_path is not None:
            self.config_path = Path(config_path).expanduser().resolve()
            self._data_dir = self.config_path.parent
            self._data_dir.mkdir(parents=True, exist_ok=True)
        else:
            self._data_dir = get_user_data_dir().resolve()
            self._data_dir.mkdir(parents=True, exist_ok=True)
            self.config_path = get_default_config_path(self._data_dir)

        self.config: AppConfig = self.load()

    @property
    def data_dir(self) -> Path:
        return self._data_dir

    def _resolve_stored_path(self, raw_path: str) -> str:
        """Resolve a stored path (converting relative paths against ``self._data_dir``)."""
        cleaned = str(raw_path or "").strip()
        if not cleaned or cleaned == ":memory:":
            return cleaned
        p = Path(cleaned)
        if not p.is_absolute():
            return str((self._data_dir / p).resolve())
        return cleaned

    def _resolve_config_paths(self, cfg: AppConfig) -> AppConfig:
        for attr in _PATH_FIELDS:
            val = getattr(cfg, attr, "")
            if val:
                setattr(cfg, attr, self._resolve_stored_path(val))
        if cfg.recent_db_paths:
            resolved_recent: List[str] = []
            seen: set[str] = set()
            for item in cfg.recent_db_paths:
                rp = self._resolve_stored_path(item)
                norm = os.path.normcase(rp)
                if rp and norm not in seen:
                    seen.add(norm)
                    resolved_recent.append(rp)
            cfg.recent_db_paths = resolved_recent[: cfg.max_recent_dbs]
        if cfg.db_display_names:
            resolved_names: Dict[str, str] = {}
            norm_to_key: Dict[str, str] = {}
            for raw_key, alias in cfg.db_display_names.items():
                rk = self._normalize_db_key(self._resolve_stored_path(raw_key))
                cleaned_alias = str(alias or "").strip()
                if not rk or rk == ":memory:" or not cleaned_alias:
                    continue
                norm = os.path.normcase(rk)
                if norm in norm_to_key:
                    resolved_names.pop(norm_to_key[norm], None)
                norm_to_key[norm] = rk
                resolved_names[rk] = cleaned_alias
            cfg.db_display_names = resolved_names
        return cfg

    def _apply_default_paths(self, cfg: AppConfig) -> AppConfig:
        if not cfg.current_db_path:
            cfg.current_db_path = str(get_default_db_path(self._data_dir))
        if not cfg.custom_rules_path:
            cfg.custom_rules_path = str(get_default_rules_path(self._data_dir))
        return cfg

    def load(self) -> AppConfig:
        """Load configuration from disk, recovering gracefully on corruption."""
        if not self.config_path.exists():
            cfg = self._apply_default_paths(AppConfig())
            self.config = cfg
            return cfg

        try:
            raw_text = self.config_path.read_text(encoding="utf-8")
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            corrupt_path = self.config_path.with_suffix(".corrupt.json")
            try:
                if self.config_path.exists():
                    os.replace(self.config_path, corrupt_path)
            except OSError:
                pass
            cfg = self._apply_default_paths(AppConfig())
            self.config = cfg
            return cfg
        except OSError:
            cfg = self._apply_default_paths(AppConfig())
            self.config = cfg
            return cfg

        cfg = AppConfig.from_dict(parsed)
        cfg = self._resolve_config_paths(cfg)
        cfg = self._apply_default_paths(cfg)
        self.config = cfg
        return cfg

    def save(self, config: Optional[AppConfig] = None) -> Path:
        """Atomically persist the configuration to disk using a unique temp file + fsync."""
        if config is not None:
            self.config = config
        self._apply_default_paths(self.config)
        self.config_path.parent.mkdir(parents=True, exist_ok=True)

        payload = json.dumps(self.config.to_dict(), ensure_ascii=False, indent=2)
        tmp_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(self.config_path.parent),
                prefix=f".{self.config_path.stem}_",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                tmp_file.write(payload)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.replace(tmp_path, self.config_path)
        except Exception:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
        return self.config_path

    def add_recent_db(self, db_path: str | Path, set_current: bool = True) -> List[str]:
        """Record a database path at the front of the recent list."""
        resolved = str(Path(db_path).resolve())
        norm_target = os.path.normcase(resolved)
        updated = [
            p for p in self.config.recent_db_paths if os.path.normcase(p) != norm_target
        ]
        updated.insert(0, resolved)
        self.config.recent_db_paths = updated[: self.config.max_recent_dbs]
        if set_current:
            self.config.current_db_path = resolved
        return list(self.config.recent_db_paths)

    def remove_recent_db(self, db_path: str | Path) -> List[str]:
        """Remove a database path from the recent list."""
        resolved = str(Path(db_path).resolve())
        norm_target = os.path.normcase(resolved)
        self.config.recent_db_paths = [
            p for p in self.config.recent_db_paths if os.path.normcase(p) != norm_target
        ]
        return list(self.config.recent_db_paths)

    def get_recent_dbs(self, existing_only: bool = False) -> List[str]:
        """Return recent database paths, optionally filtering out missing files."""
        if not existing_only:
            return list(self.config.recent_db_paths)
        return [p for p in self.config.recent_db_paths if Path(p).is_file()]

    def set_companion_extensions(self, extensions: Sequence[str]) -> List[str]:
        """Replace companion extensions with a deduplicated normalized list."""
        result: List[str] = []
        seen = set()
        for raw in extensions:
            ext = normalize_extension(raw)
            if ext and ext not in seen:
                seen.add(ext)
                result.append(ext)
        self.config.companion_extensions = result
        return list(result)

    def get_companion_extension_set(self) -> set[str]:
        """Return companion extensions as a lowercase set for fast lookup."""
        if not self.config.ignore_companion_files:
            return set()
        return {
            normalize_extension(ext)
            for ext in self.config.companion_extensions
            if normalize_extension(ext)
        }

    @staticmethod
    def _normalize_db_key(path: str | Path) -> str:
        raw = str(path or "").strip()
        if not raw or raw == ":memory:":
            return raw
        try:
            return str(Path(raw).expanduser().resolve())
        except OSError:
            return raw

    @staticmethod
    def _strip_single_db_suffix(name: str) -> str:
        cleaned = str(name or "").strip()
        low = cleaned.lower()
        for ext in _DB_FILE_SUFFIXES:
            if low.endswith(ext):
                return cleaned[: -len(ext)]
        return cleaned

    def get_managed_db_dir(self) -> Path:
        """Return the managed databases directory (``<data_dir>/databases``)."""
        return (self._data_dir / "databases").resolve()

    def is_managed_db_path(self, path: str | Path) -> bool:
        """Return True if ``path`` resides directly inside ``get_managed_db_dir()``."""
        raw = str(path or "").strip()
        if not raw or raw == ":memory:" or raw.startswith(("\\\\", "//")):
            return False
        try:
            resolved = Path(raw).expanduser().resolve()
        except OSError:
            return False
        if str(resolved).startswith(("\\\\", "//")):
            return False
        return os.path.normcase(str(resolved.parent)) == os.path.normcase(
            str(self.get_managed_db_dir())
        )

    def get_db_display_name(self, path: str | Path) -> str:
        """Return the human-facing display name for a database path."""
        raw = str(path or "").strip()
        if not raw:
            return ""
        if raw == ":memory:":
            return "内存数据库"
        resolved = self._normalize_db_key(raw)
        target_norm = os.path.normcase(resolved)
        for stored_key, alias in self.config.db_display_names.items():
            if os.path.normcase(self._normalize_db_key(stored_key)) == target_norm:
                cleaned = str(alias or "").strip()
                if cleaned:
                    return cleaned
        p = Path(resolved)
        if p.name.lower() == "default.db":
            return "默认总库"
        if p.suffix.lower() in _DB_FILE_SUFFIXES and p.stem:
            return p.stem
        return p.name or raw

    def set_db_display_name(self, path: str | Path, name: Optional[str]) -> None:
        """Set or clear a custom display alias for ``path`` using normcase matching."""
        resolved = self._normalize_db_key(path)
        if not resolved or resolved == ":memory:":
            return
        target_norm = os.path.normcase(resolved)
        to_remove = [
            k
            for k in self.config.db_display_names
            if os.path.normcase(self._normalize_db_key(k)) == target_norm
        ]
        for k in to_remove:
            self.config.db_display_names.pop(k, None)
        cleaned = str(name or "").strip()
        if cleaned:
            self.config.db_display_names[resolved] = cleaned[:120]

    def update_db_path_references(
        self,
        old_path: str | Path,
        new_path: str | Path,
        new_display_name: Optional[str] = None,
    ) -> None:
        """Update ``current_db_path``, ``recent_db_paths`` (preserving order), and aliases."""
        old_res = self._normalize_db_key(old_path)
        new_res = self._normalize_db_key(new_path)
        if not old_res or not new_res:
            return
        old_norm = os.path.normcase(old_res)

        if self.config.current_db_path:
            cur_norm = os.path.normcase(self._normalize_db_key(self.config.current_db_path))
            if cur_norm == old_norm:
                self.config.current_db_path = new_res

        updated_recent: List[str] = []
        seen_norms: set[str] = set()
        for item in self.config.recent_db_paths:
            item_norm = os.path.normcase(self._normalize_db_key(item))
            candidate = new_res if item_norm == old_norm else item
            cand_norm = os.path.normcase(self._normalize_db_key(candidate))
            if cand_norm not in seen_norms:
                seen_norms.add(cand_norm)
                updated_recent.append(candidate)
        self.config.recent_db_paths = updated_recent[: self.config.max_recent_dbs]

        old_alias: Optional[str] = None
        for k in list(self.config.db_display_names.keys()):
            if os.path.normcase(self._normalize_db_key(k)) == old_norm:
                val = self.config.db_display_names.pop(k, "").strip()
                if val:
                    old_alias = val

        if new_display_name is None:
            if old_alias:
                self.set_db_display_name(new_res, old_alias)
        else:
            self.set_db_display_name(new_res, new_display_name)

    @classmethod
    def sanitize_db_filename(cls, name: str) -> str:
        """Derive a safe database filename stem from user input."""
        stem = cls._strip_single_db_suffix(name)
        cleaned = "".join(
            "_" if (ord(ch) < 32 or ch in _INVALID_DB_FILENAME_CHARS) else ch
            for ch in stem
        )
        cleaned = cleaned.strip().rstrip(". ")
        if not cleaned or cleaned in (".", ".."):
            return ""
        if cleaned.split(".", 1)[0].rstrip(" ").upper() in _WINDOWS_RESERVED_NAMES:
            cleaned = f"db_{cleaned}"
        return cleaned[:120].rstrip(". ")

    @classmethod
    def validate_db_filename(cls, name: str) -> tuple[bool, str]:
        """Validate a user-supplied database name for safe filename creation."""
        raw = str(name or "").strip()
        if not raw:
            return False, "名称不能为空"
        stem = cls._strip_single_db_suffix(raw)
        if not stem:
            return False, "名称不能为空"
        if stem in (".", "..") or stem.endswith((".", " ")):
            return False, "名称不能以句点或空格结尾"
        if len(stem) > 120:
            return False, "名称长度不能超过 120 个字符"
        if any(ord(ch) < 32 or ch in _INVALID_DB_FILENAME_CHARS for ch in stem):
            return False, '名称不能包含 <>:"/\\|?* 或控制字符'
        if stem.split(".", 1)[0].rstrip(" ").upper() in _WINDOWS_RESERVED_NAMES:
            return False, "名称不能使用系统保留名称"
        return True, ""

    def reset_to_defaults(self) -> AppConfig:
        """Reset settings to factory defaults while keeping data_dir paths."""
        self.config = self._apply_default_paths(AppConfig())
        return self.config
