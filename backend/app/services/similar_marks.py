"""Read-only suggestions from accepted receipts for a damaged unit serial."""
import re
from dataclasses import dataclass

from sqlalchemy import case, cast, func, literal, or_, select, true
from sqlalchemy.dialects.postgresql import JSONB

from app.db.models import Document, DocumentKind, DocumentStatus, OrganizationProfile, Scan, ScanStatus
from app.services.chestnyznak import is_sscc, normalize_km_ai_prefix
from app.services.scan_input import decode_base64_mark


UNIT_PREFIX = re.compile(r'^(?:01([0-9]{14})21|([0-9]{14}))')
PRINTABLE_SERIAL = re.compile(r'[!-~]{4,20}')
AI93 = re.compile(r'93[!-~]{4}')


@dataclass(frozen=True)
class UnitMark:
    gtin: str
    prefix: str
    serial: str
    suffix: str  # Includes the real GS for AI-delimited codes; compact tobacco has none.

    def with_serial(self, serial):
        return self.prefix + serial + self.suffix


def unit_parts(raw, *, expected_tail=None):
    code = normalize_km_ai_prefix(decode_base64_mark(raw) or raw.strip())
    prefix = UNIT_PREFIX.match(code)
    if not prefix or is_sscc(code):
        return None
    gtin = prefix[1] or prefix[2]
    body = code[prefix.end():]
    if prefix[2] and len(code) == 29 and re.fullmatch(r'[!-~]{15}', body):
        return UnitMark(gtin, prefix[0], body[:7], body[7:])
    # Pasted marks may spell the separator visibly, or omit it before tobacco AI 93.
    body = re.sub(r'(?:<GS>|␝|%[cC]1)(?=93[!-~]{4}$)', '\x1d', body)
    serial, sep, tail = body.partition('\x1d')
    if (not sep and prefix[1] and len(serial) in (11, 13) and AI93.fullmatch(serial[-6:])
            and (expected_tail is None or serial[-6:] == expected_tail)):
        serial, tail = serial[:-6], serial[-6:]
        sep = '\x1d'
    if not PRINTABLE_SERIAL.fullmatch(serial):
        return None
    return UnitMark(gtin, prefix[0], serial, sep + tail if tail else '')


def copy_value(query, receipt):
    if receipt.suffix:
        return receipt.with_serial(receipt.serial), 'receipt'
    if query.suffix:
        # Changing the length would shift the price and check fields of a compact mark.
        if query.suffix.startswith('\x1d') or len(receipt.serial) == 7:
            return query.with_serial(receipt.serial), 'input_tail'
    return receipt.with_serial(receipt.serial), 'cis'


def serial_difference(typed, stored):
    if typed == stored:
        return 0, 'Серийный номер совпадает'
    if len(stored) == 7 and len(typed) == 5 and any(
        stored == typed[:i] + 'GS' + typed[i:] for i in range(6)
    ):
        return 1, 'В исходном номере пропущены буквы GS'
    if len(typed) == len(stored):
        changes = [i for i, ch in enumerate(typed) if ch != stored[i]]
        if len(changes) == 1:
            return 2, 'Отличается один символ'
        if len(changes) == 2:
            a, b = changes
            if b == a + 1 and typed[a] == stored[b] and typed[b] == stored[a]:
                return 2, 'Два соседних символа переставлены'
    if abs(len(typed) - len(stored)) == 1:
        short, long = sorted((typed, stored), key=len)
        if any(long[:i] + long[i + 1:] == short for i in range(len(long))):
            return (2, 'В исходном номере пропущен символ' if short == typed
                    else 'В исходном номере лишний символ')
    return None


async def find_similar_marks(db, user_id, profile_id, code):
    parts = unit_parts(code)
    if not parts or len(parts.serial) < 5:
        return []
    gtin, typed = parts.gtin, parts.serial
    profiles = select(OrganizationProfile).where(OrganizationProfile.user_id == user_id)
    if profile_id is not None:
        profiles = profiles.where(OrganizationProfile.id == profile_id)
    profile = await db.scalar(profiles.order_by(OrganizationProfile.is_default.desc(),
                                                OrganizationProfile.created_at).limit(1))
    if profile_id and not profile:
        return []
    scope = Document.organization_profile_id.is_(None)
    if profile:
        # Attribute pre-profile receipts by their MS organization, or to the default
        # profile if the old receipt has neither identifier.
        legacy = literal(False)
        if profile.moysklad_organization_id:
            legacy = Document.moysklad_organization_id == profile.moysklad_organization_id
        if profile.is_default:
            legacy = or_(legacy, Document.moysklad_organization_id.is_(None))
        scope = or_(Document.organization_profile_id == profile.id, scope & legacy)
        if profile.moysklad_organization_id:
            scope &= or_(Document.moysklad_organization_id.is_(None),
                         Document.moysklad_organization_id == profile.moysklad_organization_id)

    receipts = select(Document.name, Document.upd_meta['invoice_number'].astext.label('invoice'),
                      Scan.scanned_at).select_from(Scan).join(Document).where(
        Document.user_id == user_id, scope, Document.kind == DocumentKind.supply,
        Document.status == DocumentStatus.accepted, Scan.status.in_([ScanStatus.valid, ScanStatus.overflow]))
    # With five or more input characters every supported edit leaves either the
    # first two or last two characters intact. Filter in SQL before transferring rows.
    prefix = rf'(?:01{gtin}21|\(01\){gtin}\(21\)|{gtin})'
    start, end = re.escape(typed[:2]), re.escape(typed[-2:])
    series = rf'(?:{start}[!-~]{{2,18}}|[!-~]{{2,18}}{end})'
    pattern = '^' + prefix + series + r'(?:$|\x1d|93[!-~]{4}$|<GS>93|␝93|%[cC]193)'
    compact = rf'(?:{start}[!-~]{{5}}|[!-~]{{5}}{end})'
    pattern += rf'|^{gtin}{compact}[!-~]{{8}}$'
    units = receipts.add_columns(Scan.code.label('raw')).where(
        Scan.is_barcode.is_(False), Scan.is_box.is_(False), Scan.code.op('~')(pattern))
    array = case((func.jsonb_typeof(Scan.child_codes) == 'array', Scan.child_codes),
                 else_=cast(literal('[]'), JSONB))
    child = func.jsonb_array_elements_text(array).table_valued('value').lateral()
    children = receipts.join(child, true()).add_columns(child.c.value.label('raw')).where(child.c.value.op('~')(pattern))

    best = {}
    rows = await db.stream(units.union_all(children).execution_options(yield_per=500))
    async for name, invoice, scanned_at, raw in rows:
        candidate = unit_parts(raw, expected_tail=parts.suffix.removeprefix('\x1d'))
        if not candidate or candidate.gtin != gtin:
            continue
        serial = candidate.serial
        if parts.suffix and candidate.suffix and candidate.suffix != parts.suffix:
            continue
        difference = serial_difference(typed, serial)
        if difference is None:
            continue
        priority, reason = difference
        rank = (priority, not bool(candidate.suffix), -scanned_at.timestamp(), serial, raw, name)
        if serial not in best or rank < best[serial][0]:
            copy_code, copy_source = copy_value(parts, candidate)
            best[serial] = (rank, dict(code=raw, copy_code=copy_code, copy_source=copy_source,
                                       input_serial=typed, serial=serial, reason=reason,
                                       receipt=f'УПД № {invoice}' if invoice else name, scanned_at=scanned_at))
    return [hit for _, hit in sorted(best.values(), key=lambda item: item[0])]
