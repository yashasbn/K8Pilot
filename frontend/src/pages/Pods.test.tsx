import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import axios from 'axios'
import { MemoryRouter, Outlet, Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ClusterReadOnlyContext } from '../lib/clusterAccess'
import Pods from './Pods'

vi.mock('axios', async (importOriginal) => {
  const actual = await importOriginal<typeof import('axios')>()
  return { default: { ...actual.default, get: vi.fn(), post: vi.fn() } }
})

const get = vi.mocked(axios.get)
const post = vi.mocked(axios.post)
const review = vi.fn<(namespace: string) => Promise<unknown>>()
const pods = ['shop', 'other'].map(namespace => ({
  name: 'web', namespace, uid: `${namespace}-first`, cluster_id: 'cluster', containers: ['web'], phase: 'Running', restarts: 0,
}))

function renderPods(readOnly = false) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const page = (context: string) => (
    <QueryClientProvider client={client}>
      <ClusterReadOnlyContext.Provider value={readOnly}>
        <MemoryRouter>
          <Routes>
            <Route element={<Outlet context={context} />}>
              <Route index element={<Pods />} />
            </Route>
          </Routes>
        </MemoryRouter>
      </ClusterReadOnlyContext.Provider>
    </QueryClientProvider>
  )
  const { rerender } = render(page('first'))
  const user = userEvent.setup()
  const open = async (namespace = 'shop') => user.click(await screen.findByRole('row', { name: new RegExp(`web ${namespace} `) }))
  return { client, user, open, switchContext: () => rerender(page('second')) }
}

const button = (name: string) => screen.getByRole('button', { name })

describe('Pod drawer permissions', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    review.mockImplementation(async namespace => ({ delete: namespace === 'shop', exec: namespace === 'other' }))
    get.mockImplementation(async (url, config) => {
      if (url === '/api/cluster/namespaces') return { data: { namespaces: ['shop', 'other'] } }
      if (url === '/api/cluster/pods?namespace=_all') return { data: { pods } }
      if (url === '/api/cluster/metrics') return { data: {} }
      if (url.startsWith('/api/cluster/events?')) return { data: { events: [] } }
      if (url !== '/api/cluster/pod-access') throw new Error(`Unexpected URL: ${url}`)
      const params = config?.params
      if (!params || typeof params !== 'object' || !('name' in params) || params.name !== 'web' ||
        !('namespace' in params) || typeof params.namespace !== 'string') throw new Error('Missing pod target')
      return { data: await review(params.namespace) }
    })
    post.mockImplementation(async url => ({ data: url === '/api/actions/logs' ? { logs: 'pod log' } : { output: 'done' } }))
  })

  afterEach(() => vi.restoreAllMocks())

  it('reviews only the selected pod and preserves the deletion warning without granting terminal access', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValueOnce(false).mockReturnValueOnce(true)
    const { user, open } = renderPods()
    await screen.findByRole('row', { name: /web shop/ })
    expect(review).not.toHaveBeenCalled()
    await open()
    await waitFor(() => expect(button('Delete Pod')).toBeEnabled())
    expect(review).toHaveBeenCalledExactlyOnceWith('shop')
    expect(button('Terminal')).toBeDisabled()
    await user.click(button('Delete Pod'))
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining("Delete pod 'web' in namespace 'shop'?"))
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining('Deletion may be permanent'))
    expect(post).toHaveBeenCalledTimes(1)
    await user.click(button('Delete Pod'))
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining('shop-first'))
    expect(post).toHaveBeenCalledWith('/api/actions/delete-pod', {
      name: 'web', namespace: 'shop', pod_uid: 'shop-first', cluster_id: 'cluster',
    })
    await open('other')
    await waitFor(() => expect(button('Terminal')).toBeEnabled())
    expect(button('Delete Pod')).toBeDisabled()
  })

  it('does not transfer the open drawer to a replacement during inventory refresh', async () => {
    const { client, open } = renderPods()
    await open()
    await waitFor(() => expect(button('Delete Pod')).toBeEnabled())
    client.setQueryData(['pods', 'first', '_all'], { pods: [{ ...pods[0], uid: 'replacement' }, pods[1]] })
    expect(await screen.findByText(/reopen the pod/i)).toBeVisible()
    expect(button('Delete Pod')).toBeDisabled()
    expect(post.mock.calls.every(([url]) => url === '/api/actions/logs')).toBe(true)
  })

  it('requires fresh inspection after a conflict at deletion time', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
    const alert = vi.spyOn(window, 'alert').mockImplementation(() => {})
    const { user, open } = renderPods()
    await open()
    await waitFor(() => expect(button('Delete Pod')).toBeEnabled())
    post.mockRejectedValueOnce({ isAxiosError: true, response: { status: 409, data: { detail: 'Pod changed' } } })
    await user.click(button('Delete Pod'))
    expect(alert).toHaveBeenCalledWith(expect.stringContaining('Pod changed'))
    expect(screen.queryByText('Delete Pod')).not.toBeInTheDocument()
    expect(confirm).toHaveBeenCalledOnce()
  })

  it.each([true, false])('keeps viewer inspection available (read-only mode: %s)', async readOnly => {
    review.mockResolvedValue({ delete: false, exec: false })
    const { user, open } = renderPods(readOnly)
    await open()
    expect(await screen.findByText('pod log')).toBeVisible()
    if (readOnly) expect(review).not.toHaveBeenCalled()
    else expect(await screen.findByText('Deletion and terminal not allowed')).toBeVisible()
    expect(button('Delete Pod')).toBeDisabled()
    expect(button('Terminal')).toBeDisabled()
    expect(button('Diagnose with AI')).toBeEnabled()
    await user.click(button('Pod Events'))
    expect(screen.getByText(/No events recorded/)).toBeVisible()
    await user.click(button('Container Details'))
    expect(screen.getByText('Pod Overview')).toBeVisible()
  })

  it('reloads logs for a new tail length and displays a refresh failure', async () => {
    const { user, open } = renderPods()
    await open()
    expect(await screen.findByText('pod log')).toBeVisible()
    await user.click(button('250'))
    await waitFor(() => expect(post).toHaveBeenCalledWith('/api/actions/logs', {
      name: 'web', namespace: 'shop', tail_lines: 250,
    }))
    post.mockRejectedValueOnce({ isAxiosError: true, response: { data: { detail: 'Logs unavailable' } } })
    await user.click(button('Refresh'))
    expect(await screen.findByText('Error fetching logs: Logs unavailable')).toBeVisible()
  })

  it('withdraws cached grants during refresh, on failure and when an open terminal loses access', async () => {
    const { user, open } = renderPods()
    await open('other')
    await waitFor(() => expect(button('Terminal')).toBeEnabled())
    await user.click(button('Terminal'))
    await user.type(screen.getByPlaceholderText('Enter command...'), 'echo draft')
    let rejectReview!: (error: Error) => void
    review.mockReturnValueOnce(new Promise((_, reject) => { rejectReview = reject }))
    await user.click(button('Refresh access'))
    expect(await screen.findByText('Checking access...')).toBeVisible()
    expect(button('Terminal')).toBeDisabled()
    expect(screen.queryByPlaceholderText('Enter command...')).not.toBeInTheDocument()
    await user.keyboard('{Enter}')
    rejectReview(new Error('Review unavailable'))
    expect(await screen.findByText('Access check failed')).toBeVisible()
    expect(button('Delete Pod')).toBeDisabled()
    expect(button('Terminal')).toBeDisabled()
    review.mockResolvedValueOnce({ delete: true, exec: 'yes' })
    await user.click(button('Refresh access'))
    await waitFor(() => expect(button('Refresh access')).toBeEnabled())
    expect(button('Delete Pod')).toBeDisabled()
    expect(button('Terminal')).toBeDisabled()
    review.mockResolvedValueOnce({ delete: false, exec: false })
    await user.click(button('Refresh access'))
    expect(await screen.findByText('Deletion and terminal not allowed')).toBeVisible()
    expect(screen.queryByPlaceholderText('Enter command...')).not.toBeInTheDocument()
    await user.click(button('Live Logs'))
    expect(await screen.findByText('pod log')).toBeVisible()
    expect(post.mock.calls.every(([url]) => url === '/api/actions/logs')).toBe(true)
  })

  it('rechecks an open terminal immediately if Kubernetes rejects a previously permitted command', async () => {
    const { user, open } = renderPods()
    await open('other')
    await waitFor(() => expect(button('Terminal')).toBeEnabled())
    await user.click(button('Terminal'))
    await user.type(screen.getByPlaceholderText('Enter command...'), 'pwd')
    review.mockResolvedValue({ delete: false, exec: false })
    post.mockRejectedValueOnce({ isAxiosError: true, response: { status: 403, data: { detail: 'Forbidden' } } })
    await user.click(button('Run'))
    expect(await screen.findByText('Deletion and terminal not allowed')).toBeVisible()
    expect(screen.queryByPlaceholderText('Enter command...')).not.toBeInTheDocument()
  })

  it('submits an authorized command with Enter and drops history, drafts and selection on context changes', async () => {
    const { user, open, switchContext } = renderPods()
    await open('other')
    await waitFor(() => expect(button('Terminal')).toBeEnabled())
    await user.click(button('Terminal'))
    const input = screen.getByPlaceholderText('Enter command...')
    await user.type(input, 'echo hello{Enter}')
    expect(post).toHaveBeenCalledWith('/api/actions/exec', { namespace: 'other', name: 'web', command: 'echo hello' })
    expect(await screen.findByText('done')).toBeVisible()
    await user.type(input, 'draft')
    switchContext()
    expect(screen.queryByText('Delete Pod')).not.toBeInTheDocument()
    await open('other')
    await waitFor(() => expect(button('Terminal')).toBeEnabled())
    await user.click(button('Terminal'))
    expect(screen.getByPlaceholderText('Enter command...')).toHaveValue('')
    expect(screen.queryByText('done')).not.toBeInTheDocument()
    expect(review).toHaveBeenCalledTimes(2)
  })
})
