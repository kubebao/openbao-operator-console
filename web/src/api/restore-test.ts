import { z } from 'zod'

const timestamp = z.iso.datetime({ offset: true })

export const restoreTest = z.object({
  active: z.boolean().nullable(),
  lastOutcome: z.enum(['passed', 'failed', 'notRun', 'unknown']),
  lastReason: z.string(),
  snapshotComparison: z.enum(['same', 'different', 'unknown']),
  outcome: z.enum(['notRun', 'running', 'passed', 'failed', 'blocked', 'unknown']),
  finishedAt: timestamp.nullable(),
  lastSuccessAt: timestamp.nullable(),
  key: z.string().nullable(),
  digest: z.string().nullable(),
  reason: z.string(),
})
