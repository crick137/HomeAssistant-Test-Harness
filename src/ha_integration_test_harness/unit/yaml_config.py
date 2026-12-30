"""Selective loader for the parts of ``configuration.yaml`` the unit test environment reads.

Parses YAML with PyYAML only, resolving only the requested keys so unrelated missing includes
or secrets do not discard ``homeassistant:`` core settings or break ``rest_command`` stubs.
When ``secrets.yaml`` is absent at the configuration root, ``fakesecrets.yaml`` is used instead,
matching the integration test environment.
"""

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ..exceptions import HomeAssistantClientError

CORE_SETTING_KEYS = ("time_zone", "latitude", "longitude", "elevation", "unit_system")

_CONFIGURATION_FILE = "configuration.yaml"
_SECRETS_FILE = "secrets.yaml"
_FAKE_SECRETS_FILE = "fakesecrets.yaml"
_YAML_SUFFIXES = frozenset({".yaml", ".yml"})
_NULL_TAG = "tag:yaml.org,2002:null"
_STR_TAG = "tag:yaml.org,2002:str"
_SEQ_TAG = "tag:yaml.org,2002:seq"
_MERGE_TAG = "tag:yaml.org,2002:merge"


@dataclass(frozen=True)
class _NodeRef:
    """A parsed YAML node paired with the file and include stack it came from."""

    node: yaml.Node
    current_file: Path
    active_files: frozenset[Path]


@dataclass(frozen=True)
class _FileRef:
    """A YAML file deferred until a caller actually reads its key."""

    path: Path
    active_files: frozenset[Path]


_EntryRef = _NodeRef | _FileRef


class _ConfigLoader(yaml.SafeLoader):
    """``SafeLoader`` subclass that resolves Home Assistant tags for a single file context."""

    def __init__(
        self,
        stream: str,
        current_file: Path,
        config_root: Path,
        active_files: frozenset[Path],
        secrets_cache: dict[Path, dict[str, Any]],
    ) -> None:
        super().__init__(stream)
        self.current_file = current_file
        self.config_root = config_root
        self.active_files = active_files
        self.secrets_cache = secrets_cache


def _scalar_text(node: yaml.Node, current_file: Path) -> str:
    if not isinstance(node, yaml.ScalarNode):
        raise HomeAssistantClientError(f"{node.tag} in {current_file} expects a scalar value")
    return str(node.value)


def _ensure_within_root(path: Path, root: Path) -> Path:
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        raise HomeAssistantClientError(f"{path} escapes configuration root {root}")
    return resolved


def _compose_file(path: Path, root: Path, active_files: frozenset[Path]) -> tuple[yaml.Node | None, frozenset[Path]]:
    resolved = _ensure_within_root(path, root)
    if resolved in active_files:
        raise HomeAssistantClientError(f"Circular !include detected: {path}")
    try:
        text = resolved.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as e:
        raise HomeAssistantClientError(f"Could not read {path}: {e}") from e
    try:
        node: yaml.Node | None = yaml.compose(text, Loader=yaml.SafeLoader)
    except yaml.YAMLError as e:
        raise HomeAssistantClientError(f"Could not parse YAML in {path}: {e}") from e
    return node, active_files | {resolved}


def _find_yaml_files(directory: Path, root: Path) -> list[Path]:
    resolved_dir = _ensure_within_root(directory, root)
    if not resolved_dir.is_dir():
        raise HomeAssistantClientError(f"Include directory not found: {directory}")
    files: list[Path] = []
    for current_dir, dirs, filenames in resolved_dir.walk():
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d != "__pycache__")
        for filename in sorted(filenames):
            if filename.startswith(".") or filename in {_SECRETS_FILE, _FAKE_SECRETS_FILE}:
                continue
            candidate = current_dir / filename
            if candidate.suffix.lower() in _YAML_SUFFIXES:
                _ensure_within_root(candidate, root)
                files.append(candidate)
    return files


def _load_secrets_file(path: Path, root: Path, secrets_cache: dict[Path, dict[str, Any]]) -> dict[str, Any]:
    resolved = _ensure_within_root(path, root)
    if resolved in secrets_cache:
        return secrets_cache[resolved]
    try:
        text = resolved.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as e:
        raise HomeAssistantClientError(f"Could not read {path}: {e}") from e
    try:
        loaded = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise HomeAssistantClientError(f"Could not parse YAML in {path}: {e}") from e
    if loaded is None:
        result: dict[str, Any] = {}
    elif isinstance(loaded, dict):
        result = loaded
    else:
        raise HomeAssistantClientError(f"{path} must contain a YAML mapping")
    secrets_cache[resolved] = result
    return result


def _resolve_secret(name: str, current_file: Path, config_root: Path, secrets_cache: dict[Path, dict[str, Any]]) -> Any:
    root = config_root.resolve()
    folder = current_file.parent.resolve()
    if not folder.is_relative_to(root):
        raise HomeAssistantClientError(f"Cannot resolve secret {name!r} for {current_file}: directory escapes configuration root {root}")
    checked: list[Path] = []
    while True:
        if not folder.is_relative_to(root):
            break
        secret_file: Path | None = None
        if folder == root:
            real_secrets = folder / _SECRETS_FILE
            fake_secrets = folder / _FAKE_SECRETS_FILE
            # Check is_symlink() too so a broken symlink or directory secrets.yaml fails loudly instead of falling through.
            if real_secrets.is_symlink() or real_secrets.exists():
                secret_file = real_secrets
            elif fake_secrets.is_symlink() or fake_secrets.exists():
                secret_file = fake_secrets
        elif (candidate := folder / _SECRETS_FILE).is_symlink() or candidate.exists():
            secret_file = candidate

        if secret_file is not None:
            checked.append(secret_file)
            secrets = _load_secrets_file(secret_file, root, secrets_cache)
            if name in secrets:
                return secrets[name]

        if folder == root or folder == folder.parent:
            break
        folder = folder.parent

    if checked:
        paths = ", ".join(str(path) for path in checked)
        raise HomeAssistantClientError(f"Secret {name!r} not found in {paths}")
    raise HomeAssistantClientError(f"Secret {name!r} not found (no {_SECRETS_FILE} or {_FAKE_SECRETS_FILE} in {root})")


def _construct_node(
    node: yaml.Node,
    current_file: Path,
    config_root: Path,
    active_files: frozenset[Path],
    secrets_cache: dict[Path, dict[str, Any]],
) -> Any:
    loader = _ConfigLoader("", current_file, config_root, active_files, secrets_cache)
    try:
        return loader.construct_object(node, deep=True)
    except yaml.YAMLError as e:
        raise HomeAssistantClientError(f"Could not parse YAML in {current_file}: {e}") from e
    finally:
        loader.dispose()


def _load_file_value(
    path: Path,
    config_root: Path,
    active_files: frozenset[Path],
    secrets_cache: dict[Path, dict[str, Any]],
) -> Any:
    root, next_active = _compose_file(path, config_root, active_files)
    if root is None:
        return None
    return _construct_node(root, path, config_root, next_active, secrets_cache)


def _construct_secret(loader: _ConfigLoader, node: yaml.Node) -> Any:
    name = _scalar_text(node, loader.current_file)
    return _resolve_secret(name, loader.current_file, loader.config_root, loader.secrets_cache)


def _construct_include(loader: _ConfigLoader, node: yaml.Node) -> Any:
    target = loader.current_file.parent / _scalar_text(node, loader.current_file)
    return _load_file_value(target, loader.config_root, loader.active_files, loader.secrets_cache)


def _construct_include_dir_named(loader: _ConfigLoader, node: yaml.Node) -> dict[str, Any]:
    directory = loader.current_file.parent / _scalar_text(node, loader.current_file)
    result: dict[str, Any] = {}
    for file_path in _find_yaml_files(directory, loader.config_root):
        loaded = _load_file_value(file_path, loader.config_root, loader.active_files, loader.secrets_cache)
        if loaded is not None:
            result[file_path.stem] = loaded
    return result


def _construct_include_dir_merge_named(loader: _ConfigLoader, node: yaml.Node) -> dict[str, Any]:
    directory = loader.current_file.parent / _scalar_text(node, loader.current_file)
    result: dict[str, Any] = {}
    for file_path in _find_yaml_files(directory, loader.config_root):
        loaded = _load_file_value(file_path, loader.config_root, loader.active_files, loader.secrets_cache)
        if loaded is None:
            continue
        if not isinstance(loaded, dict):
            raise HomeAssistantClientError(f"{file_path} must contain a YAML mapping for !include_dir_merge_named")
        result.update(loaded)
    return result


def _construct_include_dir_list(loader: _ConfigLoader, node: yaml.Node) -> list[Any]:
    directory = loader.current_file.parent / _scalar_text(node, loader.current_file)
    result: list[Any] = []
    for file_path in _find_yaml_files(directory, loader.config_root):
        loaded = _load_file_value(file_path, loader.config_root, loader.active_files, loader.secrets_cache)
        if loaded is not None:
            result.append(loaded)
    return result


def _construct_include_dir_merge_list(loader: _ConfigLoader, node: yaml.Node) -> list[Any]:
    directory = loader.current_file.parent / _scalar_text(node, loader.current_file)
    result: list[Any] = []
    for file_path in _find_yaml_files(directory, loader.config_root):
        loaded = _load_file_value(file_path, loader.config_root, loader.active_files, loader.secrets_cache)
        if loaded is None:
            continue
        if not isinstance(loaded, list):
            raise HomeAssistantClientError(f"{file_path} must contain a YAML list for !include_dir_merge_list")
        result.extend(loaded)
    return result


def _construct_env_var(loader: _ConfigLoader, node: yaml.Node) -> str:
    parts = _scalar_text(node, loader.current_file).split(" ", 1)
    name = parts[0]
    if name in os.environ:
        return os.environ[name]
    if len(parts) > 1:
        return parts[1]
    raise HomeAssistantClientError(f"Environment variable {name!r} is not set (referenced in {loader.current_file})")


_ConfigLoader.add_constructor("!secret", _construct_secret)
_ConfigLoader.add_constructor("!include", _construct_include)
_ConfigLoader.add_constructor("!include_dir_named", _construct_include_dir_named)
_ConfigLoader.add_constructor("!include_dir_merge_named", _construct_include_dir_merge_named)
_ConfigLoader.add_constructor("!include_dir_list", _construct_include_dir_list)
_ConfigLoader.add_constructor("!include_dir_merge_list", _construct_include_dir_merge_list)
_ConfigLoader.add_constructor("!env_var", _construct_env_var)


def _resolve_ref(ref: _EntryRef, root: Path) -> tuple[yaml.Node | None, Path, frozenset[Path]]:
    if isinstance(ref, _FileRef):
        node, active = _compose_file(ref.path, root, ref.active_files)
        return node, ref.path, active
    return ref.node, ref.current_file, ref.active_files


def _construct_ref(ref: _EntryRef, config_root: Path, secrets_cache: dict[Path, dict[str, Any]]) -> Any:
    node, current_file, active_files = _resolve_ref(ref, config_root)
    if node is None:
        return None
    return _construct_node(node, current_file, config_root, active_files, secrets_cache)


def _mapping_nodes(
    node: yaml.Node,
    current_file: Path,
    config_root: Path,
    active_files: frozenset[Path],
    secrets_cache: dict[Path, dict[str, Any]],
    *,
    label: str | None = None,
    active_nodes: frozenset[int] = frozenset(),
) -> dict[str, _EntryRef]:
    node_id = id(node)
    if node_id in active_nodes:
        raise HomeAssistantClientError(f"Circular YAML merge key detected in {current_file}")
    next_nodes = active_nodes | {node_id}
    if node.tag == _NULL_TAG:
        return {}
    if node.tag == "!include":
        target = current_file.parent / _scalar_text(node, current_file)
        included, next_active = _compose_file(target, config_root, active_files)
        if included is None:
            return {}
        return _mapping_nodes(included, target, config_root, next_active, secrets_cache, label=label, active_nodes=next_nodes)
    if node.tag == "!include_dir_merge_named":
        directory = current_file.parent / _scalar_text(node, current_file)
        merged: dict[str, _EntryRef] = {}
        for file_path in _find_yaml_files(directory, config_root):
            file_node, next_active = _compose_file(file_path, config_root, active_files)
            if file_node is not None:
                merged.update(_mapping_nodes(file_node, file_path, config_root, next_active, secrets_cache, label=label, active_nodes=next_nodes))
        return merged
    if node.tag == "!include_dir_named":
        directory = current_file.parent / _scalar_text(node, current_file)
        return {file_path.stem: _FileRef(file_path, active_files) for file_path in _find_yaml_files(directory, config_root)}
    if isinstance(node, yaml.MappingNode):
        entries: dict[str, _EntryRef] = {}
        explicit: dict[str, _EntryRef] = {}
        merges: list[yaml.Node] = []
        for key_node, val_node in node.value:
            if key_node.tag == _MERGE_TAG:
                merges.append(val_node)
            elif isinstance(key_node, yaml.ScalarNode) and key_node.tag == _STR_TAG:
                explicit[key_node.value] = _NodeRef(val_node, current_file, active_files)
        for merge_node in reversed(merges):
            if merge_node.tag == _SEQ_TAG and isinstance(merge_node, yaml.SequenceNode):
                for item_node in reversed(merge_node.value):
                    entries.update(_mapping_nodes(item_node, current_file, config_root, active_files, secrets_cache, label=label, active_nodes=next_nodes))
            else:
                entries.update(_mapping_nodes(merge_node, current_file, config_root, active_files, secrets_cache, label=label, active_nodes=next_nodes))
        entries.update(explicit)
        return entries
    subject = f" for '{label}'" if label else ""
    raise HomeAssistantClientError(f"Expected a mapping{subject} in {current_file}, got {node.tag}")


def uses_fake_secrets(config_root: Path) -> bool:
    """Return True when root ``secrets.yaml`` is absent and root ``fakesecrets.yaml`` is present."""
    root = config_root.resolve()
    real_secrets = root / _SECRETS_FILE
    fake_secrets = root / _FAKE_SECRETS_FILE
    return not (real_secrets.is_symlink() or real_secrets.exists()) and (fake_secrets.is_symlink() or fake_secrets.exists())


def load_yaml_file(path: Path, config_root: Path) -> Any:
    """Load a YAML file inside ``config_root`` using Home Assistant tags and ``fakesecrets.yaml`` fallback.

    Raises:
        HomeAssistantClientError: If ``path`` escapes ``config_root`` or cannot be read or parsed.
    """
    return _load_file_value(path, config_root.resolve(), frozenset(), {})


def load_core_settings(config_root: Path) -> dict[str, Any]:
    """Read the ``homeassistant:`` settings that affect templates, ignoring unrelated config errors.

    Returns an empty dict when ``configuration.yaml`` is absent or defines none of the core settings.

    Raises:
        HomeAssistantClientError: If ``configuration.yaml`` or any of the core settings cannot be read.
    """
    root = config_root.resolve()
    configuration = root / _CONFIGURATION_FILE
    if not configuration.is_file():
        return {}
    secrets_cache: dict[Path, dict[str, Any]] = {}
    root_node, active_files = _compose_file(configuration, root, frozenset())
    if root_node is None:
        return {}
    top = _mapping_nodes(root_node, configuration, root, active_files, secrets_cache)
    ha_ref = top.get("homeassistant")
    if ha_ref is None:
        return {}
    ha_node, ha_file, ha_active = _resolve_ref(ha_ref, root)
    if ha_node is None:
        return {}
    ha_entries = _mapping_nodes(ha_node, ha_file, root, ha_active, secrets_cache, label="homeassistant")
    settings: dict[str, Any] = {}
    for key in CORE_SETTING_KEYS:
        if key in ha_entries:
            value = _construct_ref(ha_entries[key], root, secrets_cache)
            if value is not None:
                settings[key] = value
    return settings


def load_rest_command(config_root: Path, name: str) -> Any:
    """Read one ``rest_command`` definition from ``configuration.yaml``, ignoring unrelated config errors.

    Raises:
        HomeAssistantClientError: If ``configuration.yaml`` cannot be read, the command is not defined,
            or the command's own configuration cannot be resolved.
    """
    root = config_root.resolve()
    configuration = root / _CONFIGURATION_FILE
    if not configuration.is_file():
        raise HomeAssistantClientError(f"rest_command.{name} is not defined in {configuration}")
    secrets_cache: dict[Path, dict[str, Any]] = {}
    root_node, active_files = _compose_file(configuration, root, frozenset())
    if root_node is None:
        raise HomeAssistantClientError(f"rest_command.{name} is not defined in {configuration}")
    top = _mapping_nodes(root_node, configuration, root, active_files, secrets_cache)
    commands: dict[str, _EntryRef] = {}
    for key, ref in top.items():
        if key.split(" ")[0] == "rest_command":
            section_node, section_file, section_active = _resolve_ref(ref, root)
            if section_node is None:
                continue
            commands.update(_mapping_nodes(section_node, section_file, root, section_active, secrets_cache, label=key))
    if name not in commands:
        raise HomeAssistantClientError(f"rest_command.{name} is not defined in {configuration}")
    entry_ref = commands[name]
    value = _construct_ref(entry_ref, root, secrets_cache)
    if isinstance(entry_ref, _FileRef) and value is None:
        raise HomeAssistantClientError(f"rest_command.{name} is not defined in {configuration}")
    return value
