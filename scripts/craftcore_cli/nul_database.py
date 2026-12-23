"""Bounded PostgreSQL 16 read-only lifecycle inspection using the stdlib.

No installed Python, application imports, dump, decryption or initialization.
Only fixed SELECTs are exposed. SCRAM server proof is mandatory; no auth fallback.
"""
from __future__ import annotations
import base64
import hashlib
import hmac
import os
import socket
import struct
import time
from .common import Refusal

GATES = (
    "SELECT count(*) FROM chat_runs WHERE status IS NULL OR status NOT IN ('completed','failed') OR terminal_reason IS NULL",
    "SELECT count(*) FROM pending_external_operations WHERE state IS NULL OR state NOT IN ('executed_ok','executed_error','rejected','cancelled') OR (state IN ('executed_ok','executed_error') AND result IS NULL)",
    "SELECT count(*) FROM chat_runs WHERE completion_notification_state IS NOT NULL AND completion_notification_state NOT IN ('sent','failed')",
    "SELECT count(*) FROM chat_run_provider_attempts WHERE provider_invoked AND completed_at IS NULL",
    "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid() AND backend_type='client backend'",
    "SELECT count(*) FROM pg_prepared_xacts WHERE database=current_database()",
    "SELECT count(*) FROM pg_subscription WHERE subdbid=(SELECT oid FROM pg_database WHERE datname=current_database())",
    "SELECT count(*) FROM terminal_execution_history WHERE cleanup_confirmed IS FALSE OR final_group_alive IS TRUE OR termination_error_category IS NOT NULL",
)


class Connection:
    def __init__(self, values):
        self.socket = socket.create_connection(('127.0.0.1', int(values['POSTGRES_PORT'])), timeout=5)
        self.socket.settimeout(5)
        self.total = 0
        self.deadline = time.monotonic() + 30
        try:
            options = dict(user=values['POSTGRES_USER'], database=values['POSTGRES_DB'],
                application_name='craftcore-nul-inspection', client_encoding='UTF8',
                options='-c default_transaction_read_only=on -c statement_timeout=5000 -c lock_timeout=1000')
            body = struct.pack('!I', 196608) + b''.join(k.encode() + b'\0' + v.encode() + b'\0' for k, v in options.items()) + b'\0'
            self.socket.sendall(struct.pack('!I', len(body) + 4) + body)
            authenticated, signature = False, None
            first, server_first, nonce = None, None, None
            while True:
                kind, data = self.message()
                if kind == b'R':
                    method = struct.unpack('!I', data[:4])[0]
                    if method == 10 and first is None:
                        if b'SCRAM-SHA-256\0' not in data[4:].split(b'\0\0')[0] + b'\0':
                            raise Refusal('PostgreSQL SCRAM-SHA-256 is required.')
                        nonce = base64.b64encode(os.urandom(24)).decode()
                        # PostgreSQL authenticates the startup user, not SCRAM's
                        # ignored username field. No credential is put in argv.
                        first = 'n=,r=' + nonce
                        payload = ('n,,' + first).encode()
                        self.send(b'p', b'SCRAM-SHA-256\0' + struct.pack('!I', len(payload)) + payload)
                    elif method == 11 and first is not None and signature is None:
                        server_first = data[4:].decode('ascii')
                        attrs = dict(x.split('=', 1) for x in server_first.split(','))
                        if set(attrs) != {'r', 's', 'i'} or not attrs['r'].startswith(nonce) or attrs['r'] == nonce:
                            raise Refusal('PostgreSQL SCRAM challenge is invalid.')
                        rounds = int(attrs['i'])
                        if not 4096 <= rounds <= 1000000:
                            raise Refusal('PostgreSQL SCRAM work factor is unsupported.')
                        salt = base64.b64decode(attrs['s'], validate=True)
                        if not 8 <= len(salt) <= 128:
                            raise Refusal('PostgreSQL SCRAM salt is invalid.')
                        salted = hashlib.pbkdf2_hmac('sha256', values['POSTGRES_PASSWORD'].encode(), salt, rounds)
                        final = 'c=biws,r=' + attrs['r']
                        auth = (first + ',' + server_first + ',' + final).encode()
                        client_key = hmac.digest(salted, b'Client Key', 'sha256')
                        client_sig = hmac.digest(hashlib.sha256(client_key).digest(), auth, 'sha256')
                        proof = bytes(a ^ b for a, b in zip(client_key, client_sig))
                        signature = hmac.digest(hmac.digest(salted, b'Server Key', 'sha256'), auth, 'sha256')
                        self.send(b'p', (final + ',p=' + base64.b64encode(proof).decode()).encode())
                    elif method == 12 and signature is not None:
                        attrs = dict(x.split('=', 1) for x in data[4:].decode('ascii').split(','))
                        if set(attrs) != {'v'} or not hmac.compare_digest(base64.b64decode(attrs['v'], validate=True), signature):
                            raise Refusal('PostgreSQL SCRAM server identity proof failed.')
                        authenticated = True
                    elif method == 0 and authenticated:
                        pass
                    else:
                        raise Refusal('Unsupported PostgreSQL authentication sequence.')
                elif kind == b'Z':
                    if not authenticated or data != b'I':
                        raise Refusal('PostgreSQL connection is not authenticated and idle.')
                    break
                elif kind not in (b'S', b'K', b'N'):
                    raise Refusal('PostgreSQL authentication or protocol failure.')
        except BaseException:
            self.close()
            raise

    def receive(self, size):
        value = bytearray()
        while len(value) < size:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise Refusal('Read-only PostgreSQL inspection deadline exceeded.')
            self.socket.settimeout(min(5, remaining))
            part = self.socket.recv(size - len(value))
            if not part:
                raise Refusal('PostgreSQL connection ended without proof.')
            value.extend(part)
        return bytes(value)

    def message(self):
        kind = self.receive(1)
        length = struct.unpack('!I', self.receive(4))[0]
        self.total += length
        if not 4 <= length <= 65536 or self.total > 1024 * 1024:
            raise Refusal('PostgreSQL inspection exceeds bounds.')
        return kind, self.receive(length - 4)

    def send(self, kind, body):
        self.socket.sendall(kind + struct.pack('!I', len(body) + 4) + body)

    def query(self, sql):
        self.send(b'Q', sql.encode() + b'\0')
        rows = []
        while True:
            kind, data = self.message()
            if kind == b'D':
                count = struct.unpack('!H', data[:2])[0]
                at, row = 2, []
                for _ in range(count):
                    size = struct.unpack('!i', data[at:at+4])[0]
                    at += 4
                    if size < 0:
                        row.append(None)
                    else:
                        row.append(data[at:at+size].decode('utf-8'))
                        at += size
                if at != len(data) or len(rows) >= 100:
                    raise Refusal('Unexpected PostgreSQL row shape.')
                rows.append(row)
            elif kind == b'Z':
                return rows
            elif kind not in (b'T', b'C', b'N', b'S'):
                raise Refusal('Read-only PostgreSQL lifecycle inspection failed; no startup or repair attempted.')

    def close(self):
        self.socket.close()


def inspect(values):
    connection = None
    try:
        connection = Connection(values)
        connection.query('BEGIN READ ONLY')
        identity = connection.query("SELECT current_setting('server_version_num'),current_database(),current_user,current_setting('transaction_read_only')")
        if (len(identity) != 1 or len(identity[0]) != 4 or not 160000 <= int(identity[0][0]) < 170000
                or identity[0][1:] != [values['POSTGRES_DB'], values['POSTGRES_USER'], 'on']):
            raise Refusal('Dedicated PostgreSQL identity/read-only proof failed.')
        for sql in GATES:
            if connection.query(sql) != [['0']]:
                raise Refusal('Active/unknown work, external DB client or unverified cleanup remains; finish it explicitly.')
        connection.query('ROLLBACK')
        return dict(postgres_major=16, lifecycle_writers='none-observed')
    except (OSError, ValueError, KeyError, UnicodeError, struct.error):
        raise Refusal('Read-only PostgreSQL inspection unavailable; no database absence inferred.') from None
    finally:
        if connection is not None:
            connection.close()
