"""Warn about low Docker disk space and offer an environment-scoped cleanup."""

from __future__ import annotations

from functools import partial

import voluptuous as vol

from homeassistant.components.repairs import RepairsFlow
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResult, UnknownStep
from homeassistant.helpers import issue_registry as ir

from .api import ArcaneApiError
from .const import DOMAIN
from .coordinator import ArcaneCoordinator
from .storage import LOW_DISK_PERCENT, STANDARD_PRUNE_MODES, build_prune_request

ISSUE_PREFIX = "low_disk_"


@callback
def async_setup_storage_repair(
    hass: HomeAssistant, entry: ConfigEntry[ArcaneCoordinator]
) -> None:
    """Keep one repair warning per loaded Arcane environment."""
    coordinator = entry.runtime_data
    issue_id = f"{ISSUE_PREFIX}{entry.entry_id}"

    @callback
    def update_issue() -> None:
        if not coordinator.last_update_success:
            return
        percent = coordinator.data.storage.get("disk_percent")
        if percent is None:
            return
        if percent < LOW_DISK_PERCENT:
            ir.async_delete_issue(hass, DOMAIN, issue_id)
            return
        fixable = coordinator.client.uses_api_v3
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=fixable,
            severity=ir.IssueSeverity.WARNING,
            translation_key="low_disk" if fixable else "low_disk_manual",
            translation_placeholders={"instance": entry.title, "percent": str(percent)},
        )

    entry.async_on_unload(coordinator.async_add_listener(update_issue))
    entry.async_on_unload(partial(ir.async_delete_issue, hass, DOMAIN, issue_id))
    update_issue()


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, str | int | float | None] | None
) -> RepairsFlow:
    """Open the cleanup flow for the entry that raised the warning."""
    if not issue_id.startswith(ISSUE_PREFIX):
        raise UnknownStep
    return DiskCleanupFlow(issue_id.removeprefix(ISSUE_PREFIX))


class DiskCleanupFlow(RepairsFlow):
    """Run Arcane's standard cleanup only after explicit confirmation."""

    def __init__(self, entry_id: str) -> None:
        self._entry_id = entry_id

    async def async_step_init(
        self, user_input: dict[str, bool] | None = None
    ) -> FlowResult:
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if (
            entry is None
            or entry.domain != DOMAIN
            or entry.state is not ConfigEntryState.LOADED
            or not entry.runtime_data.client.uses_api_v3
        ):
            return self.async_abort(reason="instance_unavailable")

        coordinator = entry.runtime_data
        percent = coordinator.data.storage.get("disk_percent")
        if not coordinator.last_update_success or percent is None:
            return self.async_abort(reason="storage_unavailable")
        if percent < LOW_DISK_PERCENT:
            return self.async_abort(reason="no_longer_full")

        errors = {}
        if user_input is not None:
            if user_input.get("confirm") is not True:
                errors["confirm"] = "confirmation_required"
            else:
                request = build_prune_request(
                    {**STANDARD_PRUNE_MODES, "confirm": user_input["confirm"]}
                )
                try:
                    await coordinator.async_prune(request)
                except ArcaneApiError as err:
                    return self.async_abort(
                        reason="cleanup_failed", description_placeholders={"error": str(err)}
                    )
                # Submission alone does not resolve the warning. Keep it until
                # the coordinator measures disk usage below the threshold.
                return self.async_abort(reason="cleanup_submitted")

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema({vol.Required("confirm", default=False): bool}),
            errors=errors,
            description_placeholders={"instance": entry.title, "percent": str(percent)},
        )
