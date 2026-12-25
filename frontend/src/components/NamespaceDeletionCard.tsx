import { useState } from 'react'
import axios from 'axios'
import { Trash2 } from 'lucide-react'
import { useClusterReadOnly } from '../lib/clusterAccess'

interface NamespacePreview {
  name: string
  server: string
  uid: string
  cluster_id: string
}

interface NamespaceDeletionCardProps {
  name?: string
  namespace?: string
  onDeny: () => void
  onConfirm: (preview: NamespacePreview, typedName: string) => void
}

export default function NamespaceDeletionCard({ name, namespace, onDeny, onConfirm }: NamespaceDeletionCardProps) {
  const readOnly = useClusterReadOnly()
  const [preview, setPreview] = useState<NamespacePreview | null>(null)
  const [reviewing, setReviewing] = useState(false)
  const [error, setError] = useState('')
  const [typedName, setTypedName] = useState('')
  const validTarget = typeof name === 'string' && name && (namespace === undefined || namespace === name)

  const review = async () => {
    setReviewing(true)
    setError('')
    try {
      const { data } = await axios.post<NamespacePreview>('/api/ai/namespace-deletion-preview', { name })
      if (data.name !== name || !data.uid || !data.cluster_id || !data.server) {
        setError('Could not verify the namespace and cluster. Review the target again.')
        return
      }
      setPreview(data)
    } catch (err: unknown) {
      const detail = axios.isAxiosError(err) && err.response?.data?.detail
      setError(typeof detail === 'string' ? detail : 'Could not review namespace deletion.')
    } finally {
      setReviewing(false)
    }
  }

  return (
    <div className="p-3 rounded-lg border bg-red-950/20 border-red-500/30 text-sm text-red-200 space-y-3">
      <div className="flex items-center gap-2 font-semibold">
        <Trash2 size={16} className="text-red-400" />
        Delete namespace {validTarget && <code className="break-all">{name}</code>}
      </div>
      {!validTarget ? (
        <p role="alert">The proposal must specify one unambiguous namespace name.</p>
      ) : (
        <p>This deletes all resources in the namespace and cannot be undone.</p>
      )}
      {error && <p role="alert">{error}</p>}
      {preview && (
        <div className="space-y-2 text-xs text-gray-200">
          <p>Cluster API server: <code className="break-all">{preview.server}</code></p>
          <p>Namespace UID: <code className="break-all">{preview.uid}</code></p>
          {!readOnly && (
            <label className="block">
              Type <strong>{preview.name}</strong> to confirm deletion
              <input
                autoComplete="off"
                spellCheck={false}
                value={typedName}
                onChange={(event) => setTypedName(event.target.value)}
                className="block mt-1 w-full bg-gray-950 border border-gray-600 rounded px-2 py-1.5 font-mono"
              />
            </label>
          )}
        </div>
      )}
      <div className="flex justify-end gap-2 text-xs font-medium">
        <button onClick={onDeny} className="px-3 py-1.5 bg-gray-800 hover:bg-gray-700 text-gray-200 rounded-lg">
          Deny
        </button>
        {validTarget && preview && !readOnly && (
          <button
            disabled={typedName !== preview.name}
            onClick={() => onConfirm(preview, typedName)}
            className="px-3 py-1.5 rounded-lg bg-red-600 hover:bg-red-700 text-white disabled:opacity-50"
          >
            Delete namespace
          </button>
        )}
        {validTarget && !preview && (
          <button
            disabled={reviewing}
            onClick={review}
            className="px-3 py-1.5 rounded-lg border border-red-500/50 hover:bg-red-900/50 disabled:opacity-50"
          >
            {reviewing ? 'Checking namespace...' : 'Review deletion'}
          </button>
        )}
      </div>
    </div>
  )
}
