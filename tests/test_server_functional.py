"""Functional tests for the MCP server.

These tests call the server handlers directly (list_tools, call_tool)
to verify the full dispatch path works end-to-end, including argument
parsing, validation, and response formatting.
"""

import json
import re
import threading
from importlib import reload
from unittest.mock import AsyncMock, patch

import httpx
import pytest

import tp_mcp.server as server_module
from tp_mcp.auth import pin_person_id
from tp_mcp.client.http import APIResponse, TPClient
from tp_mcp.server import call_tool, list_tools
from tp_mcp.tools import auth_status
from tp_mcp.tools.workouts import tp_create_workout, tp_update_workout
from tp_mcp.write_switch import turn_writes_off, turn_writes_on


async def test_startup_reads_sha_before_server_run():
    loop_thread = threading.get_ident()

    def read_in_worker():
        assert threading.get_ident() != loop_thread

    async def check_startup(*args):
        read_sha.assert_called_once_with()

    with (
        patch.object(auth_status, "_read_git_sha", side_effect=read_in_worker) as read_sha,
        patch.object(server_module, "_validate_auth_on_startup"),
        patch.object(server_module, "stdio_server") as transport,
        patch.object(server_module.server, "run", side_effect=check_startup) as run,
    ):
        transport.return_value.__aenter__.return_value = (object(), object())
        await server_module.run_server_async()
        run.assert_awaited_once()


def _parse_result(text_contents: list) -> dict:
    """Extract the JSON dict from a call_tool response."""
    assert len(text_contents) == 1
    return json.loads(text_contents[0].text)


# ---------------------------------------------------------------------------
# list_tools
# ---------------------------------------------------------------------------


class TestListTools:
    """Verify which tools the server exposes."""

    def test_registers_only_ping_and_tool_handlers(self):
        assert {request.__name__ for request in server_module.server.request_handlers} == {
            "PingRequest",
            "ListToolsRequest",
            "CallToolRequest",
        }

    @pytest.mark.asyncio
    async def test_list_tools_returns_only_read_tools(self):
        expected = {
            "tp_analyze_workout",
            "tp_auth_status",
            "tp_download_workout_file",
            "tp_get_athlete_settings",
            "tp_get_atp",
            "tp_get_availability",
            "tp_get_equipment",
            "tp_get_events",
            "tp_get_fitness",
            "tp_get_focus_event",
            "tp_get_libraries",
            "tp_get_library_item",
            "tp_get_library_items",
            "tp_get_metrics",
            "tp_get_next_event",
            "tp_get_note",
            "tp_get_note_comments",
            "tp_get_notes",
            "tp_get_nutrition",
            "tp_get_peaks",
            "tp_get_pool_length_settings",
            "tp_get_profile",
            "tp_get_training_plan",
            "tp_get_training_plan_workouts",
            "tp_get_weekly_summary",
            "tp_get_workout",
            "tp_get_workout_comments",
            "tp_get_workout_prs",
            "tp_get_workout_types",
            "tp_get_workouts",
            "tp_list_athletes",
            "tp_list_training_plans",
            "tp_refresh_auth",
            "tp_validate_structure",
        }
        names = [tool.name for tool in await list_tools()]
        assert set(names) == server_module.READ_TOOLS == expected
        assert len(names) == len(expected)
        assert not any(
            name.startswith((
                "tp_create_", "tp_update_", "tp_delete_", "tp_copy_", "tp_schedule_", "tp_log_",
                "tp_pair_", "tp_unpair_", "tp_upload_", "tp_reorder_", "tp_add_",
            ))
            for name in server_module.READ_TOOLS
        )
        assert "tp_apply_training_plan" not in names

    @pytest.mark.asyncio
    async def test_listed_tools_never_point_to_a_tool_that_is_not_listed(self):
        hidden = {tool.name for tool in server_module.TOOLS} - server_module.READ_TOOLS
        for tool in await list_tools():
            words = set(re.findall(r"tp_\w+", (tool.description or "") + json.dumps(tool.inputSchema)))
            assert not words & hidden, tool.name

    @pytest.mark.asyncio
    async def test_write_environment_variable_does_not_enable_writes(self, monkeypatch):
        expected = server_module.READ_TOOLS
        try:
            with monkeypatch.context() as env:
                env.setenv("TP_MCP_WRITE", "1")
                module = reload(server_module)
                assert {tool.name for tool in await module.list_tools()} == module.READ_TOOLS == expected
        finally:
            reload(server_module)

    def test_all_tool_definitions_are_classified(self):
        defined = {tool.name for tool in server_module.TOOLS}
        write_tools = {
            "tp_add_note_comment",
            "tp_add_plan_workout_from_library",
            "tp_add_workout_comment",
            "tp_copy_plan_workout",
            "tp_copy_workout",
            "tp_create_availability",
            "tp_create_equipment",
            "tp_create_event",
            "tp_create_library",
            "tp_create_library_item",
            "tp_create_note",
            "tp_create_plan_workout",
            "tp_create_training_plan",
            "tp_create_workout",
            "tp_delete_availability",
            "tp_delete_equipment",
            "tp_delete_event",
            "tp_delete_library",
            "tp_delete_note",
            "tp_delete_plan_workout",
            "tp_delete_training_plan",
            "tp_delete_workout",
            "tp_delete_workout_file",
            "tp_log_metrics",
            "tp_pair_workout",
            "tp_reorder_workouts",
            "tp_schedule_library_workout",
            "tp_unpair_workout",
            "tp_update_equipment",
            "tp_update_event",
            "tp_update_ftp",
            "tp_update_hr_zones",
            "tp_update_library_item",
            "tp_update_note",
            "tp_update_nutrition",
            "tp_update_speed_zones",
            "tp_update_workout",
            "tp_upload_workout_file",
        }
        assert defined == server_module.READ_TOOLS | write_tools
        assert defined - server_module.READ_TOOLS == write_tools
        assert not any(
            name.startswith(("tp_get_", "tp_list_", "tp_analyze_", "tp_validate_"))
            for name in write_tools
        )

        guarded = {
            "tp_add_plan_workout_from_library", "tp_create_plan_workout", "tp_create_training_plan",
            "tp_delete_plan_workout", "tp_delete_training_plan",
        }
        assert server_module.GUARDED_ONLY_TOOLS == guarded
        assert server_module.WRITE_TOOLS == write_tools - guarded

    @pytest.mark.asyncio
    async def test_create_workout_schema_includes_new_fields(self):
        """The tp_create_workout schema should advertise optional structured_workout support."""
        tools = server_module.TOOLS
        cw = next(t for t in tools if t.name == "tp_create_workout")
        props = cw.inputSchema["properties"]
        assert "distance_km" in props
        assert "tss_planned" in props
        assert "structured_workout" in props
        assert "is_hidden" in props
        assert "distance_km" not in cw.inputSchema["required"]
        assert "tss_planned" not in cw.inputSchema["required"]
        assert "structured_workout" not in cw.inputSchema["required"]
        assert "is_hidden" not in cw.inputSchema["required"]
        assert props["is_hidden"]["default"] is False

    @pytest.mark.asyncio
    async def test_update_workout_schema_includes_structured_workout(self):
        tools = server_module.TOOLS
        uw = next(t for t in tools if t.name == "tp_update_workout")
        props = uw.inputSchema["properties"]
        assert "structure" in props
        assert "structured_workout" in props
        assert "is_hidden" in props

    @pytest.mark.asyncio
    async def test_workout_tools_schema_advertises_datetime_dates(self):
        """Create/update workout schemas should document datetime support."""
        tools = server_module.TOOLS
        create_tool = next(t for t in tools if t.name == "tp_create_workout")
        update_tool = next(t for t in tools if t.name == "tp_update_workout")

        assert (
            "YYYY-MM-DDTHH:MM:SS"
            in create_tool.inputSchema["properties"]["date"]["description"]
        )
        assert (
            "YYYY-MM-DDTHH:MM:SS"
            in update_tool.inputSchema["properties"]["date"]["description"]
        )


# ---------------------------------------------------------------------------
# call_tool: unknown tool
# ---------------------------------------------------------------------------


class TestUnknownTool:
    @pytest.mark.asyncio
    async def test_unknown_tool(self):
        result = _parse_result(await call_tool("nonexistent_tool", {}))
        assert result["isError"] is True
        assert result["error_code"] == "UNKNOWN_TOOL"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", sorted({tool.name for tool in server_module.TOOLS} - server_module.READ_TOOLS))
    async def test_write_tool_is_refused_without_calling_the_function(self, name):
        assert name in server_module._TOOL_HANDLERS
        handler = AsyncMock(return_value={"success": True})
        with patch.dict(server_module._TOOL_HANDLERS, {name: handler}):
            result = _parse_result(await server_module.call_tool(name, {}))

        assert result == {
            "isError": True,
            "error_code": "UNKNOWN_TOOL",
            "message": f"Unknown tool: {name}",
        }
        handler.assert_not_called()


class TestWriteSwitch:
    """Write tools: off by default, on only by this machine's switch."""

    @pytest.fixture(autouse=True)
    def _signed_in(self, monkeypatch):
        monkeypatch.delenv("TP_AUTH_COOKIE", raising=False)
        pin_person_id(9900010)

    @staticmethod
    async def start(monkeypatch):
        """Run the server's start-up, without a transport."""
        monkeypatch.setattr(server_module, "_switch_at_start", None)
        with (
            patch.object(auth_status, "_read_git_sha"),
            patch.object(server_module, "_validate_auth_on_startup"),
            patch.object(server_module, "stdio_server") as transport,
            patch.object(server_module.server, "run", new_callable=AsyncMock),
        ):
            transport.return_value.__aenter__.return_value = (object(), object())
            await server_module.run_server_async()

    @staticmethod
    async def call(name):
        handler = AsyncMock(return_value={"success": True})
        with patch.dict(server_module._TOOL_HANDLERS, {name: handler}):
            result = _parse_result(await server_module.call_tool(name, {"athlete": "9900001"}))
        assert handler.await_count == (0 if result.get("isError") else 1)
        return result

    @staticmethod
    async def listed():
        return {tool.name for tool in await server_module.list_tools()}

    async def test_a_new_machine_serves_read_tools_only(self, monkeypatch):
        await self.start(monkeypatch)
        assert await self.listed() == server_module.READ_TOOLS
        assert (await self.call("tp_delete_workout"))["error_code"] == "UNKNOWN_TOOL"
        assert (await self.call("tp_auth_status"))["write_tools"] == "off"

    async def test_the_switch_serves_every_write_tool_after_a_restart(self, monkeypatch):
        turn_writes_on()
        await self.start(monkeypatch)
        assert await self.listed() == server_module.READ_TOOLS | server_module.WRITE_TOOLS
        for name in sorted(server_module.WRITE_TOOLS):
            assert await self.call(name) == {"success": True}
        assert (await self.call("tp_auth_status"))["write_tools"] == "on"

    async def test_guarded_plan_tools_are_never_served(self, monkeypatch):
        turn_writes_on()
        await self.start(monkeypatch)
        for name in sorted(server_module.GUARDED_ONLY_TOOLS | {"tp_apply_training_plan"}):
            assert (await self.call(name))["error_code"] == "UNKNOWN_TOOL"

    async def test_turning_it_on_does_not_change_a_running_server(self, monkeypatch):
        await self.start(monkeypatch)
        turn_writes_on()
        assert await self.listed() == server_module.READ_TOOLS
        assert (await self.call("tp_create_workout"))["error_code"] == "UNKNOWN_TOOL"

    async def test_turning_it_off_stops_a_running_server(self, monkeypatch):
        turn_writes_on()
        await self.start(monkeypatch)
        turn_writes_off()
        assert await self.listed() == server_module.READ_TOOLS
        assert (await self.call("tp_create_workout"))["error_code"] == "UNKNOWN_TOOL"
        assert (await self.call("tp_auth_status"))["write_tools"] == "off"
        turn_writes_on()  # back on takes a restart
        assert await self.listed() == server_module.READ_TOOLS
        await self.start(monkeypatch)
        assert server_module.WRITE_TOOLS < await self.listed()

    async def test_off_and_on_again_between_calls_takes_a_restart(self, monkeypatch):
        turn_writes_on()
        await self.start(monkeypatch)
        turn_writes_off()
        turn_writes_on()
        assert await self.listed() == server_module.READ_TOOLS

    async def test_another_account_never_inherits_the_switch(self, monkeypatch):
        turn_writes_on()
        await self.start(monkeypatch)
        with monkeypatch.context() as env:
            env.setenv("TP_AUTH_COOKIE", "synthetic")
            assert await self.listed() == server_module.READ_TOOLS
        pin_person_id(9900020)
        assert await self.listed() == server_module.READ_TOOLS
        await self.start(monkeypatch)
        assert await self.listed() == server_module.READ_TOOLS
        turn_writes_on()  # for the new account: the running server still needs a restart
        assert await self.listed() == server_module.READ_TOOLS

    COACH = {
        "personId": 9900010, "email": "coach@example.com", "lastName": "Example",
        "athletes": [{"athleteId": 9900011, "email": "a@example.com", "lastName": "Example", "coachedBy": 9900010}],
    }
    SOLO = {"personId": 9900010, "email": "solo@example.com", "athletes": [
        {"athleteId": 9900012, "email": "solo@example.com", "coachedBy": 9900099},
    ]}

    @pytest.mark.parametrize(
        ("user", "athlete", "error"),
        [
            (COACH, None, "VALIDATION_ERROR"),
            (COACH, " ", "VALIDATION_ERROR"),
            (COACH, "9900011", None),
            (SOLO, None, None),
            ({"personId": 9900010, "athletes": []}, None, None),
            (None, None, "AUTH_INVALID"),
        ],
    )
    async def test_a_coachs_write_must_name_its_athlete(self, monkeypatch, user, athlete, error):
        turn_writes_on()
        await self.start(monkeypatch)
        monkeypatch.setattr(TPClient, "_get_user_data", AsyncMock(return_value=user))
        for name in sorted(server_module.WRITE_TOOLS):
            handler = AsyncMock(return_value={"success": True})
            arguments = {} if athlete is None else {"athlete": athlete}
            with patch.dict(server_module._TOOL_HANDLERS, {name: handler}):
                result = _parse_result(await server_module.call_tool(name, arguments))
            library = name in {
                "tp_create_library", "tp_create_library_item", "tp_delete_library", "tp_update_library_item",
            }
            assert result.get("error_code") == (None if library else error), name
            assert handler.await_count == (1 if library or error is None else 0), name

    def test_the_server_starts_with_writes_off(self):
        assert reload(server_module)._switch_at_start is None


async def test_read_tools_only_send_reads_and_query_posts(monkeypatch, mock_credential, tmp_path):
    excluded = {
        "tp_auth_status",  # Reads local credential storage and Git metadata.
        "tp_download_workout_file",  # Saves a binary file to the local filesystem.
        "tp_refresh_auth",  # Extracts browser cookies and writes local credential storage.
    }
    dates = {"start_date": "2026-01-05", "end_date": "2026-01-11"}
    workout = {"workout_id": "123"}
    plan = {"plan_id": 123}
    args_by_tool = {
        "tp_analyze_workout": workout,
        "tp_get_atp": dates,
        "tp_get_availability": dates,
        "tp_get_events": dates,
        "tp_get_fitness": dates,
        "tp_get_library_item": {"library_id": "123", "item_id": "456"},
        "tp_get_library_items": {"library_id": "123"},
        "tp_get_metrics": dates,
        "tp_get_note": {"note_id": "123"},
        "tp_get_note_comments": {"note_id": "123"},
        "tp_get_notes": dates,
        "tp_get_nutrition": dates,
        "tp_get_peaks": {"sport": "Bike", "pr_type": "power5sec", "days": 1},
        "tp_get_training_plan": plan,
        "tp_get_training_plan_workouts": plan,
        "tp_get_weekly_summary": {"week_of": dates["start_date"]},
        "tp_get_workout": workout,
        "tp_get_workout_comments": workout,
        "tp_get_workout_prs": workout,
        "tp_get_workouts": dates,
        "tp_validate_structure": {
            "structure": json.dumps({
                "steps": [{"name": "Steady", "duration_seconds": 60, "intensity_min": 75, "intensity_max": 75}],
            }),
        },
    }
    athlete_id = 9900001
    query_paths = {
        f"/fitness/v1/athletes/{athlete_id}/reporting/performancedata/2026-01-05/2026-01-11",
        "/workout-analysis/v2/analyze/summary",
        "/workout-analysis/v2/analyze/charts",
        "/workout-analysis/v2/analyze/laps",
    }
    requests = []

    def respond(request):
        path = request.url.path
        requests.append((request.method, path))
        body = {
            "/users/v3/token": {"success": True, "token": {"access_token": "synthetic_token"}},
            "/users/v3/user": {"user": {"personId": athlete_id}},
            "/plans/v1/plans/123": {"startDate": dates["start_date"], "dayCount": 7},
            "/exerciselibrary/v2/libraries/123/items": [{"exerciseLibraryItemId": 456}],
            f"/fitness/v1/athletes/{athlete_id}/settings": {"athleteId": athlete_id},
            f"/fitness/v6/athletes/{athlete_id}/workouts/123": {"workoutId": 123, "workoutDay": dates["start_date"]},
        }.get(path, {})
        return httpx.Response(200, json=body)

    async_client = httpx.AsyncClient
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: async_client(transport=transport, **kwargs))
    monkeypatch.setattr("tp_mcp.tools.analyze.ANALYSIS_DATA_DIR", tmp_path)
    monkeypatch.setattr("tp_mcp.client.http.MIN_REQUEST_INTERVAL", 0)
    for cache in ("_cached_athlete_id", "_cached_user_data", "_shared_token_cache", "_response_cache"):
        monkeypatch.setattr(TPClient, cache, None)

    for name in sorted(server_module.READ_TOOLS - excluded):
        TPClient._response_cache = None
        TPClient._cached_user_data = None
        start = len(requests)
        result = _parse_result(await call_tool(name, dict(args_by_tool.get(name, {}))))
        assert not result.get("isError"), (name, result)
        assert name == "tp_validate_structure" or requests[start:], name

    assert all(method in {"GET", "POST"} for method, _ in requests), requests
    assert {path for method, path in requests if method == "POST"} == query_paths

    # The three tools with local side effects: each name reaches its own function, and
    # the only one that calls the API sends reads alone.
    start = len(requests)
    monkeypatch.setattr("tp_mcp.tools.workout_files.FILE_DATA_DIR", tmp_path)
    download = await call_tool("tp_download_workout_file", {**workout, "file_id": "456"})
    assert _parse_result(download)["message"] == "Workout file downloaded successfully."
    assert requests[start:] and {method for method, _ in requests[start:]} == {"GET"}
    for name in ("tp_auth_status", "tp_refresh_auth"):
        own = AsyncMock(return_value={"tool": name})
        monkeypatch.setattr(server_module, name, own)
        assert _parse_result(await call_tool(name, {}))["tool"] == name
        own.assert_awaited_once()


# ---------------------------------------------------------------------------
# call_tool: tp_get_workouts  (validation only - no API)
# ---------------------------------------------------------------------------


class TestGetWorkoutsDispatch:
    """Test the server dispatch layer for tp_get_workouts."""

    @pytest.mark.asyncio
    async def test_invalid_date_format(self):
        result = _parse_result(
            await call_tool(
                "tp_get_workouts", {"start_date": "nope", "end_date": "2025-01-01"}
            )
        )
        assert result["isError"] is True
        assert result["error_code"] == "VALIDATION_ERROR"

    @pytest.mark.asyncio
    async def test_date_range_too_large(self):
        result = _parse_result(
            await call_tool(
                "tp_get_workouts",
                {"start_date": "2025-01-01", "end_date": "2025-12-01"},
            )
        )
        assert result["isError"] is True
        assert result["error_code"] == "VALIDATION_ERROR"
        assert "90" in result["message"]

    @pytest.mark.asyncio
    async def test_inverted_dates(self):
        result = _parse_result(
            await call_tool(
                "tp_get_workouts",
                {"start_date": "2025-02-01", "end_date": "2025-01-01"},
            )
        )
        assert result["isError"] is True
        assert result["error_code"] == "VALIDATION_ERROR"

    @pytest.mark.asyncio
    async def test_success_via_server(self, mock_api_responses):
        """Valid dates + mocked API should return workouts through the server layer."""
        workouts_response = APIResponse(
            success=True, data=mock_api_responses["workouts"]
        )

        with patch("tp_mcp.tools.workouts.TPClient") as mock_client:
            mock_instance = AsyncMock()
            mock_instance.ensure_athlete_id = AsyncMock(return_value=123)
            mock_instance.get = AsyncMock(return_value=workouts_response)
            mock_client.return_value.__aenter__.return_value = mock_instance

            result = _parse_result(
                await call_tool(
                    "tp_get_workouts",
                    {"start_date": "2025-01-08", "end_date": "2025-01-09"},
                )
            )

        assert result["count"] == 2
        assert len(result["workouts"]) == 2


# ---------------------------------------------------------------------------
# call_tool: tp_get_workout  (workout_id validation)
# ---------------------------------------------------------------------------


class TestGetWorkoutDispatch:
    """Test workout_id validation through server dispatch."""

    @pytest.mark.asyncio
    async def test_path_traversal_blocked(self):
        """workout_id like '../foo' must be rejected."""
        result = _parse_result(
            await call_tool("tp_get_workout", {"workout_id": "../etc/passwd"})
        )
        assert result["isError"] is True
        assert result["error_code"] == "VALIDATION_ERROR"

    @pytest.mark.asyncio
    async def test_negative_id_blocked(self):
        result = _parse_result(await call_tool("tp_get_workout", {"workout_id": "-1"}))
        assert result["isError"] is True
        assert result["error_code"] == "VALIDATION_ERROR"

    @pytest.mark.asyncio
    async def test_valid_id_reaches_api(self, mock_api_responses):
        workout_response = APIResponse(
            success=True, data=mock_api_responses["workout_detail"]
        )

        with patch("tp_mcp.tools.workouts.TPClient") as mock_client:
            mock_instance = AsyncMock()
            mock_instance.ensure_athlete_id = AsyncMock(return_value=123)
            mock_instance.get = AsyncMock(return_value=workout_response)
            mock_client.return_value.__aenter__.return_value = mock_instance

            result = _parse_result(
                await call_tool("tp_get_workout", {"workout_id": "1001"})
            )

        assert result["id"] == "1001"
        # Verify the URL used the validated integer, not the raw string
        call_args = mock_instance.get.call_args[0][0]
        assert "/workouts/1001" in call_args


# ---------------------------------------------------------------------------
# call_tool: tp_get_peaks  (validation)
# ---------------------------------------------------------------------------


class TestGetPeaksDispatch:
    @pytest.mark.asyncio
    async def test_invalid_pr_type(self):
        result = _parse_result(
            await call_tool("tp_get_peaks", {"sport": "Bike", "pr_type": "bogus"})
        )
        assert result["isError"] is True
        assert result["error_code"] == "VALIDATION_ERROR"
        assert "bogus" in result["message"]

    @pytest.mark.asyncio
    async def test_valid_pr_type(self):
        peaks_response = APIResponse(success=True, data=[])

        with patch("tp_mcp.tools.peaks.TPClient") as mock_client:
            mock_instance = AsyncMock()
            mock_instance.ensure_athlete_id = AsyncMock(return_value=123)
            mock_instance.get = AsyncMock(return_value=peaks_response)
            mock_client.return_value.__aenter__.return_value = mock_instance

            result = _parse_result(
                await call_tool(
                    "tp_get_peaks", {"sport": "Bike", "pr_type": "power20min"}
                )
            )

        assert result["records"] == []
        assert result["sport"] == "Bike"


# ---------------------------------------------------------------------------
# call_tool: tp_get_fitness  (validation)
# ---------------------------------------------------------------------------


class TestGetFitnessDispatch:
    @pytest.mark.asyncio
    async def test_days_zero_rejected(self):
        result = _parse_result(await call_tool("tp_get_fitness", {"days": 0}))
        assert result["isError"] is True
        assert result["error_code"] == "VALIDATION_ERROR"

    @pytest.mark.asyncio
    async def test_days_over_365_rejected(self):
        result = _parse_result(await call_tool("tp_get_fitness", {"days": 500}))
        assert result["isError"] is True
        assert result["error_code"] == "VALIDATION_ERROR"

    @pytest.mark.asyncio
    async def test_start_without_end_rejected(self):
        result = _parse_result(
            await call_tool("tp_get_fitness", {"start_date": "2025-01-01"})
        )
        assert result["isError"] is True
        assert result["error_code"] == "VALIDATION_ERROR"


# ---------------------------------------------------------------------------
# call_tool: tp_analyze_workout  (workout_id validation)
# ---------------------------------------------------------------------------


class TestAnalyzeWorkoutDispatch:
    @pytest.mark.asyncio
    async def test_non_numeric_id_rejected(self):
        result = _parse_result(
            await call_tool("tp_analyze_workout", {"workout_id": "abc"})
        )
        assert result["isError"] is True
        assert result["error_code"] == "VALIDATION_ERROR"


# ---------------------------------------------------------------------------
# Library calls: tp_create_workout
# ---------------------------------------------------------------------------


class TestCreateWorkoutLibrary:
    """Functional tests for tp_create_workout as a library call."""

    @pytest.mark.asyncio
    async def test_invalid_sport_rejected(self):
        result = await tp_create_workout(
            date_str="2026-01-10",
            sport="Hockey",
            title="Game",
            duration_minutes=60,
        )
        assert result["isError"] is True
        assert result["error_code"] == "VALIDATION_ERROR"

    @pytest.mark.asyncio
    async def test_empty_title_rejected(self):
        result = await tp_create_workout(
            date_str="2026-01-10",
            sport="Run",
            title="",
            duration_minutes=60,
        )
        assert result["isError"] is True
        assert result["error_code"] == "VALIDATION_ERROR"

    @pytest.mark.asyncio
    async def test_duration_zero_rejected(self):
        result = await tp_create_workout(
            date_str="2026-01-10",
            sport="Run",
            title="Test",
            duration_minutes=0,
        )
        assert result["isError"] is True
        assert result["error_code"] == "VALIDATION_ERROR"

    @pytest.mark.asyncio
    async def test_title_too_long_rejected(self):
        result = await tp_create_workout(
            date_str="2026-01-10",
            sport="Run",
            title="x" * 201,
            duration_minutes=60,
        )
        assert result["isError"] is True
        assert result["error_code"] == "VALIDATION_ERROR"

    @pytest.mark.asyncio
    async def test_success_without_optional_fields(self):
        """Basic create without distance_km / tss_planned."""
        create_response = APIResponse(
            success=True,
            data={
                "workoutId": 9001,
                "title": "Easy Run",
                "workoutDay": "2026-01-10T00:00:00",
            },
        )

        with patch("tp_mcp.tools.workouts.TPClient") as mock_client:
            mock_instance = AsyncMock()
            mock_instance.ensure_athlete_id = AsyncMock(return_value=9900001)
            mock_instance.post = AsyncMock(return_value=create_response)
            mock_client.return_value.__aenter__.return_value = mock_instance

            result = await tp_create_workout(
                date_str="2026-01-10",
                sport="Run",
                title="Easy Run",
                duration_minutes=45,
            )

        assert result["success"] is True
        assert result["workout_id"] == 9001
        payload = mock_instance.post.call_args[1]["json"]
        assert "distancePlanned" not in payload
        assert "tssPlanned" not in payload

    @pytest.mark.asyncio
    @pytest.mark.parametrize("is_hidden", [None, True, False])
    async def test_hidden_reaches_api_payload(self, is_hidden):
        """The public is_hidden argument should map to TrainingPeaks isHidden."""
        create_response = APIResponse(
            success=True,
            data={"workoutId": 9004, "title": "Hidden Run", "workoutDay": "2026-01-10T00:00:00"},
        )

        with patch("tp_mcp.tools.workouts.TPClient") as mock_client:
            mock_instance = AsyncMock()
            mock_instance.ensure_athlete_id = AsyncMock(return_value=9900001)
            mock_instance.post = AsyncMock(return_value=create_response)
            mock_client.return_value.__aenter__.return_value = mock_instance

            result = await tp_create_workout(
                date_str="2026-01-10",
                sport="Run",
                title="Hidden Run",
                duration_minutes=45,
                is_hidden=is_hidden,
            )

        assert result["success"] is True
        payload = mock_instance.post.call_args[1]["json"]
        if is_hidden is None:
            assert "isHidden" not in payload
        else:
            assert payload["isHidden"] is is_hidden

    @pytest.mark.asyncio
    async def test_datetime_date_reaches_api_payload(self):
        """Create should pass an explicit start time through the library function."""
        create_response = APIResponse(
            success=True,
            data={
                "workoutId": 9003,
                "title": "Evening Run",
                "workoutDay": "2026-01-10T00:00:00",
                "startTimePlanned": "2026-01-10T18:15:00",
            },
        )

        with patch("tp_mcp.tools.workouts.TPClient") as mock_client:
            mock_instance = AsyncMock()
            mock_instance.ensure_athlete_id = AsyncMock(return_value=9900001)
            mock_instance.post = AsyncMock(return_value=create_response)
            mock_client.return_value.__aenter__.return_value = mock_instance

            result = await tp_create_workout(
                date_str="2026-01-10T18:15:00",
                sport="Run",
                title="Evening Run",
                duration_minutes=45,
            )

        assert result["success"] is True
        assert result["date"] == "2026-01-10T18:15:00"
        payload = mock_instance.post.call_args[1]["json"]
        assert payload["workoutDay"] == "2026-01-10T00:00:00"
        assert payload["startTimePlanned"] == "2026-01-10T18:15:00"

    @pytest.mark.asyncio
    async def test_success_with_distance_and_tss(self):
        """Create with distance_km and tss_planned - verify they reach the API payload."""
        create_response = APIResponse(
            success=True,
            data={
                "workoutId": 9002,
                "title": "Long Ride",
                "workoutDay": "2026-02-01T00:00:00",
            },
        )

        with patch("tp_mcp.tools.workouts.TPClient") as mock_client:
            mock_instance = AsyncMock()
            mock_instance.ensure_athlete_id = AsyncMock(return_value=9900001)
            mock_instance.post = AsyncMock(return_value=create_response)
            mock_client.return_value.__aenter__.return_value = mock_instance

            result = await tp_create_workout(
                date_str="2026-02-01",
                sport="Bike",
                title="Long Ride",
                duration_minutes=240,
                description="Endurance ride with tempo intervals",
                distance_km=120.5,
                tss_planned=280.0,
            )

        assert result["success"] is True
        assert result["workout_id"] == 9002

        payload = mock_instance.post.call_args[1]["json"]
        assert payload["athleteId"] == 9900001
        assert payload["title"] == "Long Ride"
        assert payload["totalTimePlanned"] == 4.0  # 240 min -> 4 hours
        assert payload["distancePlanned"] == 120500.0  # 120.5 km -> metres
        assert payload["tssPlanned"] == 280.0
        assert payload["description"] == "Endurance ride with tempo intervals"
        assert payload["workoutDay"] == "2026-02-01T00:00:00"
        # Bike = (2, 2)
        assert payload["workoutTypeFamilyId"] == 2
        assert payload["workoutTypeValueId"] == 2

    @pytest.mark.asyncio
    async def test_negative_distance_rejected(self):
        result = await tp_create_workout(
            date_str="2026-01-10",
            sport="Run",
            title="Test",
            duration_minutes=60,
            distance_km=-5,
        )
        assert result["isError"] is True
        assert result["error_code"] == "VALIDATION_ERROR"


# ---------------------------------------------------------------------------
# Library calls: tp_update_workout
# ---------------------------------------------------------------------------


class TestUpdateWorkoutLibrary:
    """Functional tests for tp_update_workout as a library call."""

    @pytest.mark.asyncio
    async def test_datetime_date_reaches_api_payload(self):
        """Update should accept ISO datetime strings and preserve the time."""
        existing = {
            "workoutId": 1001,
            "workoutDay": "2026-04-13T00:00:00",
            "startTimePlanned": "2026-04-13T09:30:00",
            "title": "Original",
        }
        get_response = APIResponse(success=True, data=existing)
        put_response = APIResponse(success=True, data=None)

        with patch("tp_mcp.tools.workouts.TPClient") as mock_client:
            mock_instance = AsyncMock()
            mock_instance.ensure_athlete_id = AsyncMock(return_value=9900001)
            mock_instance.get = AsyncMock(return_value=get_response)
            mock_instance.put = AsyncMock(return_value=put_response)
            mock_client.return_value.__aenter__.return_value = mock_instance

            result = await tp_update_workout(
                workout_id="1001",
                date="2026-04-14T16:45:00",
                description="Kräftigung",
            )

        assert result["success"] is True
        payload = mock_instance.put.call_args[1]["json"]
        assert payload["workoutDay"] == "2026-04-14T00:00:00"
        assert payload["startTimePlanned"] == "2026-04-14T16:45:00"
        assert payload["description"] == "Kräftigung"

    @pytest.mark.asyncio
    async def test_negative_tss_rejected(self):
        result = await tp_create_workout(
            date_str="2026-01-10",
            sport="Run",
            title="Test",
            duration_minutes=60,
            tss_planned=-10,
        )
        assert result["isError"] is True
        assert result["error_code"] == "VALIDATION_ERROR"


# ---------------------------------------------------------------------------
# call_tool: catch-all error handler
# ---------------------------------------------------------------------------


class TestCatchAllErrorHandler:
    """Verify the server catch-all doesn't leak exception details."""

    @pytest.mark.asyncio
    async def test_internal_error_generic_message(self):
        """An unexpected exception should return generic message, not str(e)."""
        with patch(
            "tp_mcp.server.tp_get_profile",
            side_effect=RuntimeError("secret db password"),
        ):
            result = _parse_result(await call_tool("tp_get_profile", {}))

        assert result["isError"] is True
        assert result["error_code"] == "API_ERROR"
        assert "secret" not in result["message"]
        assert "password" not in result["message"]
        assert "internal error" in result["message"].lower()
