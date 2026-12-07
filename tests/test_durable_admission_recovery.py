"""R2b durable admission and retry correlation; no real workers/providers."""
import asyncio
import json
from unittest.mock import AsyncMock

from agent_bridge.models import TurnResult
from agent_bridge.runner import AgentRunner
from agent_bridge.service import ChatService
from agent_bridge.uplink import GatewayUplink


def make_uplink(service):
    up = GatewayUplink(service.config, service)
    up._ws = AsyncMock()
    return up


async def call_rpc(up, op, payload, rid='rpc'):
    await up._handle_message(json.dumps({'type': 'rpc_request', 'request_id': rid,
                                        'op': op, 'payload': payload}))
    return json.loads(up._ws.send.call_args.args[0])


async def drain(service):
    tasks = list(service._active_turns.values())
    if tasks:
        await asyncio.wait_for(asyncio.gather(*tasks), 5)


async def test_post_duplicate_survives_service_and_uplink_recreation(service, config, store):
    conv = await service.start_conversation('grok', 'web')
    payload = {'conversation_id': conv.id, 'text': 'once'}
    first = await call_rpc(make_uplink(service), 'message.post', payload, 'durable-key')
    await drain(service)
    replacement = ChatService(config, store, AgentRunner(config))
    try:
        again = await call_rpc(make_uplink(replacement), 'message.post', payload, 'durable-key')
        await drain(replacement)
        assert first['status'] == again['status'] == 202
        assert first['payload']['message']['id'] == again['payload']['message']['id']
        assert first['payload']['run_identity'] == again['payload']['run_identity']
        assert len([m for m in await store.list_messages(conv.id) if m.role == 'user']) == 1
    finally:
        await replacement.aclose()
        await service.aclose()


async def test_recreated_uplink_rejects_changed_request_payload(service):
    conv = await service.start_conversation('grok', 'web')
    await call_rpc(make_uplink(service), 'message.post', {'conversation_id': conv.id, 'text': 'one'}, 'key')
    await drain(service)
    changed = await call_rpc(make_uplink(service), 'message.post', {'conversation_id': conv.id, 'text': 'two'}, 'key')
    await drain(service)
    assert changed['status'] == 409
    assert [m.content for m in await service.store.list_messages(conv.id) if m.role == 'user'] == ['one']


async def test_turn_replay_tracks_internal_retry_after_restart(service, config, store, monkeypatch):
    conv = await service.start_conversation('grok', 'web')
    await store.set_agent_session(conv.id, 'dead-session')
    runner = AsyncMock(side_effect=[TurnResult(ok=False, reply='', exit_code=1, error='session gone'),
                                    TurnResult(ok=True, reply='retry result', agent_session_id='fresh')])
    monkeypatch.setattr(service.runner, 'run_turn', runner)
    posted = await call_rpc(make_uplink(service), 'message.post', {'conversation_id': conv.id, 'text': 'retry'}, 'retry')
    await drain(service)
    initial = posted['payload']['run_identity']
    replacement = ChatService(config, store, AgentRunner(config))
    # A later unrelated reply must be excluded, even though it is newest.
    await store.add_message(conv.id, 'agent', 'unrelated', run_id='other')
    result = await call_rpc(make_uplink(replacement), 'run.replay',
                           {'conversation_id': conv.id, 'turn_identity': initial, 'after_id': 0})
    assert result['status'] == 200
    assert result['payload']['state'] == 'completed'
    assert result['payload']['running'] is False
    assert [m['content'] for m in result['payload']['messages'] if m['role'] == 'agent'] == ['retry result']
    assert result['payload']['run_identity'] != initial
    assert runner.await_count == 2
    await replacement.aclose()
    await service.aclose()


async def test_unknown_turn_replay_never_returns_conversation_messages(service):
    conv = await service.start_conversation('grok', 'web')
    await service.store.add_message(conv.id, 'agent', 'private unrelated', run_id='other')
    result = await call_rpc(make_uplink(service), 'run.replay',
                           {'conversation_id': conv.id, 'turn_identity': 'absent'})
    assert result['status'] == 404
    assert 'private unrelated' not in str(result)


async def test_ambiguous_admission_is_unknown_and_not_reexecuted(service, config, store):
    conv = await service.start_conversation('grok', 'web')
    # Model crash after commit, before any background task could be registered.
    receipt, created = await service.admissions.reserve(conv.id, 'maybe executed', turn_id='crashed')
    assert created
    replacement = ChatService(config, store, AgentRunner(config))
    try:
        state = await call_rpc(make_uplink(replacement), 'turn.get',
                               {'conversation_id': conv.id, 'turn_identity': 'crashed'})
        assert state['payload']['state'] == 'unknown'
        blocked = await call_rpc(make_uplink(replacement), 'message.post',
                                 {'conversation_id': conv.id, 'text': 'new work'}, 'new')
        assert blocked['status'] == 409
        assert replacement._active_turns == {}
        assert len(await store.list_messages(conv.id)) == 1
    finally:
        await replacement.aclose()


async def test_synchronous_send_records_durable_receipt(service):
    conv = await service.start_conversation('grok', 'telegram')
    result = await service.send(conv.id, 'sync')
    assert result.ok
    messages = await service.store.list_messages(conv.id)
    receipt = await service.admissions.for_message(messages[0].id)
    assert receipt['state'] == 'completed'
    assert receipt['latest_run_id'] == messages[-1].run_id
