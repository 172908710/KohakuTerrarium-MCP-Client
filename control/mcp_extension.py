"""Add local Studio tools to the owned MCP app without changing installed packages."""
from __future__ import annotations

from contextlib import asynccontextmanager
from functools import wraps
from pathlib import Path

from mcp import types

from studio_control import StudioControl
from studio_full import StudioFull
from studio_streams import StudioStreams
from studio_io import StudioIO
from studio_delegation import StudioDelegation


def extend_app(app, config_path: Path):
    """Retain KT auth, workspace dispatch, lifespans and job ownership unchanged."""
    if getattr(app.state, "studio_control_enabled", False):
        return app
    endpoint = next(route.endpoint for route in app.routes if route.path == "/mcp")
    server = endpoint.manager.app
    native_list = server.request_handlers[types.ListToolsRequest]
    native_call = server.request_handlers[types.CallToolRequest]
    control = StudioControl(config_path)
    full = StudioFull(config_path)
    streams = StudioStreams(config_path, sanitizer=full._sanitize)
    io = StudioIO(config_path, sanitizer=full._sanitize)
    delegates = StudioDelegation(config_path, app, sanitizer=full._sanitize)
    providers = (control, full, streams, io, delegates)
    dispatch = {}
    for provider in providers:
        for name in provider.tool_names:
            if name in dispatch:
                raise RuntimeError("Duplicate independent Studio tool")
            dispatch[name] = provider

    original_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(owner):
        async with original_lifespan(owner):
            try:
                yield
            finally:
                # Closing streams happens while native runtime ownership is live;
                # no reader or terminal pump outlives the event loop.
                await streams.aclose()
                await io.aclose()
                await delegates.aclose()

    app.router.lifespan_context = lifespan

    @server.list_tools()
    async def list_tools():
        result = await native_list(types.ListToolsRequest(method="tools/list"))
        tools = list(result.root.tools)
        names = {tool.name for tool in tools}
        conflicts = (names & dispatch.keys()) - delegates.tool_names
        if conflicts:
            raise RuntimeError("Studio tool collides with an installed MCP tool")
        # Deliberately replace native delegation entry points so existing target
        # configurations cannot bypass dry-run, receipts or output protection.
        native_tools = [tool for tool in tools if tool.name not in delegates.tool_names]
        return native_tools + [tool for provider in providers for tool in provider.tools()]

    @server.call_tool()
    async def call_tool(name, arguments):
        if name in dispatch:
            return await dispatch[name].call(name, arguments or {})
        result = await native_call(types.CallToolRequest(
            method="tools/call",
            params=types.CallToolRequestParams(name=name, arguments=arguments or {}),
        ))
        if name in {"job_status", "job_wait"}:
            # Delegated jobs are still retrieved through the original runtime
            # owner; protect this alternate result path as well as history.
            data = result.root.model_dump(mode="json", exclude_none=True)
            return types.CallToolResult.model_validate(full._sanitize(data))
        return result.root

    server.instructions = (server.instructions or "") + (
        "\nFull native Studio control: use studio_operations to discover the pinned "
        "installed-version catalog, studio_operation_schema for one exact contract, "
        "studio_read for GET and studio_action for other HTTP methods. Studio tools "
        "do not take workspace_id except local delegation tools. Existing short "
        "session/goal tools remain compatible; new creation/configuration/topology "
        "capabilities are explicit studio_action operations. Every full-control "
        "mutation defaults to dry_run; use a stable request_id and check its receipt. "
        "Never replay uncertain outcomes with a new ID. Admission/HTTP response is "
        "not agent task completion. Native authentication, revisions and allowed "
        "actions remain authoritative. Do not paste secrets into chat; use local "
        "DPAPI secret references. Keep Studio running for silent authorization. "
        "studio_watch is bounded passive observation; studio_io owns bidirectional "
        "chat/input, UI replies, widgets and extension-owner subscriptions. Its app_update "
        "channel STARTS an update on open; never classify it as passive observation. Terminal/delegation/memory "
        "build actions are explicit and may start processes or consume model quota. "
        "A workspace is not an OS sandbox. No native authentication or Windows "
        "privilege escalation is performed."
    )
    app.state.studio_control_enabled = True
    app.state.studio_control_tool_names = tuple(sorted(dispatch))
    app.state.studio_control_providers = providers
    return app


def configure_factory(module, config_path: Path):
    if getattr(module, "_studio_control_factory_enabled", False):
        return
    native_factory = module.create_app

    @wraps(native_factory)
    def create_app(*args, **kwargs):
        return extend_app(native_factory(*args, **kwargs), config_path)

    module.create_app = create_app
    module._studio_control_factory_enabled = True
