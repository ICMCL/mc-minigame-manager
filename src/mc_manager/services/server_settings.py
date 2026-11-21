from collections.abc import Mapping, MutableMapping
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Final, cast

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from mc_manager.errors import ValidationError
from mc_manager.schemas import ServerSettings
from mc_manager.services.server_properties import update_server_properties

PROPERTY_NAMES: Final[dict[str, str]] = {
    "allow_flight": "allow-flight",
    "difficulty": "difficulty",
    "gamemode": "gamemode",
    "generate_structures": "generate-structures",
    "hardcore": "hardcore",
    "level_seed": "level-seed",
    "level_type": "level-type",
    "max_players": "max-players",
    "pvp": "pvp",
    "simulation_distance": "simulation-distance",
    "spawn_protection": "spawn-protection",
    "view_distance": "view-distance",
    "white_list": "white-list",
}


def server_settings_properties(
    settings: ServerSettings | Mapping[str, object],
) -> dict[str, str]:
    model = (
        settings
        if isinstance(settings, ServerSettings)
        else ServerSettings.model_validate(settings)
    )
    payload = model.model_dump(exclude_none=True, include=set(PROPERTY_NAMES))
    properties = {
        PROPERTY_NAMES[key]: str(value).lower() if isinstance(value, bool) else str(value)
        for key, value in payload.items()
    }
    properties.update(model.custom)
    return properties


def apply_server_settings(
    path: Path,
    settings: ServerSettings | Mapping[str, object],
    *,
    inherited: ServerSettings | Mapping[str, object] | None = None,
    forced: Mapping[str, str] | None = None,
) -> None:
    properties = server_settings_properties(settings)
    inherited_properties = server_settings_properties(inherited or {})
    update_server_properties(
        path,
        {**properties, **(forced or {})},
        remove=inherited_properties.keys() - properties.keys(),
    )


def set_connection_throttle(path: Path, milliseconds: int) -> None:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValidationError("invalid_bukkit_config", "bukkit.yml 必须为普通文件")

    yaml = YAML()
    yaml.preserve_quotes = True
    try:
        content = cast(object, yaml.load(path))  # pyright: ignore[reportUnknownMemberType]
    except FileNotFoundError:
        content = None
    except YAMLError as error:
        raise ValidationError("invalid_bukkit_config", "无效的 Bukkit YAML") from error

    document = _bukkit_mapping(content)
    settings = _bukkit_mapping(document.get("settings"))
    throttle = settings.get("connection-throttle")
    if isinstance(throttle, int) and not isinstance(throttle, bool) and throttle == milliseconds:
        return
    settings["connection-throttle"] = milliseconds
    document["settings"] = settings

    with TemporaryDirectory(dir=path.parent) as directory:
        temporary = Path(directory) / path.name
        yaml.dump(document, temporary)  # pyright: ignore[reportUnknownMemberType]
        temporary.replace(path)


def _bukkit_mapping(value: object) -> MutableMapping[str, object]:
    if value is None:
        return {}
    if not isinstance(value, MutableMapping):
        raise ValidationError("invalid_bukkit_config", "bukkit.yml 配置必须为键值映射")
    return cast(MutableMapping[str, object], value)