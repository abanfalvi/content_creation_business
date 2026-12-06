import { AlertCircle, CheckCircle2, FileText, ImageIcon, Loader2, Mic, PanelRightClose, PanelRightOpen, Trash2 } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'
import { ASPECT_LABELS, api, type Episode, type FormatInfo, type GenerateOptions, type Infographic, type InfographicOptions, type Job, type ReportSummary, type Source } from '../api'
import { POLL_FAST, POLL_IDLE, formatTime, usePolling } from '../hooks'
import ApprovalModal from './ApprovalModal'
import GenerateModal from './GenerateModal'
import InfographicModal from './InfographicModal'
import InfographicViewModal from './InfographicViewModal'
import ReportModal from './ReportModal'

// Jobs only change on their own while one is running. A job waiting for approval changes when the user decides,
// and that action refreshes immediately.
const jobsPace = (list: Job[]) => (list.some((j) => j.status === 'running') ? POLL_FAST : POLL_IDLE)
// A report is written in the background, so its row only changes while it is running.
const reportsPace = (list: ReportSummary[]) => (list.some((r) => r.status === 'running') ? POLL_FAST : POLL_IDLE)

// An infographic is drawn in the background (minutes), so its row only changes while it is running.
const infographicsPace = (list: Infographic[]) => (list.some((i) => i.status === 'running') ? POLL_FAST : POLL_IDLE)

// One row of the studio's list: an episode run that is not finished (or failed), a finished episode, a report or an infographic.
type Entry = { key: string; at: number; attention: boolean } & (
  | { kind: 'job'; job: Job }
  | { kind: 'episode'; episode: Episode }
  | { kind: 'report'; report: ReportSummary }
  | { kind: 'infographic'; infographic: Infographic }
)

interface Props {
  notebookId: string
  open: boolean
  onToggle: () => void
  sources: Source[]
  selectedSlugs: string[] // ready sources currently ticked
}

export default function StudioPanel({ notebookId, open, onToggle, sources, selectedSlugs }: Props) {
  const { data: jobs, refresh: refreshJobs } = usePolling(() => api.jobs(notebookId), jobsPace, [] as Job[])
  // Episodes change only when a job finishes, which refreshes them below; this slow tick is just a safety net.
  const { data: episodes, refresh: refreshEpisodes } = usePolling(() => api.episodes(notebookId), POLL_IDLE, [])
  const [reviewId, setReviewId] = useState<string | null>(null)
  const [customizing, setCustomizing] = useState(false) // the "Customize podcast" dialog behind the Generate button
  const { data: reports, refresh: refreshReports } = usePolling(() => api.reports(notebookId), reportsPace, [] as ReportSummary[])
  const [customizingReport, setCustomizingReport] = useState(false) // the "Customize report" dialog
  const [openReport, setOpenReport] = useState<ReportSummary | null>(null) // the report being read
  const { data: infographics, refresh: refreshInfographics } = usePolling(() => api.infographics(notebookId), infographicsPace, [] as Infographic[])
  const [customizingInfographic, setCustomizingInfographic] = useState(false) // the "Customize infographic" dialog
  const [openInfographicId, setOpenInfographicId] = useState<string | null>(null) // the infographic being viewed
  const openInfographic = infographics.find((i) => i.id === openInfographicId && i.status === 'done') ?? null

  // The formats are files on the server: load them once. If they cannot be loaded the dialog says so and the server
  // makes the episode in its default format.
  const [formats, setFormats] = useState<FormatInfo[]>([])
  useEffect(() => {
    let cancelled = false
    api.formats().then(
      (list) => {
        if (!cancelled) setFormats(list)
      },
      () => undefined,
    )
    return () => {
      cancelled = true
    }
  }, [])

  // The report formats are files on the server too.
  const [reportFormats, setReportFormats] = useState<FormatInfo[]>([])
  useEffect(() => {
    let cancelled = false
    api.reportFormats().then(
      (list) => {
        if (!cancelled) setReportFormats(list)
      },
      () => undefined,
    )
    return () => {
      cancelled = true
    }
  }, [])

  const titleOf = (slug: string) => sources.find((s) => s.slug === slug)?.title ?? slug
  // An episode is named after its sources and how it was asked for (`episode_title`). A combined episode has no
  // source of its own, so its title and members are stored on the job too.
  const jobTitle = (j: Job) => {
    if (typeof j.result?.episode_title === 'string') return j.result.episode_title
    return typeof j.result?.title === 'string' ? j.result.title : titleOf(j.slug)
  }
  const jobSources = (j: Job): string[] => (Array.isArray(j.result?.sources) ? (j.result.sources as string[]) : [j.slug])
  // The format an episode run was made in, shown for the ones that are not the default.
  const formatLabel = (j: Job) => {
    const f = formats.find((x) => x.id === j.result?.format)
    return f && !f.default ? f.label : ''
  }
  const isActive = (j: Job) => j.status === 'running' || j.status === 'awaiting_approval'
  const reviewJob = jobs.find((j) => j.id === reviewId && j.status === 'awaiting_approval') ?? null

  // A finished run adds an episode.
  const finished = jobs.filter((j) => j.status === 'done').length
  useEffect(() => void refreshEpisodes(), [finished, refreshEpisodes])

  // Selected sources an unfinished run already uses (on its own or as part of a combined episode).
  const busySelected = selectedSlugs.some((slug) => jobs.some((j) => j.kind === 'generate' && isActive(j) && jobSources(j).includes(slug)))
  const generateHint = useMemo(() => {
    if (selectedSlugs.length === 0) return 'Select a source to make an episode from it, or several to combine them into one episode.'
    if (busySelected) return selectedSlugs.length === 1 ? 'An episode is already being made from this source.' : 'An episode is already being made from one of these sources.'
    if (selectedSlugs.length > 1) return `One episode will be made from all ${selectedSlugs.length} selected sources.`
    return ''
  }, [selectedSlugs.length, busySelected])

  // Starts the episode from the dialog. A refusal (for example a source that is busy) is thrown back to the dialog,
  // which shows it and keeps what the user typed.
  async function generate(options: GenerateOptions) {
    await api.generate(selectedSlugs, options)
    await refreshJobs()
  }

  // Starts the report from the dialog. A refusal (for example a source that is busy) is thrown back to the dialog.
  async function generateReport(options: GenerateOptions) {
    await api.createReport(notebookId, selectedSlugs, options)
    await refreshReports()
  }

  // Starts the infographic from the dialog. A refusal (for example a source that is not ready) is thrown back to the dialog.
  async function generateInfographic(options: InfographicOptions) {
    await api.createInfographic(notebookId, selectedSlugs, options)
    await refreshInfographics()
  }

  async function removeInfographic(id: string) {
    try {
      await api.deleteInfographic(id)
    } catch {
      return // the list refreshes below either way; one that is already gone just disappears
    }
    await refreshInfographics()
  }

  async function removeReport(id: string) {
    try {
      await api.deleteReport(id)
    } catch {
      return // the list refreshes below either way; a report that is already gone just disappears
    }
    await refreshReports()
  }

  async function removeJob(id: string) {
    try {
      await api.deleteJob(id)
    } catch {
      return // the list refreshes below either way; a run that is already gone just disappears
    }
    await refreshJobs()
  }

  // Deleting an episode also removes the finished run that made it, so both lists are refreshed.
  async function removeEpisode(id: string) {
    try {
      await api.deleteEpisode(id)
    } catch {
      return
    }
    await Promise.all([refreshEpisodes(), refreshJobs()])
  }

  if (!open) {
    const waiting = jobs.filter((j) => j.status === 'awaiting_approval').length
    return (
      <aside className="panel rail" aria-label="Studio (collapsed)">
        <button className="icon-btn" aria-label="Open studio panel" title="Open studio" onClick={onToggle}>
          <PanelRightOpen size={20} />
        </button>
        {waiting > 0 && <span className="rail-count attention" title="Waiting for your review">{waiting}</span>}
      </aside>
    )
  }

  // Everything the studio has made or is making, in one list: runs in progress or failed, finished episodes and reports.
  // A finished run is left out (its episode is listed instead). What waits for the user's review comes first, then newest first.
  const entries: Entry[] = [
    ...jobs.filter((j) => j.status !== 'done').map((job): Entry => ({ kind: 'job', key: `job:${job.id}`, at: job.created_at, attention: job.status === 'awaiting_approval', job })),
    ...episodes.map((episode): Entry => ({ kind: 'episode', key: `episode:${episode.id}`, at: episode.created_at, attention: false, episode })),
    ...reports.map((report): Entry => ({ kind: 'report', key: `report:${report.id}`, at: report.created_at, attention: false, report })),
    ...infographics.map((infographic): Entry => ({ kind: 'infographic', key: `infographic:${infographic.id}`, at: infographic.created_at, attention: false, infographic })),
  ].sort((a, b) => Number(b.attention) - Number(a.attention) || b.at - a.at)

  function renderEntry(entry: Entry) {
    switch (entry.kind) {
      case 'job': {
        const j = entry.job
        return (
          <li key={entry.key} className={`card job ${j.status}`}>
            {j.status === 'awaiting_approval' && (
              <button
                className="alert-bubble"
                aria-label={`Review the ${j.gate?.type === 'audio' ? 'audio' : 'script'} of ${jobTitle(j)}`}
                title={`Needs your review: open the ${j.gate?.type === 'audio' ? 'audio' : 'script'}`}
                onClick={() => setReviewId(j.id)}
              >
                !
              </button>
            )}
            <div className="card-top">
              <span className="card-title">
                <TypeIcon kind="episode" />
                <strong>{jobTitle(j)}</strong>
              </span>
              {j.status === 'failed' ? (
                <span className="card-actions">
                  <AlertCircle size={16} className="bad" aria-label="Failed" />
                  <button className="icon-btn danger" aria-label={`Delete failed episode ${jobTitle(j)}`} title="Delete" onClick={() => void removeJob(j.id)}>
                    <Trash2 size={15} />
                  </button>
                </span>
              ) : (
                <StatusIcon status={j.status} />
              )}
            </div>
            {formatLabel(j) && <span className="muted small">{formatLabel(j)}</span>}
            {j.status === 'running' && <p className="muted small">{j.activity || 'Working'}…</p>}
            {j.status === 'awaiting_approval' && (
              <p className="muted small">{j.gate?.type === 'audio' ? 'The audio' : 'The script'} is ready for your review.</p>
            )}
            {j.status === 'failed' && <p className="bad small">{j.error || 'Something went wrong.'}</p>}
          </li>
        )
      }
      case 'episode': {
        const e = entry.episode
        return (
          <li key={entry.key} className="card">
            <div className="card-top">
              <span className="card-title">
                <TypeIcon kind="episode" />
                <strong>{e.title}</strong>
              </span>
              <button className="icon-btn danger" aria-label={`Delete episode ${e.title}`} title="Delete" onClick={() => void removeEpisode(e.id)}>
                <Trash2 size={15} />
              </button>
            </div>
            <span className="muted small">{formatTime(e.created_at)}</span>
            <audio controls preload="none" src={e.audio_url} />
          </li>
        )
      }
      case 'report': {
        const r = entry.report
        const label = reportFormats.find((f) => f.id === r.format)?.label
        return (
          <li key={entry.key} className={`card${r.status === 'failed' ? ' job failed' : ''}`}>
            <div className="card-top">
              <span className="card-title">
                <TypeIcon kind="report" />
                {r.status === 'done' ? (
                  <button className="link-btn" title="Open the report" onClick={() => setOpenReport(r)}>{r.title}</button>
                ) : (
                  <strong>{r.title}</strong>
                )}
              </span>
              <span className="card-actions">
                {r.status === 'running' && <Loader2 size={16} className="spin" aria-label="Writing" />}
                {r.status === 'failed' && <AlertCircle size={16} className="bad" aria-label="Failed" />}
                {r.status !== 'running' && (
                  <button className="icon-btn danger" aria-label={`Delete report ${r.title}`} title="Delete" onClick={() => void removeReport(r.id)}>
                    <Trash2 size={15} />
                  </button>
                )}
              </span>
            </div>
            <span className="muted small">{label ? `${label} · ` : ''}{formatTime(r.created_at)}</span>
            {r.status === 'running' && <p className="muted small">Writing the report…</p>}
            {r.status === 'failed' && <p className="bad small">{r.error || 'Something went wrong.'}</p>}
          </li>
        )
      }
      case 'infographic': {
        const g = entry.infographic
        return (
          <li key={entry.key} className={`card${g.status === 'failed' ? ' job failed' : ''}`}>
            <div className="card-top">
              <span className="card-title">
                <TypeIcon kind="infographic" />
                {g.status === 'done' ? (
                  <button className="link-btn" title="Open the infographic" onClick={() => setOpenInfographicId(g.id)}>{g.title}</button>
                ) : (
                  <strong>{g.title}</strong>
                )}
              </span>
              <span className="card-actions">
                {g.status === 'running' && <Loader2 size={16} className="spin" aria-label="Drawing" />}
                {g.status === 'failed' && <AlertCircle size={16} className="bad" aria-label="Failed" />}
                {g.status !== 'running' && (
                  <button className="icon-btn danger" aria-label={`Delete infographic ${g.title}`} title="Delete" onClick={() => void removeInfographic(g.id)}>
                    <Trash2 size={15} />
                  </button>
                )}
              </span>
            </div>
            <span className="muted small">{ASPECT_LABELS[g.aspect_ratio] ?? g.aspect_ratio} · {formatTime(g.created_at)}</span>
            {g.status === 'running' && <p className="muted small">{g.stage || 'Working'}… this can take a few minutes.</p>}
            {g.status === 'failed' && <p className="bad small">{g.error || 'Something went wrong.'}</p>}
          </li>
        )
      }
    }
  }

  return (
    <aside className="panel" aria-label="Studio">
      <header className="panel-head">
        <h2>Studio</h2>
        <button className="icon-btn" aria-label="Close studio panel" title="Close studio" onClick={onToggle}>
          <PanelRightClose size={20} />
        </button>
      </header>

      <div className="studio-actions">
        <button className="btn action" disabled={selectedSlugs.length === 0 || busySelected} title={generateHint || 'Generate a podcast episode from the selected sources'} onClick={() => setCustomizing(true)}>
          <Mic size={20} /> Generate podcast
        </button>
        <button className="btn action" disabled={selectedSlugs.length === 0} title={selectedSlugs.length === 0 ? 'Select a source to write a report about it' : 'Write a report from the selected sources'} onClick={() => setCustomizingReport(true)}>
          <FileText size={20} /> Generate report
        </button>
        <button className="btn action" disabled={selectedSlugs.length === 0} title={selectedSlugs.length === 0 ? 'Select a source to draw an infographic of it' : 'Draw an infographic from the selected sources'} onClick={() => setCustomizingInfographic(true)}>
          <ImageIcon size={20} /> Generate infographic
        </button>
      </div>
      {generateHint && <p className="muted small hint">{generateHint}</p>}

      <section>
        <h3 className="section-title">Generations</h3>
        {entries.length === 0 ? (
          <div className="empty compact">
            <p>Generated episodes, reports and infographics will be saved here.</p>
            <p className="muted">Select sources, then choose what to generate.</p>
          </div>
        ) : (
          <ul className="cards">{entries.map(renderEntry)}</ul>
        )}
      </section>

      {customizingReport && (
        <GenerateModal
          kind="report"
          formats={reportFormats}
          sourceCount={selectedSlugs.length}
          onClose={() => setCustomizingReport(false)}
          onGenerate={generateReport}
        />
      )}

      {customizingInfographic && (
        <InfographicModal
          sourceCount={selectedSlugs.length}
          onClose={() => setCustomizingInfographic(false)}
          onGenerate={generateInfographic}
        />
      )}

      {openInfographic && <InfographicViewModal infographic={openInfographic} onClose={() => setOpenInfographicId(null)} />}

      {openReport && <ReportModal reportId={openReport.id} title={openReport.title} onClose={() => setOpenReport(null)} />}

      {customizing && (
        <GenerateModal
          formats={formats}
          sourceCount={selectedSlugs.length}
          onClose={() => setCustomizing(false)}
          onGenerate={generate}
        />
      )}

      {reviewJob && (
        <ApprovalModal
          key={`${reviewJob.id}:${reviewJob.gate?.type}`}
          job={reviewJob}
          title={jobTitle(reviewJob)}
          onClose={() => setReviewId(null)}
          onDecided={() => void refreshJobs()}
        />
      )}
    </aside>
  )
}

/** Tells the kinds of generation apart in the list: the same icons as the two Generate buttons. */
function TypeIcon({ kind }: { kind: 'episode' | 'report' | 'infographic' }) {
  const Icon = kind === 'episode' ? Mic : kind === 'report' ? FileText : ImageIcon
  const label = kind === 'episode' ? 'Episode' : kind === 'report' ? 'Report' : 'Infographic'
  return (
    <span className="gen-icon" title={label}>
      <Icon size={16} aria-label={label} />
    </span>
  )
}

function StatusIcon({ status }: { status: Job['status'] }) {
  if (status === 'running') return <Loader2 size={16} className="spin" aria-label="Running" />
  if (status === 'done') return <CheckCircle2 size={16} className="good" aria-label="Done" />
  if (status === 'failed') return <AlertCircle size={16} className="bad" aria-label="Failed" />
  return null // waiting for review: the card's red bubble says so
}
