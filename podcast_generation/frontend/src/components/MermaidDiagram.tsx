import { useEffect, useState } from 'react'

type Mermaid = typeof import('mermaid').default

// Mermaid is large, so it is fetched the first time a diagram is shown, not with the rest of the app.
let loading: Promise<Mermaid> | null = null
function loadMermaid(): Promise<Mermaid> {
  loading ??= import('mermaid')
    .then((m) => {
      // 'strict' makes mermaid sanitise the diagram's text: the SVG it returns is inserted into the page below.
      m.default.initialize({ startOnLoad: false, securityLevel: 'strict', theme: 'dark', fontFamily: 'inherit' })
      return m.default
    })
    .catch((e) => {
      loading = null // try again next time (the chunk may have failed to load only because the network dropped)
      throw e
    })
  return loading
}

let counter = 0 // mermaid needs a unique element id for every render

/** A ```mermaid block of a report, drawn as a diagram. If it cannot be drawn, the report shows its code instead. */
export default function MermaidDiagram({ code }: { code: string }) {
  const [svg, setSvg] = useState('')
  const [failed, setFailed] = useState(false)

  useEffect(() => {
    let cancelled = false
    const id = `report-diagram-${counter++}`
    setSvg('')
    setFailed(false)
    loadMermaid().then(
      async (mermaid) => {
        try {
          // parse() answers false (instead of throwing) for text that is not a diagram; render() does not draw errors then.
          if (!(await mermaid.parse(code, { suppressErrors: true }))) throw new Error('Not a valid diagram.')
          const rendered = await mermaid.render(id, code)
          if (!cancelled) setSvg(rendered.svg)
        } catch {
          document.getElementById(`d${id}`)?.remove() // mermaid leaves its error drawing in the page
          if (!cancelled) setFailed(true)
        }
      },
      () => {
        if (!cancelled) setFailed(true)
      },
    )
    return () => {
      cancelled = true
    }
  }, [code])

  if (failed) {
    return (
      <figure className="diagram-failed">
        <pre><code>{code}</code></pre>
        <figcaption className="muted small">This diagram could not be drawn, so its source is shown.</figcaption>
      </figure>
    )
  }
  if (!svg) return <p className="muted small diagram-loading" role="status">Drawing the diagram…</p>
  return <div className="diagram" role="img" aria-label="Diagram" dangerouslySetInnerHTML={{ __html: svg }} />
}
