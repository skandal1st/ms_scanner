import { useEffect, useMemo, useRef, useState, type CSSProperties } from 'react'
import {
  useScanStore,
  effectiveGtinKey,
  selectionMatchesScan,
  ownerCheckState,
  buildProgress,
} from '../store/scanStore'
import { scansApi, type Scan } from '../api/client'
import { SerialDiagnostics } from './SerialDiagnostics'
import { verificationLabel, ownerCheckLabel, ownerBadgeLabel } from '../lib/scanVerification'
import { Icon } from './Icon'
import { packActionLabel, scanPackageLabel, scanPackageType, shouldUnpack } from '../lib/scanPackaging'
import { isProblemScan, numberedScans } from '../lib/shipmentProblems'
import { useFlowPanelVisible } from './FlowWorkspaceTabs'
import { PackagingRecheck } from './PackagingRecheck'
import { IncludeShipmentMarks } from './IncludeShipmentMarks'

const STATUS_CONFIG = {
  pending:           { label: 'Проверяется',       cls: 'badge--pending' },
  scanned:           { label: 'Отсканирован',      cls: 'badge--pending' },
  valid:             { label: 'Валиден',           cls: 'badge--ok' },
  invalid:           { label: 'Ошибка',            cls: 'badge--error' },
  ms_approved:       { label: 'Включена в отгрузку', cls: 'badge--warn' },
  duplicate:         { label: 'Дубль',             cls: 'badge--warn' },
  overflow:          { label: 'Сверх плана',       cls: 'badge--error' },
  unknown_product:   { label: 'Нет товара',        cls: 'badge--warn' },
  used_in_other_doc: { label: 'В другом документе', cls: 'badge--warn' },
} as const

export function CodesTable({ signatureInn, shipment = false }: { signatureInn?: string | null; shipment?: boolean }) {
  const {
    scans,
    removeScan,
    flashScanId,
    flashScanVersion,
    selection,
    setSelection,
    setTargetProductId,
    togglePositionSelection,
  } = useScanStore()
  const documentId = useScanStore(s => s.document?.id)
  const plan = useScanStore(s => s.document?.plan)
  const planRows = useMemo(() => plan?.length ? buildProgress(plan, []).rows : undefined, [plan])
  const [onlyProblems, setOnlyProblems] = useState(false)
  useEffect(() => { setOnlyProblems(false) }, [documentId])
  const [expanded, setExpanded] = useState<string | null>(null)
  const marksVisible = useFlowPanelVisible('marks')
  const handledRepeat = useRef(0)
  useEffect(() => {
    if (!marksVisible || !flashScanId || handledRepeat.current === flashScanVersion) return
    const repeated = scans.find(scan => scan.id === flashScanId)
    if (!repeated) return
    handledRepeat.current = flashScanVersion
    if (!isProblemScan(repeated, signatureInn, planRows)) setOnlyProblems(false)
    setExpanded(flashScanId)
  }, [marksVisible, flashScanId, flashScanVersion, scans, signatureInn, planRows])

  if (scans.length === 0) {
    return <div className="scans-empty">Коды появятся здесь после сканирования</div>
  }

  // Фокус на выбранной позиции: пока активно выделение, показываем только её марки.
  const positionScans = selection ? scans.filter(s => selectionMatchesScan(selection, s)) : scans
  const problems = positionScans.filter(s => isProblemScan(s, signatureInn, planRows))
  const visibleScans = onlyProblems ? problems : positionScans
  const numbered = shipment ? numberedScans(scans) : scans.map((scan, index) => ({ scan, number: index + 1 }))
  const visibleIds = new Set(visibleScans.map(scan => scan.id))
  const hiddenCount = scans.length - positionScans.length

  const clearSelection = () => {
    setSelection(null)
    setTargetProductId(null)
  }

  return (
    <>
      {shipment && <label className="shipment-problem-filter" title="Ошибки, марки вне плана, превышение плана и предупреждения о марке или владельце">
        <input type="checkbox" checked={onlyProblems} onChange={e => setOnlyProblems(e.target.checked)} />
        Только проблемные марки ({problems.length})
        <span className="shipment-filter-count">Показано {visibleScans.length} из {positionScans.length}</span>
      </label>}
      {selection && (
        <div style={styles.filterBar}>
          <span style={styles.filterText}>
            Показаны марки выбранной позиции
            {hiddenCount > 0 ? ` · скрыто ${hiddenCount}` : ''}
          </span>
          <button
            type="button"
            className="button"
            style={styles.filterBtn}
            onClick={clearSelection}
          >
            {shipment ? `Все позиции (${scans.length})` : `Показать все марки (${scans.length})`}
          </button>
        </div>
      )}
      {visibleScans.length === 0 ? (
        <div className="scans-empty">{onlyProblems ? 'Проблемных марок нет' : 'В этой позиции пока нет отсканированных марок'}</div>
      ) : (
        <table className="ui-table scans-table">
          <thead>
            <tr>
              {shipment && <th scope="col" title="Порядок добавления среди сохранённых сканов">№</th>}
              <th>Код</th>
              <th>Товар</th>
              <th>Статус</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {numbered.filter(({ scan }) => visibleIds.has(scan.id)).map(({ scan, number }) => (
              <ScanRow
                key={scan.id}
                scan={scan}
                number={shipment ? number : undefined}
                signatureInn={signatureInn}
                isExpanded={expanded === scan.id}
                isFlash={flashScanId === scan.id}
                flashVersion={flashScanVersion}
                isSelected={Boolean(selection && selectionMatchesScan(selection, scan))}
                onToggle={() => {
                  setExpanded(expanded === scan.id ? null : scan.id)
                  // Выделение задаём кликом по марке только когда его ещё нет. Если
                  // позиция уже выбрана — клик лишь разворачивает детали, фильтр
                  // держится (выделение не снимаем).
                  if (!selection) {
                    togglePositionSelection({
                      productId: scan.moysklad_product_id ?? null,
                      gtinKey: effectiveGtinKey(scan),
                    })
                  }
                }}
                onDelete={async () => {
                  await scansApi.delete(scan.id)
                  removeScan(scan.id)
                }}
              />
            ))}
          </tbody>
        </table>
      )}
    </>
  )
}

const styles: Record<string, CSSProperties> = {
  filterBar: {
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: 8,
    flexWrap: 'wrap',
    padding: '6px 10px',
    marginBottom: 8,
    background: 'var(--brand-weak)',
    border: '1px solid var(--st-info-bd)',
    borderRadius: 'var(--r-md)',
  },
  filterText: {
    fontSize: 12,
    color: 'var(--brand-strong)',
    fontVariantNumeric: 'tabular-nums',
  },
  filterBtn: {
    fontSize: 12,
    padding: '4px 10px',
    flexShrink: 0,
  },
}

function ScanRow({
  scan,
  number,
  signatureInn,
  isExpanded,
  isFlash,
  flashVersion,
  isSelected,
  onToggle,
  onDelete,
}: {
  scan: Scan
  number?: number
  signatureInn?: string | null
  isExpanded: boolean
  isFlash: boolean
  flashVersion: number
  isSelected: boolean
  onToggle: () => void
  onDelete: () => void
}) {
  const originalCfg = STATUS_CONFIG[scan.status]
  const withdrawalLabel = scan.inclusion_reason === 'withdrawn' ? 'Выведена из оборота' : 'Выбытие или блокировка'
  const cfg = !scan.is_barcode && ['valid', 'scanned', 'overflow', 'ms_approved'].includes(scan.status)
    ? { label: verificationLabel(scan), cls: scan.verification?.ms_error ? 'badge--error' : scan.verification?.checked_at ? originalCfg.cls : 'badge--pending' }
    : originalCfg
  const [changingPack, setChangingPack] = useState(false)
  const [packError, setPackError] = useState('')
  const document = useScanStore((state) => state.document)
  const rowRef = useRef<HTMLTableRowElement>(null)
  const marksVisible = useFlowPanelVisible('marks')
  useEffect(() => {
    if (!isFlash || !marksVisible) return
    // Let the marks tab become visible before locating the row; keep scanner focus.
    const frame = requestAnimationFrame(() => rowRef.current?.scrollIntoView({ block: 'center', behavior: 'instant' }))
    return () => cancelAnimationFrame(frame)
  }, [isFlash, flashVersion, marksVisible])
  const changePack = async () => {
    setChangingPack(true)
    setPackError('')
    try {
      const { data } = await scansApi.packMode(scan.id, shouldUnpack(scan))
      useScanStore.getState().updateScan(scan.id, data)
    } catch (error: any) {
      setPackError(String(error.response?.data?.detail || 'Не удалось изменить обработку упаковки'))
    } finally { setChangingPack(false) }
  }
  // Сверка владельца марки с владельцем подписи (только отгрузка). Подсветка, не блокировка.
  const owner = ownerCheckState(scan, signatureInn)
  const ownerCls =
    owner === 'mismatch' ? 'is-owner-mismatch' : owner === 'unknown' ? 'is-owner-unknown' : ''
  // Марка выведена из оборота / заблокирована (ЧЗ). Подсветка + предупреждение, не блокирует.
  const withdrawnCls = scan.withdrawn ? 'is-withdrawn' : ''
  // Aggregate controls apply to both group packs and SSCC transport boxes.
  // Штрихкод немаркированного товара (is_barcode) — не агрегат: box_quantity = кол-во.
  const childCount = scan.child_codes?.length ?? 0
  const isAggregate =
    !scan.is_barcode && scanPackageType(scan) !== 'UNIT'

  return (
    <>
      <tr
        ref={rowRef}
        className={`scans-row ${isExpanded ? 'is-expanded' : ''} ${isFlash ? 'is-flash' : ''} ${isSelected ? 'is-selected' : ''} ${ownerCls} ${withdrawnCls}`}
        onClick={onToggle}
      >
        {number !== undefined && <td className="scan-sequence">{number}</td>}
        <td className="is-code">
          {(scan.is_box || isAggregate) && (
            <Icon name="box" size={13} style={{ verticalAlign: '-2px', marginRight: 4, color: 'var(--ms-text-muted)' }} />
          )}
          {scan.is_barcode && (
            <Icon name="scan" size={13} style={{ verticalAlign: '-2px', marginRight: 4, color: 'var(--ms-text-muted)' }} />
          )}
          {scan.code.slice(0, 20)}{scan.code.length > 20 ? '…' : ''}
        </td>
        <td>
          {scan.product_name ? (
            scan.product_name
          ) : (
            <span className="text-muted">—</span>
          )}
          {isAggregate ? (
            <div style={{ fontSize: 10, marginTop: 2, color: 'var(--brand)' }}>
              {scanPackageLabel(scan)}
            </div>
          ) : null}
          {scan.is_barcode ? (
            <div style={{ fontSize: 10, marginTop: 2, color: 'var(--brand)' }}>
              Штрихкод · {scan.box_quantity ?? 1} шт.
            </div>
          ) : null}
          {scan.moysklad_product_id ? (
            <div className="text-muted" style={{ fontSize: 10, marginTop: 2 }}>
              → товар МС {scan.moysklad_product_id.slice(0, 8)}…
            </div>
          ) : null}
        </td>
        <td>
          {isFlash && <span role="status" className="badge badge--info scan-repeat-badge">Уже сканировали</span>}
          <span className={`badge ${cfg.cls}`}>{cfg.label}</span>
          {(scan.withdrawn || (scan.status === 'invalid' && scan.inclusion_reason === 'withdrawn')) && (
            <span
              className="badge badge--error"
              style={{ marginLeft: 4 }}
              title={scan.withdraw_reason ? `${withdrawalLabel} (${scan.withdraw_reason})` : withdrawalLabel}
            >
              {withdrawalLabel}
            </span>
          )}
          {owner === 'mismatch' && (
            <span
              className="badge badge--warn"
              style={{ marginLeft: 4 }}
              title="ИНН владельца марки не совпадает с владельцем подписи"
            >
              Чужой владелец
            </span>
          )}
          {(owner === 'unknown' || (!scan.is_barcode && scan.verification?.owner_result === 'unknown')) && (
            <span
              className="badge badge--pending scan-owner-badge"
              title={ownerCheckLabel(scan, signatureInn)}
            >
              {ownerBadgeLabel(scan, signatureInn)}
            </span>
          )}
        </td>
        <td className="is-action">
          <button
            type="button"
            onClick={(e) => { e.stopPropagation(); onDelete() }}
            className="delete-btn"
            title="Удалить"
            aria-label="Удалить"
          >
            ×
          </button>
        </td>
      </tr>
      {isExpanded && (
        <tr>
          <td colSpan={number !== undefined ? 5 : 4} className="scans-expanded">
            {document?.kind === 'demand' && document.moysklad_id && document.status === 'draft' && scan.status === 'invalid' && scan.inclusion_reason &&
              <IncludeShipmentMarks documentId={document.id} scanIds={[scan.id]} reason={scan.inclusion_reason} single />}
            <PackagingRecheck key={scan.id} scan={scan} disabled={document?.status !== 'draft'}
              onQueued={data => {
                const current = useScanStore.getState().scans.find(item => item.id === scan.id)
                if (current?.verification?.packaging_request_id === data.verification?.request_id) return
                useScanStore.getState().updateScan(scan.id, data)
              }} />
            {isAggregate && <div className="scans-expanded__row">
              <span>{scanPackageLabel(scan)}</span>
              <button type="button" className="button" disabled={changingPack || scan.status === 'pending' || document?.status !== 'draft'}
                onClick={() => void changePack()}>
                {changingPack || scan.status === 'pending' ? 'Получаем состав…' : packActionLabel(scan)}
              </button>
              {packError && <span role="alert">{packError}</span>}
            </div>}
            <div className="scans-expanded__row">
              <span className="scans-expanded__label">Полный код:</span>
              <code>{scan.code}</code>
            </div>
            <SerialDiagnostics documentId={scan.document_id} code={scan.code} />
            {scan.verification?.restored_from_receipt && <div>
              Буквы GS восстановлены по приёмке. Исходный скан <code>{scan.original_code?.replace(/\x1d/g, '⟨1D⟩')}</code>
            </div>}
            {scan.gtin && (
              <div className="scans-expanded__row">
                <span className="scans-expanded__label">GTIN:</span>
                <span>{scan.gtin}</span>
              </div>
            )}
            {scan.verification?.checked_at && <div className="text-muted">Проверка ЧЗ: {new Date(scan.verification.checked_at).toLocaleString('ru-RU')}
              {scan.verification.children_total != null && ` · вложенные марки: ${scan.verification.children_checked ?? 0}/${scan.verification.children_total}`}</div>}
            {scan.verification?.child_issues?.map(issue => <div key={issue.code} className="text-error">{issue.code}: {issue.error}</div>)}
            {!scan.is_barcode && <div className="text-muted">Проверка владельца: {ownerCheckLabel(scan, signatureInn)}</div>}
            {scan.verification?.ms_error && <div className="text-error">МойСклад: {scan.verification.ms_error}</div>}
            {(scan.owner_name || scan.owner_inn) && (
              <div className="scans-expanded__row">
                <span className="scans-expanded__label">Владелец:</span>
                <span>
                  {scan.owner_name}
                  {scan.owner_inn ? ` (ИНН ${scan.owner_inn})` : ''}
                </span>
              </div>
            )}
            {scan.withdrawn && (
              <div className="scans-expanded__row">
                <span className="scans-expanded__label">{withdrawalLabel}:</span>
                <span className="error">
                  да{scan.withdraw_reason ? ` · ${scan.withdraw_reason}` : ''}
                </span>
              </div>
            )}
            {scan.producer_name && (
              <div className="scans-expanded__row">
                <span className="scans-expanded__label">Производитель:</span>
                <span>{scan.producer_name}</span>
              </div>
            )}
            {childCount > 0 && (
              <div className="scans-expanded__row" style={{ alignItems: 'flex-start' }}>
                <span className="scans-expanded__label">Коды внутри ({childCount}):</span>
                <div style={{ maxHeight: 160, overflowY: 'auto', fontSize: 11, fontFamily: 'monospace' }}>
                  {scan.child_codes!.map((cc, i) => (
                    <div key={i}>{cc}</div>
                  ))}
                </div>
              </div>
            )}
            {scan.error_message && (
              <div className="scans-expanded__row">
                <span className="scans-expanded__label">Ошибка:</span>
                <span className="error">{scan.error_message}</span>
              </div>
            )}
            <div className="scans-expanded__row text-muted">
              <span className="scans-expanded__label">Время:</span>
              <span>{new Date(scan.scanned_at).toLocaleTimeString('ru')}</span>
            </div>
          </td>
        </tr>
      )}
    </>
  )
}
