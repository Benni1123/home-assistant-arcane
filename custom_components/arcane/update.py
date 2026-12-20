"""Update entities for Arcane containers."""

from __future__ import annotations

from typing import Any
from urllib.parse import urljoin, urlparse

from homeassistant.components.update import UpdateEntity, UpdateEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.translation import async_get_translations

from .api import ArcaneApiError
from .const import DOMAIN
from .coordinator import ArcaneCoordinator
from .entity import ArcaneEntity, compose_project, container_device_info
from .storage import LOW_DISK_PERCENT


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry[ArcaneCoordinator],
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up an update entity for every discovered container."""
    coordinator = entry.runtime_data
    translations = await async_get_translations(
        hass, hass.config.language, "common", {DOMAIN}
    )
    warning_key = (
        "update_low_disk_with_cleanup"
        if coordinator.client.uses_api_v3
        else "update_low_disk"
    )
    disk_warning = translations[f"component.{DOMAIN}.common.{warning_key}"]
    known: set[str] = set()

    @callback
    def add_new_entities() -> None:
        keys = set(coordinator.data.containers) if coordinator.data else set()
        new_keys = sorted(keys - known)
        if not new_keys:
            return
        known.update(new_keys)
        async_add_entities(
            [ArcaneContainerUpdate(coordinator, key, disk_warning) for key in new_keys]
        )

    add_new_entities()
    entry.async_on_unload(coordinator.async_add_listener(add_new_entities))
    entry.async_on_unload(coordinator.async_add_forget_listener(known.difference_update))


def _short_digest(digest: str | None) -> str | None:
    if not digest:
        return None
    return str(digest).removeprefix("sha256:")[:12]


def _label(tag: str | None, digest: str | None) -> str | None:
    """Combine an image tag and a short digest into one comparable label."""
    if tag and digest:
        return f"{tag}@{digest}"
    return tag or digest


class ArcaneContainerUpdate(ArcaneEntity, UpdateEntity):
    """Represent the image update state of one Docker container."""

    _attr_supported_features = UpdateEntityFeature.INSTALL
    _attr_icon = "mdi:docker"

    def __init__(
        self, coordinator: ArcaneCoordinator, key: str, disk_warning: str
    ) -> None:
        super().__init__(coordinator)
        self._key = key
        self._disk_warning = disk_warning
        self._attr_unique_id = f"{coordinator.environment_id}_{key}_update"
        self._installing = False

        containers = coordinator.data.containers if coordinator.data else {}
        container = containers.get(key) or {}
        self._attr_device_info, self._attr_name = container_device_info(
            coordinator, key, container
        )

    @property
    def _container(self) -> dict[str, Any] | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.containers.get(self._key)

    @property
    def _update_info(self) -> dict[str, Any]:
        container = self._container or {}
        return container.get("updateInfo") or {}

    @property
    def available(self) -> bool:
        """Return whether the container still exists."""
        return super().available and self._container is not None

    @property
    def entity_picture(self) -> str | None:
        """Use Arcane's service icon metadata when available."""
        container = self._container or {}
        icon_url = container.get("iconLightUrl") or container.get("iconDarkUrl")
        if icon_url:
            icon_url = str(icon_url).strip()
            if urlparse(icon_url).scheme in ("http", "https"):
                return icon_url
            if icon_url.startswith("/"):
                return urljoin(f"{self.coordinator.client.base_url}/", icon_url)

        image = str(container.get("image", "")).lower()
        if "getarcaneapp/arcane" in image or self._key.lower() == "arcane":
            image_path = (
                "/api/app/images"
                if self.coordinator.client.uses_api_v3
                else "/api/app-images"
            )
            return (
                f"{self.coordinator.client.base_url}"
                f"{image_path}/pwa/icon-192x192.png"
            )
        return None

    @property
    def _is_digest_update(self) -> bool:
        """Use digests to distinguish updates without a distinct version."""
        info = self._update_info
        if not info.get("hasUpdate"):
            return False
        # A floating tag can change both digest and version. Arcane still
        # classifies that as a digest update.
        latest_version = info.get("latestVersion")
        return not latest_version or latest_version == info.get("currentVersion")

    @property
    def installed_version(self) -> str | None:
        """Return Arcane's current image version or digest."""
        container = self._container
        if container is None:
            return None
        info = self._update_info
        current_version = info.get("currentVersion") or None
        current_digest = _short_digest(info.get("currentDigest")) or _short_digest(
            container.get("imageId")
        )
        if self._is_digest_update:
            return _label(current_version, current_digest)
        return current_version or current_digest

    @property
    def latest_version(self) -> str | None:
        """Return the newest registry version or digest."""
        container = self._container
        if container is None:
            return None
        info = self._update_info
        if not info.get("hasUpdate"):
            return self.installed_version
        if self._is_digest_update:
            return _label(
                info.get("currentVersion") or None,
                _short_digest(info.get("latestDigest")),
            ) or self.installed_version
        return info.get("latestVersion") or self.installed_version

    @property
    def release_summary(self) -> str | None:
        """Show low disk space before the user attempts an available update."""
        if not self._update_info.get("hasUpdate"):
            return None
        percent = self.coordinator.data.storage.get("disk_percent")
        if percent is None or percent < LOW_DISK_PERCENT:
            return None
        return self._disk_warning.format(percent=percent)

    @property
    def in_progress(self) -> bool:
        """Return whether HA initiated an update for this container."""
        return self._installing

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose useful Arcane image details."""
        container = self._container or {}
        info = self._update_info
        return {
            "image": container.get("image"),
            "container_state": container.get("state"),
            "compose_project": compose_project(container) if container else None,
            "current_digest": info.get("currentDigest"),
            "latest_digest": info.get("latestDigest"),
            "update_type": info.get("updateType"),
            "last_checked": info.get("checkTime"),
            "arcane_error": info.get("error") or None,
        }

    async def async_install(
        self,
        version: str | None,
        backup: bool,
        **kwargs: Any,
    ) -> None:
        """Install the latest image using Arcane's update strategy."""
        self._installing = True
        self.async_write_ha_state()
        try:
            await self.coordinator.async_install_update(self._key)
        except ArcaneApiError as err:
            message = str(err).lower()
            if err.status != 507 and not any(
                detail in message
                for detail in ("no space left on device", "disk quota exceeded")
            ):
                raise HomeAssistantError(str(err)) from err
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key=(
                    "update_disk_full_with_cleanup"
                    if self.coordinator.client.uses_api_v3
                    else "update_disk_full"
                ),
            ) from err
        finally:
            self._installing = False
            self.async_write_ha_state()
