"""Public Distribution ADR §5.7.1 seam S-1(c): the shared container-execution
primitives moved UNCHANGED out of `build_executor_runner` into
`container_runner_primitives`, so the general agent-facing `msi` / `apk`
Instrument Tools no longer import the operator Build Job pipeline.

`test_build_executor_runner.py` exercises the same primitives through the runner
but needs the Test PostgreSQL (it imports the Build Job store); this module is
DB-free and pins the public consumers, hardened `docker run` argv, resource
preflight and patchability. Private runner compatibility assertions live in
test_build_executor_runner.py, which is excluded from the public export."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import apk_tool_execution, container_runner_primitives as primitives
from app import isolated_tool_runner, msi_tool_execution

class PublicConsumerTest(unittest.TestCase):
    def test_the_public_tools_take_the_primitives_from_the_neutral_module(self) -> None:
        self.assertIs(apk_tool_execution.REPO_ROOT, primitives.REPO_ROOT)
        self.assertIs(msi_tool_execution.CRAFTCORE_WINE_WIX_ENVIRONMENT, primitives.CRAFTCORE_WINE_WIX_ENVIRONMENT)
        for name in ("DEFAULT_RUNNER_CONFIG", "check_resource_preflight", "_docker_kill", "_force_remove_container", "_isolated_docker_run_argv", "REPO_ROOT"):
            self.assertIs(getattr(isolated_tool_runner, name), getattr(primitives, name), name)

    def test_the_repository_root_is_unchanged(self) -> None:
        self.assertEqual(primitives.REPO_ROOT, Path(__file__).resolve().parents[3])
        self.assertTrue((primitives.REPO_ROOT / "apps" / "server" / "app").is_dir())


class PinnedEnvironmentTest(unittest.TestCase):
    def test_the_wine_wix_identity_is_the_pinned_one(self) -> None:
        env = primitives.CRAFTCORE_WINE_WIX_ENVIRONMENT
        self.assertEqual(env.environment_id, "craftcore-build-wine-wix:4.0.6-r1")
        self.assertEqual(env.environment_digest, "sha256:793e0227947923015ece6987285cc8feb0a502c7fa39cb4b77eec918f1136b2e")
        self.assertEqual(env.container_user, "10001:10001")

    def test_a_privileged_container_user_is_refused(self) -> None:
        for bad in ("0:0", "999:999", "1000", "root:root", "1000:0"):
            with self.assertRaises(ValueError, msg=bad):
                primitives.BuildEnvironment(environment_id="x", environment_digest="sha256:" + "0" * 64, image_reference="x", container_user=bad)


class IsolatedDockerRunArgvTest(unittest.TestCase):
    def argv(self, **overrides):
        kwargs = dict(
            container_name="craftcore-tool-x", image_ref="img@sha256:" + "0" * 64, network_mode="none", cpu_limit="1.0",
            memory_limit="1g", pids_limit=256, container_user="10001:10001", mounts=["/a:/workspace/input:ro"],
            workdir="/workspace", container_env={"B": "2", "A": "1"}, command=["tool", "--flag"],
        )
        kwargs.update(overrides)
        return primitives._isolated_docker_run_argv(**kwargs)

    def test_the_hardening_flags_are_present_and_nothing_privileged_is(self) -> None:
        argv = self.argv()
        joined = " ".join(argv)
        for flag in ("--rm", "--pull never", "--network none", "--cap-drop ALL", "--security-opt no-new-privileges", "--pids-limit 256", "--user 10001:10001"):
            self.assertIn(flag, joined)
        for forbidden in ("--privileged", "--device", "--cap-add", "--pid", "--ipc", "--uts", "--userns"):
            self.assertNotIn(forbidden, argv)  # exact flag tokens ("--pids-limit" is a different, required flag)
        self.assertNotIn("docker.sock", joined)
        self.assertNotIn("--network host", joined)
        self.assertEqual(argv[:2], ("docker", "run"))
        self.assertEqual(argv[-3:], ("img@sha256:" + "0" * 64, "tool", "--flag")[-3:])

    def test_environment_is_sorted_and_the_optional_tightening_flags_are_additive(self) -> None:
        argv = self.argv(memory_swap="1g", read_only_rootfs=True, tmpfs=["/tmp:rw,size=64m"], remove_on_exit=False)
        self.assertLess(argv.index("A=1"), argv.index("B=2"))
        self.assertIn("--read-only", argv)
        self.assertIn("--memory-swap", argv)
        self.assertIn("/tmp:rw,size=64m", argv)
        self.assertNotIn("--rm", argv)

    def test_only_the_none_network_is_implemented(self) -> None:
        for mode in ("bridge", "host", "container:x", ""):
            with self.assertRaises(primitives.NetworkModeNotEnabledError):
                self.argv(network_mode=mode)


class ResourcePreflightTest(unittest.TestCase):
    def test_ok_when_resources_are_sufficient(self) -> None:
        with patch.object(primitives, "read_host_disk", return_value=(0, 100 * 1024**3)), patch.object(
            primitives, "read_host_memory", return_value=(0, 8 * 1024**3)
        ):
            result = primitives.check_resource_preflight(primitives.DEFAULT_RUNNER_CONFIG)
        self.assertTrue(result.ok)
        self.assertIsNone(result.reason)

    def test_fails_when_disk_is_low(self) -> None:
        config = primitives.BuildExecutorRunnerConfig(min_free_disk_bytes=10 * 1024**3)
        with patch.object(primitives, "read_host_disk", return_value=(99 * 1024**3, 100 * 1024**3)), patch.object(
            primitives, "read_host_memory", return_value=(0, 8 * 1024**3)
        ):
            result = primitives.check_resource_preflight(config)
        self.assertFalse(result.ok)
        self.assertIn("disk", result.reason)

    def test_fails_when_ram_is_low(self) -> None:
        config = primitives.BuildExecutorRunnerConfig(min_available_ram_bytes=4 * 1024**3)
        with patch.object(primitives, "read_host_disk", return_value=(0, 100 * 1024**3)), patch.object(
            primitives, "read_host_memory", return_value=(7 * 1024**3, 8 * 1024**3)
        ):
            result = primitives.check_resource_preflight(config)
        self.assertFalse(result.ok)
        self.assertIn("RAM", result.reason)

    def test_the_default_limits_are_unchanged(self) -> None:
        config = primitives.DEFAULT_RUNNER_CONFIG
        self.assertEqual((config.cpu_limit, config.memory_limit, config.pids_limit), ("1.0", "1g", 256))
        self.assertEqual(config.min_free_disk_bytes, 2 * 1024**3)
        self.assertEqual(config.min_available_ram_bytes, 256 * 1024**2)
        self.assertEqual(config.step_timeout_seconds, 15 * 60.0)
        self.assertEqual(config.output_dir_max_bytes, 512 * 1024 * 1024)


class PatchabilityTest(unittest.TestCase):
    """The existing suites patch a name in the namespace of the module that USES it."""

    def test_patching_the_tool_runner_binding_does_not_touch_the_primitives_binding(self) -> None:
        sentinel = primitives.BuildExecutorRunnerConfig(cpu_limit="0.5")
        with patch.object(isolated_tool_runner, "DEFAULT_RUNNER_CONFIG", sentinel):
            self.assertIs(isolated_tool_runner.DEFAULT_RUNNER_CONFIG, sentinel)
            self.assertIsNot(primitives.DEFAULT_RUNNER_CONFIG, sentinel)
        self.assertIs(isolated_tool_runner.DEFAULT_RUNNER_CONFIG, primitives.DEFAULT_RUNNER_CONFIG)

    def test_each_consumer_resolves_the_cleanup_helpers_in_its_own_namespace(self) -> None:
        with patch.object(isolated_tool_runner, "_force_remove_container", return_value="patched") as patched:
            self.assertIs(isolated_tool_runner._force_remove_container, patched)
        self.assertIs(isolated_tool_runner._force_remove_container, primitives._force_remove_container)


if __name__ == "__main__":
    unittest.main()
