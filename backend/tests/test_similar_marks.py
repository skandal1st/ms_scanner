import os
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.scans import search_scans_by_code
from app.core.config import settings
from app.db.models import Base, Document, OrganizationProfile, Scan, User
from app.services.similar_marks import copy_value, serial_difference, unit_parts


PREFIX = '010462718329678321'
SHORT = PREFIX + 'hE;en' + '\x1d936OSG'


@pytest.mark.parametrize(('typed', 'stored', 'priority'), [
    ('LdEp:', 'LdEp:GS', 1), ('hE;en', 'hE;GSen', 1),
    ('a%_[]', 'GS' + 'a%_[]', 1), ('abcDe', 'abcde', 2),
    ('abcde', 'abXcde', 2), ('abcXde', 'abcde', 2),
    ('abcde', 'abdce', 2), ('abcde', 'aecda', None),
])
def test_serial_edits(typed, stored, priority):
    match = serial_difference(typed, stored)
    assert (match[0] if match else None) == priority


@pytest.mark.parametrize('separator', ['\x1d', '<GS>', '␝', '%C1', ''])
def test_pasted_crypto_separator(separator):
    query = unit_parts(PREFIX + 'hE;en' + separator + '936OSG')
    assert copy_value(query, unit_parts(PREFIX + 'hE;GSen')) == (PREFIX + 'hE;GSen\x1d936OSG', 'input_tail')
    assert unit_parts('00' + '0' * 18) is None


@pytest.mark.parametrize(('query', 'receipt', 'value', 'source'), [
    ('010464027597302721LdEp:\x1d93hP4P', '010464027597302721LdEp:GS',
     '010464027597302721LdEp:GS\x1d93hP4P', 'input_tail'),
    (PREFIX+'hE;en', '(01)04627183296783(21)hE;GSen<GS>936OSG', PREFIX+'hE;GSen\x1d936OSG', 'receipt'),
    (PREFIX+'hE;en', PREFIX+'hE;GSen', PREFIX+'hE;GSen', 'cis'),
    ('04627183296783abcdefX1234TAIL', '04627183296783abcdefY', '04627183296783abcdefY1234TAIL', 'input_tail'),
    (PREFIX+'abcdefX', '04627183296783abcdefY1234TAIL', '04627183296783abcdefY1234TAIL', 'receipt'),
    (PREFIX+'abcdefX\x1d91ABCD\x1d92signature', PREFIX+'abcdefY',
     PREFIX+'abcdefY\x1d91ABCD\x1d92signature', 'input_tail'),
])
def test_copy_payload_preserves_full_code_format(query, receipt, value, source):
    assert copy_value(unit_parts(query), unit_parts(receipt)) == (value, source)


@pytest.mark.skipif(os.getenv('AUDIT_POSTGRES') != '1', reason='isolated PostgreSQL required')
async def test_suggestions_alongside_invalid_hit_and_exact_lookup():
    engine = create_async_engine(settings.DATABASE_URL, poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            user, foreign = [User(email=f'{uuid4()}@example.test', password_hash='test') for _ in range(2)]
            db.add_all([user, foreign])
            await db.flush()
            active = OrganizationProfile(user_id=user.id, name='A', is_default=True)
            other = OrganizationProfile(user_id=user.id, name='B')
            db.add_all([active, other])
            await db.flush()
            def supply(owner=user, profile=active, status='accepted'):
                return Document(user_id=owner.id, organization_profile_id=profile.id if profile else None,
                                name='Receipt', kind='supply', status=status, upd_meta={'invoice_number':'339'})
            receipt, draft, elsewhere, outsider = supply(), supply(status='draft'), supply(profile=other), supply(foreign, None)
            outgoing = Document(user_id=user.id, organization_profile_id=active.id, name='Order', kind='demand')
            db.add_all([receipt, draft, elsewhere, outsider, outgoing])
            await db.flush()
            correct = PREFIX + 'hE;GSen'
            near = [PREFIX + 'hE;e' + letter for letter in 'abcde']
            db.add_all([
                Scan(document_id=outgoing.id, code=SHORT, status='invalid'),
                Scan(document_id=receipt.id, code=correct, status='valid'),
                *[Scan(document_id=receipt.id, code=code, status='valid') for code in near],
                Scan(document_id=receipt.id, code=near[0]+'\x1d936OSG', status='valid'),
                Scan(document_id=receipt.id, code='box', is_box=True,
                     child_codes=[correct, PREFIX + 'GShE;en'], status='valid'),
                Scan(document_id=receipt.id, code=PREFIX+'hE;eX\x1d93DIFF', status='valid'),
                Scan(document_id=receipt.id, code=PREFIX+'hE;enGS', status='invalid'),
                Scan(document_id=receipt.id, code='010464027597302721hE;enGS', status='valid'),
                Scan(document_id=receipt.id, code='010464027597302721LdEp:GS', status='valid'),
                Scan(document_id=receipt.id, code=PREFIX+'[%GS_].', status='valid'),
                *[Scan(document_id=doc.id, code=PREFIX+'hE;enGS', status='valid') for doc in (draft, elsewhere, outsider)],
            ])
            await db.commit()
            found = await search_scans_by_code(SHORT, user, db, active.id)
            assert [row.status.value for row in found.scans] == ['invalid']
            assert len(found.suggestions) == 7
            assert {row.serial for row in found.suggestions} == {'hE;GSen', 'GShE;en', *(code[18:] for code in near)}
            for row in found.suggestions:
                assert row.copy_code == PREFIX + row.serial + '\x1d936OSG'
                assert row.copy_source == ('receipt' if row.serial == near[0][18:] else 'input_tail')
            assert all(row.receipt == 'УПД № 339' and row.input_serial == 'hE;en' for row in found.suggestions)
            exact = await search_scans_by_code(correct, user, db, active.id)
            assert exact.scans and not exact.suggestions
            assert not (await search_scans_by_code(SHORT, user, db, uuid4())).suggestions
            assert not (await search_scans_by_code(PREFIX+'noMatch', user, db)).suggestions
            for damaged, expected in [
                ('010464027597302721LdEp:<GS>93hP4P', 'LdEp:GS'),
                (PREFIX + '[%_].', '[%GS_].'),
            ]:
                matches = await search_scans_by_code(damaged, user, db, active.id)
                assert [row.serial for row in matches.suggestions] == [expected]
    finally:
        await engine.dispose()
