import { Bot, Check, ChevronUp, Search } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import type { ChatMode } from '../api'

const MODES: { id: ChatMode; label: string; hint: string; icon: typeof Search }[] = [
  { id: 'qa', label: 'QA', hint: 'Searches your sources and answers', icon: Search },
  { id: 'agent', label: 'Agent', hint: 'Can also grep the sources and draw diagrams', icon: Bot },
]

/** The chat mode selector next to the message box. Its menu opens upward because the box is at the bottom of the panel. */
export default function ModeSelect({ mode, onChange }: { mode: ChatMode; onChange: (mode: ChatMode) => void }) {
  const [open, setOpen] = useState(false)
  const ref = useRef<HTMLDivElement>(null)
  const current = MODES.find((m) => m.id === mode) ?? MODES[0]
  const Icon = current.icon

  useEffect(() => {
    if (!open) return
    const close = (e: MouseEvent) => ref.current && !ref.current.contains(e.target as Node) && setOpen(false)
    const escape = (e: KeyboardEvent) => e.key === 'Escape' && setOpen(false)
    document.addEventListener('mousedown', close)
    document.addEventListener('keydown', escape)
    return () => {
      document.removeEventListener('mousedown', close)
      document.removeEventListener('keydown', escape)
    }
  }, [open])

  return (
    <div className="mode-picker" ref={ref}>
      <button type="button" className="mode-btn" aria-haspopup="listbox" aria-expanded={open} aria-label={`Chat mode: ${current.label}`} title={current.hint} onClick={() => setOpen((o) => !o)}>
        <Icon size={15} />
        <span>{current.label}</span>
        <ChevronUp size={14} />
      </button>
      {open && (
        <div className="menu mode-menu" role="listbox" aria-label="Chat mode">
          {MODES.map(({ id, label, hint, icon: ItemIcon }) => (
            <button
              key={id}
              type="button"
              role="option"
              aria-selected={id === mode}
              className={`mode-option${id === mode ? ' current' : ''}`}
              onClick={() => {
                onChange(id)
                setOpen(false)
              }}
            >
              <ItemIcon size={18} />
              <span className="mode-text">
                <strong>{label}</strong>
                <small className="muted">{hint}</small>
              </span>
              {id === mode && <Check size={16} />}
            </button>
          ))}
        </div>
      )}
    </div>
  )
}
