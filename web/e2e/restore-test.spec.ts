import { expect, test } from '@playwright/test'
import { snapshotSchema } from '../src/api/schema'

test('a new reservation keeps the last completed result and its snapshot visible', async ({
  page,
}) => {
  await page.route('**/api/v1/snapshot', async (route) => {
    const response = await route.fetch()
    const snapshot = snapshotSchema.parse(await response.json())
    const deployments = snapshot.deployments.map((deployment) => {
      const backup = deployment.backup
      if (deployment.id !== 'customer-x' || !backup?.restoreTest) return deployment
      return {
        ...deployment,
        backup: {
          ...backup,
          restoreTest: {
            ...backup.restoreTest,
            outcome: 'running',
            active: true,
            lastOutcome: 'failed',
            lastReason: 'PreparationFailed',
            snapshotComparison: 'different',
          },
        },
      }
    })
    await route.fulfill({ response, json: { ...snapshot, deployments } })
  })
  await page.goto('/deployments/customer-x?tab=backups')
  const rows = page.locator('.detail-rows > div')
  await expect(rows.filter({ hasText: 'Last completed test' })).toContainText('Failed')
  await expect(rows.filter({ hasText: 'Result reason' })).toContainText('PreparationFailed')
  await expect(rows.filter({ hasText: 'Compared with latest backup' })).toContainText(
    'Different snapshot',
  )
  await expect(rows.filter({ hasText: 'Active test reservation' })).toContainText('Yes')
})
