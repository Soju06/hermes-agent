"""`hermes sessions prune` while the always-on gateway owns state.db (live smoke LS-F7).

The gateway is always up, so a CLI prune that refuses whenever a process holds the store (and
deletes under it with ``--force``) is unusable or a second writer. With a ready owner the CLI only
reads its preview; the owner deletes through ``session.prune`` with the housekeeping retirement
path, which keeps a retained reset child's logical owner. A REAL foreign process holds the store,
as the gateway does; the owner end is the production ``AuthorityConnection`` dispatch.
"""
import subprocess
import sys
import time
from argparse import Namespace
from contextlib import asynccontextmanager
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from gateway.session_authority import LiveSession, SessionAuthority
from gateway.session_controls import AuthorityConnection
from hermes_cli import sessions_cmd
from persistence.authority.runtime import Reset
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_read import session_row, transcript_rows
from tests.fixtures.storage_seed import seed_messages, seed_session

pytestmark = pytest.mark.platforms("posix")  # the holder scan the old path refused on is POSIX-only

_HOLDER = ("import sqlite3, sys\nconn = sqlite3.connect(sys.argv[1])\n"
           "conn.execute('SELECT count(*) FROM sqlite_master')\nprint('ready', flush=True)\nsys.stdin.readline()\n")


def _aged(handle, sid, days, *, ended=True):
    at = time.time() - days * 86400

    def write(conn):  # last activity = freshest of row activity and the latest message
        conn.execute('UPDATE sessions SET started_at=?, last_activity_at=?, ended_at=? WHERE id=?',
                     (at, at, at if ended else None, sid))
        conn.execute('UPDATE messages SET timestamp=? WHERE session_id=?', (at, sid))
    raw_holder(handle)._execute_write(write)


def _local_session(handle, epoch, cwd):
    """Commit a local session (policy receipt and route), the conversation a reset publishes a fresh target for."""
    from gateway.config import Platform
    from gateway.session import SessionEntry, SessionSource
    from gateway.session_lifecycle import _now
    from gateway.session_local import commit_local_session
    from gateway.session_policy import build_policy
    from persistence.authority.bindings import local_session_id
    sid = local_session_id('profile', 'human', 'r')
    source = SessionSource(platform=Platform.LOCAL, chat_id=sid, user_id='human', chat_type='dm')
    now = _now()
    entry = SessionEntry('local:' + sid, sid, now, now, origin=source, platform=Platform.LOCAL)
    policy = build_policy({'source': 'cli', 'cwd': str(cwd), 'model': 'm', 'toolsets': []},
                          {'platform_toolsets': {'cli': []}}, private_secrets={})
    commit_local_session(handle, epoch=epoch, receipt={
        'profile_id': 'profile', 'principal_id': 'human', 'request_id': 'r', 'session_id': sid,
        'route': entry.session_key, 'entry': entry.to_dict(), 'policy': asdict(policy)})
    return sid


def _reset(handle, epoch, sid):
    """Reset the local session through the runtime authority; returns the fresh physical target's id."""
    session = handle.sessions.get(sid)
    outcome = handle.runtime.mutate(epoch, principal_id='human', session_id=sid,
                                    request_id='reset-' + str(session.runtime_revision),
                                    expected_revision=session.runtime_revision, command=Reset(),
                                    expected_generation=session.runtime_generation, owner=None)
    return outcome.result['target_session_id']


def _connection(authority, *, operator, native=True):
    identity = {'user_id': 'local-operator', 'provider': 'local', 'profile_id': authority.profile_id,
                'instance_id': authority.instance_id, 'native_bootstrap': native,
                'capabilities': ['session:create', 'session:read', 'session:submit', 'session:control']}
    return AuthorityConnection(authority, object(), identity, operator=operator)


@pytest.fixture
def owned_store(monkeypatch, tmp_path):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    handle = open_persistence(profile_scope(home=tmp_path))
    epoch = handle.runtime.begin_epoch(instance_id='owner')
    retired = []
    runner = SimpleNamespace(_draining=False, session_store=SimpleNamespace(retire_runtime_sessions=retired.extend))
    authority = SessionAuthority(runner, profile_id=str(tmp_path), instance_id='owner', epoch=epoch, persistence=handle)
    owner = _local_session(handle, epoch, tmp_path)
    child = _reset(handle, epoch, owner)  # ends `owner`, keeps it as the FIFO owner
    seed_messages(handle, child, {'role': 'user', 'content': 'kept turn'})
    _aged(handle, owner, 200)
    for sid, source, days in (('old-cli', 'cli', 200), ('old-cron', 'cron', 200), ('fresh-cli', 'cli', 1)):
        seed_session(handle, sid, source)
        seed_messages(handle, sid, {'role': 'user', 'content': sid})
        _aged(handle, sid, days)
    authority.sessions['old-cli'] = LiveSession(None, 'route-old-cli')  # resident in owner memory
    with handle:
        yield SimpleNamespace(handle=handle, authority=authority, owner=owner, child=child, retired=retired,
                              path=tmp_path / 'state.db')


def _serve_owner(monkeypatch, authority):
    """``hermes sessions prune`` discovers a ready gateway whose socket is *authority*'s production dispatch."""
    from hermes_cli import gateway_client
    from hermes_cli import gateway_runtime
    from hermes_cli.gateway_client import rpc_error

    @asynccontextmanager
    async def owner_socket(*_args, **_kwargs):
        connection = _connection(authority, operator=True)

        async def rpc(method, _timeout=None, **params):
            frame = await connection.dispatch({'id': 1, 'method': method, 'params': params})
            if 'error' in frame:
                raise rpc_error(frame['error'])
            return frame['result']
        try:
            yield SimpleNamespace(rpc=rpc)
        finally:
            await connection.close()

    monkeypatch.setattr(gateway_runtime, 'discover_gateway_endpoint',
                        lambda home, **_: gateway_runtime.GatewayDiscovery('ready', endpoint=object()))
    monkeypatch.setattr(gateway_client, 'connect_gateway', owner_socket)


def _prune_args(**overrides):
    args = Namespace(sessions_action='prune', dry_run=False, yes=True, force=False, never_active=False,
                     include_archived=False, include_pinned=False, ids_file=None,
                     **{name: None for name in sessions_cmd._FILTER_ARGS})
    for name, value in overrides.items():
        setattr(args, name, value)
    return args


def test_prune_under_the_live_owner_is_applied_by_the_owner_not_refused(owned_store, monkeypatch, capsys):
    import persistence_assembly
    store = owned_store
    holder = subprocess.Popen([sys.executable, '-c', _HOLDER, str(store.path)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert holder.stdout.readline().strip() == 'ready'
    opened = []
    real_reader, real_writer = persistence_assembly.open_persistence_reader, persistence_assembly.open_persistence

    def recording_reader(*args, **kwargs):
        opened.append(True)
        return real_reader(*args, **kwargs)

    def recording_writer(*args, **kwargs):
        opened.append(False)
        return real_writer(*args, **kwargs)

    _serve_owner(monkeypatch, store.authority)
    monkeypatch.setattr(persistence_assembly, 'open_persistence_reader', recording_reader)
    monkeypatch.setattr(persistence_assembly, 'open_persistence', recording_writer)
    args = _prune_args(older_than='90')
    try:
        assert sessions_cmd.cmd_sessions(args) in (None, 0)
    finally:
        holder.stdin.close()
        holder.wait(timeout=10)
    out = capsys.readouterr().out
    assert 'Refusing' not in out and 'Pruned 2 session(s).' in out, out
    handle = store.handle
    # --older-than honoured; the retained reset child's logical owner and its history survive.
    assert session_row(handle, 'old-cli') is None and session_row(handle, 'old-cron') is None
    assert session_row(handle, 'fresh-cli') is not None and session_row(handle, store.owner) is not None
    assert [m['content'] for m in transcript_rows(handle, store.child)] == ['kept turn']
    # The CLI never opened a writer; the owner retired the deleted ids from its own memory too.
    assert opened == [True], opened
    assert 'old-cli' not in store.authority.sessions and set(store.retired) == {'old-cli', 'old-cron'}


@pytest.mark.asyncio
@pytest.mark.parametrize('grant', ['viewer', 'remote_operator'])
async def test_owner_prune_is_local_operator_only(owned_store, grant):
    """Store-wide deletion across every principal's rows: only the native local operator ticket."""
    connection = _connection(owned_store.authority, operator=grant == 'remote_operator',
                             native=grant != 'remote_operator')
    try:
        refused = await connection.dispatch({'id': 1, 'method': 'session.prune',
                                             'params': {'filters': {'older_than_days': 0}}})
    finally:
        await connection.close()
    assert refused['error']['message'] == 'permission_denied', refused
    assert session_row(owned_store.handle, 'old-cli') is not None


@pytest.mark.parametrize('path', ['owner', 'local'])
def test_an_ids_file_fences_the_prune_on_both_dispatch_paths(owned_store, monkeypatch, tmp_path, capsys, path):
    """`--ids-file` (the janitor's verified export): only listed ids that still match are deleted,
    through the owner's ``session.prune`` and through the local prune alike."""
    if path == 'owner':
        _serve_owner(monkeypatch, owned_store.authority)
    import argparse
    from hermes_cli.subcommands.sessions import build_sessions_parser
    ids_file = tmp_path / 'exported.ids'
    ids_file.write_text('old-cli\n\nfresh-cli\n')  # old-cron is eligible but was never exported
    parser = argparse.ArgumentParser()
    build_sessions_parser(parser.add_subparsers(dest='command'), cmd_sessions=sessions_cmd.cmd_sessions)
    args = parser.parse_args(['sessions', 'prune', '--older-than', '90', '--ids-file', str(ids_file), '--yes'])
    assert args.func(args) in (None, 0)
    assert 'Pruned 1 session(s).' in capsys.readouterr().out
    handle = owned_store.handle
    assert session_row(handle, 'old-cli') is None
    assert session_row(handle, 'old-cron') is not None and session_row(handle, 'fresh-cli') is not None


@pytest.mark.asyncio
@pytest.mark.parametrize('session_ids, deleted', [
    ([], 0), (['old-cli', 'fresh-cli'], 1),
    ('old-cli', None), ([''], None), ([7], None), ({'old-cli': 1}, None), ('oversized', None),
])
async def test_owner_prune_accepts_only_a_bounded_list_of_ids_as_its_fence(owned_store, session_ids, deleted):
    if session_ids == 'oversized':
        from persistence.housekeeping.maintenance import PRUNE_MAX_SESSION_IDS
        session_ids = ['old-cli'] * (PRUNE_MAX_SESSION_IDS + 1)
    connection = _connection(owned_store.authority, operator=True)
    try:
        frame = await connection.dispatch({'id': 1, 'method': 'session.prune', 'params': {'filters': {
            'older_than_days': 90, 'archived': False, 'session_ids': session_ids}}})
    finally:
        await connection.close()
    if deleted is None:
        assert frame['error']['message'] == 'invalid_params', frame
    else:
        assert frame['result']['deleted'] == deleted, frame
    assert (session_row(owned_store.handle, 'old-cli') is None) is bool(deleted)
    assert session_row(owned_store.handle, 'old-cron') is not None
