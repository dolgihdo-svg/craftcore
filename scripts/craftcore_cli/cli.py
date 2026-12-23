"""The public command surface for this source implementation stage."""
import argparse
from pathlib import Path
import sys
import os
import re
from .common import Refusal, postgres_module, LAYOUT


class SafeParser(argparse.ArgumentParser):
    def error(self, message):
        # An invalid argv may contain an accidental credential. Do not echo it.
        self.print_usage(sys.stderr)
        self.exit(2, 'craftcore: invalid arguments; use --help. No operation performed.\n')


def main(argv=None):
    parser = SafeParser(prog='craftcore', description='Core installation, local backup and read-only diagnostics.')
    parser.add_argument('--state-root', type=Path, help='Explicit installed control root emitted by its launcher/Resume diagnostic.')
    sub = parser.add_subparsers(dest='command', required=True)
    install = sub.add_parser('install', help='Initial installation; requires pre-provisioned Ubuntu prerequisites.')
    install.add_argument('--archive', required=True, type=Path)
    install.add_argument('--sha256sums', required=True, type=Path)
    install.add_argument('--instance', required=True)
    install.add_argument('--postgres-port', type=int, default=None)
    install.add_argument('--print-settings', action='store_true', help='Print default/selected initial JSON without installation effects (archive/instance arguments remain required).')
    install.add_argument('--config', type=Path, help='External root-owned mode-0600 initial settings JSON; editable before completion.')
    install.add_argument('--yes', action='store_true', help='Confirm the displayed documented host effects.')
    install.add_argument('--accept-license', action='store_true',
                         help='Accept CraftCore Community License 1.0 after reading LICENSE; requires user/organization authority.')
    configure = sub.add_parser('configure', help='Official allowlisted post-install configuration.')
    configure.add_argument('--print', dest='print_settings', action='store_true')
    configure.add_argument('--config', type=Path)
    configure.add_argument('--yes', action='store_true')
    configure.add_argument('--stop-services', action='store_true')
    configure.add_argument('--writers-stopped', action='store_true')
    sub.add_parser('doctor', help='Read-only; never provisions, repairs, starts services or logs in.')
    backup = sub.add_parser('backup', help='Local unencrypted backup; explicit maintenance and writer acknowledgements required.')
    backup.add_argument('--plan', action='store_true', help='Read-only inventory and preflight; no service stop or persistent writes.')
    backup.add_argument('--stop-services', action='store_true')
    backup.add_argument('--acknowledge-sensitive', action='store_true')
    backup.add_argument('--writers-stopped', action='store_true', help='Confirm clients, cron, editors and other external writers are stopped for the entire maintenance window.')
    restore = sub.add_parser('restore', help='Restore a verified Backup into a clean exact-source installation.')
    restore.add_argument('--archive', type=Path, required=True)
    restore.add_argument('--sha256', required=True)
    restore.add_argument('--instance', required=True)
    restore.add_argument('--resume', metavar='OPERATION_ID')
    restore.add_argument('--yes', action='store_true')
    restore.add_argument('--writers-stopped', action='store_true')
    restore.add_argument('--acknowledge-sensitive', action='store_true')
    upgrade = sub.add_parser('upgrade', help='Exact-pair verified release transition; no --yes performs read-only preflight.')
    for name in ('archive', 'sha256sums', 'compatibility'):
        upgrade.add_argument('--'+name, required=True, type=Path)
    rollback = sub.add_parser('rollback', help='Only the recorded previous release; never restores data.')
    for command in (upgrade, rollback):
        command.add_argument('--yes', action='store_true')
        command.add_argument('--stop-services', action='store_true')
        command.add_argument('--writers-stopped', action='store_true')
    upgrade.add_argument('--acknowledge-sensitive', action='store_true')
    for command in (backup, upgrade):
        command.add_argument('--filesystem-attestation', type=Path, help='Explicit operator-approved exact legacy source/whole-filesystem identity; never a force or repair flag.')
    uninstall = sub.add_parser('uninstall', help='Selective native uninstall; unknown/modified leftovers and user state survive.')
    mode = uninstall.add_mutually_exclusive_group()
    mode.add_argument('--dry-run', action='store_true')
    mode.add_argument('--verify', metavar='OPERATION_ID')
    mode.add_argument('--resume', metavar='OPERATION_ID')
    uninstall.add_argument('--purge', action='store_true', help='Separate destructive operation after verified ordinary Uninstall.')
    uninstall.add_argument('--data', metavar='CATEGORIES', help='Purge only: state,database (default: both).')
    uninstall.add_argument('--acknowledge-data-loss', action='store_true', help='Purge only: irreversible live data loss and affected writers stopped.')
    uninstall.add_argument('--format', choices=('text', 'json'), default='text')
    uninstall.add_argument('--legacy-profile', choices=('legacy',), help='Unsupported in public releases; no native legacy execution.')
    uninstall.add_argument('--plan', metavar='SHA256')
    uninstall.add_argument('--yes', action='store_true')
    uninstall.add_argument('--writers-stopped', action='store_true')
    legacy = sub.add_parser('legacy', help='Deferred legacy compatibility; adoption is unavailable under NUL R2.')
    adoption = legacy.add_subparsers(dest='legacy_action', required=True).add_parser('adopt')
    adoption.add_argument('--profile', required=True, choices=('legacy',))
    adoption.add_argument('--plan', required=True, metavar='SHA256')
    adoption.add_argument('--yes', action='store_true')
    adoption.add_argument('--resume', metavar='OPERATION_ID')
    upkeep = sub.add_parser('maintenance', help='Explicit trusted maintenance setup or operator-authorized scoped recovery.')
    upkeep = upkeep.add_subparsers(dest='maintenance_action', required=True)
    prepare = upkeep.add_parser('prepare')
    prepare.add_argument('--provenance', required=True, type=Path)
    prepare.add_argument('--sha256', required=True)
    prepare.add_argument('--yes', action='store_true')
    recover = upkeep.add_parser('recover-upgrade', help='Exact post-switch/pre-start recovery; no general resume or release repair.')
    recover.add_argument('--plan', required=True, type=Path)
    recover.add_argument('--sha256', required=True)
    recover.add_argument('--yes', action='store_true')
    recover.add_argument('--writers-stopped', action='store_true')
    args = parser.parse_args(argv)
    if args.command in ('uninstall', 'legacy'):
        if args.plan is not None and not re.fullmatch('[0-9a-f]{64}', args.plan):
            parser.error('plan')
        if getattr(args, 'resume', None) and not re.fullmatch('[0-9a-f]{32}', args.resume):
            parser.error('resume')
        if getattr(args, 'verify', None) and not re.fullmatch('[0-9a-f]{32}', args.verify):
            parser.error('verify')
        if args.command == 'uninstall':
            if (args.data is not None or args.acknowledge_data_loss) and not args.purge:
                parser.error('purge flags')
            if args.data is not None:
                from .purge import categories
                try:
                    categories(args.data)
                except Refusal:
                    parser.error('categories')
            if args.purge and (args.verify or args.legacy_profile or args.writers_stopped
                    or args.resume and args.data is not None
                    or args.dry_run and args.acknowledge_data_loss):
                parser.error('purge mode flags')
            if ((args.dry_run or args.verify) and (args.plan or args.yes or args.writers_stopped)
                    or args.verify and args.legacy_profile
                    or args.resume and (not args.plan or args.legacy_profile)):
                parser.error('mode flags')
    if args.command == 'maintenance' and not re.fullmatch('[0-9a-f]{64}', args.sha256):
        parser.error('checksum')
    try:
        from .settings import runtime_layout
        layout = runtime_layout(args.state_root) if args.state_root else LAYOUT
        if args.command in ('uninstall', 'legacy'):
            return nul_command(args, list(sys.argv[1:] if argv is None else argv), layout=layout)
        if args.command == 'maintenance' and args.maintenance_action == 'recover-upgrade':
            from .upgrade_recovery import Recovery
            return Recovery(layout).recover(args.plan,args.sha256,confirmed=args.yes,writers=args.writers_stopped)
        if args.command == 'maintenance':
            from .nul_maintenance import prepare
            print(str(prepare(args.provenance, args.sha256, confirmed=args.yes, layout=layout)))
            return 0
        if args.command == 'configure':
            from .configure import Configure
            return Configure(layout).execute(args.config, print_settings=args.print_settings, confirmed=args.yes, maintenance=args.stop_services, writers=args.writers_stopped)
        if args.command == 'doctor':
            from .doctor import doctor
            return doctor(layout)
        if args.command == 'restore':
            if not re.fullmatch('[0-9a-f]{64}', args.sha256):
                parser.error('checksum')
            from .restore import restore as run_restore
            return run_restore(layout, args.archive, args.sha256, instance=args.instance, confirmed=args.yes,
                               writers=args.writers_stopped, sensitive=args.acknowledge_sensitive, resume=args.resume)
        if args.command == 'backup':
            from .backup import Backup
            return Backup(layout, filesystem_attestation=args.filesystem_attestation).backup(plan=args.plan, maintenance=args.stop_services, sensitive=args.acknowledge_sensitive, writers=args.writers_stopped)
        if args.command in ('upgrade', 'rollback'):
            from .upgrade import Upgrade
            operation = Upgrade(layout, filesystem_attestation=getattr(args, 'filesystem_attestation', None))
            flags = dict(confirmed=args.yes, maintenance=args.stop_services, writers=args.writers_stopped)
            if args.command == 'rollback':
                return operation.rollback(**flags)
            return operation.upgrade(args.archive, args.sha256sums, args.compatibility,
                                     sensitive=args.acknowledge_sensitive, **flags)
        from .install import Installer
        from .settings import defaults, read_input, layout_for
        desired = read_input(args.config) if args.config else defaults(layout)
        if args.print_settings:
            from .common import encoded
            print(encoded(desired).decode(),end='')
            return 0
        if args.postgres_port is not None:
            if args.config and args.postgres_port != desired['ports']['postgres']:
                raise Refusal('--postgres-port differs from --config; use one explicit initial input.')
            desired['ports']['postgres'] = args.postgres_port
        if args.state_root and desired['paths']['state'] != str(args.state_root):
            raise Refusal('Resume cannot relocate its materialized control root.')
        return Installer(layout_for(desired, layout)).install(args.archive, args.sha256sums, args.instance,
            desired['ports']['postgres'], confirmed=args.yes, accept_license=args.accept_license,
            initial_settings=desired, settings_path=str(args.config) if args.config else None)
    except postgres_module().Refusal as error:
        print('CraftCore PostgreSQL safety refusal: ' + postgres_module().safe_reason(error), file=sys.stderr)
    except Refusal as error:
        print('CraftCore refused: ' + str(error), file=sys.stderr)
    except Exception:
        # Raw exceptions may contain credentials or untrusted file contents.
        print('CraftCore input, permissions or operation failure. Preserve partial state; inspect protected inputs/logs privately. No cleanup performed.', file=sys.stderr)
    return 1


def nul_command(args, argv, *, layout=LAYOUT):
    from . import uninstall, nul_inventory as inventory, nul_journal as journal, nul_maintenance as maintenance
    LAYOUT = layout
    output = getattr(args, 'format', 'text')
    operation = 'purge' if getattr(args, 'purge', False) else None
    try:
        if os.geteuid() != 0:
            raise Refusal('UNVERIFIED: full native inventory/execution requires root; no implicit sudo.')
        if getattr(args, 'purge', False):
            from .purge import command
            return command(args, argv, layout=layout)
        ident = getattr(args, 'verify', None) or getattr(args, 'resume', None)
        collector = inventory.Inventory(layout)
        if ident:
            original, events = journal.read(LAYOUT, ident)
            operation = original['operation']
            if getattr(args, 'verify', None):
                maintenance.ensure_executor(LAYOUT, original['executor'], argv)
                if original['operation'] == 'purge':
                    from .purge import verify
                    value, code = verify(ident, layout=layout)
                else:
                    value, code = uninstall.verify(ident, layout=layout)
                uninstall.emit(value, output)
                return code
            if original['operation'] == 'purge':
                raise Refusal('Purge resumes only with --purge and separate data-loss consent.')
            if args.command == 'legacy' and original['operation'] != 'adopt':
                raise Refusal('Adoption resume cannot execute an uninstall operation; command and original operation must match.')
            if original['operation'] == 'adopt' and args.command != 'legacy':
                raise Refusal('An adoption operation resumes only through legacy adopt --resume with the original profile/plan.')
            if args.plan != original['plan_id']:
                raise Refusal('Resume approval does not match the original plan, including terminal operations.')
            if events[-1]['event'] in journal.TERMINAL:
                uninstall.approve(original, args.plan, args.yes, events[0]['payload'].get('writers_stopped', False))
                maintenance.ensure_executor(LAYOUT, original['executor'], argv)
                value, code = uninstall.verify(ident, layout=layout)
                uninstall.emit(value, output)
                return code
            plan = original
            if args.command == 'legacy' and args.profile != plan['profile']['name']:
                raise Refusal('Adoption resume profile differs from the original plan.')
            collector.active_operation = ident
            approval = uninstall.approve(plan, args.plan, args.yes,
                getattr(args, 'writers_stopped', False) or events[0]['payload'].get('writers_stopped', False))
        else:
            profile = args.profile if args.command == 'legacy' else args.legacy_profile
            plan = collector.plan(profile=profile, operation='adopt' if args.command == 'legacy' else None)
            if output == 'text' or getattr(args, 'dry_run', False) or plan['blockers']:
                uninstall.emit(plan, output)
            if plan['blockers']:
                return 1
            if getattr(args, 'dry_run', False):
                return 0
            if plan['operation'] == 'adopt' and args.command != 'legacy':
                raise Refusal('Legacy preview requires a separate legacy adopt --profile/--plan approval; uninstall never implicitly adopts.')
            approval = uninstall.approve(plan, args.plan, args.yes, getattr(args, 'writers_stopped', False))
        if approval is None:
            uninstall.emit(dict(format='craftcore-uninstall-result-v2', policy=inventory.POLICY, status='cancelled'), output)
            return 1
        maintenance.ensure_executor(LAYOUT, plan['executor'], argv)
        value, code = uninstall.execute_plan(collector, plan, approval, resume=ident)
        uninstall.emit(value, output)
        return code
    except Exception as error:
        reason = str(error) if isinstance(error, Refusal) else 'Native lifecycle evidence/input unavailable; preserve partial state and inspect privately.'
        if operation == 'purge':
            from .purge import POLICY, RESULT
            value = dict(format=RESULT, operation='purge', policy=POLICY, status='blocked', blockers=[reason])
        else:
            value = dict(format='craftcore-uninstall-result-v2', policy=inventory.POLICY, status='blocked', blockers=[reason])
        uninstall.emit(value, output)
        return 1
