import { Download } from 'lucide-react'
import type { Infographic } from '../api'
import Modal from './Modal'

interface Props {
  infographic: Infographic
  onClose: () => void
}

// A file name from a title: letters and digits kept (any language), everything else a hyphen.
const fileName = (title: string) => `${title.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, '-').replace(/^-+|-+$/g, '') || 'infographic'}.png`

// The reviewer's dimensions arrive as snake_case ids: "visual_hierarchy" reads "Visual hierarchy".
const dimensionLabel = (id: string) => {
  const text = id.replace(/_/g, ' ')
  return text.charAt(0).toUpperCase() + text.slice(1)
}

/** A finished infographic, with the strict reviewer's verdict beside it. The picture can be downloaded as a PNG. */
export default function InfographicViewModal({ infographic, onClose }: Props) {
  const { review, image_url: src } = infographic
  const scores = review ? Object.entries(review.scores) : []

  const footer = src ? (
    <a className="btn primary" href={src} download={fileName(infographic.title)}>
      <Download size={16} /> Download
    </a>
  ) : undefined

  return (
    <Modal title={infographic.title} onClose={onClose} wide footer={footer}>
      <div className="infographic-view">
        {src ? (
          <img className="infographic-img" src={src} alt={`Infographic: ${infographic.title}`} />
        ) : (
          <p className="notice bad" role="alert">This infographic has no image.</p>
        )}

        <aside className="infographic-review" aria-label="Review">
          <h3 className="dialog-label">Review</h3>
          {!review || !review.reviewed ? (
            <p className="muted small">The reviewer was not available, so this image went out unchecked. Look it over before you use it.</p>
          ) : (
            <>
              <p className={review.passed ? 'good' : 'warn'}>
                <strong>{review.average?.toFixed(1)} / 5</strong>{' '}
                {review.passed ? 'cleared the review' : 'did not clear the review: this is the best of the attempts'}
              </p>
              <p className="muted small">
                {review.attempts === 1 ? 'Drawn once.' : `Drawn and redrawn ${review.attempts} times.`}
              </p>
              <ul className="score-list">
                {scores.map(([dim, score]) => (
                  <li key={dim}>
                    <span>{dimensionLabel(dim)}</span>
                    <span className="score-bar" aria-hidden="true"><span style={{ width: `${(score / 5) * 100}%` }} /></span>
                    <span className="score-num">{score.toFixed(1)}</span>
                  </li>
                ))}
              </ul>
            </>
          )}
        </aside>
      </div>
    </Modal>
  )
}
