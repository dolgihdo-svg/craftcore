"""Public installation interface tests; no filesystem writes, DB or Docker.

Run from the public tree with python3 -B -m unittest discover -s tests/public
-p test_installation_layout.py. Real file-permission/mount evidence is separate.
"""
import os
from contextlib import ExitStack
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'apps/server'))
from app import installation_config as config
from app import product_run_confinement as confinement


class InstallationLayout(unittest.TestCase):
    def test_legacy_defaults_and_no_state_read_are_preserved(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(config, '_read_state', side_effect=AssertionError('unexpected I/O')):
            layout = config.installation_layout()
            self.assertIsNone(layout.state_file)
            self.assertEqual(layout.unit_prefix, 'ai-platform-')
            self.assertEqual(layout.product_root, confinement.DEFAULT_PRODUCT_ROOT)
            self.assertEqual(layout.agent_state_root, confinement.DEFAULT_AGENT_STATE_ROOT)
            self.assertEqual(config.toolchain_image('apk', fallback_reference='legacy:v1', fallback_digest='legacy-digest'), ('legacy:v1', 'legacy-digest'))

    def test_explicit_layout_protects_specific_secret_paths(self):
        with patch.dict(os.environ, {'CRAFTCORE_INSTALL_STATE_FILE': '/var/lib/craftcore/install-state.json'}, clear=True):
            layout = config.installation_layout()
            self.assertEqual(layout.unit_prefix, 'craftcore-')
            self.assertEqual(layout.product_root, Path('/var/lib/craftcore/products'))
            self.assertEqual(layout.agent_state_root, Path('/var/lib/craftcore/agent-state'))
            self.assertEqual(set(layout.secret_paths), {Path('/etc/craftcore'), Path('/var/lib/craftcore/mcp'), Path('/var/lib/craftcore/install-state.json'), Path('/var/backups/craftcore'), Path('/var/lib/craftcore/platform')})
            self.assertNotIn(Path('/var/lib/craftcore'), layout.secret_paths)

    def test_registry_state_directory_is_protected_and_not_a_product_root(self):
        environment = {'CRAFTCORE_INSTALL_STATE_FILE': '/var/lib/craftcore/install-state.json'}
        with patch.dict(os.environ, environment, clear=True):
            self.assertIn(Path('/var/lib/craftcore/platform'), confinement.protected_craftcore_trees())
            self.assertEqual(confinement.configured_product_root(), Path('/var/lib/craftcore/products'))
            workspace = Path('/var/lib/craftcore/products/fixture')
            state = Path('/var/lib/craftcore/agent-state/fixture/claude')
            profile = confinement.ProductRunConfinement('product', (workspace, state), 'claude', 'fixture', state)
            with ExitStack() as patches:
                patches.enter_context(patch.object(confinement, 'locate_bwrap', return_value='/synthetic/bwrap'))
                for helper in ('shared_scientific_binds', '_artifact_read_only_binds', '_craftcore_systemd_metadata_mask_args', '_provider_auth_overlay_binds', '_provider_installation_ro_binds', '_host_ipc_isolation_args'):
                    patches.enter_context(patch.object(confinement, helper, return_value=[]))
                argv = confinement.build_confined_argv(['claude', '--version'], profile, host_home=Path('/nonexistent'))
            self.assertIn('--tmpfs /var/lib/craftcore/platform', ' '.join(argv))
            self.assertFalse(confinement.path_is_readable_in_confinement(Path('/var/lib/craftcore/platform/projects.json'), profile))
            self.assertFalse(confinement.path_is_readable_in_confinement(Path('/var/lib/craftcore/platform/uploads/files/fixture.png'), profile))
            self.assertTrue(confinement.path_is_readable_in_confinement(workspace, profile))
            os.environ['CRAFTCORE_PRODUCT_ROOT'] = '/var/lib/craftcore/platform/workspaces'
            with self.assertRaises(confinement.ProductRunConfinementError):
                confinement.configured_product_root()

    def test_explicit_missing_toolchain_never_uses_fallback(self):
        with patch.dict(os.environ, {'CRAFTCORE_INSTALL_STATE_FILE': '/var/lib/craftcore/install-state.json'}, clear=True), patch.object(config, '_read_state', return_value={'schema': 1, 'toolchains': {}}):
            for component in ('apk', 'msi'):
                with self.assertRaises(config.InstallationConfigurationError):
                    config.toolchain_image(component, fallback_reference='legacy:v1', fallback_digest='legacy-digest')

    def test_unsafe_state_or_unit_prefix_fails_closed(self):
        for value in ('', 'relative/install-state.json', '/var/lib/../install-state.json', '/var/lib/craftcore/wrong.json'):
            with patch.dict(os.environ, {'CRAFTCORE_INSTALL_STATE_FILE': value}, clear=True):
                with self.assertRaises(config.InstallationConfigurationError):
                    config.installation_layout()
        for prefix in ('*', 'craftcore-*', '../craftcore-', 'craftcore'):
            with patch.dict(os.environ, {'CRAFTCORE_SYSTEMD_UNIT_PREFIX': prefix}, clear=True):
                with self.assertRaises(config.InstallationConfigurationError):
                    config.installation_layout()


if __name__ == '__main__':
    unittest.main()
