import rehypeKatex from 'rehype-katex'
import remarkMath from 'remark-math'
import 'katex/dist/katex.min.css'
import type { Options } from 'react-markdown'

type Plugins = NonNullable<Options['remarkPlugins']>

// Equations in chat answers and reports: LaTeX between $$ ... $$ is drawn by KaTeX (inline when it sits inside a
// sentence, as its own block when it stands on separate lines). A single $ is NOT math: sources are full of amounts
// like "from $5 to $10", and those must stay text. The writing prompts ask the models for the double dollars.
export const mathRemarkPlugins: Plugins = [[remarkMath, { singleDollarTextMath: false }]]

// A formula KaTeX cannot read is shown as its source, not as an error that breaks the answer.
export const mathRehypePlugins: Plugins = [[rehypeKatex, { throwOnError: false, strict: 'ignore' }]]
