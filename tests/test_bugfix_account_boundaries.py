"""Regression cases for account isolation and delayed-send races."""
import asyncio
from types import SimpleNamespace

import pytest

from src.identity.session import SessionKey
from src.repositories.business_repository import BusinessOperationRecord, BusinessRepository
from src.runtime.account_assembly import AccountScopeSender, AccountSendReceipt
from src.runtime.business_outbox import BusinessOutbox


@pytest.mark.parametrize('field,value', [('account_id','a|private'),('external_id','id|topic'),('external_id',1)])
def test_session_components_cannot_alias_another_key(field, value):
    args = dict(account_id='a', conversation_type='private', external_id='id')
    args[field] = value
    with pytest.raises(ValueError):
        SessionKey(**args)


@pytest.mark.asyncio
async def test_sender_rejects_wrong_account_and_wrong_conversation_type():
    calls = []
    async def dispatch(*args):
        calls.append(args)
        return {'ok': True, 'data': {'message_id':'1'}}
    sender = AccountScopeSender('a', 'onebot11', SimpleNamespace(dispatch_action=dispatch))
    for key in [SessionKey('b','private','id'), SessionKey('a','group','id')]:
        result = await sender.send_private_receipt(key, 'hello')
        assert result.state == 'failed'
    assert calls == []


@pytest.mark.asyncio
async def test_outbox_rejects_runtime_account_mismatch(tmp_path):
    repo = BusinessRepository(str(tmp_path/'biz.db'))
    try:
        with pytest.raises(ValueError):
            await BusinessOutbox(repo).send(SimpleNamespace(account_id='b',sender=None),
                                           SessionKey('a','private','id'),'hello',operation_key='key')
        assert repo.get_operation('key') is None
    finally:
        repo.close()


@pytest.mark.asyncio
async def test_duplicate_operation_cannot_return_foreign_account_record(tmp_path):
    repo = BusinessRepository(str(tmp_path/'biz.db'))
    try:
        repo.claim_operation(BusinessOperationRecord(operation_key='same',account_id='b',
            session_key=SessionKey('b','private','id').composite(),status='unknown'))
        with pytest.raises(ValueError):
            await BusinessOutbox(repo).send(SimpleNamespace(account_id='a',sender=None),
                SessionKey('a','private','id'),'hello',operation_key='same')
    finally:
        repo.close()


@pytest.mark.asyncio
async def test_delayed_receipt_cannot_overwrite_manual_resolution(tmp_path):
    repo = BusinessRepository(str(tmp_path/'biz.db'))
    started, finish = asyncio.Event(), asyncio.Event()
    async def send(*args):
        started.set()
        await finish.wait()
        return AccountSendReceipt(ok=False,error='late failure')
    outbox = BusinessOutbox(repo)
    runtime = SimpleNamespace(account_id='a',sender=SimpleNamespace(send_private_receipt=send))
    try:
        task = asyncio.create_task(outbox.send(runtime,SessionKey('a','private','id'), 'hello',operation_key='race'))
        await started.wait()
        assert outbox.confirm_delivered('race','remote-proof')
        finish.set()
        await task
        record = outbox.get('race')
        assert record.status == 'accepted'
        assert record.upstream_message_id == 'remote-proof'
    finally:
        repo.close()


@pytest.mark.asyncio
async def test_cached_sender_rechecks_disabled_account_before_dispatch():
    calls=[]
    account=SimpleNamespace(status='active')
    async def dispatch(*args):
        calls.append(args)
        return {'ok':True,'data':{'message_id':'1'}}
    sender=AccountScopeSender('a','onebot11',SimpleNamespace(dispatch_action=dispatch),account_lookup=lambda _:account)
    key=SessionKey('a','private','id')
    assert (await sender.send_private_receipt(key,'first')).state=='accepted'
    account.status='disabled'
    assert (await sender.send_private_receipt(key,'second')).state=='failed'
    assert len(calls)==1
