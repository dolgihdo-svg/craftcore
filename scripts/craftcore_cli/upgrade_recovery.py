"""Explicit, one-attempt settlement of a proven post-switch/pre-start refusal."""
from .common import CONTROL_STATE_LIMIT
from .common import release_path
from pathlib import Path
import hashlib
import os
import re
from .common import LAYOUT, Probe, Refusal, digest, encoded, parse_json, read_file, secure, postgres_values
from .install import lifecycle_lock, load_state, new_file, sync_directory
from .upgrade import Upgrade, read_operation, source_files, verify_link, publish_json
from . import nul_maintenance as maintenance, upgrade_compatibility as compat
from .upgrade_artifacts import snapshot
from .backup import APPS, storage_plan
from . import doctor
from .backup_archive import verify_archive, inventory, fingerprint, BLOCK

PLAN_KEYS = {'format','operation_id','operation_sha256','state_sha256','tool_sha256',
             'baseline_file','baseline_sha256'}
DATA_ROOTS = {'platform','products','home','agent_state','telegram_persistent'}


def checked_plan(path, checksum):
    raw = read_file(path, 65536, protected=True, mode=0o600)
    if digest(raw) != checksum:
        raise Refusal('Recovery plan checksum mismatch.')
    p = parse_json(raw)
    active=isinstance(p,dict) and p.get('format')=='craftcore-switched-recovery-v2'
    keys=PLAN_KEYS|{'mode','service_witness'} if active else PLAN_KEYS
    if (not isinstance(p,dict) or set(p)!=keys
            or (not active and p['format']!='craftcore-switched-recovery-v1')
            or (active and (p['mode']!='verify-active' or not isinstance(p['service_witness'],dict)
                            or set(p['service_witness'])!={'boot_id','units'}))
            or not isinstance(p['operation_id'],str) or not re.fullmatch('[0-9a-f]{32}',p['operation_id'])
            or any(not isinstance(p[k],str) or not re.fullmatch('[0-9a-f]{64}',p[k])
                   for k in ('operation_sha256','state_sha256','tool_sha256','baseline_sha256'))):
        raise Refusal('Unsupported exact recovery plan.')
    if not isinstance(p['baseline_file'],str):
        raise Refusal('Recovery baseline path must be text.')
    base = Path(p['baseline_file'])
    if not base.is_absolute() or base.resolve()!=base:
        raise Refusal('Recovery baseline path is not canonical.')
    baseline_raw = read_file(base,16*1024*1024,protected=True,mode=0o600)
    if digest(baseline_raw)!=p['baseline_sha256']:
        raise Refusal('Recovery baseline checksum mismatch.')
    return p, parse_json(baseline_raw), raw


def scope(record, plan, state, record_raw, state_raw):
    if (not record or digest(record_raw)!=plan['operation_sha256']
            or digest(state_raw)!=plan['state_sha256'] or record.get('id')!=plan['operation_id']
            or record.get('kind')!='upgrade' or record.get('stage')!='failed_uncertain'
            or record.get('failed_stage')!='switched' or record.get('switched') is not True
            or record.get('switch_attempted') is not True or record.get('startup_may_have_occurred') is not False
            or 'command_guard' not in record or record['command_guard'] is not None
            or record.get('recovery_settlement') is not None
            or compat.identity(state)!=record.get('target') or state.get('phase')!='installed'):
        raise Refusal('Recovery scope/outcome differs; no retry, rollback or guard clearing authorized.')


def service_witness(worker, proc=Path('/proc')):
    boot=read_file(proc/'sys/kernel/random/boot_id',128).decode().strip()
    if not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',boot):
        raise Refusal('Current boot identity is unverified.')
    units=worker.states()
    for name,values in units.items():
        values=dict(values);units[name]=values
        pid=values['MainPID']
        if values['ActiveState']=='active':
            if not pid.isdecimal() or int(pid)<=1 or values['ControlGroup']!='/system.slice/'+name:
                raise Refusal('Active service process ownership is unverified.')
            process=proc/pid
            raw=read_file(process/'stat',65536).decode()
            parts=raw.rsplit(')',1)[-1].split()
            if len(parts)<=19 or not parts[19].isdecimal():
                raise Refusal('Active service process start identity is unverified.')
            groups=read_file(process/'cgroup',65536).decode().splitlines()
            if '0::'+values['ControlGroup'] not in groups:
                raise Refusal('Active MainPID is outside its expected service cgroup.')
            values.update(start_ticks=parts[19],cmdline_sha256=digest(read_file(process/'cmdline',65536)))
        else:
            values.update(start_ticks=None,cmdline_sha256=None)
    return dict(boot_id=boot,units=units)


def semantic(records):
    # Device numbers and capture-time fingerprints are observations, not data.
    keys={'type','size','mode','uid','gid','user','group','xattrs','acl_accounts','sha256','link'}
    return {n:{k:v for k,v in r.items() if k in keys} for n,r in records.items()}


def file_inventory(roots):
    records=inventory(roots)
    original={n:dict(r) for n,r in records.items()}
    for name,record in records.items():
        if record['type']!='file':
            continue
        parts=Path(name).parts;path=roots[parts[1]].joinpath(*parts[2:])
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        with os.fdopen(fd,'rb') as stream:
            if list(fingerprint(os.fstat(stream.fileno())))!=record['fingerprint']:
                raise Refusal('Persistent file identity changed before recovery hashing.')
            h=hashlib.sha256()
            while chunk:=stream.read(BLOCK):h.update(chunk)
            if list(fingerprint(os.fstat(stream.fileno())))!=record['fingerprint']:
                raise Refusal('Persistent file changed during recovery hashing.')
        record['sha256']=h.hexdigest()
    if inventory(roots)!=original:
        raise Refusal('Persistent inventory changed during recovery hashing.')
    return records


def table_hashes(probe, layout, state, release):
    pg,values=postgres_values(layout,state['instance'],state['postgres_port'])
    script="""import json,hashlib,os,psycopg
from psycopg import sql
with psycopg.connect(os.environ['DATABASE_URL'],connect_timeout=5,options='-c default_transaction_read_only=on -c statement_timeout=10000') as c:
 c.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
 names=[r[0] for r in c.execute("SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename")]
 result={}
 for name in names:
  rows=c.execute(sql.SQL('SELECT row_to_json(t)::text FROM public.{} t ORDER BY row_to_json(t)::text').format(sql.Identifier(name))).fetchall()
  result[name]=dict(rows=len(rows),sha256=hashlib.sha256(json.dumps(rows,separators=(',',':')).encode()).hexdigest())
 print(json.dumps(result))
"""
    return parse_json(probe.run([release/'.venv/bin/python','-I','-B','-c',script],env=pg.client_values(values),timeout=60))


class Recovery(Upgrade):
    def __init__(self, layout=LAYOUT, probe=None):
        super().__init__(layout,probe)
        self.recovery_work=None

    def preservation(self, state, release, baseline, manifest):
        if table_hashes(self.probe,self.layout,state,release)!=baseline['database_data']['tables']:
            raise Refusal('Recovery database values differ from the recorded before-Upgrade baseline.')
        roots,mappings=storage_plan(self.layout,release)
        if mappings!=manifest['workspaces']:
            raise Refusal('Recovery Workspace mappings differ from the verified Backup.')
        wanted={k:p for k,p in roots.items() if k in DATA_ROOTS or re.fullmatch(r'workspace_[0-9]+',k)}
        if any(str(p)!=manifest['roots'].get(k) for k,p in wanted.items()):
            raise Refusal('Recovery persistent root identity differs from the verified Backup.')
        prefixes=tuple('files/'+k+'/' for k in wanted)
        names={'files/'+k for k in wanted}
        expected={n:r for n,r in manifest['files'].items() if n in names or n.startswith(prefixes)}
        if semantic(file_inventory(wanted))!=semantic(expected):
            raise Refusal('Recovery persistent file content, ownership or security metadata differs.')
        if self.persistence_markers(state,release)!=self.record['persistence_markers']:
            raise Refusal('Recovery configuration, credential, OAuth or MCP lineage differs.')
        pg,values=postgres_values(self.layout,state['instance'],state['postgres_port'])
        rows=parse_json(self.probe.run(['docker','--context','default','inspect','--type','container',
                                       values['CRAFTCORE_PG_PROJECT']+'-postgres-1']))
        if len(rows)!=1:
            raise Refusal('Recovery PostgreSQL container identity is ambiguous.')
        row=rows[0]
        container=dict(container_id=row['Id'],mounts=[{k:v for k,v in m.items() if k in ('Type','Name','Source','Destination')} for m in row['Mounts']],
                       network_ids={n:v['NetworkID'] for n,v in row['NetworkSettings']['Networks'].items()})
        if container!=baseline['docker']:
            raise Refusal('Recovery PostgreSQL container/storage differs from the before-Upgrade baseline.')
        # Compare full supported Vault/row-count inspection, not just table hashes.
        if self.worker.database(state,release,idle=False)!=baseline['database_inspection']:
            raise Refusal('Recovery Vault or database ownership evidence differs.')
        return dict(database_values=True,persistent_files=True,configuration_credentials=True,vault_mcp=True)

    def active_checks(self, state, release, plan):
        validated,actual=self.worker.validate()
        if validated!=state or actual!=release:
            raise Refusal('Active recovery installation identity changed.')
        witness=service_witness(self.worker)
        if witness!=plan['service_witness']:
            raise Refusal('Active recovery boot/process witness changed.')
        states=witness['units'];prior=self.record['previous_services']
        if (any(states[n]['ActiveState']!=prior[n]['ActiveState'] for n in APPS)
                or any(states[n]['ActiveState']!='active' for n in ('craftcore-backend.service','craftcore-web.service'))):
            raise Refusal('Active recovery requires exactly the original eligible service set.')
        roots,_=storage_plan(self.layout,release)
        for side in ('source','target'):
            roots['release_'+side]=release_path(self.layout, self.record[side])
        self.worker._running_checks(state,release,roots,states)
        if doctor.doctor(self.layout,self.probe,lifecycle_operation=self.record['id']):
            raise Refusal('Active recovery Doctor failed; no settlement authorized.')
        if service_witness(self.worker)!=plan['service_witness']:
            raise Refusal('Active service identity changed during verification.')

    def preflight_recovery(self, plan, baseline):
        record_raw=read_file(self.root/'operation.json',65536,protected=True,mode=0o600)
        record=read_operation(self.layout)
        state_raw=read_file(self.layout.state_file, CONTROL_STATE_LIMIT, protected=True,mode=0o600)
        state=load_state(self.layout)
        scope(record,plan,state,record_raw,state_raw)
        self.record=dict(record);self.work=self.root/record['id']
        self.recovery_work=self.work/'scoped-recovery'
        if self.recovery_work.exists() or self.recovery_work.is_symlink():
            raise Refusal('A recovery attempt already exists; inspect settlement, never retry automatically.')
        if (self.root/'previous.json').exists() or (self.root/'previous.json.next').exists():
            raise Refusal('Unexpected previous-release publication; recovery scope is ambiguous.')
        if read_file(self.work/'operation.json',65536,protected=True,mode=0o600)!=record_raw:
            raise Refusal('Operation snapshots disagree; publication outcome is unsettled.')
        target_state_raw=read_file(self.work/'target-state.json', CONTROL_STATE_LIMIT, protected=True,mode=0o600)
        if target_state_raw!=state_raw:
            raise Refusal('Published install-state differs from the prepared target state.')
        source=parse_json(read_file(self.work/'source-state.json', CONTROL_STATE_LIMIT, protected=True,mode=0o600))
        target=parse_json(read_file(self.work/'target-identity.json', CONTROL_STATE_LIMIT, protected=True,mode=0o600))
        if compat.identity(source)!=record['source'] or compat.identity(target)!=record['target']:
            raise Refusal('Recorded source/target evidence differs.')
        if compat.identity(baseline['identity'])!=record['source'] or baseline['state_file']['sha256']!=digest(encoded(source)):
            raise Refusal('Before-Upgrade baseline is not bound to the original source.')
        release=release_path(self.layout, state)
        previous=release_path(self.layout, source)
        verify_link(self.layout,release)
        source_files(release,state,self.layout);source_files(previous,source,self.layout)
        for path,name in ((release,'target-runtime.json'),(previous,'source-runtime.json')):
            expected=parse_json(read_file(self.work/name,32*1024*1024,protected=True,mode=0o600))
            if snapshot(path)!=expected:
                raise Refusal('Recovery prepared runtime identity differs; no rebuild or adoption.')
        declaration,raw,_=compat.load(self.work/'compatibility.json',self.work/'SHA256SUMS',source,target)
        if digest(raw)!=record['compatibility_sha256']:
            raise Refusal('Recovery exact-pair declaration differs.')
        backup=record['backup'];ident=backup['backup_id']
        if (backup.get('verified') is not True or not re.fullmatch(r'[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32}',ident)
                or Path(backup['path'])!=self.layout.backups/(ident+'.tar')
                or Path(backup['evidence'])!=self.layout.backups/(ident+'.evidence')):
            raise Refusal('Recovery Backup location or identity differs.')
        manifest=verify_archive(Path(backup['path']),backup['sha256'])
        if (manifest['release']!=source['release'] or manifest['source_inventory_sha256']!=source['inputs_sha256']
                or manifest['source_archive_sha256']!=source['archive_sha256']):
            raise Refusal('Recovery Backup is not the recorded source archive.')
        evidence=Path(backup['evidence']);secure(evidence,directory=True,mode=0o700)
        complete=parse_json(read_file(evidence/'complete.json',protected=True,mode=0o600))
        if complete!={'archive':Path(backup['path']).name,'sha256':backup['sha256']}:
            raise Refusal('Recovery Backup completion evidence differs.')
        guards=[p for p in evidence.glob('command-*') if re.fullmatch(r'command-[1-9][0-9]*',p.name)]
        if not guards:
            raise Refusal('Prior command settlement evidence is absent.')
        for command in guards:
            if read_file(command,65536,protected=True,mode=0o600)!=b'unsettled\n':
                raise Refusal('Prior command intent differs.')
            if read_file(command.with_suffix('.settled'),65536,protected=True,mode=0o600)!=b'completed\n':
                raise Refusal('Prior command completion is unverified.')
        prior=record['previous_services']
        if (set(prior)!=set(APPS) or any(prior[n]['ActiveState'] not in ('active','inactive') for n in APPS)
                or any(prior[n]['ActiveState']!=manifest['previous_services'][n] for n in APPS)):
            raise Refusal('Recovery prior service scope differs from the verified Backup.')
        self.worker.operation_id=record['id']  # Only after the entire exact frozen scope was checked.
        self.worker.state=state
        self.state=state
        if plan.get('mode')=='verify-active':
            self.active_checks(state,release,plan)
        else:
            self.quiescent(state,release)  # Normal stopped ownership/PG/writer/manager gates.
        self.observations(state,release,declaration,side='target')
        proofs=self.preservation(state,release,baseline,manifest)
        if plan.get('mode')=='verify-active' and service_witness(self.worker)!=plan['service_witness']:
            raise Refusal('Active witness changed before recovery admission completed.')
        return state,release,declaration,manifest,record_raw,proofs

    def recover(self, plan_path, checksum, *, confirmed=False, writers=False):
        if os.geteuid()!=0:
            raise Refusal('Scoped recovery requires root; no implicit sudo.')
        plan,baseline,plan_raw=checked_plan(plan_path,checksum)
        tool=maintenance.identity()
        launcher=maintenance.verify(self.layout,plan['tool_sha256'])
        if (tool['sha256']!=plan['tool_sha256']
                or Path(__file__).resolve()!=launcher.parent/'craftcore_cli/upgrade_recovery.py'):
            raise Refusal('Run the exact verified installed maintenance executor.')
        with lifecycle_lock():
            state,release,declaration,manifest,original,proofs=self.preflight_recovery(plan,baseline)
            if not confirmed:
                print('Scoped recovery read-only preflight verified; no writes or service actions.')
                return 0
            if not writers:
                raise Refusal('Scoped recovery requires explicit --writers-stopped acknowledgement.')
            # Preserve the failed record and source/state bytes before any effect.
            if read_file(self.root/'operation.json',65536,protected=True,mode=0o600)!=original:
                raise Refusal('Operation changed before recovery intent; no effect authorized.')
            if plan.get('mode')=='verify-active' and service_witness(self.worker)!=plan['service_witness']:
                raise Refusal('Active witness changed before recovery intent; no effect authorized.')
            self.recovery_work.mkdir(mode=0o700)  # Exclusive publication; never adopt an existing attempt.
            secure(self.recovery_work,directory=True,mode=0o700)
            sync_directory(self.work)
            new_file(self.recovery_work/'original-failed-operation.json',original,0o600)
            new_file(self.recovery_work/'plan.json',plan_raw,0o600)
            new_file(self.recovery_work/'preflight.json',encoded(proofs),0o600)
            if plan.get('mode')=='verify-active':
                new_file(self.recovery_work/'observed-startup.json',encoded(plan['service_witness']),0o600)
            self.record['recovery_settlement']=dict(format='craftcore-switched-recovery-v1',
                original_operation_sha256=digest(original),plan_sha256=checksum,tool_sha256=tool['sha256'],
                evidence='scoped-recovery',outcome='intent',mode=plan.get('mode','pre-start'))
            self.worker.stage=self.recovery_work
            self.stage('failed_uncertain')  # Durable intent, original failure remains preserved.
            try:
                if plan.get('mode')=='verify-active':
                    self.stage('verification',startup_may_have_occurred=True)
                    self.active_checks(state,release,plan)
                    self.observations(state,release,declaration,side='target')
                else:
                    self.start_verify(state,release,declaration,self.record['previous_services'])
                final=self.preservation(state,release,baseline,manifest)
                if snapshot(release)!=parse_json(read_file(self.work/'target-runtime.json',32*1024*1024,protected=True,mode=0o600)):
                    raise Refusal('Runtime changed during recovery; no completion claimed.')
                if plan.get('mode')=='verify-active' and service_witness(self.worker)!=plan['service_witness']:
                    raise Refusal('Active service identity changed before settlement.')
                new_file(self.recovery_work/'verified.json',encoded(final),0o600)
                self.record['recovery_settlement'].update(outcome='verified',proof_sha256=digest(encoded(final)))
                self.stage('completed')
                publish_json(self.root/'previous.json',dict(format=1,operation_id=self.record['id']))
                print('Scoped recovery verified; original failure and complete Backup retained. Installed release bytes unchanged.')
                return 0
            except BaseException:
                failed=self.record['stage'];self.record['recovery_settlement']['outcome']='failed_uncertain'
                self.stage('failed_uncertain',failed_stage=failed)
                raise Refusal('Scoped recovery outcome is not complete; preserve all evidence and do not retry.') from None
