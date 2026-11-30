import axios from 'axios'
import { installTsdAuth } from '../lib/tsdAuth'
import { getClientTimezoneContext } from '../lib/clientTimezone'
import { canonicalGtin, confirmGtinConflicts, type GtinConflict } from '../lib/gtinConfirmation'

const api = axios.create({
  baseURL: '/api',
  headers: { 'Content-Type': 'application/json' },
})

export interface GtinAuditCard {
  id: string
  name: string
  archived: boolean
  gtins: string[]
  pack_gtins: string[]
  url: string | null
}
export interface GtinAuditRun {
  id: string
  status: 'queued' | 'running' | 'done' | 'error'
  phase: string
  products_checked: number
  summary: Record<string, number> | null
  error_message: string | null
  created_at: string
  started_at: string | null
  finished_at: string | null
  updated_at: string
}
export interface GtinAuditStatus { job: GtinAuditRun | null; report: GtinAuditRun | null }
export interface GtinAuditFinding {
  id: string
  kind: 'mapping' | 'duplicate'
  category: string
  gtin: string
  saved_product_id: string | null
  saved_product_name: string | null
  saved_card: GtinAuditCard | null
  candidates: GtinAuditCard[]
  current_mapping?: GtinMapping | null
}
export interface GtinMapping { product_id: string; product_name: string | null; updated_at: string }
export interface GtinSyncSelection { run_id: string; finding_id: string; target_product_id: string }
export interface GtinSyncPreview { gtin: string; before: GtinMapping; target: GtinAuditCard }
export interface GtinAuditPage { total: number; page: number; page_size: number; items: GtinAuditFinding[] }
export interface GtinNationalCatalogResult {
  gtin: string
  status: 'found' | 'not_found'
  good_name: string | null
  brand_name: string | null
  category: string | null
  checked_at: string
  source: 'cache' | 'national_catalog'
}
export const gtinControlApi = {
  syncPreview: (selection: GtinSyncSelection) => api.post<GtinSyncPreview>('/gtin-control/sync-preview', selection),
  syncMapping: (selection: GtinSyncSelection, preview: GtinSyncPreview) =>
    api.post<{ gtin: string; mapping: GtinMapping }>('/gtin-control/sync', { ...selection,
      expected_product_id: preview.before.product_id, expected_product_name: preview.before.product_name,
      expected_updated_at: preview.before.updated_at, target_name: preview.target.name }),
  status: () => api.get<GtinAuditStatus>('/gtin-control'),
  refresh: () => api.post<GtinAuditRun>('/gtin-control/refresh'),
  nationalCatalog: (run_id: string, gtin: string, refresh = false) =>
    api.post<GtinNationalCatalogResult>('/gtin-control/national-catalog', { run_id, gtin, refresh }),
  findings: (params: { run_id: string; kind: 'mapping' | 'duplicate'; category?: string; q?: string;
    include_archived?: boolean; page: number }) => api.get<GtinAuditPage>('/gtin-control/findings', { params }),
}

// Desktop-only mapping writes. Inspect the actual card before local mapping or MS mutations.
api.interceptors.request.use(async config => {
  if (config.method !== 'post' || !['/products/link-gtin', '/products/link-gtin-bulk',
      '/inventory/link-gtin', '/inventory/relink-gtin'].includes(config.url || '')) return config
  const body = typeof config.data === 'string' ? JSON.parse(config.data) : config.data
  const links = (body.links || [body]) as { gtin: string; moysklad_product_id: string }[]
  const cards = new Map<string, { name: string; gtins: string[] }>()
  const conflicts: GtinConflict[] = []
  for (const link of links) {
    if (!link.gtin || !link.moysklad_product_id) continue
    let card = cards.get(link.moysklad_product_id)
    if (!card) {
      card = (await api.get<{ name: string; gtins: string[] }>(`/products/${encodeURIComponent(link.moysklad_product_id)}/gtins`)).data
      cards.set(link.moysklad_product_id, card)
    }
    if (card.gtins.length && !card.gtins.includes(canonicalGtin(link.gtin) || link.gtin)) {
      conflicts.push({ name: card.name, gtin: link.gtin, existing: card.gtins })
    }
  }
  await confirmGtinConflicts(conflicts)
  return config
})

api.interceptors.request.use((config) => {
  const token = localStorage.getItem('access_token')
  if (token) config.headers.Authorization = `Bearer ${token}`
  const organizationProfileId = localStorage.getItem('organization_profile_id')
  if (organizationProfileId) {
    config.headers['X-Organization-Profile'] = organizationProfileId
  }
  return config
})

// Единый refresh на параллельные 401: чтобы пачка одновременных запросов не
// дёргала /auth/refresh многократно. Раздаётся один промис на всех.
let refreshPromise: Promise<string | null> | null = null

async function tryRefresh(): Promise<string | null> {
  const rt = localStorage.getItem('refresh_token')
  if (!rt) return null
  try {
    // Прямой axios (не `api`) — минуем этот же интерцептор, без рекурсии на 401.
    const resp = await axios.post<{ access_token: string; refresh_token: string }>(
      '/api/auth/refresh',
      { refresh_token: rt },
    )
    localStorage.setItem('access_token', resp.data.access_token)
    if (resp.data.refresh_token) {
      localStorage.setItem('refresh_token', resp.data.refresh_token)
    }
    return resp.data.access_token
  } catch {
    return null
  }
}

api.interceptors.response.use(
  (r) => r,
  async (error) => {
    const original = error.config
    if (error.response?.status === 401 && original && !original._retry) {
      original._retry = true
      refreshPromise = refreshPromise ?? tryRefresh()
      const newToken = await refreshPromise
      refreshPromise = null
      if (newToken) {
        original.headers = original.headers ?? {}
        original.headers.Authorization = `Bearer ${newToken}`
        return api(original)
      }
      // Refresh не удался — сессия действительно закончилась.
      localStorage.removeItem('access_token')
      localStorage.removeItem('refresh_token')
      localStorage.removeItem('user_id')
      localStorage.removeItem('organization_profile_id')
      window.location.href = '/login'
    }
    return Promise.reject(error)
  }
)

export default api

export type DocumentKind = 'demand' | 'loss' | 'supply'
export interface PlanSync {
  checked_at: string
  changes: { kind: 'added' | 'removed' | 'quantity' | 'details'; product_id: string | null;
    product_name: string; before: number; after: number }[]
}

export interface MsDocument {
  state_name?: string | null
  state_color?: number | null
  id: string
  name: string
  moment: string | null
  customer_order_name: string | null
  agent_name: string | null
  shipment_count?: number | null
  retail_sale_count?: number
  empty_shipments_message?: string | null
}

export interface PlanItem {
  folder_id?: string | null
  folder_name?: string | null
  gtin: string | null
  gtins?: string[]
  pack_gtins?: string[]
  product_id: string | null
  product_name: string
  expected_qty: number
  /** Маркированный товар (по trackingType МС). false/undefined — немаркированный (штрихкод). */
  marked?: boolean
}

export interface Document {
  plan_sync?: PlanSync | null
  can_resend_marks?: boolean
  display_name?: string | null
  collection_started?: boolean
  customer_order_name?: string | null
  id: string
  moysklad_id: string | null
  name: string
  kind: DocumentKind
  status: 'draft' | 'processing' | 'accepted'
  scan_count: number
  plan: PlanItem[]
  writeoff_reason?: string | null
  /** Причина неуспешной отправки в МС (напр. «нет на складе»), если была. */
  error_message?: string | null
  processing_progress?: { sent: number; total: number; stage: string } | null
  cz_doc_ids?: { pg: string; doc_id?: string; state?: string; status?: string }[] | null
  organization_profile_id?: string | null
  moysklad_organization_id?: string | null
  moysklad_store_id?: string | null
  created_at: string
}

// ── Контроль марок (ЭДО Saby) ────────────────────────────────────────────────
export interface SabyStatus {
  connected: boolean
  mode?: 'service' | 'login' | null
  login?: string | null
  account?: string | null
  app_client_id?: string | null
}

export interface SabyConnectPayload {
  app_client_id?: string
  app_secret?: string
  secret_key?: string
  login?: string
  password?: string
  account?: string
}

export interface EdoDocRow {
  id?: string | null
  number?: string | null
  date?: string | null
  type?: string | null
  direction?: string | null
  counterparty_name?: string | null
  counterparty_inn?: string | null
  state_code?: number | null
  state_name?: string | null
  state_desc?: string | null
  incomplete?: boolean | null
  unsigned?: boolean | null
  note?: string | null
}

export interface EdoDocumentsResult {
  documents: EdoDocRow[]
  unsigned_count: number
}

export const markControlApi = {
  sabyStatus: () => api.get<SabyStatus>('/mark-control/saby/status'),
  sabyConnect: (payload: SabyConnectPayload) =>
    api.post<SabyStatus>('/mark-control/saby/connect', payload),
  sabyDocuments: (params: {
    direction?: string
    doc_type?: string
    date_from?: string
    date_to?: string
    page?: number
    page_size?: number
  }) => api.post<EdoDocumentsResult>('/mark-control/saby/documents', params),
  edoSync: (date_from: string, date_to?: string, use_cursor = false) =>
    api.post<{ status: string }>('/mark-control/edo/sync', { date_from, date_to, use_cursor }),
  edoBackfillNames: (days = 365) =>
    api.post<{ status: string; days: number }>('/mark-control/edo/backfill-names', { days }),
  edoSyncStatus: () =>
    api.get<{ running: boolean; result: EdoSyncResult | null; progress: EdoSyncProgress | null }>(
      '/mark-control/edo/sync/status',
    ),
  edoDocumentsDb: () => api.get<EdoDbDoc[]>('/mark-control/edo/documents-db'),
  edoStuck: (onlyStuck = true) =>
    api.get<EdoStuckResult>('/mark-control/edo/stuck', { params: { only_stuck: onlyStuck } }),
  czSnapshotRefresh: () => api.post<{ status: string }>('/mark-control/cz/snapshot/refresh'),
  czSnapshotStatus: () =>
    api.get<{ running: boolean; size: number; at: string | null; result: any }>(
      '/mark-control/cz/snapshot/status',
    ),
  edoStuckXlsx: (onlyStuck = true) =>
    api.get('/mark-control/edo/stuck.xlsx', { params: { only_stuck: onlyStuck }, responseType: 'blob' }),
}

export interface EdoStuckCounterparty {
  counterparty_inn?: string | null
  counterparty_name?: string | null
  not_accepted_upd: number
  marks_total: number
  stuck_marks: number
}

export interface EdoStuckDoc {
  number?: string | null
  doc_date?: string | null
  counterparty_inn?: string | null
  counterparty_name?: string | null
  state_name?: string | null
  total: number
  stuck: number
}

export interface EdoStuckResult {
  has_snapshot: boolean
  snapshot_size: number
  snapshot_at?: string | null
  counterparties?: EdoStuckCounterparty[]
  documents: EdoStuckDoc[]
  stuck_docs?: number
  stuck_marks?: number
}

export interface EdoSyncResult {
  pages: number
  documents: number
  out_realizations: number
  parsed_docs: number
  marks_saved: number
  names_saved?: number
  downloaded?: number
  skipped?: number
}

export interface EdoSyncProgress {
  pages: number
  documents: number
  out_realizations: number
  parsed_docs: number
  marks_saved: number
  names_saved: number
  downloaded: number
  skipped: number
  percent: number | null
  backfill: boolean
}

export interface EdoDbDoc {
  number?: string | null
  doc_date?: string | null
  counterparty_name?: string | null
  counterparty_inn?: string | null
  state_name?: string | null
  codes_total: number
  marks_parsed: boolean
}

// ── Инвентаризация: сверка остатков ЧЗ ↔ МС ──────────────────────────────────

export interface InventoryStore {
  id: string
  name: string
  href: string
}

export interface SnapshotStatus {
  running: boolean
  size: number
  at: string | null
  result: any
}

export interface ReconcileRow {
  gtin: string | null
  product_name: string | null
  /** Товар МС, на который сейчас привязан GTIN (из снимка остатка) — для смены привязки. */
  ms_product_id: string | null
  folder_id: string | null
  folder_name: string
  qty_cz: number
  qty_upd: number
  qty_ms: number
  diff: number
  to_search: number
  not_in_ms?: boolean
  unmatched?: boolean
  /** Есть явная привязка GTIN→товар МС (gtin_product_map), даже если товара нет в снимке остатка. */
  has_link?: boolean
  /** Позиция отложена в архив (несопоставимая) — не попадает в подбор/«не сопоставлено». */
  archived?: boolean
  name_via_nk?: boolean
}

export interface NkEnrichStatus {
  running: boolean
  phase?: 'collecting' | 'enriching' | 'waiting' | 'done' | 'error'
  total?: number
  processed?: number
  enriched?: number
  done?: boolean
  error?: string
  wait_s?: number
  eta_s?: number
}

export interface ReconcileBrand {
  folder_id: string | null
  folder_name: string
  positions: number
  qty_cz: number
  qty_upd: number
  qty_ms: number
  diff: number
  to_search: number
}

export interface ReconcileResult {
  has_ms_snapshot: boolean
  ms_size: number
  cz_size: number
  search_total: number
  unmatched_positions: number
  unmatched_marks: number
  archived_positions: number
  brands: ReconcileBrand[]
  rows: ReconcileRow[]
  totals: { positions: number; qty_cz: number; qty_upd: number; qty_ms: number; diff: number; to_search: number }
}

export type ReconcileDiff = 'all' | 'to_search' | 'cz_gt_ms' | 'ms_gt_cz' | 'mismatch'
export type ReconcileMatch = 'all' | 'unmatched' | 'matched' | 'archived'

export interface StoresResponse {
  stores: InventoryStore[]
  selected: string[]
  available: boolean
}

export const inventoryApi = {
  stores: () => api.get<StoresResponse>('/inventory/stores'),
  saveStores: (store_ids: string[]) =>
    api.post<StoresResponse>('/inventory/stores', { store_ids }),
  czRefresh: () => api.post<{ status: string }>('/inventory/cz-stock/refresh'),
  czStatus: () => api.get<SnapshotStatus>('/inventory/cz-stock/status'),
  msRefresh: () => api.post<{ status: string }>('/inventory/ms-stock/refresh'),
  msStatus: () => api.get<SnapshotStatus>('/inventory/ms-stock/status'),
  reconcile: (brand?: string, diff: ReconcileDiff = 'all', match: ReconcileMatch = 'all') =>
    api.get<ReconcileResult>('/inventory/reconcile', { params: { brand: brand || undefined, diff, match } }),
  reconcileXlsx: (brand?: string, diff: ReconcileDiff = 'all', match: ReconcileMatch = 'all') =>
    api.get('/inventory/reconcile.xlsx', { params: { brand: brand || undefined, diff, match }, responseType: 'blob' }),
  matchSuggestions: (brand?: string, limit = 40) =>
    api.get<InventoryMatchResult>('/inventory/match-suggestions', {
      params: { brand: brand || undefined, limit },
    }),
  linkGtin: (gtin: string, moysklad_product_id: string, product_name?: string | null) =>
    api.post<{ status: string; gtin: string; barcode_written: boolean }>('/inventory/link-gtin', {
      gtin,
      moysklad_product_id,
      product_name: product_name ?? null,
    }),
  /** Сменить привязку GTIN на другой товар МС (перенос штрихкода старая→новая карточка). */
  relinkGtin: (
    gtin: string,
    moysklad_product_id: string,
    product_name?: string | null,
    old_moysklad_product_id?: string | null,
  ) =>
    api.post<{ status: string; gtin: string; barcode_written: boolean; removed_from: string[] }>(
      '/inventory/relink-gtin',
      {
        gtin,
        moysklad_product_id,
        product_name: product_name ?? null,
        old_moysklad_product_id: old_moysklad_product_id ?? null,
      },
    ),
  unmatched: (brand?: string, limit = 200, offset = 0) =>
    api.get<InventoryUnmatchedResult>('/inventory/unmatched', {
      params: { brand: brand || undefined, limit, offset },
    }),
  setName: (gtin: string, product_name: string) =>
    api.post<{ status: string; gtin: string; name: string }>('/inventory/set-name', {
      gtin,
      product_name,
    }),
  enrichStart: (brand?: string) =>
    api.post<{ status: 'started' | 'already_running' }>('/inventory/enrich-names', undefined, {
      params: { brand: brand || undefined },
    }),
  enrichStatus: () => api.get<NkEnrichStatus>('/inventory/enrich-names/status'),
  /** Отправить GTIN «в архив» (несопоставимая позиция — убрать из подбора/не сопоставленных). */
  archive: (gtin: string, product_name?: string | null) =>
    api.post<{ status: string; gtin: string }>('/inventory/archive', {
      gtin,
      product_name: product_name ?? null,
    }),
  /** Вернуть GTIN из архива. */
  unarchive: (gtin: string) =>
    api.post<{ status: string; gtin: string }>('/inventory/unarchive', { gtin }),
  archived: () => api.get<InventoryArchivedResult>('/inventory/archived'),
}

export interface InventoryArchivedItem {
  gtin: string | null
  product_name: string | null
  qty_cz: number
  folder_name: string
}

export interface InventoryArchivedResult {
  items: InventoryArchivedItem[]
  total: number
}

export interface InventoryUnmatchedItem {
  gtin: string | null
  qty_cz: number
  folder_name: string
}

export interface InventoryUnmatchedResult {
  total: number
  unmatched_marks: number
  items: InventoryUnmatchedItem[]
}

export interface InventoryMatchItem {
  gtin: string | null
  name: string | null
  qty_cz: number
  confidence: 'high' | 'low' | 'none'
  best: ProductSearchItem | null
  suggestions: ProductSearchItem[]
}

export interface InventoryMatchResult {
  items: InventoryMatchItem[]
  total_candidates: number
}

export interface UpdParty {
  name: string; inn: string; kpp: string; address: string
  last_name: string; first_name: string; middle_name: string
}
export interface UpdExportOptions {
  function: 'СЧФДОП' | 'ДОП'; number: string; document_date: string
  sender_id: string; receiver_id: string; seller: UpdParty; buyer: UpdParty
  signer_last_name: string; signer_first_name: string; signer_middle_name: string
  signer_position: string; signer_is_principal: boolean; no_excise: boolean; cargo_parties_match: boolean
}
export interface UpdContext {
  seller: UpdParty; buyer: UpdParty; number: string; document_date: string
  function: 'СЧФДОП' | 'ДОП'; invoice_locked: boolean; warnings: string[]
  shipment_name: string; total: number; positions: number
}
export interface UpdDraft {
  id: string; status: 'prepared' | 'uploading' | 'uncertain' | 'failed' | 'created'
  url: string | null; external_state: string | null; error: string | null
  filename: string; options: UpdExportOptions
}

export const documentsApi = {
  customerOrders: (search: string, offset = 0, filterId?: string) =>
    api.get<MsDocument[]>('/documents/customer-orders', { params: { search, cursor: offset, filter_id: filterId || undefined } }),
  orderShipments: (orderId: string) =>
    api.get<MsDocument[]>(`/documents/customer-orders/${orderId}/shipments`),
  listMs: (kind: DocumentKind, search?: string) =>
    api.get<MsDocument[]>(`/documents/moysklad/${kind}`, {
      params: search ? { search } : {},
    }),
  list: (kind?: DocumentKind) =>
    api.get<Document[]>('/documents/', { params: kind ? { kind } : {} }),
  create: (name: string, kind: DocumentKind, moysklad_id?: string) =>
    api.post<Document>('/documents/', { name, kind, moysklad_id }),
  /** Найти-или-создать наш документ по документу МС (для попапа из кнопки МС). */
  resolve: (moysklad_id: string, kind: DocumentKind, customer_order_id?: string) =>
    api.post<Document>('/documents/resolve', { moysklad_id, kind, customer_order_id }),
  get: (id: string) => api.get<Document>(`/documents/${id}`),
  deleteShipmentAssembly: (id: string) => api.delete<void>(`/documents/${id}/assembly`),
  startCollection: (id: string) => api.post(`/documents/${id}/start-collection`, getClientTimezoneContext()),
  refreshPlan: (id: string) => api.post<Document>(`/documents/${id}/refresh-plan`),
  importShipmentCodes: (id: string) =>
    api.post<{ imported: number; skipped: number; source_name: string }>(`/documents/${id}/import-shipment-codes`),
  openShipmentWriteoff: (id: string) => api.post<Document>(`/documents/${id}/writeoff`),
  verify: (id: string, recheckAll = false) =>
    api.post<{ status: string; document_id: string; count: number }>(
      `/documents/${id}/verify`, undefined, { params: { recheck_all: recheckAll } },
    ),
  process: (id: string) => api.post(`/documents/${id}/process`),
  exportXlsx: (id: string) =>
    api.get<Blob>(`/documents/${id}/export.xlsx`, { responseType: 'blob' }),
  updContext: (id: string) => api.get<UpdContext>(`/documents/${id}/upd-context`, { timeout: 180000 }),
  exportUpd: (id: string, options: UpdExportOptions) =>
    api.post<Blob>(`/documents/${id}/export.upd.xml`, options, { responseType: 'blob', timeout: 180000 }),
  updDraft: (id: string) => api.get<UpdDraft | null>(`/documents/${id}/upd-draft`),
  createUpdDraft: (id: string, options: UpdExportOptions) =>
    api.post<UpdDraft>(`/documents/${id}/upd-draft`, options, { timeout: 240000 }),
  downloadUpdDraft: (id: string) => api.get<Blob>(`/documents/${id}/upd-draft.xml`, { responseType: 'blob' }),
}

export function isSscc(code: string): boolean {
  return code.length === 20 && code.startsWith('00') && /^\d+$/.test(code)
}

export type ScanStatus =
  | 'pending'
  | 'scanned'
  | 'valid'
  | 'invalid'
  | 'ms_approved'
  | 'duplicate'
  | 'overflow'
  | 'unknown_product'
  | 'used_in_other_doc'

export type ShipmentInclusionReason = 'applied' | 'withdrawn' | 'flagged'

export interface Scan {
  inclusion_reason?: ShipmentInclusionReason | null
  can_include_in_shipment?: boolean
  id: string
  document_id: string
  code: string
  original_code?: string | null
  gtin: string | null
  status: ScanStatus
  product_name: string | null
  moysklad_product_id?: string | null
  error_message: string | null
  scanned_at: string
  /** Короб SSCC, сохранённый целиком (transportpack). */
  is_box?: boolean
  package_type?: 'UNIT' | 'GROUP' | 'BOX' | null
  keep_aggregate?: boolean
  box_expanded?: boolean
  /** Скан обычного штрихкода немаркированного товара (не КМ): box_quantity — кол-во. */
  is_barcode?: boolean
  /** Число SGTIN внутри короба/блока (из ЧЗ) либо кол-во для штрихкодового скана. */
  box_quantity?: number | null
  /** Владелец и производитель КМ из ЧЗ (cises/info). */
  owner_name?: string | null
  producer_name?: string | null
  /** ИНН владельца марки (ЧЗ) — сверка с владельцем подписи (cz_inn) в отгрузке. */
  owner_inn?: string | null
  verified_at?: string | null
  verification?: {
    source: string
    request_id?: string
    packaging_checked_at?: string
    packaging_rule_saved?: boolean
    restored_from_receipt?: boolean
    packaging_request_id?: string
    packaging_message?: string
    checked_at?: string | null
    format_valid?: boolean
    owner_result?: 'match' | 'mismatch' | 'unknown'
    owner_reason?: string
    children_total?: number
    children_checked?: number
    child_issues?: { code: string; error: string }[]
    ms_error?: string
    ms_error_at?: string
  } | null
  /** Марка выведена из оборота / заблокирована (ЧЗ markWithdraw) + причина. */
  withdrawn?: boolean
  withdraw_reason?: string | null
  /** Состав агрегата (блок/короб): КМ вложенных пачек из ЧЗ. */
  child_codes?: string[] | null
  /** Повторный скан кода, уже присутствующего в этом документе (строка не добавляется). */
  duplicate?: boolean
}

/** Документ приложения, в котором найдена искомая марка (ответ /scans/search). */
export interface CodeSearchHit {
  document_id: string
  document_name: string
  document_kind: string
  document_status?: 'draft' | 'processing' | 'accepted'
  accepted_without_cz?: boolean
  scan_id: string
  code: string
  status: ScanStatus
  product_name: string | null
  scanned_at: string
}

/** УПД из ЭДО (Saby), где числится марка. direction — «Входящий»/«Исходящий». */
export interface UpdSearchHit {
  edo_document_id: string
  direction: string | null
  doc_type: string | null
  number: string | null
  doc_date: string | null
  counterparty_name: string | null
  counterparty_inn: string | null
  state_code?: number | null
  state_name?: string | null
  cis_raw: string
  gtin: string | null
}

/** Ответ /scans/search: марка в документах приложения + в УПД ЭДО. */
export interface CodeSearchResponse {
  scans: CodeSearchHit[]
  upds: UpdSearchHit[]
  suggestions?: SimilarMarkHit[]
  edo_synced_at?: string | null
  edo_unparsed_outgoing_documents?: number
}

export interface SimilarMarkHit {
  code: string
  copy_code: string
  copy_source: 'receipt' | 'input_tail' | 'cis'
  input_serial: string
  serial: string
  reason: string
  receipt: string
  scanned_at: string
}

export interface MarkCurrentInfo {
  cis: string | null
  product_name: string | null
  status: string | null
  status_label: string
  owner_name: string | null
  owner_inn: string | null
  owner_checked_at?: string | null
  owner_is_stale?: boolean
  owner_address: string | null
  region: string | null
  region_source: 'cz' | 'address' | null
  withdrawn: boolean
  withdraw_reason: string | null
  withdraw_reason_label: string | null
}

export interface MarkHistoryEvent {
  operation_at: string | null
  recorded_at: string | null
  status: string | null
  status_label: string
  owner_inn: string | null
  document_id: string | null
  parent: string | null
}

export interface MarkHistoryResponse {
  organization_profile_id: string
  organization_name: string
  current: MarkCurrentInfo | null
  events: MarkHistoryEvent[] | null
  info_checked_at: string | null
  history_checked_at: string | null
  requested_at: string | null
  refreshing: boolean
  info_error: string | null
  history_error: string | null
}

export const markHistoryApi = {
  refresh: (code: string, force = false) => api.post<MarkHistoryResponse>('/marks/history', { code, force }),
  get: (code: string) => api.get<MarkHistoryResponse>('/marks/history', { params: { code } }),
}

export interface PackagingNode {
  code: string
  kind: 'BOX' | 'GROUP' | 'UNIT' | 'UNKNOWN'
  children: PackagingNode[]
  incomplete?: boolean
  expected_units?: number
  unit_count?: number
  fetched_at?: string | null
  error?: string | null
}
export interface PackagingCompositionData {
  roots: PackagingNode[]
  job: { id?: string; status?: string; error?: string | null }
}

export type MixedImportTarget = 'units' | 'blocks' | 'blocks_loose' | 'boxes'

export interface MixedImportJob {
  target?: MixedImportTarget
  blocks?: number
  boxes?: number
  loose_units?: number
  id?: string
  status?: 'queued' | 'running' | 'completed' | 'conflict' | 'failed'
  added?: number
  duplicates?: number
  units?: number
  error?: string
  conflicts?: { code: string; message: string }[]
}

export const scansApi = {
  includeShipmentMarks: (documentId: string, scanIds: string[], reason: ShipmentInclusionReason) =>
    api.post<Scan[]>(`/scans/${documentId}/include-${reason}`, { scan_ids: scanIds, acknowledge_possible_block: reason === 'flagged' }),
  composition: (document_id: string) => api.get<PackagingCompositionData>(`/scans/composition/${document_id}`),
  refreshComposition: (document_id: string, code?: string) => api.post(`/scans/composition/${document_id}`, { code }),
  serialAttempts: (documentId: string, code: string) =>
    api.post<{ received_at: string; raw_hex: string; received_code: string }[]>(
      `/scans/serial-diagnostics/${documentId}`, { code }),
  create: (document_id: string, code: string, moysklad_product_id?: string | null, rawHex?: string) =>
    api.post<Scan>('/scans/', {
      document_id,
      code,
      ...(moysklad_product_id ? { moysklad_product_id } : {}),
      serial_raw_hex: rawHex,
    }),
  /** Принять SSCC-короб. unpack=true — раскрыть на штучные КМ; false — целиком (transportpack). */
  box: (document_id: string, sscc: string, unpack: boolean, rawHex?: string) =>
    api.post<Scan[]>('/scans/box', { document_id, sscc, unpack, serial_raw_hex: rawHex }),
  /** Массовая загрузка списка марок (отгрузка): проходят обычный конвейер проверки. */
  bulk: (document_id: string, codes: string[], unpack_boxes = false) =>
    api.post<Scan[]>('/scans/bulk', { document_id, codes, unpack_boxes }),
  mixedBulk: async (document_id: string, codes: string[], target: MixedImportTarget = 'units') => {
    let { data: job } = await api.post<MixedImportJob>('/scans/mixed-import', { document_id, codes, target })
    const id = job.id
    const deadline = Date.now() + 11 * 60_000
    while (job.status === 'queued' || job.status === 'running') {
      if (Date.now() > deadline) throw new Error('Загрузка ещё выполняется. Откройте документ заново, чтобы проверить результат.')
      await new Promise(resolve => setTimeout(resolve, 1000))
      job = (await api.get<MixedImportJob>(`/scans/mixed-import/${document_id}`)).data
      if (job.id !== id) throw new Error('Началась другая загрузка. Обновите документ.')
    }
    if (job.status !== 'completed') {
      const error = new Error(job.error || 'Конфликт состава упаковок. Список не добавлен, документ не изменён.')
      Object.assign(error, { conflicts: job.conflicts || [] })
      throw error
    }
    return job
  },
  patchProduct: (scan_id: string, moysklad_product_id: string | null) =>
    api.patch<Scan>(`/scans/item/${scan_id}`, { moysklad_product_id }),
  packMode: (scan_id: string, unpack: boolean) => api.post<Scan>(`/scans/item/${scan_id}/pack-mode`, { unpack }),
  recheckPackaging: (scan_id: string) => api.post<Scan>(`/scans/item/${scan_id}/recheck-packaging`),
  list: (document_id: string) => api.get<Scan[]>(`/scans/${document_id}`),
  delete: (scan_id: string) => api.delete(`/scans/${scan_id}`),
  /** Удалить пачку сканов по id (напр. позицию не из плана целиком). */
  deleteBulk: (document_id: string, scan_ids: string[]) =>
    api.post<{ deleted: number }>('/scans/delete-bulk', { document_id, scan_ids }),
  /** Удалить все марки документа из БД. */
  clearDocument: (document_id: string) => api.delete(`/scans/by-document/${document_id}`),
  /** Найти документы пользователя + УПД ЭДО, где уже есть указанный код маркировки. */
  searchByCode: (code: string) =>
    api.get<CodeSearchResponse>('/scans/search', { params: { code } }),
}

export interface ProductSearchItem {
  id: string
  name: string
  article: string
  code: string
  barcodes: string[]
}

export interface MatchSuggestion {
  gtin: string
  gtin_key: string
  name: string | null
  count: number
  confidence: 'high' | 'low' | 'none'
  best: ProductSearchItem | null
  suggestions: ProductSearchItem[]
}

export interface BulkLinkItem {
  gtin: string
  moysklad_product_id: string
  product_name?: string | null
}

export const productsApi = {
  confirmScanGtin: (document_id: string, gtin: string, product_id: string, existing_gtins: string[]) =>
    api.post('/products/confirm-scan-gtin', { document_id, gtin, product_id, existing_gtins }),
  search: (q: string) =>
    api.get<ProductSearchItem[]>('/products/search', { params: { q } }),
  linkGtin: (
    document_id: string,
    gtin: string,
    moysklad_product_id: string,
    product_name?: string | null,
  ) =>
    api.post<{ updated_count: number }>('/products/link-gtin', {
      document_id,
      gtin,
      moysklad_product_id,
      product_name: product_name ?? null,
    }),
  linkUpdPosition: (data: {
    document_id: string
    xml_index?: number | null
    line_number: number | null
    position_name: string
    article: string | null
    gtin?: string | null
    quantity: number | null
    price: number | null
    vat: number | null
    moysklad_product_id: string
    product_name?: string | null
  }) => api.post<{
    position_key: string
    product_id: string
    product_name: string | null
  }>('/products/link-upd-position', data),
  matchSuggestions: (document_id: string) =>
    api.get<MatchSuggestion[]>('/products/match-suggestions', {
      params: { document_id },
    }),
  linkGtinBulk: (document_id: string, links: BulkLinkItem[]) =>
    api.post<{ updated_total: number; results: { gtin: string; updated: number }[] }>(
      '/products/link-gtin-bulk',
      { document_id, links },
    ),
}

// ---------- Приёмка по УПД (XML 5.03) ----------

export interface ProductGroup {
  code: string
  label: string
}

export interface AcceptanceDoc {
  cz_check_enabled?: boolean
  id: string
  name: string
  kind: string
  status: 'draft' | 'processing' | 'accepted'
  product_group: string | null
  /** Привязанное поступление МС (если выбрано) — куда пишутся КМ. */
  moysklad_id: string | null
  scan_count: number
  /** Кол-во позиций поступления МС, подтянутых в план. */
  plan_count: number
  /** Причина неуспешной отправки в МС (напр. истёк токен ЧЗ), если была. */
  error_message: string | null
  processing_progress?: { sent: number; total: number; stage: string } | null
}

export interface ImportPositionResult {
  name: string
  xml_index?: number | null
  source_codes?: string[] | null
  link_by_line?: boolean
  gtin: string | null
  article: string | null
  quantity: number | null
  codes_count: number
  packages_count: number
  product_id: string | null
  product_name: string | null
  matched: boolean
  /** Номер строки позиции в таблице УПД (НомСтр). */
  line_number: number | null
  /** Цена за единицу С НДС (руб.) из УПД. */
  price: number | null
  /** Ставка НДС (НалСт, %) из УПД. */
  vat: number | null
}

export interface ImportUpdResult {
  document_id: string
  positions: ImportPositionResult[]
  created_scans: number
  skipped_duplicates: number
  unmatched_gtins: string[]
  /** Сумма по УПД с НДС (СтТовУчНалВсего из <ВсегоОпл>). */
  total_amount: number | null
  /** Итоговая сумма НДС (СумНалВсего/СумНал из <ВсегоОпл>). */
  total_vat: number | null
}

export interface EdoIncomingDoc {
  external_id: string
  number: string | null
  date: string | null
  counterparty_name: string | null
  counterparty_inn: string | null
  state_name: string | null
}

export interface EdoImportResult {
  document: AcceptanceDoc
  import_result: ImportUpdResult
}

export const acceptanceApi = {
  productGroups: () => api.get<ProductGroup[]>('/acceptance/product-groups'),
  /** Входящие УПД (Поступление) для приёмки — из БД. refresh=1 — живой скан Saby. */
  edoIncoming: (refresh?: boolean) =>
    api.get<EdoIncomingDoc[]>('/acceptance/edo/incoming', {
      params: refresh ? { refresh: 1 } : undefined,
    }),
  /** Число новых входящих УПД (не принятых) — для бейджа на вкладке «Приёмка». */
  edoIncomingCount: () =>
    api.get<{ count: number }>('/acceptance/edo/incoming-count'),
  /** Создать приёмку из входящего УПД ЭДО (скачивает XML из Saby и импортирует). */
  edoImport: (body: {
    external_id: string
    product_group: string
    moysklad_id?: string
    name?: string
  }) => api.post<EdoImportResult>('/acceptance/edo/import', body),
  createDoc: (name: string, product_group: string, moysklad_id?: string) =>
    api.post<AcceptanceDoc>('/acceptance/documents', {
      name,
      product_group,
      ...(moysklad_id ? { moysklad_id } : {}),
    }),
  getDoc: (id: string) => api.get<AcceptanceDoc>(`/acceptance/documents/${id}`),
  importUpd: (documentId: string, file: File) => {
    const form = new FormData()
    form.append('file', file)
    return api.post<ImportUpdResult>(
      `/acceptance/documents/${documentId}/import-upd`,
      form,
      { headers: { 'Content-Type': 'multipart/form-data' } },
    )
  },
  /** Ручная загрузка списка марок в приёмку (альтернатива УПД). */
  importMarks: (documentId: string, codes: string[]) =>
    api.post<ImportUpdResult>(
      `/acceptance/documents/${documentId}/import-marks`,
      { codes },
    ),
}

export interface Integration {
  acceptance_cz_check_enabled?: boolean
  edition: 'ms_lite' | 'full'
  has_moysklad: boolean
  moysklad_account_name: string | null
  has_cz: boolean
  cz_token_valid_until: string | null
  cz_cert_subject: string | null
  cz_auth_method: string
  cz_box_mode_enabled: boolean
  cz_inn: string | null
  cz_product_groups: string[]
  organization_profile_id: string | null
  organization_profile_name: string | null
}

export interface Workplace {
  id: string
  organization_profile_id: string
  name: string
  store_ids: string[]
  is_default: boolean
  is_active: boolean
  scan_mode: 'com' | 'tsd'
}

export interface OrganizationProfile {
  id: string
  moysklad_organization_id: string | null
  name: string
  is_default: boolean
  cz_inn: string | null
  has_cz: boolean
  inventory_store_ids: string[]
  workplaces: Workplace[]
}

export interface CustomerOrderFilter {
  marking_values?: { id: string; name: string }[]
  marking_attribute_id?: string | null
  marking_dictionary_id?: string | null
  delivery_values?: { id: string; name: string }[]
  delivery_attribute_id?: string | null
  delivery_dictionary_id?: string | null
  states: { id: string; name: string }[]
  projects: { id: string; name: string }[]
  sale_values: { id: string; name: string }[]
  id: string
  name: string
  project_id: string | null
  project_name: string | null
  sale_attribute_id: string | null
  sale_dictionary_id: string | null
  sale_value_id: string | null
  sale_value_name: string | null
}

export interface CustomerOrderFilterOptions {
  marking_values: { id: string; name: string }[]
  marking_attribute_id: string | null
  marking_dictionary_id: string | null
  delivery_values: { id: string; name: string }[]
  delivery_attribute_id: string | null
  delivery_dictionary_id: string | null
  states: { id: string; name: string }[]
  projects: { id: string; name: string }[]
  sale_values: { id: string; name: string }[]
  sale_attribute_id: string | null
  sale_dictionary_id: string | null
  warnings: string[]
}

export const organizationProfilesApi = {
  orderFilters: () => api.get<CustomerOrderFilter[]>('/organization-profiles/order-filters'),
  saveOrderFilters: (filters: CustomerOrderFilter[]) =>
    api.put<CustomerOrderFilter[]>('/organization-profiles/order-filters', { filters }),
  orderFilterOptions: () => api.get<CustomerOrderFilterOptions>('/organization-profiles/order-filter-options'),
  list: () => api.get<OrganizationProfile[]>('/organization-profiles/'),
  sync: () => api.post<OrganizationProfile[]>('/organization-profiles/sync'),
  update: (
    id: string,
    data: { name?: string; is_default?: boolean; inventory_store_ids?: string[] },
  ) => api.put<OrganizationProfile>(`/organization-profiles/${id}`, data),
  createWorkplace: (data: {
    organization_profile_id: string
    name: string
    store_ids?: string[]
    is_default?: boolean
    scan_mode?: 'com' | 'tsd'
  }) => api.post<Workplace>('/organization-profiles/workplaces', data),
  updateWorkplaceMode: (id: string, scan_mode: 'com' | 'tsd') =>
    api.patch<Workplace>(`/organization-profiles/workplaces/${id}/scan-mode`, { scan_mode }),
}

export interface TsdPairing {
  code: string
  payload: string
  expires_in: number
  workplace_name: string
}

export interface TsdDeviceInfo {
  id: string
  name: string
  workplace_name: string
  is_active: boolean
  last_seen_at: string | null
  created_at: string
  allowed_modes: TsdMode[]
}

export type TsdMode = 'shipment' | 'acceptance' | 'inventory'
export const tsdModeLabels: Record<TsdMode, string> = { shipment: 'Отгрузка', acceptance: 'Приёмка', inventory: 'Инвентаризация' }

export const tsdAdminApi = {
  subscription: () => api.get<MarketplaceSubscription>('/tsd/subscription'),
  createPairing: (workplace_id?: string, allowed_modes: TsdMode[] = ['shipment']) =>
    api.post<TsdPairing>('/tsd/pairings', { workplace_id: workplace_id ?? null, allowed_modes }),
  modes: (id: string, allowed_modes: TsdMode[]) => api.patch(`/tsd/devices/${id}/modes`, { allowed_modes }),
  devices: () => api.get<TsdDeviceInfo[]>('/tsd/devices'),
  revoke: (id: string) => api.delete(`/tsd/devices/${id}`),
}

export interface MarketplaceSubscription {
  managed: boolean
  active: boolean
  plan: 'basic' | 'tsd5' | 'unlimited' | null
  name: string
  price_monthly: number | null
  trial: boolean
  expires_at: string | null
  active_devices: number
  tsd_limit: number | null
  can_pair: boolean
  can_use_tsd: boolean
  message: string | null
}

export const tsdClient = axios.create({
  baseURL: '/api',
  timeout: 20_000,
  headers: { 'Content-Type': 'application/json' },
})

installTsdAuth(tsdClient)

export interface TsdContext {
  allowed_modes: TsdMode[]
  device_id: string
  device_name: string
  workplace_id: string
  workplace_name: string
  organization_profile_id: string
  organization_name: string
}

export interface TsdDocumentItem {
  moysklad_id: string
  local_document_id: string | null
  name: string
  agent_name: string | null
  customer_order_name: string | null
  store_name: string | null
  moment: string | null
  collected: number
  expected: number
  in_work: boolean
  active_on_other_device: boolean
}

export interface TsdDocumentDetail {
  plan_sync?: PlanSync | null
  can_resend_marks?: boolean
  error_message?: string | null
  collection_started?: boolean
  id: string
  name: string
  status: string
  plan: PlanItem[]
  scans: Scan[]
  session_id: string
  active_on_other_device: boolean
  customer_order_id?: string | null
  customer_order_name?: string | null
}

export interface TsdOrderItem {
  active_on_this_device?: boolean
  state_color?: number | null
  moysklad_id: string
  name: string
  agent_name: string | null
  store_name: string | null
  moment: string | null
  state_name: string | null
  shipment_count: number | null
  retail_sale_count?: number
  in_work: boolean
}

export interface TsdOrderShipments {
  order_id: string
  order_name: string
  shipments: TsdDocumentItem[]
  empty_shipments_message?: string | null
}

export const tsdApi = {
  exchange: (code: string, device_name: string) =>
    axios.post<{
      access_token: string
      refresh_token: string
      device_id: string
      device_name: string
      workplace_name: string
      organization_name: string
    }>('/api/tsd/auth/exchange', { code, device_name }, { timeout: 20_000 }),
  me: () => tsdClient.get<TsdContext>('/tsd/me'),
  orderFilters: () => tsdClient.get<CustomerOrderFilter[]>('/tsd/order-filters'),
  orders: (search?: string, offset = 0, filterId?: string) =>
    tsdClient.get<TsdOrderItem[]>('/tsd/orders', { params: { search: search || undefined, cursor: offset, filter_id: filterId || undefined } }),
  orderShipments: (orderId: string) => tsdClient.get<TsdOrderShipments>(`/tsd/orders/${orderId}/shipments`),
  documents: (search?: string) =>
    tsdClient.get<TsdDocumentItem[]>('/tsd/documents', {
      params: search ? { search } : {},
    }),
  selectDocument: (moysklad_id: string, customer_order_id?: string) =>
    tsdClient.post<TsdDocumentDetail>('/tsd/documents/select', { moysklad_id, customer_order_id }),
  getDocument: (id: string) => tsdClient.get<TsdDocumentDetail>(`/tsd/documents/${id}`),
  startCollection: (id: string) => tsdClient.post(`/tsd/documents/${id}/start-collection`, getClientTimezoneContext()),
  verify: (id: string) => tsdClient.post(`/tsd/documents/${id}/verify`, undefined, { params: { recheck_all: true } }),
  scan: (id: string, code: string, moysklad_product_id?: string) =>
    tsdClient.post<Scan>(`/tsd/documents/${id}/scans`, { code, moysklad_product_id }),
  undoLast: (id: string) =>
    tsdClient.delete<Scan>(`/tsd/documents/${id}/scans/last`),
  deleteScan: (id: string, scanId: string) =>
    tsdClient.delete<Scan>(`/tsd/documents/${id}/scans/${scanId}`),
  complete: (id: string) => tsdClient.post(`/tsd/documents/${id}/complete`),
  release: (id: string) => tsdClient.post(`/tsd/documents/${id}/release`),
  packMode: (id: string, scanId: string, unpack: boolean) =>
    tsdClient.post<Scan>(`/tsd/documents/${id}/scans/${scanId}/pack-mode`, { unpack }),
  refreshPlan: (id: string) => tsdClient.post<Document>(`/tsd/documents/${id}/refresh-plan`),
  recheckPackaging: (id: string, scanId: string) =>
    tsdClient.post<Scan>(`/tsd/documents/${id}/scans/${scanId}/recheck-packaging`),
}

export interface ProductGroup {
  code: string
  label: string
}

export const integrationsApi = {
  get: () => api.get<Integration>('/integrations/'),
  update: (data: {
    acceptance_cz_check_enabled?: boolean
    moysklad_token?: string
    cz_box_mode_enabled?: boolean
    cz_inn?: string
    cz_product_groups?: string[]
  }) => api.put<Integration>('/integrations/', data),
  productGroups: () =>
    api.get<ProductGroup[]>('/integrations/cz/product-groups'),
}

export interface CzChallenge {
  uuid: string
  data: string
}

export interface CzLoginResult {
  cz_token_valid_until: string
  cz_cert_subject: string | null
}

export interface WriteoffPart {
  pg: string
  product_document_b64: string
}

export interface UnresolvedCode {
  cis: string
  reason: string
}

export interface WriteoffPrepareResult {
  writeoff_token: string
  parts: WriteoffPart[]
  unresolved: UnresolvedCode[]
}

export const WRITEOFF_REASONS: { value: string; label: string }[] = [
  { value: 'spoilage', label: 'Порча, утилизация' },
  { value: 'own_use', label: 'Собственные нужды предприятия' },
  { value: 'demo', label: 'Демонстрационные образцы' },
  { value: 'general_business', label: 'Списание на общехозяйственные расходы' },
  { value: 'production', label: 'Списание на производственные расходы' },
  { value: 'non_commercial', label: 'Списание на общехоз. некоммерческую деятельность' },
]

// Справочник товарных групп ЧЗ (для ручной привязки GTIN, когда автоопределение из МС неверно).
export const CZ_PRODUCT_GROUPS: { value: string; label: string }[] = [
  { value: 'milk', label: 'Молочная продукция' },
  { value: 'water', label: 'Упакованная вода' },
  { value: 'beer', label: 'Пиво и слабоалкогольные напитки' },
  { value: 'softdrinks', label: 'Безалкогольные напитки и соки' },
  { value: 'tobacco', label: 'Табачная продукция' },
  { value: 'otp', label: 'Альтернативная табачная продукция' },
  { value: 'ncp', label: 'Никотиносодержащая продукция' },
  { value: 'shoes', label: 'Обувные товары' },
  { value: 'lp', label: 'Товары лёгкой промышленности' },
  { value: 'perfumery', label: 'Духи и туалетная вода' },
  { value: 'tires', label: 'Шины и покрышки' },
  { value: 'photo', label: 'Фотокамеры и лампы-вспышки' },
  { value: 'bio', label: 'БАД к пище' },
  { value: 'antiseptic', label: 'Антисептики' },
]

export interface WriteoffPlace {
  fiasId: string | null
  kpp: string | null
  address: string
}

export const czApi = {
  challenge: () => api.post<CzChallenge>('/integrations/cz/challenge'),
  setGtinGroup: (gtin: string, product_group: string) =>
    api.post<{ gtin: string; product_group: string }>('/integrations/cz/gtin-group', {
      gtin,
      product_group,
    }),
  login: (body: {
    uuid: string
    signed_data: string
    cert_thumbprint?: string
    cert_subject?: string
  }) => api.post<CzLoginResult>('/integrations/cz/login', body),
  logout: () => api.delete<Integration>('/integrations/cz'),
  writeoffPlaces: (documentId: string, productGroup: string) =>
    api.get<WriteoffPlace[]>('/integrations/cz/writeoff/places', {
      params: { document_id: documentId, product_group: productGroup || undefined },
    }),
  writeoffPrepare: (body: {
    fias_id?: string
    kpp?: string
    document_id: string
    reason: string
    product_group?: string
    basis_number?: string
    basis_date?: string
  }) => api.post<WriteoffPrepareResult>('/integrations/cz/writeoff/prepare', body),
  writeoffSubmit: (body: {
    writeoff_token: string
    signatures: { pg: string; signature: string }[]
  }) => api.post<{ doc_ids: string[] }>('/integrations/cz/writeoff/submit', body),
  check: (codes: string[]) =>
    api.post<CzCheckResult>('/integrations/cz/check', { codes }),
}

export interface CzCheckDocRef {
  document_id: string
  name: string
  kind: DocumentKind
  scan_status: string
}

export interface CzCheckItem {
  code: string
  found: boolean
  product_name: string | null
  gtin: string | null
  owner_name: string | null
  owner_inn: string | null
  producer_name: string | null
  product_group: string | null
  status: string | null
  package_type: string | null
  child_count: number
  error: string | null
  documents: CzCheckDocRef[]
}

export interface CzCheckResult {
  items: CzCheckItem[]
}

// ---------- Техподдержка (тикеты в AXIMA ERP) ----------

export interface SupportCategory {
  value: string
  label: string
}

export interface SupportTicketResult {
  ok: boolean
  ref: string | null
}

export const supportApi = {
  categories: () => api.get<SupportCategory[]>('/support/categories'),
  createTicket: (body: {
    subject: string
    message: string
    category: string
    page?: string
  }) => api.post<SupportTicketResult>('/support/ticket', body),
}

export interface ShipmentCorrectionDelta {
  preview_hash: string
  added: { position_id: string; product_name: string; code: string; units: number | null; package: boolean }[]
  removed: { position_id: string; product_name: string; code: string; units: number | null; package: boolean }[]
  quantities: { product_name: string; before: number; after: number }[]
}

export interface ShipmentCorrectionDetail {
  id: string; name: string; status: string; error_message: string | null; locked: boolean
  processing_progress: { sent: number; total: number } | null
  baseline_mark_count: number
  positions: { id: string; name: string; quantity: number }[]
  scans: (Scan & { position_id: string; existing: boolean; package: boolean })[]
  delta: ShipmentCorrectionDelta | null
}

export interface ShipmentMarkResendState {
  id?: string
  status?: 'queued' | 'running' | 'done' | 'error'
  expected?: number
  already?: number
  added?: number
  confirmed?: number
  error?: string | null
  updated_at?: string
}

export function shipmentCorrectionsApi(terminal = false) {
  const client = terminal ? tsdClient : api
  const base = '/shipment-corrections'
  return {
    resendMarks: (id: string) => client.post<ShipmentMarkResendState>(`${base}/${id}/resend-marks`),
    resendStatus: (id: string) => client.get<ShipmentMarkResendState>(`${base}/${id}/resend-marks`),
    list: () => client.get<{ id: string; name: string; resume: boolean }[]>(base),
    open: (id: string) => client.post<{ id: string }>(`${base}/${id}/open`),
    get: (id: string) => client.get<ShipmentCorrectionDetail>(`${base}/${id}`),
    scan: (id: string, code: string, position_id?: string, replace_scan_id?: string, rawHex?: string) => client.post<{ duplicate: boolean; replaced?: boolean }>(`${base}/${id}/scans`, { code, position_id, replace_scan_id, serial_raw_hex: rawHex }),
    remove: (id: string, scanId: string) => client.delete(`${base}/${id}/scans/${scanId}`),
    verify: (id: string) => client.post(`${base}/${id}/verify`),
    preview: (id: string) => client.post<ShipmentCorrectionDelta>(`${base}/${id}/preview`, { adjust_quantities: false }),
    save: (id: string, preview_hash: string) => client.post(`${base}/${id}/save`, { adjust_quantities: false, preview_hash }),
    cancel: (id: string) => client.post(`${base}/${id}/cancel`),
    rebase: (id: string) => client.post<{ id: string }>(`${base}/${id}/rebase`),
  }
}
