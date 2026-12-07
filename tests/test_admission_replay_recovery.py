"""Concurrent local/gateway admission and run-attributed replay regressions."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from agent_bridge.uplink import GatewayUplink
from agent_bridge.web.api import post_message


@pytest.fixture
async def active_service(service, monkeypatch):
    original = service.runner.run_turn
    entered, release = asyncio.Event(), asyncio.Event()
    tasks = []
    async def slow(*args, **kwargs):
        tasks.append(asyncio.current_task())
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)
    monkeypatch.setattr(service.runner, 'run_turn', slow)
    yield service, entered, release
    release.set()
    # Include BTW tasks that acquire the turn lock after the first exits.
    async def drain():
        while service.turn_running(cid if (cid := next(iter(service._active_turns), '')) else ''):
            await asyncio.sleep(0.01)
    await asyncio.wait_for(drain(), 3)
    await asyncio.gather(*tasks, return_exceptions=True)
    await service.aclose()


def make_uplink(service):
    up = GatewayUplink(service.config, service)
    up._ws = AsyncMock()
    return up


async def call_rpc(up, op, payload, rid='rpc'):
    await up._handle_message(json.dumps({'type': 'rpc_request', 'request_id': rid,
                                        'op': op, 'payload': payload}))
    return json.loads(up._ws.send.call_args.args[0])


async def test_simultaneous_local_api_and_gateway_accept_only_one(active_service):
    svc, entered, release = active_service
    conv = await svc.start_conversation('grok', 'web')
    up = make_uplink(svc)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(service=svc)),
                              json=AsyncMock(return_value={'text': 'local'}))
    local, remote = await asyncio.gather(post_message(request, conv.id),
        call_rpc(up, 'message.post', {'conversation_id': conv.id, 'text': 'remote'}))
    assert sorted([local.status_code, remote['status']]) == [202, 409]
    msgs = await svc.store.list_messages(conv.id)
    assert sum(m.role == 'user' for m in msgs) == 1


async def test_direct_service_double_admission_is_rejected(active_service):
    svc, entered, release = active_service
    conv = await svc.start_conversation('grok', 'web')
    outcomes = await asyncio.gather(svc.start_turn(conv.id, 'one'), svc.start_turn(conv.id, 'two'), return_exceptions=True)
    assert sum(type(x).__name__ == 'TurnBusyError' for x in outcomes) == 1
    assert sum(m.role == 'user' for m in await svc.store.list_messages(conv.id)) == 1


async def test_explicit_queue_still_runs_in_order(active_service):
    svc, entered, release = active_service
    conv = await svc.start_conversation('grok', 'web')
    first = await svc.start_turn(conv.id, 'first')
    await asyncio.wait_for(entered.wait(), 1)
    queued = await svc.start_turn(conv.id, 'btw', allow_queue=True)
    assert queued is not None
    release.set()
    last = svc._active_turns[conv.id]
    await asyncio.wait_for(last, 3)
    msgs = await svc.store.list_messages(conv.id)
    assert [m.content for m in msgs if m.role == 'user'] == ['first', 'btw']
    replies = [m for m in msgs if m.role == 'agent']
    assert len(replies) == 2
    assert [m.run_id for m in replies] == [svc.admitted_run_id(first.id), svc.admitted_run_id(queued.id)]
    assert replies[0].run_id != replies[1].run_id


async def test_stale_run_replay_cannot_return_newer_reply(service):
    conv = await service.start_conversation('grok', 'web')
    service.runtime.begin(conv.id, run_id='newer-run', kind='grok')
    await service.store.add_message(conv.id, 'agent', 'newer result', run_id='newer-run')
    result = await call_rpc(make_uplink(service), 'run.replay',
                           {'conversation_id': conv.id, 'after_id': 0, 'run_identity': 'old-run'})
    assert result['status'] == 409
    assert 'newer result' not in json.dumps(result)


async def test_matching_replay_excludes_unrelated_messages(service):
    conv = await service.start_conversation('grok', 'web')
    service.runtime.begin(conv.id, run_id='wanted', kind='grok')
    await service.store.add_message(conv.id, 'agent', 'unrelated', run_id='old-run')
    await service.store.add_message(conv.id, 'agent', 'wanted result', run_id='wanted')
    result = await call_rpc(make_uplink(service), 'run.replay',
                           {'conversation_id': conv.id, 'after_id': 0, 'run_identity': 'wanted'})
    assert result['status'] == 200
    assert [m['content'] for m in result['payload']['messages']] == ['wanted result']
    assert result['payload']['run_identity'] == 'wanted'


async def test_post_identity_belongs_to_admitted_message_not_later_run(service, monkeypatch):
    conv = await service.start_conversation('grok', 'web')
    original = service.start_turn
    async def admitted_then_superseded(cid, text, **kwargs):
        msg = await original(cid, text, **kwargs)
        await service._active_turns[cid]
        service.runtime.begin(cid, run_id='unrelated-later-run', kind='grok')
        return msg
    monkeypatch.setattr(service, 'start_turn', admitted_then_superseded)
    result = await call_rpc(make_uplink(service), 'message.post',
                           {'conversation_id': conv.id, 'text': 'owned'})
    assert result['status'] == 202
    messages = await service.store.list_messages(conv.id)
    owned = next(m.run_id for m in messages if m.role == 'agent')
    assert owned
    assert result['payload']['run_identity'] == owned
    assert result['payload']['run_identity'] != 'unrelated-later-run'


async def test_concurrent_conversations_keep_their_admitted_identity(service):
    first = await service.start_conversation('grok', 'web')
    second = await service.start_conversation('grok', 'web')
    messages = await asyncio.gather(service.start_turn(first.id, 'one'),
                                    service.start_turn(second.id, 'two'))
    await asyncio.gather(*list(service._active_turns.values()))
    ids = []
    for conv, msg in zip((first, second), messages):
        reply = next(m for m in await service.store.list_messages(conv.id) if m.role == 'agent')
        assert reply.run_id == service.admitted_run_id(msg.id)
        ids.append(reply.run_id)
    assert all(ids) and len(set(ids)) == 2
