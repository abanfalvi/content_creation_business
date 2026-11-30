import { useMemo } from 'react'
import ReactMarkdown, { type Components } from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { remarkAlert } from 'remark-github-blockquote-alert'
import 'remark-github-blockquote-alert/alert.css'
import { mathRehypePlugins, mathRemarkPlugins } from '../markdownMath'
import MermaidDiagram from './MermaidDiagram'

const remarkPlugins = [remarkGfm, remarkAlert, ...mathRemarkPlugins] // tables and task lists; > [!NOTE] style callouts; $$ equations

const components: Components = {
  // A ```mermaid block becomes a diagram. Every other code block stays an ordinary <pre>.
  pre({ node, children, ...rest }) {
    const code = node?.children[0]
    if (code?.type === 'element' && code.tagName === 'code') {
      const classes = code.properties.className
      if (Array.isArray(classes) && classes.includes('language-mermaid')) {
        const text = code.children.map((c) => (c.type === 'text' ? c.value : '')).join('')
        return <MermaidDiagram code={text.trim()} />
      }
    }
    return <pre {...rest}>{children}</pre>
  },
  // A wide table scrolls inside the report instead of pushing the page wider.
  table({ node: _node, children }) {
    return (
      <div className="table-scroll">
        <table>{children}</table>
      </div>
    )
  },
  a({ node: _node, children, ...rest }) {
    return <a {...rest} target="_blank" rel="noreferrer noopener">{children}</a>
  },
}

/** A report: markdown with tables, callouts and Mermaid diagrams. Reports have no citations (unlike chat answers). */
export default function MarkdownReport({ text }: { text: string }) {
  const body = useMemo(() => <ReactMarkdown remarkPlugins={remarkPlugins} rehypePlugins={mathRehypePlugins} components={components}>{text}</ReactMarkdown>, [text])
  return <div className="markdown report">{body}</div>
}
