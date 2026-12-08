import { ExternalLink } from 'lucide-react'
import type { Figure } from '../api'

/** A drawn diagram or a built demo, shown above the reply that tells about it. */
export default function FigureCard({ figure }: { figure: Figure }) {
  const demo = figure.kind === 'html'
  if (figure.status === 'failed') {
    return <p className="figure-failed bad">Could not {demo ? 'build' : 'draw'} "{figure.title}"{figure.error ? `: ${figure.error}` : '.'}</p>
  }
  if (!figure.url) return null
  return (
    <figure className="figure-card">
      {demo ? (
        // A demo is generated code. Without allow-same-origin it runs in an origin of its own and cannot reach the app.
        <div className="figure-demo">
          <iframe src={figure.url} title={figure.title} sandbox="allow-scripts allow-forms allow-modals" />
        </div>
      ) : (
        // An <img> never runs script, so the SVG can only be displayed.
        <img src={figure.url} alt={figure.title} />
      )}
      <figcaption>
        <span>{figure.title}</span>
        <a href={figure.url} target="_blank" rel="noreferrer" title={`Open the ${demo ? 'demo' : 'SVG'} in a new tab`} aria-label={`Open ${figure.title} in a new tab`}>
          <ExternalLink size={14} />
        </a>
      </figcaption>
    </figure>
  )
}
