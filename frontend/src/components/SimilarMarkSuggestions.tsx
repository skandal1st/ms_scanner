import { useRef, useState } from 'react'
import type { SimilarMarkHit } from '../api/client'

const PAGE_SIZE = 5
const sourceLabel = {
  receipt: 'Полный код из приёмки',
  input_tail: 'Криптохвост из введённой марки',
  cis: 'Сохранён только код идентификации',
}

export function SimilarMarkSuggestions({ hits, viewedCode, onOpen }: {
  hits: SimilarMarkHit[]
  viewedCode: string
  onOpen: (code: string) => void
}) {
  const [limit, setLimit] = useState(PAGE_SIZE)
  const [feedback, setFeedback] = useState<{ code: string; copied: boolean } | null>(null)
  const attempt = useRef(0)
  const copy = async (hit: SimilarMarkHit, button: HTMLButtonElement) => {
    const id = ++attempt.current
    let copied = false
    try {
      await navigator.clipboard.writeText(hit.copy_code)
      copied = true
    } catch {
      // Some iframe hosts block the async Clipboard API but allow copying a selection.
      if (!button.isConnected || attempt.current !== id) return
      const field = document.createElement('textarea')
      field.className = 'visually-hidden'
      field.readOnly = true
      field.value = hit.copy_code
      button.parentElement?.append(field)
      try {
        field.select()
        copied = document.execCommand('copy')
      } catch {
        // Both clipboard paths are blocked; expose a selected field for manual copy.
      } finally {
        field.remove()
        button.focus({ preventScroll: true })
      }
    }
    if (attempt.current === id) setFeedback({ code: hit.code, copied })
  }
  const visible = hits.slice(0, limit)
  const remaining = hits.length - visible.length
  return (
    <section className="mark-suggestions" aria-label="Похожие марки из приёмок">
      <h3>Похожие марки из приёмок ({hits.length})</h3>
      <p>Серийный номер в запросе <code>{hits[0].input_serial}</code></p>
      <ul>{visible.map(hit => {
        const result = feedback?.code === hit.code ? feedback : null
        const copyLabel = hit.copy_source === 'cis' ? 'Скопировать КИ' : 'Скопировать марку'
        return (
          <li key={hit.code}>
            <div>
              <strong><code>{hit.serial}</code></strong> · {hit.reason}
              <div className="text-muted">{hit.receipt} · Скан от {new Date(hit.scanned_at).toLocaleDateString('ru', { timeZone: 'Europe/Moscow' })}</div>
              {hit.copy_source && <div>{sourceLabel[hit.copy_source]}</div>}
            </div>
            <div className="mark-suggestions__actions">
              {hit.copy_code && <button type="button" className="button button--sm" aria-label={`${copyLabel} ${hit.serial}`}
                onClick={event => void copy(hit, event.currentTarget)}>{result?.copied ? 'Скопировано' : copyLabel}</button>}
              <button type="button" className="button button--sm" aria-label={`Открыть историю марки ${hit.serial}`}
                aria-pressed={viewedCode === hit.code} onClick={() => onOpen(hit.code)}>
                {viewedCode === hit.code ? 'История выбрана' : 'Открыть историю'}
              </button>
            </div>
            {result && !result.copied && <label className="mark-suggestions__manual">
              Выделенный код можно скопировать вручную
              <input className="ui-input" readOnly autoFocus value={hit.copy_code}
                onFocus={event => event.currentTarget.select()} onClick={event => event.currentTarget.select()} />
            </label>}
          </li>
        )
      })}</ul>
      {remaining > 0 && <button type="button" className="button button--sm mt-8"
        onClick={() => setLimit(limit + PAGE_SIZE)}>Показать ещё {Math.min(PAGE_SIZE, remaining)} · показано {visible.length} из {hits.length}</button>}
      <span className="visually-hidden" role="status">{feedback?.copied ? 'Код скопирован' : ''}</span>
    </section>
  )
}
