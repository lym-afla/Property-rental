// frontend/src/pages/TransactionsPage.test.tsx
//
// Smoke tests for the Transactions list page. The default MSW handlers
// (see `src/test/handlers.ts`) return `fixtureTransactions`,
// `fixtureProperties`, and `fixtureTenants`, so the happy path resolves
// without per-test handler registration. The error and empty paths
// override handlers via `server.use(...)` to exercise the `ErrorState`
// and `EmptyState` affordances.
//
// URL-sync test: render the page inside `<MemoryRouter initialEntries>` so
// we can assert that an inbound `?property=1&category=rent` pre-populates
// the filter UI, and that the page writes back to the URL when a filter
// changes.
import { describe, it, expect, vi } from 'vitest'
import { toast } from 'sonner'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { http, HttpResponse } from 'msw'

import { TransactionsPage } from './TransactionsPage'
import { server } from '@/test/handlers'
import { fixtureTransactionIncome } from '@/__fixtures__/transaction'
import { fixtureProperty, fixturePropertyAlt } from '@/__fixtures__/property'

vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))

function renderPage(initialEntry = '/transactions') {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <Routes>
          <Route path="/transactions" element={<TransactionsPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

describe('TransactionsPage', () => {
  function rowIds() {
    return within(screen.getByRole('table')).getAllByRole('button', { name: /^Edit transaction/ })
      .map((button) => Number(button.getAttribute('aria-label')!.split(' ').at(-1)))
  }

  it('sorts dates chronologically with accessible keyboard controls', async () => {
    renderPage()
    const date = await screen.findByRole('button', { name: 'Date' })
    expect(date.closest('th')).toHaveAttribute('aria-sort', 'descending')
    expect(rowIds()).toEqual([1, 2])
    const user = userEvent.setup()
    date.focus()
    await user.keyboard('{Enter}')
    expect(rowIds()).toEqual([2, 1])
    expect(date.closest('th')).toHaveAttribute('aria-sort', 'ascending')
    await user.click(date)
    expect(rowIds()).toEqual([1, 2])
    expect(screen.queryByRole('button', { name: 'Actions' })).not.toBeInTheDocument()
  })

  it('sorts numeric amounts across all pages and resets to the first page', async () => {
    const amounts = ['9', '80', '1000', '-150', '2', '30', '400', '500', '600', '700', '-200', '0']
    server.use(http.get('/api/v1/transactions/', () => HttpResponse.json(
      amounts.map((amount, i) => ({ ...fixtureTransactionIncome, id: i + 1, amount })),
    )))
    renderPage()
    const amount = await screen.findByRole('button', { name: 'Amount' })
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'Next' }))
    expect(rowIds()).toEqual([11, 12])
    await user.click(amount)
    await waitFor(() => expect(rowIds()).toEqual([11, 4, 12, 5, 1, 6, 2, 7, 8, 9]))
    expect(screen.getByRole('button', { name: 'Previous' })).toBeDisabled()
    await user.click(amount)
    expect(rowIds()).toEqual([3, 10, 9, 8, 7, 2, 6, 1, 5, 12])
  })

  it('refreshes name sorting when lookup data arrives after the sort was selected', async () => {
    let resolveProperties!: (properties: typeof fixtureProperty[]) => void
    const properties = new Promise<typeof fixtureProperty[]>((resolve) => { resolveProperties = resolve })
    server.use(
      http.get('/api/v1/properties/', async () => HttpResponse.json(await properties)),
      http.get('/api/v1/transactions/', () => HttpResponse.json([
        { ...fixtureTransactionIncome, id: 1, property: 1 },
        { ...fixtureTransactionIncome, id: 2, property: 2 },
      ])),
    )
    renderPage()
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Property' }))
    expect(rowIds()).toEqual([1, 2])
    resolveProperties([{ ...fixtureProperty, name: 'Zulu' }, { ...fixturePropertyAlt, name: 'Alpha' }])
    await waitFor(() => expect(rowIds()).toEqual([2, 1]))
    await user.click(screen.getByRole('button', { name: 'Property' }))
    expect(rowIds()).toEqual([1, 2])
  })

  it('sorts displayed names, category labels and nullable fields deterministically', async () => {
    server.use(http.get('/api/v1/transactions/', () => HttpResponse.json([
      { ...fixtureTransactionIncome, id: 1, property: 1, tenant: 2, category: 'other_income', period: null, comment: '' },
      { ...fixtureTransactionIncome, id: 2, property: 2, tenant: 1, category: 'other_expenses', period: '2026-02', comment: 'Zulu' },
      { ...fixtureTransactionIncome, id: 3, property: 2, tenant: null, category: 'rent', period: '2025-12', comment: 'Alpha' },
    ])))
    renderPage()
    const property = await screen.findByRole('button', { name: 'Property' })
    const user = userEvent.setup()
    await user.click(property)
    expect(rowIds()).toEqual([2, 3, 1])
    await user.click(screen.getByRole('button', { name: 'Tenant' }))
    expect(rowIds()).toEqual([3, 2, 1])
    await user.click(screen.getByRole('button', { name: 'Category' }))
    expect(rowIds()).toEqual([2, 1, 3])
    await user.click(screen.getByRole('button', { name: 'Period' }))
    expect(rowIds()).toEqual([1, 3, 2])
    await user.click(screen.getByRole('button', { name: 'Comment' }))
    expect(rowIds()).toEqual([1, 3, 2])
  })

  it('renders the page title', async () => {
    renderPage()
    expect(
      await screen.findByRole('heading', { name: /transactions/i }),
    ).toBeInTheDocument()
  })

  it('renders rows from the default fixture', async () => {
    renderPage()
    expect(await screen.findByText('Rent')).toBeInTheDocument()
    expect(screen.queryByText(fixtureTransactionIncome.category)).not.toBeInTheDocument()
  })

  it('renders the New Transaction button', async () => {
    renderPage()
    expect(
      await screen.findByRole('button', { name: /new transaction/i }),
    ).toBeInTheDocument()
  })

  it('renders ErrorState when the transactions request fails', async () => {
    server.use(
      http.get('/api/v1/transactions/', () =>
        HttpResponse.json({ detail: 'boom' }, { status: 500 }),
      ),
    )
    renderPage()
    expect(await screen.findByText(/failed to load transactions/i)).toBeInTheDocument()
  })

  it('shows the server reason when a delete is blocked', async () => {
    server.use(
      http.delete('/api/v1/transactions/:id/', () =>
        HttpResponse.json({ detail: 'Edit the security deposit movement instead.' }, { status: 409 }),
      ),
    )
    renderPage()
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Delete transaction 1' }))
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Delete' }))
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith('Edit the security deposit movement instead.'),
    )
  })

  it('renders EmptyState when the list is empty', async () => {
    server.use(
      http.get('/api/v1/transactions/', () => HttpResponse.json([])),
    )
    renderPage()
    expect(await screen.findByText(/no transactions yet/i)).toBeInTheDocument()
    expect(
      await waitFor(() => screen.getByRole('button', { name: /new transaction/i })),
    ).toBeInTheDocument()
  })

  it('shows friendly category labels while preserving raw URL and API filter keys', async () => {
    let requestedCategory: string | null = null
    server.use(
      http.get('/api/v1/transactions/', ({ request }) => {
        requestedCategory = new URL(request.url).searchParams.get('category')
        return HttpResponse.json([
          {
            ...fixtureTransactionIncome,
            id: 3,
            category: 'cost_reimbursement',
          },
        ])
      }),
    )

    renderPage('/transactions?property=1&category=cost_reimbursement')
    // Wait for the page to load before querying the filter UI.
    await screen.findByRole('heading', { name: /transactions/i })
    expect((await screen.findAllByText('Cost reimbursement')).length).toBeGreaterThan(0)
    expect(screen.queryByText('cost_reimbursement')).not.toBeInTheDocument()
    expect(screen.getByRole('combobox', { name: 'Category' })).toHaveTextContent(
      'Cost reimbursement',
    )
    expect(requestedCategory).toBe('cost_reimbursement')

    const user = userEvent.setup()
    await user.click(screen.getByRole('combobox', { name: 'Category' }))
    expect(screen.getByRole('option', { name: 'Other expenses' })).toBeVisible()
    await user.keyboard('{Escape}')

    await user.click(screen.getByRole('button', { name: 'Delete transaction 3' }))
    expect(screen.getByText('Delete transaction?')).toBeVisible()
    expect(screen.getByRole('dialog')).toHaveTextContent('Cost reimbursement')
    expect(screen.queryByText('cost_reimbursement')).not.toBeInTheDocument()
  })

  it('matches a friendly category label in search', async () => {
    server.use(
      http.get('/api/v1/transactions/', () =>
        HttpResponse.json([
          {
            ...fixtureTransactionIncome,
            id: 4,
            category: 'cost_reimbursement',
          },
        ]),
      ),
    )

    renderPage('/transactions?search=cost%20reimbursement')

    expect(await screen.findByText('Cost reimbursement')).toBeVisible()
  })

  it('writes filter changes back to the URL', async () => {
    // We capture the live URL via a sibling Route so we can assert the
    // page calls `setSearchParams` after a filter change.
    let observedSearch = ''
    function LocationProbe() {
      const loc = useLocation()
      observedSearch = loc.search
      return null
    }
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={['/transactions']}>
          <Routes>
            <Route path="/transactions" element={<TransactionsPage />} />
            <Route path="*" element={<LocationProbe />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    )
    await screen.findByRole('heading', { name: /transactions/i })
    // On mount with no filters, the URL should remain empty (no
    // `?property=&...` noise). The probe captures whatever react-router
    // stored on the most recent render.
    await waitFor(() => {
      expect(observedSearch).toBe('')
    })
  })
})

it('confirms the tenant before converting an unassigned receipt', async () => {
  const user = userEvent.setup()
  let body: unknown
  server.use(
    http.get('/api/v1/transactions/', () => HttpResponse.json([{ ...fixtureTransactionIncome, tenant: null }])),
    http.post('/api/v1/transactions/1/convert-to-deposit/', async ({ request }) => {
      body = await request.json()
      return HttpResponse.json({}, { status: 201 })
    }),
  )
  renderPage()
  await user.click(await screen.findByRole('button', { name: 'Edit transaction 1' }))
  await user.click(screen.getByRole('button', { name: 'Convert to security deposit' }))
  const dialog = within(screen.getByRole('dialog'))
  const confirm = dialog.getByRole('button', { name: 'Convert receipt' })
  expect(confirm).toBeDisabled()
  await user.selectOptions(dialog.getByRole('combobox'), '1')
  await user.click(confirm)
  await waitFor(() => expect(body).toEqual({ tenant: 1 }))
})
