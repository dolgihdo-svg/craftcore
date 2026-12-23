"""Standard complete-package commands using the existing lifecycle executor."""
from pathlib import Path
import os
import sys

from .common import LAYOUT, Refusal, digest, read_file


def main(package_root, manifest, argv=None):
    from .cli import SafeParser

    modern = manifest['format'] == 'craftcore-package-v2'
    parser = SafeParser(prog='craftcore-package', description='Verifiable CraftCore installation and upgrade package.')
    parser.add_argument('action', choices=['verify', 'install', 'upgrade', 'restore'] if modern else ['upgrade'])
    parser.add_argument('--development-instance')
    parser.add_argument('--instance')
    parser.add_argument('--state-root', type=Path)
    parser.add_argument('--config', type=Path)
    parser.add_argument('--trust-local-package', action='store_true')
    parser.add_argument('--accept-license', action='store_true')
    parser.add_argument('--resume', metavar='OPERATION_ID')
    parser.add_argument('--corrected-executor', action='store_true')
    parser.add_argument('--archive', type=Path)
    parser.add_argument('--sha256')
    parser.add_argument('--yes', action='store_true')
    parser.add_argument('--stop-services', action='store_true')
    parser.add_argument('--writers-stopped', action='store_true')
    parser.add_argument('--acknowledge-sensitive', action='store_true')
    parser.add_argument('--acknowledge-current-filesystem', action='store_true')
    args = parser.parse_args(argv)
    try:
        if args.resume and (not modern or args.action not in ('upgrade', 'restore')):
            raise Refusal('--resume requires a complete package and the upgrade or restore command.')
        if args.corrected_executor and not (modern and args.action == 'upgrade' and args.resume):
            raise Refusal('--corrected-executor requires Upgrade Resume.')
        if (args.archive or args.sha256) and args.action != 'restore':
            raise Refusal('--archive and --sha256 belong to Restore.')
        inputs = None
        if modern:
            from .package_v2 import PackageInputs
            inputs = PackageInputs(package_root, manifest, protected=args.action != 'verify')
        if args.action == 'verify':
            print('Verified package '+inputs.checksum+' ('+manifest['kind']+').')
            return 0
        if os.geteuid() != 0 or not args.trust_local_package:
            raise Refusal('Root and explicit --trust-local-package are required; embedded hashes do not authenticate a publisher.')
        from .install import Installer, load_state
        from .settings import defaults, layout_for, read_input, runtime_layout
        if args.action == 'install':
            if not args.instance or args.state_root:
                raise Refusal('Install requires --instance; set custom paths through --config.')
            if manifest['kind'] == 'development' and args.development_instance != args.instance:
                raise Refusal('A development Install requires the exact --development-instance.')
            desired = read_input(args.config) if args.config else defaults(LAYOUT)
            layout = layout_for(desired, LAYOUT)
            return Installer(layout).install(None, None, args.instance, desired['ports']['postgres'],
                confirmed=args.yes, accept_license=args.accept_license, initial_settings=desired,
                settings_path=str(args.config) if args.config else None, package_inputs=inputs)

        layout = runtime_layout(args.state_root or LAYOUT.state)
        state = load_state(layout)
        if manifest['kind'] == 'development' and state['instance'] != args.development_instance:
            raise Refusal('Development package is not authorized for this exact installed instance.')
        if args.action == 'restore':
            import re
            if (args.config or args.accept_license or not args.instance or not args.archive
                    or not re.fullmatch('[0-9a-f]{64}', args.sha256 or '')):
                raise Refusal('Restore requires the verified Backup path, checksum and target instance.')
            from .restore import restore
            return restore(layout, args.archive, args.sha256, instance=args.instance, confirmed=args.yes,
                           writers=args.writers_stopped, sensitive=args.acknowledge_sensitive, resume=args.resume)
        if args.instance or args.config or args.accept_license:
            raise Refusal('Initial settings and license flags are for fresh Install only.')
        if not modern:
            from .deterministic import SUPPORT
            if manifest['support'] != SUPPORT:
                raise Refusal('Unsupported historical package transition contract.')
        checksum = inputs.checksum if modern else digest(read_file(package_root/'manifest.json',1024*1024))
        build = dict(kind=manifest['kind'], sha256=checksum, instance=state['instance'])
        from .upgrade import Upgrade
        operation = Upgrade(layout, package=build, package_inputs=inputs,
                            acknowledge_device_change=args.acknowledge_current_filesystem)
        options = dict(confirmed=args.yes, maintenance=args.stop_services, sensitive=args.acknowledge_sensitive,
                       writers=args.writers_stopped)
        if args.resume:
            return operation.resume(args.resume, corrected_executor=args.corrected_executor, **options)
        return operation.upgrade(package_root/'payload.tar', package_root/'SHA256SUMS', None, **options)
    except Refusal as error:
        print('CraftCore refused: '+str(error), file=sys.stderr, flush=True)
        return 1
    except (OSError, ValueError, KeyError, TypeError) as error:
        print('CraftCore package could not be processed ('+type(error).__name__+').', file=sys.stderr, flush=True)
        return 1
