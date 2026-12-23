import asyncio
import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.encoders import jsonable_encoder

from app import main
from app import system_metrics
from app.models import LiveSystemMetricsResponse


class ParseProcMeminfoTest(unittest.TestCase):
    def test_used_is_total_minus_available(self) -> None:
        text = "MemTotal:        4106092544 kB\nMemFree:          500000 kB\nMemAvailable:    2000000 kB\n"
        used, total = system_metrics.parse_proc_meminfo(text)

        self.assertEqual(total, 4106092544 * 1024)
        self.assertEqual(used, (4106092544 - 2000000) * 1024)

    def test_missing_fields_do_not_raise(self) -> None:
        used, total = system_metrics.parse_proc_meminfo("SomeOtherField:   123 kB\n")

        self.assertEqual(used, 0)
        self.assertEqual(total, 0)


class ParseProcStatCpuLineTest(unittest.TestCase):
    def test_idle_and_total_from_aggregate_line(self) -> None:
        text = "cpu  100 0 50 800 20 0 0 0 0 0\ncpu0 50 0 25 400 10 0 0 0 0 0\n"

        idle, total = system_metrics.parse_proc_stat_cpu_line(text)

        self.assertEqual(idle, 800 + 20)
        self.assertEqual(total, 100 + 0 + 50 + 800 + 20)

    def test_missing_cpu_line_raises(self) -> None:
        with self.assertRaises(ValueError):
            system_metrics.parse_proc_stat_cpu_line("no cpu line here\n")

    def test_malformed_cpu_line_with_too_few_fields_raises(self) -> None:
        with self.assertRaises(ValueError):
            system_metrics.parse_proc_stat_cpu_line("cpu  100 0\n")


class ParseCpuStatUsageUsecTest(unittest.TestCase):
    def test_extracts_usage_usec(self) -> None:
        text = "usage_usec 1372963555\nuser_usec 1128528695\nsystem_usec 244434860\n"

        self.assertEqual(system_metrics.parse_cpu_stat_usage_usec(text), 1372963555)

    def test_missing_usage_usec_raises(self) -> None:
        with self.assertRaises(ValueError):
            system_metrics.parse_cpu_stat_usage_usec("user_usec 1\nsystem_usec 2\n")


class CollectLiveSystemMetricsLiveHostSmokeTest(unittest.IsolatedAsyncioTestCase):
    """Live-host smoke coverage only: exercises the real /proc, cgroup v2,
    and `docker inspect` code paths on whatever machine runs this suite.

    Implementation Review (closure) Must Fix 3: this module must pass in
    an environment with no Docker socket access and no ai-platform-*
    cgroups deployed at all -- so nothing here asserts that any specific
    CraftCore component actually succeeded. Every legitimate outcome
    (measured, or safely degraded to unavailable) is accepted; only an
    exception or an out-of-bounds value would fail these tests.
    CraftCoreCpuCalculationTest and CraftCoreAggregationTest below give
    the exact, deterministic coverage of the same arithmetic and of the
    success/partial/complete-failure branches, fully mocked and requiring
    no environment access whatsoever.
    """

    async def test_schema_and_value_bounds(self) -> None:
        response = await system_metrics.collect_live_system_metrics(cpu_sample_interval_seconds=0.05)

        self.assertIsInstance(response, LiveSystemMetricsResponse)
        self.assertTrue(response.generated_at)

        self.assertGreaterEqual(response.ram.craftcore_used_bytes, 0)
        self.assertGreaterEqual(response.ram.host_used_bytes, 0)
        self.assertGreater(response.ram.host_total_bytes, 0)
        self.assertLessEqual(response.ram.host_used_bytes, response.ram.host_total_bytes)

        self.assertGreaterEqual(response.cpu.craftcore_usage_percent, 0.0)
        self.assertLessEqual(response.cpu.craftcore_usage_percent, 100.0)
        self.assertGreaterEqual(response.cpu.host_usage_percent, 0.0)
        self.assertLessEqual(response.cpu.host_usage_percent, 100.0)

        self.assertGreaterEqual(response.disk.host_used_bytes, 0)
        self.assertGreater(response.disk.host_total_bytes, 0)
        self.assertLessEqual(response.disk.host_used_bytes, response.disk.host_total_bytes)

        # Whatever this machine could or could not measure, every reported
        # unavailable name must be one of the four ADR SS12 components --
        # never an exception, and never something outside that set.
        expected_names = set(system_metrics.CRAFTCORE_SYSTEMD_UNITS) | {system_metrics.CRAFTCORE_POSTGRES_CONTAINER}
        self.assertTrue(set(response.craftcore_components_unavailable).issubset(expected_names))

    async def test_fictitious_components_degrade_safely_regardless_of_docker_access(self) -> None:
        # Names that cannot exist on any machine -- this does not depend on
        # Docker socket access or on any specific systemd unit actually
        # being deployed. Whether `docker inspect` fails because the
        # binary is missing, the socket is unreachable, or the container
        # genuinely does not exist, the outcome must be identical: this
        # component is reported unavailable, not an exception.
        original_units = system_metrics.CRAFTCORE_SYSTEMD_UNITS
        original_container = system_metrics.CRAFTCORE_POSTGRES_CONTAINER
        try:
            system_metrics.CRAFTCORE_SYSTEMD_UNITS = ("nonexistent-unit-a.service", "nonexistent-unit-b.service")
            system_metrics.CRAFTCORE_POSTGRES_CONTAINER = "nonexistent-container-xyz"

            response = await system_metrics.collect_live_system_metrics(cpu_sample_interval_seconds=0.05)

            self.assertEqual(response.ram.craftcore_used_bytes, 0)
            self.assertEqual(response.cpu.craftcore_usage_percent, 0.0)
            self.assertEqual(
                set(response.craftcore_components_unavailable),
                {"nonexistent-unit-a.service", "nonexistent-unit-b.service", "nonexistent-container-xyz"},
            )
            # Host figures must remain unaffected by CraftCore component failures.
            self.assertGreater(response.ram.host_total_bytes, 0)
            self.assertGreater(response.disk.host_total_bytes, 0)
        finally:
            system_metrics.CRAFTCORE_SYSTEMD_UNITS = original_units
            system_metrics.CRAFTCORE_POSTGRES_CONTAINER = original_container


class ResolveDockerContainerCgroupPathLiveHostSmokeTest(unittest.IsolatedAsyncioTestCase):
    """Live-host smoke coverage only. Implementation Review (closure) Must
    Fix 3: a fictitious container name must resolve to None the same way
    whether Docker is unreachable, unauthorized, or the container simply
    does not exist -- this does not require Docker socket access to pass.
    DockerInspectSubprocessTest below adds isolated, mock-based coverage
    of every branch, including the success path and the Must Fix 1
    timeout/ProcessLookupError cleanup path, none of which need Docker
    access either.
    """

    async def test_unknown_container_returns_none(self) -> None:
        path = await system_metrics.resolve_docker_container_cgroup_path("nonexistent-container-xyz")

        self.assertIsNone(path)


class LiveSystemMetricsEndpointTest(unittest.IsolatedAsyncioTestCase):
    async def test_endpoint_returns_live_system_metrics_response(self) -> None:
        response = await main.get_live_system_metrics()

        self.assertIsInstance(response, LiveSystemMetricsResponse)


# -- Implementation Review Must Fix 4: isolated, mock-based coverage -------
#
# Everything below patches system_metrics' own read/subprocess functions
# directly, so it is fully deterministic and independent of whatever the
# host machine actually reports -- unlike the live-host tests above.


def _patched_collect_environment(
    *,
    component_paths: dict[str, str | None],
    memory_by_path: dict[str, object],
    cpu_usec_by_path: dict[str, list[object]],
    host_cpu_ticks: list[object],
    monotonic_values: list[float],
    cpu_count: int,
    host_memory: tuple[int, int] = (0, 1),
    host_disk: tuple[int, int] = (0, 1),
) -> ExitStack:
    """Patches every I/O boundary collect_live_system_metrics() touches
    (component resolution, cgroup reads, /proc/stat, wall-clock, cpu_count,
    host memory/disk, and asyncio.sleep) so its arithmetic can be exercised
    with exact, hand-picked inputs and asserted against exact outputs."""
    stack = ExitStack()

    async def fake_component_paths() -> dict[str, str | None]:
        return dict(component_paths)

    def fake_memory_reader(path: str) -> int:
        value = memory_by_path[path]
        if isinstance(value, Exception):
            raise value
        return value  # type: ignore[return-value]

    cpu_queues = {path: list(values) for path, values in cpu_usec_by_path.items()}

    def fake_cpu_reader(path: str) -> int:
        value = cpu_queues[path].pop(0)
        if isinstance(value, Exception):
            raise value
        return value  # type: ignore[return-value]

    stack.enter_context(
        patch("app.system_metrics._craftcore_component_cgroup_paths", side_effect=fake_component_paths)
    )
    stack.enter_context(patch("app.system_metrics.read_cgroup_memory_current", side_effect=fake_memory_reader))
    stack.enter_context(patch("app.system_metrics.read_cgroup_cpu_usage_usec", side_effect=fake_cpu_reader))
    stack.enter_context(patch("app.system_metrics.read_host_cpu_ticks", side_effect=list(host_cpu_ticks)))
    stack.enter_context(patch("app.system_metrics.time.monotonic", side_effect=list(monotonic_values)))
    stack.enter_context(patch("app.system_metrics.os.cpu_count", return_value=cpu_count))
    stack.enter_context(patch("app.system_metrics.read_host_memory", return_value=host_memory))
    stack.enter_context(patch("app.system_metrics.read_host_disk", return_value=host_disk))
    stack.enter_context(patch("app.system_metrics.asyncio.sleep", new=AsyncMock()))
    return stack


class CraftCoreCpuCalculationTest(unittest.IsolatedAsyncioTestCase):
    async def test_single_component_cpu_delta_normalized_to_host_capacity(self) -> None:
        with _patched_collect_environment(
            component_paths={"unit-a.service": "/fake/unit-a"},
            memory_by_path={"/fake/unit-a": 500_000_000},
            cpu_usec_by_path={"/fake/unit-a": [1_000_000, 1_200_000]},
            host_cpu_ticks=[(0, 0), (0, 0)],
            monotonic_values=[0.0, 0.2],
            cpu_count=4,
        ):
            response = await system_metrics.collect_live_system_metrics(cpu_sample_interval_seconds=0.01)

        # delta = 200_000 usec over a 200_000 usec wall interval == one full
        # core continuously busy; normalized against a 4-core host that is
        # exactly 25% of total capacity.
        self.assertEqual(response.cpu.craftcore_usage_percent, 25.0)
        self.assertEqual(response.ram.craftcore_used_bytes, 500_000_000)
        self.assertEqual(response.craftcore_components_unavailable, [])

    async def test_normalization_scales_with_host_cpu_count(self) -> None:
        for cpu_count, expected_percent in ((1, 100.0), (8, 12.5)):
            with self.subTest(cpu_count=cpu_count):
                with _patched_collect_environment(
                    component_paths={"unit-a.service": "/fake/unit-a"},
                    memory_by_path={"/fake/unit-a": 0},
                    cpu_usec_by_path={"/fake/unit-a": [1_000_000, 1_200_000]},
                    host_cpu_ticks=[(0, 0), (0, 0)],
                    monotonic_values=[0.0, 0.2],
                    cpu_count=cpu_count,
                ):
                    response = await system_metrics.collect_live_system_metrics(cpu_sample_interval_seconds=0.01)

                self.assertEqual(response.cpu.craftcore_usage_percent, expected_percent)

    async def test_negative_or_reset_cpu_counter_is_clamped_to_zero(self) -> None:
        # A cgroup's usage_usec counter going backwards (recreated cgroup,
        # measurement race) must not produce a negative CPU contribution.
        with _patched_collect_environment(
            component_paths={"unit-a.service": "/fake/unit-a"},
            memory_by_path={"/fake/unit-a": 0},
            cpu_usec_by_path={"/fake/unit-a": [2_000_000, 1_000_000]},
            host_cpu_ticks=[(0, 0), (0, 0)],
            monotonic_values=[0.0, 0.2],
            cpu_count=4,
        ):
            response = await system_metrics.collect_live_system_metrics(cpu_sample_interval_seconds=0.01)

        self.assertEqual(response.cpu.craftcore_usage_percent, 0.0)
        self.assertEqual(response.craftcore_components_unavailable, [])

    async def test_host_cpu_delta_calculation(self) -> None:
        with _patched_collect_environment(
            component_paths={},
            memory_by_path={},
            cpu_usec_by_path={},
            host_cpu_ticks=[(100, 1000), (150, 1500)],
            monotonic_values=[0.0, 0.2],
            cpu_count=4,
        ):
            response = await system_metrics.collect_live_system_metrics(cpu_sample_interval_seconds=0.01)

        # idle_delta=50, total_delta=500 -> (1 - 50/500) * 100 == 90%.
        self.assertEqual(response.cpu.host_usage_percent, 90.0)
        self.assertEqual(response.cpu.craftcore_usage_percent, 0.0)

    async def test_zero_host_total_delta_reports_zero_percent_without_dividing_by_zero(self) -> None:
        with _patched_collect_environment(
            component_paths={},
            memory_by_path={},
            cpu_usec_by_path={},
            host_cpu_ticks=[(100, 1000), (100, 1000)],
            monotonic_values=[0.0, 0.2],
            cpu_count=4,
        ):
            response = await system_metrics.collect_live_system_metrics(cpu_sample_interval_seconds=0.01)

        self.assertEqual(response.cpu.host_usage_percent, 0.0)

    async def test_malformed_host_cpu_stat_propagates_rather_than_silently_zeroing(self) -> None:
        # Host /proc/stat failing is a different failure class from a
        # CraftCore component being unavailable (ADR SS11's per-component
        # degradation contract is scoped to the four named components, not
        # to the host's own /proc availability) -- this pins that boundary.
        with _patched_collect_environment(
            component_paths={},
            memory_by_path={},
            cpu_usec_by_path={},
            host_cpu_ticks=[ValueError("cpu line not present in /proc/stat")],
            monotonic_values=[0.0, 0.2],
            cpu_count=4,
        ):
            with self.assertRaises(ValueError):
                await system_metrics.collect_live_system_metrics(cpu_sample_interval_seconds=0.01)

    async def test_failure_on_second_cpu_read_excludes_component_from_delta_but_keeps_its_ram(self) -> None:
        with _patched_collect_environment(
            component_paths={"unit-a.service": "/fake/unit-a"},
            memory_by_path={"/fake/unit-a": 42},
            cpu_usec_by_path={"/fake/unit-a": [1_000_000, OSError("gone")]},
            host_cpu_ticks=[(0, 0), (0, 0)],
            monotonic_values=[0.0, 0.2],
            cpu_count=4,
        ):
            response = await system_metrics.collect_live_system_metrics(cpu_sample_interval_seconds=0.01)

        # RAM was already measured successfully before the second CPU read
        # failed, so it still counts -- but the component contributes
        # nothing to the CPU delta and is reported unavailable. This is
        # exactly the partial state the frontend's craftcore_components_
        # unavailable handling (Must Fix 2) exists to surface.
        self.assertEqual(response.ram.craftcore_used_bytes, 42)
        self.assertEqual(response.cpu.craftcore_usage_percent, 0.0)
        self.assertEqual(response.craftcore_components_unavailable, ["unit-a.service"])


class CraftCoreAggregationTest(unittest.IsolatedAsyncioTestCase):
    async def test_exact_partial_component_aggregation(self) -> None:
        with _patched_collect_environment(
            component_paths={
                "a.service": "/fake/a",
                "b.service": "/fake/b",
                "c.service": None,
                "postgres": "/fake/postgres",
            },
            memory_by_path={
                "/fake/a": 100_000_000,
                "/fake/b": 200_000_000,
                "/fake/postgres": OSError("no such file"),
            },
            cpu_usec_by_path={
                "/fake/a": [500_000, 600_000],
                "/fake/b": [1_000_000, 1_300_000],
            },
            host_cpu_ticks=[(0, 0), (0, 0)],
            monotonic_values=[0.0, 0.2],
            cpu_count=4,
        ):
            response = await system_metrics.collect_live_system_metrics(cpu_sample_interval_seconds=0.01)

        self.assertEqual(response.ram.craftcore_used_bytes, 300_000_000)
        # delta = (600_000-500_000) + (1_300_000-1_000_000) = 400_000 usec
        # over a 200_000 usec wall interval, normalized by 4 cores -> 50%.
        self.assertEqual(response.cpu.craftcore_usage_percent, 50.0)
        self.assertEqual(response.craftcore_components_unavailable, ["c.service", "postgres"])

    async def test_complete_component_unavailability(self) -> None:
        with _patched_collect_environment(
            component_paths={"a.service": None, "b.service": None, "c.service": None, "postgres": None},
            memory_by_path={},
            cpu_usec_by_path={},
            host_cpu_ticks=[(0, 0), (0, 0)],
            monotonic_values=[0.0, 0.2],
            cpu_count=4,
            host_memory=(1_000, 4_000),
            host_disk=(2_000, 8_000),
        ):
            response = await system_metrics.collect_live_system_metrics(cpu_sample_interval_seconds=0.01)

        self.assertEqual(response.ram.craftcore_used_bytes, 0)
        self.assertEqual(response.cpu.craftcore_usage_percent, 0.0)
        self.assertEqual(
            response.craftcore_components_unavailable,
            ["a.service", "b.service", "c.service", "postgres"],
        )
        # Host figures must still be reported even when every CraftCore
        # component is unavailable.
        self.assertEqual(response.ram.host_used_bytes, 1_000)
        self.assertEqual(response.ram.host_total_bytes, 4_000)
        self.assertEqual(response.disk.host_used_bytes, 2_000)
        self.assertEqual(response.disk.host_total_bytes, 8_000)


class _CompletedProcess:
    """Mirrors CompletedProcess in test_docker_tool_execution.py -- the
    established fake-subprocess shape already used in this repository for
    asyncio.create_subprocess_exec-based tests."""

    def __init__(self, *, stdout: bytes, stderr: bytes, returncode: int) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode
        self.killed = False

    async def communicate(self) -> tuple[bytes, bytes]:
        return self.stdout, self.stderr

    def kill(self) -> None:
        self.killed = True


class _TimeoutProcess:
    """Mirrors TimeoutProcess/AwaitableBytes in test_docker_tool_execution.py:
    communicate() is callable more than once (once for the timed-out call,
    once for the post-kill() reap), tracking how many times it was actually
    awaited so the test can prove the process was reaped, not abandoned."""

    returncode = None

    def __init__(self) -> None:
        self.killed = False
        self.communicate_call_count = 0

    def communicate(self) -> "_AwaitableBytes":
        self.communicate_call_count += 1
        return _AwaitableBytes()

    def kill(self) -> None:
        self.killed = True


class _TimeoutThenGoneProcess(_TimeoutProcess):
    """Implementation Review (closure) Must Fix 1: reproduces the race
    where the child exits on its own between the wait_for() timeout and
    the cleanup kill() -- kill() then raises ProcessLookupError, exactly
    as the real asyncio subprocess transport does when the PID is already
    gone."""

    def kill(self) -> None:
        self.killed = True
        raise ProcessLookupError()


class _AwaitableBytes:
    def __await__(self):
        async def _value() -> tuple[bytes, bytes]:
            return b"", b""

        return _value().__await__()


class DockerInspectSubprocessTest(unittest.IsolatedAsyncioTestCase):
    """Implementation Review Must Fix 1 and Must Fix 4: isolated coverage
    of resolve_docker_container_cgroup_path()'s subprocess handling,
    including the timeout-cleanup path -- reusing the exact fake-process
    pattern test_docker_tool_execution.py already established for the same
    kind of asyncio.wait_for(process.communicate(), timeout=...) call."""

    async def test_successful_container_id_resolution_builds_cgroup_path(self) -> None:
        process = _CompletedProcess(stdout=b"abc123def456\n", stderr=b"", returncode=0)

        async def fake_create_subprocess_exec(*_argv, **_kwargs):
            return process

        with patch("app.system_metrics.asyncio.create_subprocess_exec", side_effect=fake_create_subprocess_exec):
            with patch("app.system_metrics.os.path.isdir", return_value=True):
                path = await system_metrics.resolve_docker_container_cgroup_path("ai-platform-postgres")

        self.assertEqual(path, f"{system_metrics.CGROUP_SYSTEM_SLICE}/docker-abc123def456.scope")

    async def test_resolved_path_not_a_directory_returns_none(self) -> None:
        process = _CompletedProcess(stdout=b"abc123def456\n", stderr=b"", returncode=0)

        async def fake_create_subprocess_exec(*_argv, **_kwargs):
            return process

        with patch("app.system_metrics.asyncio.create_subprocess_exec", side_effect=fake_create_subprocess_exec):
            with patch("app.system_metrics.os.path.isdir", return_value=False):
                path = await system_metrics.resolve_docker_container_cgroup_path("ai-platform-postgres")

        self.assertIsNone(path)

    async def test_nonzero_exit_code_returns_none(self) -> None:
        process = _CompletedProcess(stdout=b"", stderr=b"Error: No such object\n", returncode=1)

        async def fake_create_subprocess_exec(*_argv, **_kwargs):
            return process

        with patch("app.system_metrics.asyncio.create_subprocess_exec", side_effect=fake_create_subprocess_exec):
            path = await system_metrics.resolve_docker_container_cgroup_path("missing-container")

        self.assertIsNone(path)

    async def test_empty_container_id_returns_none(self) -> None:
        process = _CompletedProcess(stdout=b"\n", stderr=b"", returncode=0)

        async def fake_create_subprocess_exec(*_argv, **_kwargs):
            return process

        with patch("app.system_metrics.asyncio.create_subprocess_exec", side_effect=fake_create_subprocess_exec):
            path = await system_metrics.resolve_docker_container_cgroup_path("ai-platform-postgres")

        self.assertIsNone(path)

    async def test_missing_docker_binary_returns_none_not_exception(self) -> None:
        async def fake_create_subprocess_exec(*_argv, **_kwargs):
            raise FileNotFoundError("docker")

        with patch("app.system_metrics.asyncio.create_subprocess_exec", side_effect=fake_create_subprocess_exec):
            path = await system_metrics.resolve_docker_container_cgroup_path("ai-platform-postgres")

        self.assertIsNone(path)

    async def test_timeout_kills_and_reaps_the_child_process(self) -> None:
        process = _TimeoutProcess()

        async def fake_create_subprocess_exec(*_argv, **_kwargs):
            return process

        with patch("app.system_metrics.asyncio.create_subprocess_exec", side_effect=fake_create_subprocess_exec):
            with patch("app.system_metrics.asyncio.wait_for", side_effect=asyncio.TimeoutError):
                path = await system_metrics.resolve_docker_container_cgroup_path("ai-platform-postgres")

        # Must Fix 1: on timeout, the child is killed and then explicitly
        # reaped via a second communicate() -- never left behind.
        self.assertIsNone(path)
        self.assertTrue(process.killed)
        self.assertEqual(process.communicate_call_count, 2)

    async def test_timeout_then_process_already_gone_still_reaps_and_degrades_safely(self) -> None:
        process = _TimeoutThenGoneProcess()

        async def fake_create_subprocess_exec(*_argv, **_kwargs):
            return process

        with patch("app.system_metrics.asyncio.create_subprocess_exec", side_effect=fake_create_subprocess_exec):
            with patch("app.system_metrics.asyncio.wait_for", side_effect=asyncio.TimeoutError):
                path = await system_metrics.resolve_docker_container_cgroup_path("ai-platform-postgres")

        # Must Fix 1 (closure): kill() racing against the child's own exit
        # (ProcessLookupError) must not propagate as an unhandled
        # exception -- the endpoint still degrades this component to
        # unavailable (None), and the process is still reaped via a
        # second communicate() rather than abandoned.
        self.assertIsNone(path)
        self.assertEqual(process.communicate_call_count, 2)


class LiveSystemMetricsRouteContractTest(unittest.IsolatedAsyncioTestCase):
    """Must Fix 4: route-level HTTP contract/schema for GET
    /api/live-system-metrics, not only a direct handler call. This
    repository has no httpx/TestClient dependency (see the same
    constraint already documented in test_workspace_activity_timeline.py
    and test_artifact_endpoints.py, and AGENTS.md's "do not add
    dependencies unless clearly justified"), so the route registered on
    the real FastAPI app is inspected directly via app.routes -- proving
    the path/method/response_model contract and the exact JSON shape
    FastAPI would serialize -- without adding a new dependency.
    """

    def _find_route(self):
        matches = [route for route in main.app.routes if getattr(route, "path", None) == "/api/live-system-metrics"]
        self.assertEqual(len(matches), 1, "expected exactly one route registered for /api/live-system-metrics")
        return matches[0]

    def test_route_is_registered_as_get_with_the_declared_response_model(self) -> None:
        route = self._find_route()

        self.assertEqual(route.methods, {"GET"})
        self.assertIs(route.response_model, LiveSystemMetricsResponse)

    async def test_route_endpoint_response_matches_declared_json_schema(self) -> None:
        route = self._find_route()

        response = await route.endpoint()

        self.assertIsInstance(response, LiveSystemMetricsResponse)
        encoded = jsonable_encoder(response)
        self.assertEqual(
            set(encoded.keys()),
            {"generated_at", "ram", "cpu", "disk", "craftcore_components_unavailable"},
        )
        self.assertEqual(
            set(encoded["ram"].keys()), {"craftcore_used_bytes", "host_used_bytes", "host_total_bytes"}
        )
        self.assertEqual(set(encoded["cpu"].keys()), {"craftcore_usage_percent", "host_usage_percent"})
        self.assertEqual(set(encoded["disk"].keys()), {"host_used_bytes", "host_total_bytes"})
        self.assertIsInstance(encoded["craftcore_components_unavailable"], list)


if __name__ == "__main__":
    unittest.main()
