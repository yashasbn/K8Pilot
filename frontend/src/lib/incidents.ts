export interface IncidentItem {
  id: number
  title: string
  namespace: string
  severity: 'critical' | 'warning' | 'info'
  source: string
  details: {
    resource_kind?: string
    resource_name?: string
    pod_name?: string
    container_name?: string
    reason?: string
    message?: string
    restarts?: number
    recommended_action?: string
    action_payload?: Record<string, unknown>
    detected_at?: string
    last_seen?: string
    healed_at?: string
    healed_by?: string
    resolution_note?: string
    remediation_requested_at?: string
    remediation_message?: string
    remediation_rollout?: {
      kind: 'Deployment' | 'StatefulSet' | 'DaemonSet'
      name: string
      uid: string
      generation: number
      restarted_at: string
    }
    [key: string]: unknown
  } | null
  status: 'open' | 'resolved' | 'dismissed'
  created_at: string | null
}

export function matchesIncidentSearch(incident: IncidentItem, search: string): boolean {
  const q = search.trim().toLowerCase()
  if (!q) return true
  const d = incident.details
  return [incident.title, incident.namespace, d?.resource_name, d?.pod_name, d?.reason].some(
    (field) => typeof field === 'string' && field.toLowerCase().includes(q),
  )
}
