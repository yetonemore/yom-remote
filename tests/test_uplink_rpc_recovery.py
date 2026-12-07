"""Real ChatService RPC contract, isolated SQLite and mock provider only."""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from agent_bridge.uplink import GatewayUplink


async def rpc(up, op, payload=None, request_id='r1'):
    up._ws.send.reset_mock()
    await up._handle_message(json.dumps({'type': 'rpc_request', 'request_id': request_id,
                                         'op': op, 'payload': payload or {}}))
    assert up._ws.send.await_count == 1, 'RPC must respond, not silently drop requests'
    return json.loads(up._ws.send.call_args.args[0])


@pytest.fixture
async def up(config, service):
    obj = GatewayUplink(config, service)
    obj._ws = AsyncMock()
    yield obj
    for task in list(service._active_turns.values()):
        await asyncio.wait_for(task, 3)


async def test_create_post_replay_real_service(up, service):
    created = await rpc(up, 'conversation.create', {'surface_id': 'grok'})
    assert created['status'] == 201
    cid = created['payload']['id']
    posted = await rpc(up, 'message.post', {'conversation_id': cid, 'text': 'hello'}, 'post')
    assert posted['status'] == 202
    assert posted['payload']['generation'] > 0
    assert posted['payload']['run_identity']
    if cid in service._active_turns:
        await service._active_turns[cid]
    result = await rpc(up, 'run.replay', {'conversation_id': cid, 'after_id': posted['payload']['message']['id']}, 'replay')
    assert result['payload']['running'] is False
    assert result['payload']['messages'][-1]['role'] == 'agent'


@pytest.mark.parametrize('op', ['shell.exec', 'action.run', 'file.read', 'job.start'])
async def test_forbidden_operations(up, op):
    assert (await rpc(up, op))['status'] == 403


async def test_duplicate_post_and_conflicting_request_id(up, service):
    cid = (await rpc(up, 'conversation.create', {'surface_id': 'grok'}))['payload']['id']
    payload = {'conversation_id': cid, 'text': 'one turn'}
    first = await rpc(up, 'message.post', payload, 'same')
    again = await rpc(up, 'message.post', payload, 'same')
    assert again == first
    conflict = await rpc(up, 'message.post', {**payload, 'text': 'different'}, 'same')
    assert conflict['status'] == 409
    msgs = await service.store.list_messages(cid)
    assert sum(m.role == 'user' for m in msgs) == 1


async def test_stop_requires_identity_and_uses_service_fence(up, service):
    cid = (await rpc(up, 'conversation.create', {'surface_id': 'grok'}))['payload']['id']
    service.runtime.begin(cid, run_id='new', kind='grok')
    service.stop_turn = AsyncMock()
    assert (await rpc(up, 'turn.stop', {'conversation_id': cid}, 'no-fence'))['status'] == 409
    service.stop_turn.assert_not_awaited()
    from agent_bridge.service import StopOutcome
    service.stop_turn.return_value = StopOutcome(cancelled=False, reason='stale stop refused', run_id='new', generation=3)
    result = await rpc(up, 'turn.stop', {'conversation_id': cid, 'run_identity': 'old', 'generation': 2}, 'stale')
    assert result['status'] == 409
    service.stop_turn.assert_awaited_once_with(cid, run_id='old', generation=2)


async def test_busy_post_rejected(up, service):
    cid = (await rpc(up, 'conversation.create', {'surface_id': 'grok'}))['payload']['id']
    from unittest.mock import patch
    with patch.object(service, 'turn_running', return_value=True):
        assert (await rpc(up, 'message.post', {'conversation_id': cid, 'text': 'second'}, 'post'))['status'] == 409
    assert await service.store.count_messages(cid) == 0


async def test_rate_limit_is_not_accepted(up, service):
    cid = (await rpc(up, 'conversation.create', {'surface_id': 'grok'}))['payload']['id']
    service._check_rate_limit = AsyncMock(return_value='Rate limit reached')
    result = await rpc(up, 'message.post', {'conversation_id': cid, 'text': 'hello'}, 'post')
    assert result['status'] == 409
    assert not service.turn_running(cid)


@pytest.mark.parametrize('message', ['[]', 'null', '17', '"text"', '{'])
async def test_malformed_frames_do_not_crash(up, message):
    await up._handle_message(message)


async def test_unknown_conversation(up):
    assert (await rpc(up, 'turn.get', {'conversation_id': 'missing'}))['status'] == 404


async def test_stale_stop_preserves_newer_real_runtime(up, service):
    cid = (await rpc(up, 'conversation.create', {'surface_id': 'grok'}))['payload']['id']
    service.runtime.begin(cid, run_id='new', kind='grok', seed_generation=2)
    service._do_cancel = AsyncMock(return_value=(True, False))
    result = await rpc(up, 'turn.stop', {'conversation_id': cid, 'run_identity': 'old', 'generation': 2}, 'old-stop')
    assert result['status'] == 409
    service._do_cancel.assert_not_awaited()
    assert service.runtime.current_run_identity(cid)['run_id'] == 'new'


async def test_stop_matching_real_runtime(up, service):
    cid = (await rpc(up, 'conversation.create', {'surface_id': 'grok'}))['payload']['id']
    service.runtime.begin(cid, run_id='owned', kind='grok')
    service._do_cancel = AsyncMock(return_value=(True, False))
    result = await rpc(up, 'turn.stop', {'conversation_id': cid, 'run_identity': 'owned', 'generation': 1}, 'stop')
    assert result['status'] == 200
    assert result['payload']['cancelled'] is True
    service._do_cancel.assert_awaited_once()
