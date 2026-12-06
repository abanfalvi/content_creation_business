import { useEffect, useState } from 'react'
import { api, type CostRow, type LlmUsage } from '../api'
import { formatTime } from '../hooks'
import Modal from './Modal'

/** Costs are fractions of a cent, so they get four decimals until they reach a dollar. */
function money(usd: number): string {
  if (usd === 0) return '$0.00'
  if (usd < 0.0001) return '<$0.0001'
  return `$${usd.toFixed(usd >= 1 ? 2 : 4)}`
}

const STATE: Record<string, string> = { running: 'running', failed: 'failed', awaiting_approval: 'waiting for review' }

interface SectionProps {
  title: string
  rows: (CostRow & { detail?: string })[]
  empty: string
}

function Section({ title, rows, empty }: SectionProps) {
  const subtotal = rows.reduce((sum, r) => sum + r.cost, 0)
  return (
    <section className="cost-section">
      <h3>
        <span>{title}</span>
        <span className="cost-amount">{money(subtotal)}</span>
      </h3>
      {rows.length === 0 ? (
        <p className="muted">{empty}</p>
      ) : (
        <ul className="pref-list">
          {rows.map((r) => (
            <li key={r.id} className="pref-item">
              <div className="pref-text">
                {r.title}
                <span className="muted pref-meta">{[r.detail, formatTime(r.created_at)].filter(Boolean).join(' · ')}</span>
              </div>
              <span className="cost-amount">{money(r.cost)}</span>
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}

/** What the model calls behind each chat, report, infographic and episode of the notebook have cost. */
export default function CostModal({ notebookId, onClose }: { notebookId: string; onClose: () => void }) {
  const [usage, setUsage] = useState<LlmUsage | null>(null)
  const [problem, setProblem] = useState('')

  useEffect(() => {
    api.llmUsage(notebookId).then(setUsage, (e: unknown) => setProblem(e instanceof Error ? e.message : 'Could not load the costs.'))
  }, [notebookId])

  return (
    <Modal title="What this notebook has cost" onClose={onClose}>
      {problem && <p className="notice bad" role="alert">{problem}</p>}
      {!usage && !problem && <p className="muted">Loading…</p>}
      {usage && (
        <>
          <div className="cost-total">
            <span>Total</span>
            <strong>{money(usage.total)}</strong>
          </div>
          <Section title="Chats" rows={usage.chats} empty="No chats yet." />
          <Section title="Reports" rows={usage.reports.map((r) => ({ ...r, detail: STATE[r.status] }))} empty="No reports yet." />
          <Section title="Infographics" rows={usage.infographics.map((g) => ({ ...g, detail: STATE[g.status] }))} empty="No infographics yet." />
          <Section title="Podcasts" rows={usage.podcasts.map((p) => ({ ...p, detail: STATE[p.status] }))} empty="No podcasts yet." />
          <p className="muted cost-note">
            Everything the models do while you chat or while a report, infographic or podcast is made: answers, search, speech, naming
            the drawing and reviewing of images, and the source digests. Preparing a source when you add it is not included, and a chat, report, infographic or podcast you
            delete takes its cost with it.
          </p>
        </>
      )}
    </Modal>
  )
}
