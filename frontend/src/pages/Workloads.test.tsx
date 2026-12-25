import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import axios from 'axios'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ClusterReadOnlyContext } from '../lib/clusterAccess'
import Workloads from './Workloads'

vi.mock('axios', () => ({ default: { get: vi.fn(), post: vi.fn() } }))

const get = vi.mocked(axios.get)
const post = vi.mocked(axios.post)
const workload = { name: 'web', replicas: 1, ready: 1, updated: 1, available: 1, images: ['web:v1'] }
const workloads = {
  deployments: [{ ...workload, namespace: 'shop' }, { ...workload, namespace: 'other' }],
  statefulsets: [{ ...workload, namespace: 'shop', current: 1 }],
  daemonsets: [{ ...workload, namespace: 'other', desired: 1, current: 1, misscheduled: 0 }],
}

function renderWorkloads(readOnly = false) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={client}>
      <ClusterReadOnlyContext.Provider value={readOnly}>
        <Workloads />
      </ClusterReadOnlyContext.Provider>
    </QueryClientProvider>,
  )
  return { user: userEvent.setup(), client }
}

describe('Workload permissions', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    get.mockImplementation(async (url, config) => {
      if (url === '/api/cluster/namespaces') return { data: { namespaces: ['shop', 'other'] } }
      if (url === '/api/cluster/workloads?namespace=_all') return { data: workloads }
      if (url !== '/api/cluster/workload-access') throw new Error(`Unexpected URL: ${url}`)
      const params = config?.params
      if (!params || typeof params !== 'object' || !('name' in params) || params.name !== 'web' ||
        !('kind' in params) || !('namespace' in params)) throw new Error('Missing workload target')
      const { kind, namespace } = params
      if (kind === 'StatefulSet') throw new Error('Review unavailable')
      if (kind === 'DaemonSet') return { data: { scale: false, restart: false } }
      return { data: { scale: namespace === 'shop', restart: namespace === 'other' } }
    })
    post.mockResolvedValue({ data: { status: 'success' } })
  })

  it('checks scale separately from restart on identically named Deployments in different namespaces', async () => {
    const { user } = renderWorkloads()
    const shop = within(await screen.findByRole('row', { name: /web shop/ }))
    const other = within(screen.getByRole('row', { name: /web other/ }))
    await waitFor(() => expect(shop.getByTitle('Scale Up')).toBeEnabled())
    expect(shop.getByRole('button', { name: 'Restart' })).toBeDisabled()
    expect(other.getByTitle('Scale Up')).toBeDisabled()
    await waitFor(() => expect(other.getByRole('button', { name: 'Restart' })).toBeEnabled())
    await user.click(shop.getByTitle('Scale Up'))
    await user.click(shop.getByRole('button', { name: 'Apply' }))
    expect(post).toHaveBeenCalledWith('/api/actions/scale', expect.objectContaining({
      name: 'web', kind: 'Deployment', namespace: 'shop', replicas: 2,
    }))
    await user.click(other.getByRole('button', { name: 'Restart' }))
    expect(post).toHaveBeenCalledWith('/api/actions/restart', expect.objectContaining({
      name: 'web', kind: 'Deployment', namespace: 'other',
    }))
  })

  it('keeps inspection available on review errors and distinguishes them from denied restarts', async () => {
    const { user } = renderWorkloads()
    await user.click(await screen.findByRole('button', { name: /StatefulSets \(1\)/ }))
    expect(await screen.findByText('Access check failed')).toBeVisible()
    expect(screen.getByTitle('Scale Up')).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Restart' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'YAML' })).toBeEnabled()
    await user.click(screen.getByRole('button', { name: /DaemonSets \(1\)/ }))
    expect(await screen.findByText('Restart not allowed')).toBeVisible()
    expect(screen.getByRole('button', { name: 'Restart' })).toBeDisabled()
    expect(post).not.toHaveBeenCalled()
  })

  it('withdraws a cached grant and hides a pending scale if the next check fails', async () => {
    const { user, client } = renderWorkloads()
    const shop = within(await screen.findByRole('row', { name: /web shop/ }))
    await waitFor(() => expect(shop.getByTitle('Scale Up')).toBeEnabled())
    await user.click(shop.getByTitle('Scale Up'))
    expect(shop.getByRole('button', { name: 'Apply' })).toBeEnabled()
    get.mockRejectedValue(new Error('Review unavailable'))
    await client.invalidateQueries({ queryKey: ['workload-access'] })
    expect(await shop.findByText('Access check failed')).toBeVisible()
    expect(shop.getByTitle('Scale Up')).toBeDisabled()
    expect(shop.queryByRole('button', { name: 'Apply' })).not.toBeInTheDocument()
    expect(post).not.toHaveBeenCalled()
  })

  it('skips self-reviews when the backend is read-only', async () => {
    renderWorkloads(true)
    const row = within(await screen.findByRole('row', { name: /web shop/ }))
    expect(row.getByTitle('Scale Up')).toBeDisabled()
    expect(row.getByRole('button', { name: 'Restart' })).toBeDisabled()
    expect(get.mock.calls.some(([url]) => url === '/api/cluster/workload-access')).toBe(false)
  })
})
