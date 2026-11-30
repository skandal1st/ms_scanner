"""Recover the literal letters GS in a shortened unit serial using accepted receipts."""
import re
from dataclasses import replace

from sqlalchemy import select, or_, func, text
from sqlalchemy.dialects.postgresql import array

from app.db.models import Document, DocumentKind, DocumentStatus, Scan, ScanStatus
from app.services.scan_verification import acceptable, evidence
from app.services.scan_input import decode_base64_mark
from app.services.applied_shipment import reserves_mark


SHORT = re.compile(r'(01[0-9]{14}21)([!-~]{5})(\x1d93[!-~]{4})')
UNIT = re.compile(r'(01[0-9]{14}21)([!-~]{7})(?:\x1d?93[!-~]{4})?')


def variants(short_code):
    match = SHORT.fullmatch(short_code)
    if not match:
        return {}
    prefix, serial, tail = match.groups()
    forms = {}
    for i in range(len(serial) + 1):
        cis = prefix + serial[:i] + 'GS' + serial[i:]
        full = cis + tail
        for form in (cis, full, cis + tail[1:]):
            forms[form] = full
    return forms


async def lock_unit(db, user_id, code):
    match = UNIT.fullmatch(code)
    if match and 'GS' in match[2]:
        await db.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))'),
                         {'key': f'gs-serial:{user_id}:{match[1]}{match[2]}'})
        return match[1] + match[2]
    return None


def same_unit(cis, code):
    # The CIS identifies the unit even if another scan has a different crypto tail.
    return or_(Scan.code == cis, Scan.code.startswith(cis + '\x1d93', autoescape=True),
               (Scan.code.startswith(cis + '93', autoescape=True) & (func.length(Scan.code) == len(cis) + 6)),
               Scan.child_codes.has_any(array([cis, code, code.replace('\x1d', '')])))


async def existing_repair(db, document_id, short_code):
    candidates = set(variants(short_code).values())
    rows = (await db.scalars(select(Scan).where(Scan.document_id == document_id,
        Scan.code.in_(candidates), Scan.original_code.is_not(None)))).all()
    return next((s for s in rows if (decode_base64_mark(s.original_code) or s.original_code) == short_code), None)


async def receipt_candidates(db, doc, forms):
    keys = list(forms)
    receipts = select(Scan).join(Document).where(
        Document.user_id == doc.user_id, Document.kind == DocumentKind.supply,
        Document.status == DocumentStatus.accepted, Scan.status.in_([ScanStatus.valid, ScanStatus.overflow]),
        or_(Document.organization_profile_id.is_(None), Document.organization_profile_id == doc.organization_profile_id))
    if doc.moysklad_organization_id:
        receipts = receipts.where(or_(Document.moysklad_organization_id.is_(None),
                                     Document.moysklad_organization_id == doc.moysklad_organization_id))
    units = receipts.with_only_columns(Scan.code).where(Scan.code.in_(keys))
    children = receipts.with_only_columns(func.jsonb_array_elements_text(Scan.child_codes).label('code')).where(
        Scan.child_codes.has_any(array(keys))).subquery()
    matches = await db.scalars(units.union(select(children.c.code).where(children.c.code.in_(keys))))
    return {forms[c] for c in matches}


async def confirm(db, scan, doc, cz, inn, original):
    """Return a proposed full-code check. No scan is modified during network I/O."""
    if original.found or original.uncertain or not cz or not inn:
        return original
    forms = variants(scan.code)
    matches = await receipt_candidates(db, doc, forms)
    if len(matches) != 1:
        if matches:
            return replace(original, error='В приёмках несколько марок с подходящим серийным номером. Пересканируйте пачку.')
        return original
    full, = matches
    check, = await cz.check_codes([full])
    if check.uncertain:
        return replace(original, uncertain=True, error='Не удалось проверить марку из приёмки в ЧЗ. Повторите проверку.')
    if not (check.code == full and acceptable(check) and check.package_type == 'UNIT'
            and not check.child_count and check.gtin == full[2:16] and check.owner_inn == inn):
        return replace(original, error='ЧЗ не подтвердил пачку из приёмки в обороте у вашей организации. Пересканируйте марку.')
    valid, uncertain = await cz.check_full_code(full)
    if not valid:
        return replace(original, uncertain=uncertain, error='ЧЗ не подтвердил полный код с криптохвостом. Повторите проверку марки.')
    check.verification = evidence(check, inn)
    return check


async def apply_repair(db, doc, scan, original, checked):
    """Caller holds the editable document and scan row locks."""
    forms = variants(scan.code)
    full = checked.code
    cis = await lock_unit(db, doc.user_id, full)
    if await receipt_candidates(db, doc, forms) != {full}:
        return replace(original, error='Сведения о марке в приёмках изменились. Повторите проверку.')
    conflict = await db.scalar(select(Scan.id).join(Document).where(
        Document.user_id == doc.user_id, Document.kind == DocumentKind.demand, Scan.id != scan.id,
        Document.upd_meta['superseded_by_document_id'].astext.is_(None),
        or_(Scan.document_id == doc.id, reserves_mark()),
        same_unit(cis, full)).limit(1))
    if conflict:
        return replace(original, error='Марка из приёмки уже есть в сборке отгрузки. Проверьте повтор.')
    scan.original_code = scan.original_code or scan.code
    scan.code = full
    scan.serial = full[18:25]
    checked.verification['restored_from_receipt'] = True
    return checked
