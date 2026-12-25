import { skipToken, useQuery } from '@tanstack/react-query'
import axios from 'axios'
import { createContext, useContext, useEffect, useRef, useState } from 'react'
import { useOutletContext } from 'react-router-dom'

export const ClusterReadOnlyContext = createContext(true)

export function useClusterReadOnly() {
  return useContext(ClusterReadOnlyContext)
}

export type AccessTarget = {
  kind: 'Pod' | 'Deployment' | 'StatefulSet' | 'DaemonSet'
  namespace: string
  name: string
}

// Avoid reviewing every row in a large inventory or every proposal in a saved chat.
export function useNearViewport<T extends HTMLElement>() {
  const ref = useRef<T>(null)
  const [visible, setVisible] = useState(typeof IntersectionObserver === 'undefined')
  useEffect(() => {
    if (!ref.current || typeof IntersectionObserver === 'undefined') return
    const observer = new IntersectionObserver(([entry]) => setVisible(entry.isIntersecting), { rootMargin: '120px' })
    observer.observe(ref.current)
    return () => observer.disconnect()
  }, [])
  return { ref, visible }
}

export function useResourceAccess(target: AccessTarget | null, visible = true) {
  const context = useOutletContext<string | null>()
  const readOnly = useClusterReadOnly()
  const enabled = !!target && visible && !readOnly
  const { kind, namespace, name } = target ?? {}
  const pod = kind === 'Pod'
  const query = useQuery({
    queryKey: pod ? ['pod-access', context, namespace, name] : ['workload-access', context, kind, namespace, name],
    queryFn: target ? ({ signal }) => axios.get<Record<string, unknown>>(
      pod ? '/api/cluster/pod-access' : '/api/cluster/workload-access',
      { params: pod ? { namespace, name } : { kind, namespace, name }, signal },
    ).then(r => r.data) : skipToken,
    enabled,
    retry: false,
    gcTime: 0,
    refetchInterval: 60000,
  })
  const data = enabled && query.isSuccess && query.fetchStatus === 'idle' ? query.data : undefined
  const verified = pod
    ? typeof data?.delete === 'boolean' && typeof data?.exec === 'boolean'
    : typeof data?.scale === 'boolean' && typeof data?.restart === 'boolean'
  return {
    context, readOnly, enabled, verified, isFetching: query.isFetching, refetch: query.refetch,
    delete: verified && pod && data?.delete === true,
    exec: verified && pod && data?.exec === true,
    scale: verified && !pod && data?.scale === true,
    restart: verified && !pod && data?.restart === true,
  }
}
