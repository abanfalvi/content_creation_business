import { ImageIcon, Loader2 } from 'lucide-react'
import { useState } from 'react'
import { ASPECT_LABELS, ASPECT_RATIOS, type AspectRatio, type InfographicOptions } from '../api'
import Modal from './Modal'

// The longest steering the server accepts (MAX_INSTRUCTION_CHARS there).
const MAX_TEXT = 1000

const SHAPE_NOTES: Record<AspectRatio, string> = {
  '9:16': 'A tall poster, read top to bottom. Best for most topics.',
  '3:2': 'A wide slide, for flows and side-by-side comparisons.',
  '1:1': 'One compact picture, for a single idea or a social post.',
}

interface Props {
  sourceCount: number // how many sources are selected: they all go into the one infographic
  onClose: () => void
  onGenerate: (options: InfographicOptions) => Promise<void> // rejects with the reason it could not be started
}

/** The dialog behind "Generate infographic": pick a shape, optionally steer the design, then start it. */
export default function InfographicModal({ sourceCount, onClose, onGenerate }: Props) {
  const [ratio, setRatio] = useState<AspectRatio>(ASPECT_RATIOS[0])
  const [instructions, setInstructions] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  async function submit() {
    setBusy(true)
    setError('')
    try {
      await onGenerate({ aspectRatio: ratio, instructions: instructions.trim() })
      onClose()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not start the infographic.')
      setBusy(false)
    }
  }

  const footer = (
    <>
      <button className="btn ghost" disabled={busy} onClick={onClose}>Cancel</button>
      <button className="btn primary" disabled={busy} onClick={() => void submit()}>
        {busy ? <Loader2 size={16} className="spin" /> : <ImageIcon size={16} />} Generate
      </button>
    </>
  )

  return (
    <Modal title="Customize infographic" onClose={onClose} footer={footer}>
      <div className="field">
        <label className="dialog-label" htmlFor="infographic-shape">Shape</label>
        <select id="infographic-shape" className="field-input" value={ratio} onChange={(e) => setRatio(e.target.value as AspectRatio)}>
          {ASPECT_RATIOS.map((r) => (
            <option key={r} value={r}>{ASPECT_LABELS[r]}</option>
          ))}
        </select>
        <span className="muted small">{SHAPE_NOTES[ratio]}</span>
      </div>

      <div className="dialog-row">
        <h3 className="dialog-label">Sources</h3>
        <span className="muted">{sourceCount} {sourceCount === 1 ? 'source' : 'sources'} selected</span>
      </div>

      <label className="field">
        <span className="dialog-label">What should the infographic focus on? <span className="optional">(optional)</span></span>
        <textarea
          className="field-input"
          rows={4}
          maxLength={MAX_TEXT}
          value={instructions}
          onChange={(e) => setInstructions(e.target.value)}
          placeholder={'- Show the main steps as a simple flow\n- Aimed at a complete beginner, no jargon'}
          autoFocus
        />
      </label>

      <p className="muted small">
        The facts and numbers come from your sources. The picture is drawn, checked by a strict reviewer and redrawn
        until it is clear and correct, so it can take a few minutes.
      </p>

      {error && <p className="notice bad" role="alert">{error}</p>}
    </Modal>
  )
}
