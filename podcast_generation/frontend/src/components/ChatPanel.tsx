import { ArrowUp, BookOpen, ChevronDown, Loader2, MessageSquare, Pencil, Plus, Trash2 } from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'
import { api, streamChat, streamFigure, type ChatEvent, type ChatMessage, type ChatMode, type Citation, type ContextUsage, type Figure, type Session } from '../api'
import { POLL_FAST, POLL_IDLE, usePersistentState, usePolling } from '../hooks'
import CitedAnswer from './CitedAnswer'
import ContextRing from './ContextRing'
import FigureCard from './FigureCard'
import MessageModal from './MessageModal'
import ModeSelect from './ModeSelect'
import TitleInput from './TitleInput'

interface Props {
  notebookId: string
  selectedSlugs: string[]
}

/** Sources arrive in batches while the answer streams; keep one entry per passage. */
const mergeSources = (have: Citation[] = [], more: Citation[]) => [...new Map([...have, ...more].map((s) => [s.ref, s])).values()]

const SUGGESTIONS = [
  'Summarize the key ideas',
  'What are the main arguments?',
  'What are the most important ideas, and what examples back them up?',
]

export default function ChatPanel({ notebookId, selectedSlugs }: Props) {
  const [sessions, setSessions] = useState<Session[]>([])
  const [activeId, setActiveId] = usePersistentState<string | null>(`${notebookId}:chatSession`, null)
  const [renamingId, setRenamingId] = useState<string | null>(null)
  const [problem, setProblem] = useState('')
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [input, setInput] = useState('')
  const [streaming, setStreaming] = useState(false)
  const [status, setStatus] = useState('')
  const [menuOpen, setMenuOpen] = useState(false)
  const [usage, setUsage] = useState<ContextUsage | null>(null)
  const [mode, setMode] = usePersistentState<ChatMode>(`${notebookId}:chatMode`, 'qa')

  const abortRef = useRef<AbortController | null>(null)
  const listRef = useRef<HTMLDivElement>(null)
  const inputRef = useRef<HTMLTextAreaElement>(null)
  const menuRef = useRef<HTMLDivElement>(null)
  const stickRef = useRef(true)
  const usageFor = useRef<string | null>(null) // the chat whose usage was requested last, so a slow answer cannot overwrite a newer chat's

  const noSources = selectedSlugs.length === 0
  const active = sessions.find((s) => s.id === activeId)

  const woken = useRef(new Set<string>()) // figures this page has already tried to deliver, so a failed delivery is not retried in a loop

  // The chat's figures. Polls fast while one is being made or waits for delivery.
  // The data carries its chat id, so a late response for the previous chat is ignored.
  const figurePoll = usePolling<{ sessionId: string | null; list: Figure[] }>(
    async () => ({ sessionId: activeId, list: activeId ? await api.figures(activeId) : [] }),
    (d) => (d.list.some((f) => f.status === 'running' || (!f.delivered && !woken.current.has(f.id))) ? POLL_FAST : POLL_IDLE),
    { sessionId: null, list: [] },
  )
  const refreshFigures = figurePoll.refresh
  useEffect(() => {
    void refreshFigures() // fetch the new chat's figures now, without waiting for the next poll
  }, [activeId, refreshFigures])
  const figures = figurePoll.data.sessionId === activeId ? figurePoll.data.list : []
  const drawing = figures.filter((f) => f.status === 'running')

  const loadUsage = useCallback(async (id: string) => {
    usageFor.current = id
    setUsage(null)
    const loaded = await api.contextUsage(id).catch(() => null)
    if (usageFor.current === id) setUsage(loaded)
  }, [])

  const loadSessions = useCallback(async () => {
    try {
      const list = await api.sessions(notebookId)
      setSessions(list)
      return list
    } catch {
      return []
    }
  }, [notebookId])

  // Restore the last open chat (or the most recent one) on first load.
  useEffect(() => {
    void (async () => {
      const list = await loadSessions()
      const target = list.find((s) => s.id === activeId) ?? list[0]
      if (!target) return setActiveId(null)
      setActiveId(target.id)
      void loadUsage(target.id)
      setMessages(await api.messages(target.id).catch(() => []))
    })()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // Follow the answer as it streams, unless the reader has scrolled up.
  useEffect(() => {
    const el = listRef.current
    if (el && stickRef.current) el.scrollTop = el.scrollHeight
  }, [messages])

  // Close the chat list when clicking elsewhere.
  useEffect(() => {
    if (!menuOpen) return
    const close = (e: MouseEvent) => menuRef.current && !menuRef.current.contains(e.target as Node) && setMenuOpen(false)
    document.addEventListener('mousedown', close)
    return () => document.removeEventListener('mousedown', close)
  }, [menuOpen])

  // Grow the text box with its content.
  useEffect(() => {
    const el = inputRef.current
    if (!el) return
    el.style.height = 'auto'
    el.style.height = `${Math.min(el.scrollHeight, 160)}px`
  }, [input])

  const stopStreaming = () => {
    abortRef.current?.abort()
    abortRef.current = null
    setStreaming(false)
    setStatus('')
  }

  async function openSession(id: string) {
    stopStreaming()
    setMenuOpen(false)
    setActiveId(id)
    setMessages([])
    stickRef.current = true
    void loadUsage(id)
    setMessages(await api.messages(id).catch(() => []))
  }

  async function newChat() {
    stopStreaming()
    setMenuOpen(false)
    if (activeId && messages.length === 0) return inputRef.current?.focus() // already a blank chat
    try {
      const session = await api.createSession(notebookId)
      setSessions((list) => [session, ...list])
      setActiveId(session.id)
      usageFor.current = session.id
      setUsage(null)
      setMessages([])
      setInput('')
      inputRef.current?.focus()
    } catch {
      /* server unreachable: the banner in the header already says so */
    }
  }

  async function renameSession(id: string, title: string) {
    setRenamingId(null)
    try {
      const updated = await api.renameSession(id, title)
      setSessions((list) => list.map((s) => (s.id === id ? updated : s)))
    } catch (e) {
      setProblem(e instanceof Error ? e.message : 'Could not rename the chat.')
    }
  }

  async function removeSession(id: string) {
    try {
      await api.deleteSession(id)
    } catch {
      return
    }
    const list = await loadSessions()
    if (id === activeId) {
      if (list[0]) await openSession(list[0].id)
      else {
        stopStreaming()
        setActiveId(null)
        usageFor.current = null
        setUsage(null)
        setMessages([])
      }
    }
  }

  const patchLast = (fn: (m: ChatMessage) => ChatMessage) =>
    setMessages((list) => (list.length ? [...list.slice(0, -1), fn(list[list.length - 1])] : list))

  /** Stream one assistant turn into the last message. `start` opens the stream, for a question or a figure delivery. */
  async function runTurn(sessionId: string, start: (onEvent: (event: ChatEvent) => void, signal: AbortSignal) => Promise<void>) {
    stickRef.current = true
    setStreaming(true)
    setStatus('Thinking…')
    const controller = new AbortController()
    abortRef.current = controller

    try {
      await start((event) => {
        if (event.type === 'status') setStatus(event.text)
        else if (event.type === 'token') {
          setStatus('')
          patchLast((m) => ({ ...m, text: m.text + event.text }))
        } else if (event.type === 'sources') patchLast((m) => ({ ...m, sources: mergeSources(m.sources, event.sources) }))
        else if (event.type === 'figure') patchLast((m) => ({ ...m, figures: [...(m.figures ?? []), event.figure] }))
        else if (event.type === 'context') {
          if (usageFor.current === sessionId) setUsage({ used: event.used, window: event.window })
        } else if (event.type === 'error') patchLast((m) => ({ ...m, text: event.message, error: true }))
      }, controller.signal)
    } catch (e) {
      if (!controller.signal.aborted) patchLast((m) => ({ ...m, text: e instanceof Error ? e.message : 'Something went wrong.', error: true }))
    } finally {
      if (abortRef.current === controller) {
        abortRef.current = null
        setStreaming(false)
        setStatus('')
      }
      void loadSessions() // the first message names the chat
      void figurePoll.refresh() // the answer may have started a figure
    }
  }

  async function send(text = input) {
    text = text.trim()
    if (!text || streaming || noSources) return

    let sessionId = activeId
    if (!sessionId) {
      try {
        const session = await api.createSession(notebookId)
        setSessions((list) => [session, ...list])
        setActiveId(session.id)
        usageFor.current = session.id
        setUsage(null)
        sessionId = session.id
      } catch {
        return
      }
    }

    setInput('')
    setMessages((list) => [...list, { role: 'user', text }, { role: 'assistant', text: '' }])
    const id = sessionId
    await runTurn(id, (onEvent, signal) => streamChat(id, text, selectedSlugs, mode, onEvent, signal))
  }

  /** Deliver a finished figure to the chat agent, which then tells the user about it. The user does not type anything. */
  async function deliver(sessionId: string, figure: Figure) {
    setMessages((list) => [...list, { role: 'assistant', text: '' }])
    await runTurn(sessionId, (onEvent, signal) => streamFigure(sessionId, figure.id, selectedSlugs, onEvent, signal))
    // If another tab delivered it first, nothing came back, so remove the empty bubble.
    setMessages((list) => (list.length && !list[list.length - 1].text && !list[list.length - 1].figures?.length ? list.slice(0, -1) : list))
  }

  useEffect(() => {
    if (streaming || !activeId || figurePoll.data.sessionId !== activeId) return
    const next = figures.find((f) => f.status !== 'running' && !f.delivered && !woken.current.has(f.id))
    if (!next) return
    woken.current.add(next.id)
    void deliver(activeId, next)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [figurePoll.data, streaming, activeId])

  return (
    <main className="panel chat" aria-label="Chat">
      <header className="panel-head chat-head">
        <div className="session-picker" ref={menuRef}>
          <button className="session-btn" aria-haspopup="listbox" aria-expanded={menuOpen} onClick={() => setMenuOpen((o) => !o)}>
            <MessageSquare size={18} />
            <span className="session-title">{active?.title ?? 'New chat'}</span>
            <ChevronDown size={16} />
          </button>
          {menuOpen && (
            <div className="menu" role="listbox" aria-label="Chats">
              {sessions.length === 0 && <p className="muted menu-empty">No chats yet.</p>}
              {sessions.map((s) => (
                <div key={s.id} className={`menu-item${s.id === activeId ? ' current' : ''}`}>
                  {renamingId === s.id ? (
                    <TitleInput className="menu-rename" value={s.title} label="Chat title" onSave={(t) => void renameSession(s.id, t)} onCancel={() => setRenamingId(null)} />
                  ) : (
                    <>
                      <button className="menu-main" role="option" aria-selected={s.id === activeId} onClick={() => void openSession(s.id)}>
                        {s.title}
                      </button>
                      <button className="icon-btn" aria-label={`Rename chat ${s.title}`} title="Rename chat" onClick={() => setRenamingId(s.id)}>
                        <Pencil size={15} />
                      </button>
                      <button className="icon-btn danger" aria-label={`Delete chat ${s.title}`} title="Delete chat" onClick={() => void removeSession(s.id)}>
                        <Trash2 size={15} />
                      </button>
                    </>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>
        <button className="btn ghost" onClick={() => void newChat()}>
          <Plus size={18} /> New chat
        </button>
      </header>

      <div
        className="messages"
        ref={listRef}
        onScroll={(e) => {
          const el = e.currentTarget
          stickRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 120
        }}
      >
        {messages.length === 0 ? (
          <div className="chat-empty">
            <BookOpen size={36} />
            <h3>{noSources ? 'Choose what to talk about' : 'Ask about your sources'}</h3>
            <p className="muted">
              {noSources
                ? 'Add a PDF and select at least one source on the left, then ask your questions here.'
                : 'Answers come only from the sources you have selected, with the passages they are based on.'}
            </p>
            {!noSources && (
              <div className="chips">
                {SUGGESTIONS.map((s) => (
                  <button key={s} className="chip" onClick={() => void send(s)}>{s}</button>
                ))}
              </div>
            )}
          </div>
        ) : (
          messages.map((m, i) => {
            const last = i === messages.length - 1
            return m.role === 'user' ? (
              <div key={i} className="msg user"><p>{m.text}</p></div>
            ) : (
              <div key={i} className={`msg assistant${m.error ? ' error' : ''}`}>
                {m.figures?.map((f) => <FigureCard key={f.id} figure={f} />)}
                {m.text ? (
                  m.error ? <p>{m.text}</p> : <CitedAnswer text={m.text} sources={m.sources} streaming={last && streaming} />
                ) : (
                  last && streaming && <p className="muted status">{status || 'Thinking…'}</p>
                )}
                {m.text && last && streaming && status && <p className="muted status">{status}</p>}
              </div>
            )
          })
        )}
      </div>

      {drawing.length > 0 && (
        <p className="figure-working" role="status">
          <Loader2 size={16} className="spin" />
          <span>
            {drawing[0].kind === 'html' ? 'Building' : 'Drawing'} "{drawing[0].title}"{drawing[0].stage ? ` · ${drawing[0].stage}` : ''}
            {drawing.length > 1 ? ` (+${drawing.length - 1} more)` : ''}
          </span>
        </p>
      )}

      <form className="composer" onSubmit={(e) => { e.preventDefault(); void send() }}>
        <textarea
          ref={inputRef}
          rows={1}
          value={input}
          disabled={noSources}
          placeholder={noSources ? 'Select at least one source to start chatting' : 'Ask a question about your sources'}
          aria-label="Message"
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault()
              void send()
            }
          }}
        />
        <div className="composer-bar">
          <ModeSelect mode={mode} onChange={setMode} />
          {usage && <ContextRing usage={usage} />}
          <span className="source-count">{selectedSlugs.length} {selectedSlugs.length === 1 ? 'source' : 'sources'}</span>
          <button type="submit" className="send" aria-label="Send" disabled={streaming || noSources || !input.trim()}>
            <ArrowUp size={18} />
          </button>
        </div>
      </form>
      {problem && <MessageModal title="Something went wrong" message={problem} onClose={() => setProblem('')} />}
    </main>
  )
}
