// Types and calls for the Level Up Lab API (podcast_generation/api/routes.py).

export interface Notebook {
  id: string
  title: string
  created_at: number
  updated_at: number
  source_count: number
  chat_count: number
  episode_count: number
  report_count: number
  infographic_count: number
}

export type SourceStatus = 'processing' | 'ready' | 'failed'

export interface Source {
  slug: string
  title: string
  filename: string
  /** A PDF book, or a YouTube video whose audio was transcribed. */
  kind: 'pdf' | 'youtube'
  url: string
  /** A video's channel. */
  author: string
  /** A video's length in seconds. */
  duration: number
  pages: number
  status: SourceStatus
  stage: string
  error: string
  created_at: number
}

export interface UploadResult {
  filename: string
  source: Source | null
  error: string | null
}

export interface Session {
  id: string
  title: string
  created_at: number
  updated_at: number
}

/** A passage the assistant retrieved. The answer cites it inline as `[[ref]]`. */
export interface Citation {
  ref: string
  kind: 'chunk' | 'summary' | 'lines'
  title: string
  chapter: string
  text: string
}

/** A diagram drawn in the background. `url` is set once it is done. `delivered` is true once the chat agent has told the user. */
export interface Figure {
  id: string
  kind: 'svg' | 'html'
  title: string
  status: 'running' | 'done' | 'failed'
  stage: string
  error: string
  delivered: boolean
  url: string | null
}

/** In QA mode the chat agent searches the sources and answers. In Agent mode it can also grep them and draw diagrams. */
export type ChatMode = 'qa' | 'agent'

export interface ChatMessage {
  role: 'user' | 'assistant'
  text: string
  sources?: Citation[]
  figures?: Figure[]
  error?: boolean
}

export type Gate =
  | { type: 'script'; instructions: string; script: string }
  | { type: 'audio'; message: string; audio_url: string; rubric: Record<string, number | string> | null }

export type JobStatus = 'running' | 'awaiting_approval' | 'done' | 'failed'

export interface Job {
  id: string
  kind: 'generate'
  slug: string
  status: JobStatus
  stage: string
  gate: Gate | null
  result: Record<string, unknown> | null
  error: string
  activity: string
  created_at: number
  updated_at: number
}

/** An episode format the user can pick (from GET /formats). */
export interface FormatInfo {
  id: string
  label: string
  description: string
  default: boolean
  needs_description: boolean // the user has to describe the episode themselves (the Custom format)
}

export interface GenerateOptions {
  format?: string // an id from `formats`; the server's default when left out
  instructions?: string // custom instructions that steer the episode within its format
  formatDescription?: string // the user's own description of the episode, for a format that needs one
}

export type ReportStatus = 'running' | 'done' | 'failed'

/** A report as the list shows it: no content. */
export interface ReportSummary {
  id: string
  title: string
  /** An id from GET /reports-formats. */
  format: string
  status: ReportStatus
  error: string
  source_slugs: string[]
  created_at: number
}

/** One report with its content, which is markdown (tables, callouts and ```mermaid diagrams included). */
export interface Report extends ReportSummary {
  content: string
}

export type InfographicStatus = 'running' | 'done' | 'failed'

/** The shapes an infographic can be drawn in, portrait first (the default); the server validates the same ratios. */
export const ASPECT_RATIOS = ['9:16', '3:2', '1:1'] as const
export type AspectRatio = (typeof ASPECT_RATIOS)[number]
/** What the UI calls each ratio: people pick a shape, not a ratio. */
export const ASPECT_LABELS: Record<AspectRatio, string> = { '9:16': 'Portrait', '3:2': 'Landscape', '1:1': 'Square' }

/** What the strict reviewer made of the shipped image. `scores` are 1-5 per dimension; none if it went out unreviewed. */
export interface InfographicReview {
  reviewed: boolean
  /** How many drawing passes it took. */
  attempts: number
  scores: Record<string, number>
  average: number | null
  /** Whether it cleared the bar; false when the passes ran out and the best attempt shipped. */
  passed: boolean | null
}

/** The facts an infographic carries, written before it was designed. */
export interface InfographicBrief {
  title: string
  summary: string
  sections: { label: string; value: string; detail: string }[]
}

export interface Infographic {
  id: string
  title: string
  status: InfographicStatus
  /** What a running one is doing now ("Drawing the infographic", ...); empty otherwise. */
  stage: string
  error: string
  aspect_ratio: AspectRatio
  source_slugs: string[]
  created_at: number
  /** The image, once it is done. */
  image_url: string | null
  review: InfographicReview | null
  /** The brief the image was designed from; null for one made before briefs. */
  brief: InfographicBrief | null
  /** The prompt the image was drawn from; empty for one made before it was kept. */
  drawing_prompt: string
}

export interface InfographicOptions {
  aspectRatio?: AspectRatio // the server's default (portrait) when left out
  instructions?: string // steers the design; the server's prompt writer decides the rest
}

export interface Episode {
  id: string
  slug: string
  title: string
  created_at: number
  audio_url: string
}

/** Tokens a chat has used so far, and the model's context window. */
/** Something the chat assistant remembered about how the user wants to be answered. */
export interface Preference {
  id: string
  scope: 'global' | 'notebook'
  attribute: string
  value: string
  signal: 'explicit' | 'implicit'
  evidence: string
}

/** What the model calls behind one chat, report, infographic or episode run cost, in USD. */
export interface CostRow {
  id: string
  title: string
  cost: number
  created_at: number
}

/** What a notebook's chats, reports, infographics and episode runs have cost so far (GET /notebooks/:id/llm-usage). */
export interface LlmUsage {
  total: number
  chats: CostRow[]
  reports: (CostRow & { format: string; status: ReportStatus })[]
  infographics: (CostRow & { status: InfographicStatus })[]
  podcasts: (CostRow & { status: JobStatus })[]
}

export interface ContextUsage {
  used: number
  window: number
}

export type ChatEvent =
  | { type: 'status'; text: string }
  | { type: 'token'; text: string }
  | { type: 'sources'; sources: Citation[] }
  | { type: 'figure'; figure: Figure }
  | ({ type: 'context' } & ContextUsage)
  | { type: 'done' }
  | { type: 'error'; message: string }

/** An error response from the API; `status` is the HTTP status (404 = it does not exist). */
export class ApiError extends Error {
  status: number

  constructor(message: string, status: number) {
    super(message)
    this.status = status
  }
}

async function failure(res: Response): Promise<ApiError> {
  let detail = `${res.status} ${res.statusText}`
  try {
    const body = await res.json()
    if (typeof body.detail === 'string') detail = body.detail
    else if (Array.isArray(body.detail)) detail = body.detail.map((d: { msg?: string }) => d.msg).join('; ')
  } catch {
    /* not JSON */
  }
  return new ApiError(detail, res.status)
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`/api${path}`, init)
  if (!res.ok) throw await failure(res)
  return res.status === 204 ? (undefined as T) : ((await res.json()) as T)
}

const json = (body: unknown): RequestInit => ({
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(body),
})

const patch = (body: unknown): RequestInit => ({ ...json(body), method: 'PATCH' })

export const api = {
  notebooks: () => request<Notebook[]>('/notebooks'),
  notebook: (id: string) => request<Notebook>(`/notebooks/${id}`),
  createNotebook: () => request<Notebook>('/notebooks', { method: 'POST' }),
  renameNotebook: (id: string, title: string) => request<Notebook>(`/notebooks/${id}`, patch({ title })),
  deleteNotebook: (id: string) => request<void>(`/notebooks/${id}`, { method: 'DELETE' }),

  // Everything below belongs to one notebook.
  sources: (notebookId: string) => request<Source[]>(`/notebooks/${notebookId}/sources`),
  uploadSources(notebookId: string, files: File[]) {
    const form = new FormData()
    files.forEach((f) => form.append('files', f))
    return request<UploadResult[]>(`/notebooks/${notebookId}/sources`, { method: 'POST', body: form })
  },
  addYouTubeSource: (notebookId: string, url: string) =>
    request<Source>(`/notebooks/${notebookId}/sources/youtube`, json({ url })),
  deleteSource: (slug: string) => request<void>(`/sources/${encodeURIComponent(slug)}`, { method: 'DELETE' }),

  sessions: (notebookId: string) => request<Session[]>(`/notebooks/${notebookId}/chat/sessions`),
  createSession: (notebookId: string) => request<Session>(`/notebooks/${notebookId}/chat/sessions`, { method: 'POST' }),
  renameSession: (id: string, title: string) => request<Session>(`/chat/sessions/${id}`, patch({ title })),
  deleteSession: (id: string) => request<void>(`/chat/sessions/${id}`, { method: 'DELETE' }),
  messages: (id: string) => request<ChatMessage[]>(`/chat/sessions/${id}/messages`),
  preferences: (notebookId: string) => request<Preference[]>(`/notebooks/${notebookId}/preferences`),
  deletePreference: (id: string) => request<void>(`/preferences/${id}`, { method: 'DELETE' }),
  llmUsage: (notebookId: string) => request<LlmUsage>(`/notebooks/${notebookId}/llm-usage`),
  contextUsage: (id: string) => request<ContextUsage>(`/chat/sessions/${id}/context`),
  figures: (id: string) => request<Figure[]>(`/chat/sessions/${id}/figures`),

  formats: () => request<FormatInfo[]>('/formats'),
  // One slug makes an episode from that source; several make one combined episode from all of them.
  generate: (sourceSlugs: string[], options: GenerateOptions = {}) =>
    request<Job>('/generate', json({
      source_slugs: sourceSlugs,
      format: options.format,
      instructions: options.instructions,
      format_description: options.formatDescription,
    })),
  jobs: (notebookId: string) => request<Job[]>(`/notebooks/${notebookId}/jobs`),
  deleteEpisode: (episodeId: string) => request<void>(`/episodes/${episodeId}`, { method: 'DELETE' }),
  deleteJob: (jobId: string) => request<void>(`/jobs/${jobId}`, { method: 'DELETE' }),
  decide: (jobId: string, approved: boolean, feedback = '') =>
    request<Job>(`/jobs/${jobId}/decision`, json({ approved, feedback })),

  episodes: (notebookId: string) => request<Episode[]>(`/notebooks/${notebookId}/episodes`),

  reportFormats: () => request<FormatInfo[]>('/reports-formats'),
  reports: (notebookId: string) => request<ReportSummary[]>(`/notebooks/${notebookId}/reports`),
  report: (reportId: string) => request<Report>(`/reports/${reportId}`),
  // A report is written in the background: this returns it as `running`, and the list shows when it is done.
  createReport: (notebookId: string, sourceSlugs: string[], options: GenerateOptions = {}) =>
    request<ReportSummary>(`/notebooks/${notebookId}/reports`, json({
      source_slugs: sourceSlugs,
      format: options.format,
      instructions: options.instructions,
      format_description: options.formatDescription,
    })),
  deleteReport: (reportId: string) => request<void>(`/reports/${reportId}`, { method: 'DELETE' }),

  infographics: (notebookId: string) => request<Infographic[]>(`/notebooks/${notebookId}/infographics`),
  // An infographic is drawn in the background (minutes): this returns it as `running`, and the list shows its stage.
  createInfographic: (notebookId: string, sourceSlugs: string[], options: InfographicOptions = {}) =>
    request<Infographic>(`/notebooks/${notebookId}/infographics`, json({
      source_slugs: sourceSlugs,
      aspect_ratio: options.aspectRatio,
      instructions: options.instructions,
    })),
  deleteInfographic: (infographicId: string) => request<void>(`/infographics/${infographicId}`, { method: 'DELETE' }),
}

/** Ask a question and receive the answer as it is written (server-sent events over a POST). */
export const streamChat = (
  sessionId: string,
  message: string,
  sourceSlugs: string[],
  mode: ChatMode,
  onEvent: (event: ChatEvent) => void,
  signal: AbortSignal,
): Promise<void> =>
  streamEvents(`/chat/sessions/${sessionId}/messages`, { message, source_slugs: sourceSlugs, mode }, onEvent, signal)

/** Send a finished figure to the chat agent and stream the turn in which it tells the user. A figure event comes first, then the usual ones. */
export const streamFigure = (
  sessionId: string,
  figureId: string,
  sourceSlugs: string[],
  onEvent: (event: ChatEvent) => void,
  signal: AbortSignal,
): Promise<void> =>
  streamEvents(`/chat/sessions/${sessionId}/figures/${figureId}/deliver`, { source_slugs: sourceSlugs }, onEvent, signal)

async function streamEvents(path: string, body: unknown, onEvent: (event: ChatEvent) => void, signal: AbortSignal): Promise<void> {
  const res = await fetch(`/api${path}`, { ...json(body), signal })
  if (!res.ok || !res.body) throw await failure(res)

  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    let end: number
    while ((end = buffer.indexOf('\n\n')) !== -1) {
      const frame = buffer.slice(0, end)
      buffer = buffer.slice(end + 2)
      const data = frame.split('\n').find((l) => l.startsWith('data: '))
      if (data) onEvent(JSON.parse(data.slice(6)) as ChatEvent)
    }
  }
}
