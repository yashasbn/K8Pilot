import { useQuery } from '@tanstack/react-query'
import axios from 'axios'
import { Check, FileText, Plus, RefreshCw, RotateCcw, Scale, ShieldAlert, Trash2 } from 'lucide-react'
import { useNearViewport, useResourceAccess, type AccessTarget } from '../lib/clusterAccess'

export interface PendingAction {
  action: string
  name?: string
  namespace?: string
  deployment?: string
  replicas?: number
  manifest?: string
  [key: string]: unknown
}

interface Remediation {
  target: AccessTarget
  permission: 'delete' | 'scale' | 'restart'
  request: PendingAction
}

type PodIdentity = { pod_uid: string; cluster_id: string }

function isPodIdentity(value: unknown): value is PodIdentity {
  return !!value && typeof value === 'object' &&
    'pod_uid' in value && typeof value.pod_uid === 'string' && !!value.pod_uid.trim() &&
    'cluster_id' in value && typeof value.cluster_id === 'string' && !!value.cluster_id.trim()
}

function usePodReview(request: PendingAction, observed: unknown, context: string | null, permitted: boolean) {
  const { name, namespace } = request
  const identified = isPodIdentity(observed)
  const review = useQuery({
    queryKey: ['pod-deletion-preview', context, namespace, name],
    queryFn: ({ signal }) => axios.post<PodIdentity & { name: string; namespace: string }>(
      '/api/actions/pod-deletion-preview', { name, namespace }, { signal },
    ).then(r => r.data),
    enabled: permitted && identified,
    retry: false,
    gcTime: 0,
  })
  if (!identified) return { note: 'No verified pod identity. Inspect the pod in Pods or request a new proposal.' }
  if (!permitted || review.isPending || review.fetchStatus !== 'idle') return { note: 'Checking pod identity...' }
  if (review.isError) return { note: 'Could not verify the pod. Refresh access or inspect it in Pods.' }
  const live = review.data
  if (live?.namespace !== namespace || live?.name !== name ||
    live?.pod_uid !== observed.pod_uid || live?.cluster_id !== observed.cluster_id) {
    return { note: 'Pod or cluster changed. Inspect the current pod before requesting a new proposal.' }
  }
  return { identity: { pod_uid: live.pod_uid, cluster_id: live.cluster_id } }
}

// Build the review and the confirmation from the same fields used by the AI executor.
function remediationFor(proposal: PendingAction): Remediation | null {
  const { action, name, deployment, namespace = 'default', replicas, kind } = proposal
  if (typeof namespace !== 'string' || !namespace.trim()) return null
  if (action === 'delete_pod') {
    if (typeof name !== 'string' || !name.trim() || deployment !== undefined || (kind !== undefined && kind !== 'Pod')) return null
    return { target: { kind: 'Pod', namespace, name }, permission: 'delete', request: { action, name, namespace } }
  }
  if (action !== 'scale' && action !== 'restart') return null
  if (typeof deployment !== 'string' || !deployment.trim() || (name !== undefined && name !== deployment) ||
    (kind !== undefined && kind !== 'Deployment')) return null
  if (action === 'scale' && (typeof replicas !== 'number' || !Number.isSafeInteger(replicas) || replicas < 0)) return null
  return {
    target: { kind: 'Deployment', namespace, name: deployment },
    permission: action,
    request: action === 'scale' ? { action, deployment, namespace, replicas } : { action, deployment, namespace },
  }
}

export default function ActionCard({ proposal, onDeny, onConfirm }: {
  proposal: PendingAction
  onDeny: () => void
  onConfirm: (action: PendingAction) => void
}) {
  const remediation = remediationFor(proposal)
  const { ref, visible } = useNearViewport<HTMLDivElement>()
  const access = useResourceAccess(remediation?.target ?? null, visible)
  const request = remediation?.request ?? proposal
  const { action, name, deployment, namespace, replicas, manifest } = request
  const permitted = remediation ? access[remediation.permission]
    : action === 'get_logs' || (action === 'create' && !access.readOnly)
  const deletingPod = action === 'delete_pod'
  const review = usePodReview(request, proposal.observed_pod, access.context, deletingPod && permitted)
  const allowed = permitted && (!deletingPod || !!review.identity)
  const destructive = action === 'delete_pod' || (action === 'scale' && replicas === 0)
  let note = ''
  if (!remediation && action !== 'get_logs' && action !== 'create') note = 'Invalid or unsupported action proposal'
  else if (access.enabled) {
    if (access.isFetching) note = 'Checking access...'
    else if (!access.verified) note = 'Access check failed'
    else if (!permitted) note = action === 'delete_pod' ? 'Pod deletion not allowed'
      : action === 'scale' ? 'Scale not allowed' : 'Restart not allowed'
    else if (deletingPod && review.note) note = review.note
  }

  let ActionIcon = ShieldAlert
  if (action === 'create') ActionIcon = Plus
  else if (action === 'delete_pod') ActionIcon = Trash2
  else if (action === 'restart') ActionIcon = RotateCcw
  else if (action === 'scale') ActionIcon = Scale
  else if (action === 'get_logs') ActionIcon = FileText

  return (
    <div ref={ref} className={`p-3 rounded-lg border text-sm ${
      destructive ? 'bg-red-950/20 border-red-500/30 text-red-200' : 'bg-gray-800/40 border-gray-750 text-gray-300'
    }`}>
      <div className="flex items-start gap-2.5">
        <ActionIcon size={16} className={`mt-0.5 ${destructive ? 'text-red-400' : 'text-blue-400'}`} />
        <div className="flex-1 space-y-1">
          <span className="font-bold text-xs uppercase tracking-wider">
            {typeof action === 'string' ? action.replace('_', ' ') : 'Unknown action'}
          </span>
          <div className="text-xs font-mono space-y-0.5 text-gray-400 break-all">
            {remediation && access.context && <div><strong>Context:</strong> {access.context}</div>}
            {typeof namespace === 'string' && <div><strong>Namespace:</strong> {namespace}</div>}
            {typeof name === 'string' && <div><strong>Name:</strong> {name}</div>}
            {review.identity && <div><strong>Pod UID:</strong> {review.identity.pod_uid}</div>}
            {typeof deployment === 'string' && <div><strong>Deployment:</strong> {deployment}</div>}
            {typeof replicas === 'number' && <div><strong>Replicas:</strong> {replicas}</div>}
            {typeof manifest === 'string' && manifest && (
              <details className="mt-1 cursor-pointer">
                <summary className="text-2xs text-blue-400 hover:underline">View YAML Manifest</summary>
                <pre className="mt-1.5 p-2 bg-gray-950 rounded text-3xs overflow-x-auto whitespace-pre font-mono text-gray-300 border border-gray-800">
                  {manifest}
                </pre>
              </details>
            )}
          </div>
          {action === 'delete_pod' && <p className="text-xs">Deletion may be permanent. Kubernetes may not create a replacement.</p>}
          {action !== 'get_logs' && (
            <p className="text-xs text-amber-300">AI-proposed action: verify it addresses the issue before confirming. Permission does not mean the action is appropriate.</p>
          )}
          {note && <p role="status" className="text-xs text-amber-300">{note}</p>}
        </div>
      </div>
      <div className="flex flex-wrap justify-end gap-2 mt-4">
        {remediation && !access.readOnly && (
          <button
            onClick={() => access.refetch()}
            disabled={!access.enabled || access.isFetching}
            className="flex items-center gap-1 text-xs text-gray-400 hover:text-gray-200 disabled:opacity-50"
          >
            <RefreshCw size={12} /> Refresh access
          </button>
        )}
        <button onClick={onDeny} className="px-3 py-1.5 bg-gray-800 hover:bg-gray-700 text-gray-300 hover:text-white rounded-lg text-xs font-medium transition">
          Deny
        </button>
        <button
          onClick={() => allowed && onConfirm(review.identity ? { ...request, ...review.identity } : request)}
          disabled={!allowed}
          className={`px-3 py-1.5 flex items-center gap-1 text-xs font-medium rounded-lg text-white transition disabled:opacity-50 ${
            destructive ? 'bg-red-600 hover:bg-red-700 shadow-lg shadow-red-900/20' : 'bg-blue-600 hover:bg-blue-700 shadow-lg shadow-blue-900/20'
          }`}
        >
          <Check size={12} /> Confirm & Run
        </button>
      </div>
    </div>
  )
}
