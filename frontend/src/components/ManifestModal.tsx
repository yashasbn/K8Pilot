import { useState } from 'react'
import { useQuery, useMutation } from '@tanstack/react-query'
import axios, { type AxiosError } from 'axios'
import { X, Copy, Check, Download, FileCode, Loader2, Edit3, Eye, Play, ShieldCheck } from 'lucide-react'
import { useClusterReadOnly } from '../lib/clusterAccess'

interface ManifestModalProps {
  isOpen: boolean
  onClose: () => void
  kind: string
  name: string
  namespace: string
}

interface ManifestPreview {
  resource: string
  namespace: string
  changes: { path: string; before: string | null; after: string | null }[]
  truncated: boolean
}

interface ApplyRequest {
  manifest: string
  dryRun: boolean
  overrideConflict?: string
}

interface ApplyFeedback {
  type: 'success' | 'error'
  text: string
  manifest: string
  conflict?: string
  preview?: ManifestPreview
}

function ChangePreview({ preview }: { preview: ManifestPreview }) {
  return (
    <section aria-label="Manifest changes" className="mt-2 text-gray-200">
      <p className="font-semibold">{preview.resource} in {preview.namespace} · No changes applied</p>
      {preview.changes.length === 0 ? (
        <p className="mt-1">No configuration changes detected.</p>
      ) : (
        <>
          <table className="mt-2 w-full table-fixed text-left">
            <thead className="bg-gray-900 text-gray-300">
              <tr>
                <th className="p-2 w-1/2">Changed field</th>
                <th className="p-2">Live</th>
                <th className="p-2">Proposed</th>
              </tr>
            </thead>
            <tbody className="font-mono break-all divide-y divide-gray-800">
              {preview.changes.map(({ path, before, after }) => (
                <tr key={path}>
                  <th className="p-2 font-normal">{path}</th>
                  <td className="p-2 text-rose-300 bg-rose-500/5">{before ?? 'Not set'}</td>
                  <td className="p-2 text-emerald-300 bg-emerald-500/5">{after ?? 'Removed'}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {preview.truncated && <p className="mt-1 text-amber-300">Showing only the first {preview.changes.length} changes.</p>}
        </>
      )}
    </section>
  )
}

export default function ManifestModal({
  isOpen,
  onClose,
  kind,
  name,
  namespace,
}: ManifestModalProps) {
  const readOnly = useClusterReadOnly()
  const [copied, setCopied] = useState(false)
  const [editMode, setEditMode] = useState(false)
  const [editedYaml, setEditedYaml] = useState('')
  const [applyFeedback, setApplyFeedback] = useState<ApplyFeedback | null>(null)

  const { data, isLoading, error } = useQuery({
    queryKey: ['manifest', kind, name, namespace],
    queryFn: () =>
      axios
        .get(`/api/cluster/manifest?kind=${encodeURIComponent(kind)}&name=${encodeURIComponent(name)}&namespace=${encodeURIComponent(namespace || 'default')}`)
        .then((r) => r.data),
    enabled: isOpen && !!name && !!kind,
  })

  const [loadedManifest, setLoadedManifest] = useState<{ yaml: string; isOpen: boolean } | null>(null)
  if (data?.yaml && (loadedManifest?.yaml !== data.yaml || loadedManifest?.isOpen !== isOpen)) {
    setLoadedManifest({ yaml: data.yaml, isOpen })
    setEditedYaml(data.yaml)
    setApplyFeedback(null)
  }

  const applyMutation = useMutation({
    mutationFn: ({ manifest, dryRun, overrideConflict }: ApplyRequest) =>
      axios.post<{ message: string; preview?: ManifestPreview }>('/api/actions/apply-yaml', {
        manifest,
        namespace: namespace || 'default',
        dry_run: dryRun,
        ...(dryRun && { include_diff: true }),
        ...(overrideConflict !== undefined && { force_conflicts: true }),
      }),
    onMutate: () => setApplyFeedback(null),
    onSuccess: ({ data }, { manifest, dryRun, overrideConflict }) => {
      setApplyFeedback({
        type: 'success',
        text: data.message,
        manifest,
        preview: data.preview,
        conflict: dryRun ? overrideConflict : undefined,
      })
    },
    onError: (err: AxiosError<{ detail?: string; can_force_conflicts?: boolean }>, { manifest }) => {
      const response = err.response
      const text = response?.data?.detail || err.message || 'Failed to apply YAML'
      setApplyFeedback({
        type: 'error',
        text,
        manifest,
        conflict: response?.status === 409 && response.data?.can_force_conflicts === true ? text : undefined,
      })
    },
  })

  if (!isOpen) return null

  const handleCopy = () => {
    if (data?.yaml) {
      navigator.clipboard.writeText(data.yaml)
      setCopied(true)
      setTimeout(() => setCopied(false), 2000)
    }
  }

  const handleDownload = () => {
    if (data?.yaml) {
      const blob = new Blob([data.yaml], { type: 'text/yaml' })
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = url
      a.download = `${kind.toLowerCase()}-${name}.yaml`
      a.click()
      URL.revokeObjectURL(url)
    }
  }

  const lines = data?.yaml ? data.yaml.split('\n') : []

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/75 backdrop-blur-sm animate-fadeIn">
      <div className="bg-gray-900 border border-gray-700/80 rounded-xl shadow-2xl w-full max-w-4xl max-h-[85vh] flex flex-col overflow-hidden">
        {/* Header */}
        <div className="flex items-center justify-between px-6 py-4 border-b border-gray-800 bg-gray-900/90">
          <div className="flex items-center gap-3">
            <div className="p-2 rounded-lg bg-blue-500/10 text-blue-400 border border-blue-500/20">
              <FileCode size={20} />
            </div>
            <div>
              <div className="flex items-center gap-2">
                <span className="text-xs uppercase font-mono px-2 py-0.5 rounded bg-gray-800 text-blue-300 border border-gray-700 font-semibold">
                  {kind}
                </span>
                <h3 className="text-lg font-semibold text-white tracking-wide">{name}</h3>
              </div>
              <p className="text-xs text-gray-400 mt-0.5">
                Namespace: <span className="font-mono text-gray-300">{namespace || 'default'}</span>
              </p>
            </div>
          </div>

          <div className="flex items-center gap-2">
            <button
              onClick={() => {
                setEditMode(!editMode)
                setApplyFeedback(null)
              }}
              disabled={isLoading || !data?.yaml || applyMutation.isPending}
              className={`flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-lg border transition disabled:opacity-50 ${
                editMode
                  ? 'bg-blue-600/20 text-blue-300 border-blue-500/40'
                  : 'bg-gray-800 text-gray-300 border-gray-700 hover:bg-gray-700 hover:text-white'
              }`}
            >
              {editMode ? <Eye size={14} /> : <Edit3 size={14} />}
              {editMode ? 'View Mode' : 'Edit YAML'}
            </button>
            <button
              onClick={handleCopy}
              disabled={isLoading || !data?.yaml}
              className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-gray-300 bg-gray-800 hover:bg-gray-700 hover:text-white rounded-lg border border-gray-700 transition disabled:opacity-50"
              title="Copy to Clipboard"
            >
              {copied ? <Check size={14} className="text-emerald-400" /> : <Copy size={14} />}
              {copied ? 'Copied!' : 'Copy YAML'}
            </button>
            <button
              onClick={handleDownload}
              disabled={isLoading || !data?.yaml}
              className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-gray-300 bg-gray-800 hover:bg-gray-700 hover:text-white rounded-lg border border-gray-700 transition disabled:opacity-50"
              title="Download YAML file"
            >
              <Download size={14} />
              Download
            </button>
            <button
              onClick={onClose}
              className="p-1.5 text-gray-400 hover:text-white hover:bg-gray-800 rounded-lg transition ml-2"
              title="Close modal"
            >
              <X size={18} />
            </button>
          </div>
        </div>

        {/* Content */}
        <div className="flex-1 overflow-auto bg-gray-950 p-4 font-mono text-xs">
          {isLoading ? (
            <div className="flex flex-col items-center justify-center py-24 text-gray-400 gap-3">
              <Loader2 size={28} className="animate-spin text-blue-400" />
              <span>Fetching live manifest from Kubernetes API...</span>
            </div>
          ) : error ? (
            <div className="p-6 text-center text-rose-400 bg-rose-500/10 border border-rose-500/20 rounded-lg m-4">
              <p className="font-semibold">Failed to load manifest</p>
              <p className="text-xs text-rose-300 mt-1">
                {(axios.isAxiosError<{ detail?: string }>(error) && error.response?.data?.detail) || error.message}
              </p>
            </div>
          ) : editMode ? (
            <textarea
              value={editedYaml}
              readOnly={applyMutation.isPending}
              onChange={(e) => {
                setEditedYaml(e.target.value)
                setApplyFeedback(null)
              }}
              spellCheck={false}
              className="w-full h-96 bg-gray-950 text-gray-100 font-mono text-xs p-3 rounded-lg border border-gray-800 focus:outline-none focus:border-blue-500 resize-y"
            />
          ) : (
            <div className="table w-full">
              {lines.map((line: string, idx: number) => (
                <div key={idx} className="table-row hover:bg-gray-900/60 transition-colors">
                  <span className="table-cell select-none text-right pr-4 text-gray-600 w-12 border-r border-gray-800/80">
                    {idx + 1}
                  </span>
                  <span className="table-cell pl-4 text-gray-200 whitespace-pre">
                    {line}
                  </span>
                </div>
              ))}
            </div>
          )}
        </div>

        {/* Feedback Banner */}
        {applyFeedback?.manifest === editedYaml && (
          <div
            className={`px-6 py-2 text-xs border-t max-h-[36vh] overflow-auto shrink-0 ${
              applyFeedback.type === 'success'
                ? 'bg-emerald-500/10 border-emerald-500/30 text-emerald-300'
                : 'bg-rose-500/10 border-rose-500/30 text-rose-300'
            }`}
          >
            <p className="whitespace-pre-wrap break-words">{applyFeedback.text}</p>
            {applyFeedback.preview && <ChangePreview preview={applyFeedback.preview} />}
            {editMode && applyFeedback.conflict && (
              <div className="mt-2 flex flex-wrap items-center gap-3 text-rose-300">
                {applyFeedback.type === 'success' && (
                  <p className="w-full whitespace-pre-wrap break-words">
                    <strong>Original conflict without override:</strong> {applyFeedback.conflict}
                  </p>
                )}
                <p>Force Apply overwrites the conflicting fields and transfers ownership to K8Pilot.</p>
                {applyFeedback.type === 'error' && (
                  <button
                    onClick={() => applyMutation.mutate({ manifest: editedYaml, dryRun: true, overrideConflict: applyFeedback.conflict })}
                    disabled={applyMutation.isPending}
                    className="px-3 py-1.5 rounded-lg border border-amber-500/50 text-amber-300 hover:bg-amber-600/20 font-medium"
                  >
                    Preview override
                  </button>
                )}
                <button
                  onClick={() => {
                    if (confirm(`Overwrite the conflicting fields and take ownership for K8Pilot?\n\n${applyFeedback.conflict}`)) {
                      applyMutation.mutate({ manifest: editedYaml, dryRun: false, overrideConflict: applyFeedback.conflict })
                    }
                  }}
                  disabled={readOnly || applyMutation.isPending}
                  className="shrink-0 px-3 py-1.5 rounded-lg bg-rose-600 hover:bg-rose-700 text-white font-medium disabled:opacity-50"
                >
                  Force Apply
                </button>
              </div>
            )}
          </div>
        )}

        {/* Footer */}
        <div className="px-6 py-3 border-t border-gray-800 bg-gray-900/80 flex items-center justify-between text-xs text-gray-400">
          <span>{applyMutation.isPending
            ? (applyMutation.variables.dryRun ? 'Checking changes...' : 'Applying changes...')
            : readOnly ? 'Read-only: preview changes with Dry-Run. Apply is disabled.'
            : (editMode ? 'Dry-Run previews changes without applying them.' : 'Kubernetes API manifest export')}</span>
          <div className="flex items-center gap-2">
            {editMode && (
              <>
                <button
                  onClick={() => applyMutation.mutate({ manifest: editedYaml, dryRun: true })}
                  disabled={applyMutation.isPending}
                  className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-amber-600/20 hover:bg-amber-600/30 text-amber-300 border border-amber-500/30 transition font-medium disabled:opacity-50"
                >
                  <ShieldCheck size={14} />
                  Dry-Run
                </button>
                <button
                  onClick={() => {
                    if (confirm('Apply these YAML changes to the cluster?')) {
                      applyMutation.mutate({ manifest: editedYaml, dryRun: false })
                    }
                  }}
                  disabled={readOnly || applyMutation.isPending}
                  className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-emerald-600 hover:bg-emerald-500 text-white transition font-medium disabled:opacity-50"
                >
                  <Play size={14} />
                  Apply
                </button>
              </>
            )}
            <button
              onClick={onClose}
              className="px-4 py-1.5 rounded-lg bg-gray-800 hover:bg-gray-700 text-gray-200 transition font-medium"
            >
              Close
            </button>
          </div>
        </div>
      </div>
    </div>
  )
}
