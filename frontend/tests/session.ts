import { expect, type Page } from '@playwright/test'
import type { UserView } from '../src/api/client'

export const member:UserView={
  id:'user-1', username:'青岚', email:'member@example.test', role:'user',
  can_live:false, is_active:true, created_at:'2026-12-01T00:00:00Z',
}
export const readiness={live_ready:true, demo_ready:true, invite_code_enabled:true,
  email_code_enabled:false, email_code_cooldown_seconds:60}

// Keep the actual session cookie, demo workflow, SSE and downloads in integration tests.
export async function createSession(page:Page){
  const result=await page.request.post('api/v1/auth/register',{
    data:{email:crypto.randomUUID()+'@example.test',password:crypto.randomUUID(),username:'旅人'},
  })
  expect(result.status()).toBe(201)
}
