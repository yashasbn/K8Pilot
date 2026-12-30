import { useState } from 'react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { Prism as SyntaxHighlighter } from 'react-syntax-highlighter'
import { oneDark } from 'react-syntax-highlighter/dist/esm/styles/prism'
import { Check, Copy, Play } from 'lucide-react'

interface MarkdownRendererProps {
  content: string
  onApplyYaml?: (yamlContent: string) => void
}

export default function MarkdownRenderer({ content, onApplyYaml }: MarkdownRendererProps) {
  const [copiedKey, setCopiedKey] = useState<string | null>(null)

  const handleCopy = (text: string, key: string) => {
    navigator.clipboard.writeText(text)
    setCopiedKey(key)
    setTimeout(() => setCopiedKey(null), 2000)
  }

  return (
    <div className="prose prose-invert prose-sm max-w-none break-words">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={{
          h1: ({ children }) => (
            <h1 className="text-base font-bold text-white mt-3 mb-1.5 border-b border-gray-700 pb-1">
              {children}
            </h1>
          ),
          h2: ({ children }) => (
            <h2 className="text-sm font-bold text-blue-300 mt-3 mb-1">{children}</h2>
          ),
          h3: ({ children }) => (
            <h3 className="text-xs font-semibold text-gray-200 uppercase tracking-wider mt-2.5 mb-1">
              {children}
            </h3>
          ),
          p: ({ children }) => <p className="mb-2 last:mb-0 leading-relaxed">{children}</p>,
          ul: ({ children }) => <ul className="list-disc pl-5 mb-2 space-y-1">{children}</ul>,
          ol: ({ children }) => <ol className="list-decimal pl-5 mb-2 space-y-1">{children}</ol>,
          li: ({ children }) => <li className="text-gray-200">{children}</li>,
          blockquote: ({ children }) => (
            <blockquote className="border-l-2 border-blue-500 pl-3 italic text-gray-400 my-2">
              {children}
            </blockquote>
          ),
          table: ({ children }) => (
            <div className="overflow-x-auto my-2 rounded-lg border border-gray-700">
              <table className="w-full text-xs text-left">{children}</table>
            </div>
          ),
          thead: ({ children }) => (
            <thead className="bg-gray-900/90 text-gray-300 uppercase text-[10px] tracking-wider">
              {children}
            </thead>
          ),
          th: ({ children }) => <th className="px-3 py-2 border-b border-gray-700">{children}</th>,
          td: ({ children }) => <td className="px-3 py-1.5 border-b border-gray-800">{children}</td>,
          a: ({ href, children }) => (
            <a
              href={href}
              target="_blank"
              rel="noopener noreferrer"
              className="text-blue-400 hover:underline"
            >
              {children}
            </a>
          ),
          code({ className, children, ...props }) {
            const match = /language-(\w+)/.exec(className || '')
            const codeString = String(children ?? '').replace(/\n$/, '')
            if (!codeString.trim()) return null
            const isBlock = Boolean(match) || codeString.includes('\n')

            if (!isBlock) {
              return (
                <code
                  className="px-1.5 py-0.5 rounded bg-gray-900/90 text-amber-300 font-mono text-xs border border-gray-700/60"
                  {...props}
                >
                  {children}
                </code>
              )
            }

            const lang = match ? match[1].toLowerCase() : 'text'
            const isYaml = lang === 'yaml' || lang === 'yml'
            const blockKey = `${lang}-${codeString.slice(0, 24)}-${codeString.length}`

            return (
              <div className="my-2.5 rounded-lg overflow-hidden border border-gray-700/80 bg-[#1e222a]">
                <div className="flex items-center justify-between px-3 py-1.5 bg-gray-900/90 border-b border-gray-700/80 text-[11px] text-gray-400">
                  <span className="font-mono uppercase tracking-wider text-gray-400">{lang}</span>
                  <div className="flex items-center gap-2">
                    {isYaml && onApplyYaml && (
                      <button
                        type="button"
                        onClick={() => onApplyYaml(codeString)}
                        className="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-emerald-600/20 hover:bg-emerald-600/30 text-emerald-300 border border-emerald-500/30 transition text-[11px] font-medium"
                        title="Apply this YAML manifest to the cluster"
                      >
                        <Play size={10} />
                        <span>Apply to Cluster</span>
                      </button>
                    )}
                    <button
                      type="button"
                      onClick={() => handleCopy(codeString, blockKey)}
                      className="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-gray-800 hover:bg-gray-700 text-gray-300 transition text-[11px]"
                      title="Copy code"
                    >
                      {copiedKey === blockKey ? (
                        <>
                          <Check size={11} className="text-emerald-400" />
                          <span className="text-emerald-400">Copied</span>
                        </>
                      ) : (
                        <>
                          <Copy size={11} />
                          <span>Copy</span>
                        </>
                      )}
                    </button>
                  </div>
                </div>
                <SyntaxHighlighter
                  style={oneDark}
                  language={lang}
                  PreTag="div"
                  customStyle={{
                    margin: 0,
                    padding: '0.75rem',
                    fontSize: '0.75rem',
                    lineHeight: '1.5',
                    background: 'transparent',
                  }}
                >
                  {codeString}
                </SyntaxHighlighter>
              </div>
            )
          },
        }}
      >
        {content}
      </ReactMarkdown>
    </div>
  )
}
