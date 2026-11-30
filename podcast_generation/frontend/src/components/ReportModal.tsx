import { Check, Copy, Download, Printer } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { api, type Report } from '../api'
import MarkdownReport from './MarkdownReport'
import Modal from './Modal'

interface Props {
  reportId: string
  title: string // shown while the report is loading
  onClose: () => void
}

// A file name from a title: letters and digits kept (any language), everything else a hyphen.
const fileName = (title: string) => `${title.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, '-').replace(/^-+|-+$/g, '') || 'report'}.md`

/** A finished report, read in a wide dialog. It can be copied or downloaded as markdown, or printed (to paper or PDF). */
export default function ReportModal({ reportId, title, onClose }: Props) {
  const [report, setReport] = useState<Report | null>(null)
  const [error, setError] = useState('')
  const [copied, setCopied] = useState(false)
  const copiedTimer = useRef<number | undefined>(undefined)

  useEffect(() => {
    let cancelled = false
    api.report(reportId).then(
      (r) => !cancelled && setReport(r),
      (e) => !cancelled && setError(e instanceof Error ? e.message : 'Could not load the report.'),
    )
    return () => {
      cancelled = true
    }
  }, [reportId])

  useEffect(() => () => window.clearTimeout(copiedTimer.current), [])

  async function copy() {
    if (!report) return
    try {
      await navigator.clipboard.writeText(report.content)
    } catch {
      return // the clipboard is not available here (for example a page that is not secure): the download still works
    }
    setCopied(true)
    window.clearTimeout(copiedTimer.current)
    copiedTimer.current = window.setTimeout(() => setCopied(false), 2000)
  }

  function download() {
    if (!report) return
    const url = URL.createObjectURL(new Blob([report.content], { type: 'text/markdown;charset=utf-8' }))
    const link = document.createElement('a')
    link.href = url
    link.download = fileName(report.title)
    link.click()
    URL.revokeObjectURL(url)
  }

  const footer = (
    <>
      <button className="btn ghost" disabled={!report} onClick={() => void copy()}>
        {copied ? <Check size={16} /> : <Copy size={16} />} {copied ? 'Copied' : 'Copy markdown'}
      </button>
      <button className="btn ghost" disabled={!report} onClick={download}>
        <Download size={16} /> Download
      </button>
      <button className="btn primary" disabled={!report} onClick={() => window.print()}>
        <Printer size={16} /> Print / PDF
      </button>
    </>
  )

  return (
    <Modal title={report?.title ?? title} onClose={onClose} wide footer={footer}>
      {error ? (
        <p className="notice bad" role="alert">{error}</p>
      ) : report ? (
        <div className="report-print">
          <MarkdownReport text={report.content} />
        </div>
      ) : (
        <p className="muted" role="status">Loading the report…</p>
      )}
    </Modal>
  )
}
