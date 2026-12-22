"""Searchable action choices, resolved within a single Donetick integration."""
from collections import Counter
from copy import copy

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.exceptions import HomeAssistantError

from .const import CONF_USER_MAPPING, DOMAIN


async def async_get_action_options(hass):
    """Return the dropdown choices per field, including private tasks (admin only)."""
    mapped = {user_id for entry_id in hass.data.get(DOMAIN, {})
              if (entry := hass.config_entries.async_get_entry(entry_id)) is not None
              for user_id in entry.data.get(CONF_USER_MAPPING, {})}
    users = [user for user in await hass.auth.async_get_users()
             if user.is_active and not user.system_generated and user.id in mapped]
    names = [user.name or user.id for user in users]
    ha_options = [
        {"value": user.id, "label": (user.name or user.id)
         if names.count(user.name or user.id) == 1 else f"{user.name or user.id} ({user.id})"}
        for user in sorted(users, key=lambda user: (user.name or user.id).casefold())
    ]
    tasks, members, integrations, assignees = [], [], [], []
    for entry_id, config in hass.data.get(DOMAIN, {}).items():
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None:
            continue
        reference = entry_id[-6:]
        if sum(key.endswith(reference) for key in hass.data[DOMAIN]) != 1:
            reference = entry_id
        label = f"{entry.title} ({reference})"
        integrations.append({"value": entry_id, "label": label})
        active_members = [member for member in config.get("circle_members", []) if member.is_active]
        usernames = {member.user_id: member.username for member in active_members}
        for member in active_members:
            value = f"{entry_id}/{member.username}"
            members.append({"value": value, "label": f"{member.username} · {label}"})
            name = (member.display_name or "").strip() or member.username
            assignees.append((value, name, member.username, label))
        for task in config["coordinator"].data or []:
            if not task.is_active:
                continue
            assignee = usernames.get(task.assigned_to, "Anyone" if task.assigned_to is None else f"User #{task.assigned_to}")
            project = f" · Project #{task.project_id}" if task.project_id is not None else ""
            task_label = f"#{task.id} · {assignee} · {task.name}{project} · {label}"
            # The searchable HA picker displays its stored value. Resolve the
            # number and integration suffix so renamed tasks still work.
            tasks.append({"value": task_label, "label": task_label})
    name_counts = Counter(
        (connection, name.casefold()) for _, name, _, connection in assignees
    )
    assignee_options = []
    for value, name, username, connection in assignees:
        if name_counts[connection, name.casefold()] > 1:
            name = f"{name} ({username})"
        if len(integrations) > 1:
            name = f"{name} · {connection}"
        assignee_options.append({"value": value, "label": name})
    options = {"task": tasks, "completed_by_ha_user": ha_options,
               "completed_by_username": members, "assigned_to_username": assignee_options,
               "config_entry_id": integrations}
    return {field: sorted(choices, key=lambda choice: choice["label"].casefold())
            for field, choices in options.items()}


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "donetick/action_options"})
@websocket_api.async_response
async def _ws_action_options(hass, connection, msg):
    """Serve the choices only to admins, instead of publishing them in the shared service schema."""
    connection.send_result(msg["id"], await async_get_action_options(hass))


async def async_setup_action_selectors(hass, entry):
    """Register the admin-only choices command once per HA process."""
    if not hass.data.setdefault("donetick_action_options_ws", False):
        websocket_api.async_register_command(hass, _ws_action_options)
        hass.data["donetick_action_options_ws"] = True


async def async_prepare_action_call(hass, call, resolve_entry):
    """Resolve selectors to legacy IDs before any action changes a task."""
    data = dict(call.data)
    if call.service != "create_task":
        if ("task" in data) == ("task_id" in data):
            raise HomeAssistantError("Choose either Task or Task ID, not both; one is required")
    performer_fields = ("completed_by", "completed_by_ha_user", "completed_by_username")
    if sum(field in data for field in performer_fields) > 1:
        raise HomeAssistantError("Choose only one completion performer: ID, HA user, or Donetick username")
    if "assigned_to" in data and "assigned_to_username" in data:
        raise HomeAssistantError("Choose either Assignee User ID or Assignee username, not both")

    scoped_entry = None
    for field in ("task", "completed_by_username", "assigned_to_username"):
        if field not in data:
            continue
        value = data[field]
        if field == "task" and value.startswith("#") and " · " in value and value.endswith(")") and " (" in value:
            task_id = value.split(" · ", 1)[0][1:]
            reference = value.rsplit(" (", 1)[1][:-1]
            entries = [key for key in hass.data.get(DOMAIN, {}) if key.endswith(reference)]
            if len(entries) != 1:
                raise HomeAssistantError("The task's integration is unavailable or ambiguous; choose the task again or use Task ID")
            value = f"{entries[0]}/{task_id}"
        if "/" in value:
            entry_id, value = value.split("/", 1)
            if scoped_entry is not None and entry_id != scoped_entry:
                raise HomeAssistantError("Task and username selections must use the same Donetick integration")
            scoped_entry = entry_id
        elif field == "task":
            raise HomeAssistantError("Choose a task from the picker or provide task_id")
        data[field] = value

    selector = data.get("config_entry_id")
    entry = await resolve_entry(hass, selector if selector is not None else scoped_entry)
    if entry is None:
        raise HomeAssistantError("No matching Donetick integration found")
    if scoped_entry is not None and scoped_entry != entry.entry_id:
        raise HomeAssistantError("The selected task or username belongs to a different Donetick integration")
    data["config_entry_id"] = entry.entry_id
    if "task" in data:
        try:
            task_id = int(data.pop("task"))
            if task_id < 1:
                raise ValueError
        except ValueError as err:
            raise HomeAssistantError("Invalid task selection; choose a task again") from err
        data["task_id"] = task_id

    username_fields = {"completed_by_username": "completed_by", "assigned_to_username": "assigned_to"}
    if any(field in data for field in username_fields):
        # Check current membership rather than trusting a cached dropdown.
        try:
            members = await hass.data[DOMAIN][entry.entry_id]["client"].async_get_circle_members()
        except Exception as err:
            raise HomeAssistantError("Unable to load current Donetick users; check the integration connection") from err
        for field, target in username_fields.items():
            if field not in data:
                continue
            username = data.pop(field)
            matches = [member for member in members if member.is_active and member.username == username]
            if len(matches) != 1:
                raise HomeAssistantError(f"Donetick username '{username}' is unavailable or ambiguous in this integration")
            data[target] = matches[0].user_id
    prepared = copy(call)
    prepared.data = data
    return prepared
