import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.api import scans
from app.core.config import settings
from app.db import session
from app.db.models import Base, Document, Scan, ScanStatus, User
from app.services import chestnyznak, cz_logger
from app.services.chestnyznak import ChestnyZnakService, CisCheck
from app.worker import tasks

PREFIX = '010462718329680621'
TAIL = '\x1d93ryrd'
SHORT = PREFIX + 'zNda7' + TAIL
CIS = PREFIX + 'zNGSda7'
FULL = CIS + TAIL


@pytest.mark.parametrize('body,valid', [({'result': True}, True), ({'result': False, 'codes': []}, False),
                                       ({'codes': []}, False), ({'result': False, 'codes': [FULL]}, False)])
async def test_full_check_requires_explicit_positive_for_exact_payload(monkeypatch, body, valid):
    import json
    def respond(request):
        assert request.url.path.endswith('/cises/check') and json.loads(request.content) == {'codes': [FULL]}
        return httpx.Response(200, json=body)
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(cz_logger, 'log_cz_request', AsyncMock())
    cz = ChestnyZnakService(token='test', mock=False, product_groups=['otp'])
    assert await cz.check_full_code(FULL) == (valid, False)


@pytest.mark.skipif(os.getenv('AUDIT_POSTGRES') != '1', reason='isolated PostgreSQL required')
@pytest.mark.parametrize('case', ['receipt', 'child', 'ambiguous', 'unaccepted', 'foreign', 'busy', 'bad_tail',
                                 'owner_mismatch', 'withdrawn', 'timeout', 'original_valid', 'race'])
async def test_scan_to_shipment_payload(monkeypatch, case):
    engine = create_async_engine(settings.DATABASE_URL, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    monkeypatch.setattr(session, 'AsyncSessionLocal', factory)
    monkeypatch.setattr(settings, 'CZ_MOCK_MODE', False)
    enqueue = Mock()
    monkeypatch.setattr(tasks.verify_code_task, 'delay', enqueue)
    monkeypatch.setattr(tasks, '_get_cz_token', AsyncMock(return_value='test'))
    monkeypatch.setattr(tasks, '_get_cz_source', AsyncMock(return_value=SimpleNamespace(cz_inn='123', cz_product_groups=['otp'])))
    monkeypatch.setattr(tasks, '_push_ws_update', AsyncMock())
    def check(codes):
        code, = codes
        found = code == FULL or case == 'original_valid'
        return [CisCheck(code=code, found=found, status='INTRODUCED' if found else None,
                         package_type='UNIT', gtin=PREFIX[2:16], mark_withdraw=case == 'withdrawn',
                         owner_inn='456' if case == 'owner_mismatch' else '123')]
    monkeypatch.setattr(chestnyznak.ChestnyZnakService, 'check_codes', AsyncMock(side_effect=check))
    crypto = AsyncMock(return_value=(case not in {'bad_tail', 'timeout'}, case == 'timeout'))
    monkeypatch.setattr(chestnyznak.ChestnyZnakService, 'check_full_code', crypto)
    try:
        async with factory() as db:
            user = User(id=uuid4(), email=f'{uuid4()}@example.test', password_hash='test')
            db.add(user)
            await db.flush()
            owner = user
            if case == 'foreign':
                owner = User(id=uuid4(), email=f'{uuid4()}@example.test', password_hash='test')
                db.add(owner)
                await db.flush()
            receipt = Document(user_id=owner.id, name='receipt', kind='supply',
                               status='draft' if case == 'unaccepted' else 'accepted')
            doc = Document(user_id=user.id, name='shipment', kind='demand', status='draft',
                           plan=[{'gtin': PREFIX[2:16], 'product_id': 'product', 'expected_qty': 2}])
            db.add_all([receipt, doc])
            await db.flush()
            db.add(Scan(document_id=receipt.id, code='box' if case == 'child' else CIS,
                        child_codes=[CIS] if case == 'child' else None, status='valid'))
            if case == 'ambiguous':
                db.add(Scan(document_id=receipt.id, code=PREFIX+'GSzNda7', status='valid'))
            if case == 'busy':
                db.add(Scan(document_id=doc.id, code=FULL, status='scanned'))
            await db.commit()
            req = scans.CreateScanRequest(document_id=doc.id, code=SHORT)
            created = await scans.create_scan(req, user, db)
            enqueue.assert_called_once_with(str(created.id), SHORT, str(user.id))
            if case == 'race':
                # Both documents can hold the same short input if an earlier check rejected it.
                first = await db.get(Scan, created.id)
                first.status = ScanStatus.invalid
                other = Document(user_id=user.id, name='other shipment', kind='demand', status='draft', plan=doc.plan)
                db.add(other)
                await db.commit()
                second = await scans.create_scan(scans.CreateScanRequest(document_id=other.id, code=SHORT), user, db)
                assert second.status == ScanStatus.scanned
                await asyncio.gather(*(tasks._verify_code_async(str(s.id), str(user.id), expected_code=SHORT)
                                       for s in (created, second)))
                outcomes = [await db.get(Scan, s.id, populate_existing=True) for s in (created, second)]
                assert {(s.code, s.status) for s in outcomes} == {(FULL, ScanStatus.valid), (SHORT, ScanStatus.invalid)}
                return
            await tasks._verify_code_async(str(created.id), str(user.id), expected_code=SHORT)
            result = await db.get(Scan, created.id, populate_existing=True)
            if case in {'receipt', 'child'}:
                crypto.assert_awaited_once_with(FULL)
                assert (result.code, result.original_code, result.serial) == (FULL, SHORT, 'zNGSda7')
                assert result.status == ScanStatus.valid and result.verification['restored_from_receipt']
                payload, = tasks._build_moysklad_scans_data([result], 'demand', {})
                assert payload['code'] == FULL
                from app.services.moysklad import MoySkladService
                assert MoySkladService('')._tracking_code_entry(payload, 'OTP')['cis'] == CIS
                assert (await scans.create_scan(req, user, db)).duplicate
                await tasks._verify_code_async(str(created.id), str(user.id), expected_code=SHORT)
                assert (await db.get(Scan, created.id, populate_existing=True)).code == FULL
            else:
                assert result.code == SHORT
                expected = {'timeout': ScanStatus.scanned, 'original_valid': ScanStatus.valid}
                assert result.status == expected.get(case, ScanStatus.invalid)
                if case in {'ambiguous', 'unaccepted', 'foreign', 'owner_mismatch', 'withdrawn', 'original_valid'}:
                    crypto.assert_not_awaited()
    finally:
        await engine.dispose()
