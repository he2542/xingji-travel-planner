import { createSession } from './session'
import { test, expect } from '@playwright/test'
test('interrupted lazy route reloads the existing task without another create',async({page})=>{
  let blocked=false,creates=0
  page.on('request',r=>{if(r.method()==='POST'&&r.url().endsWith('/api/v1/tasks'))creates++})
  await page.route('**/src/views/TaskView.vue*',route=>{if(!blocked){blocked=true;return route.abort('connectionclosed')}return route.continue()})
  await createSession(page)
  await page.goto('/travel/')
  await page.getByRole('button',{name:'开启协作演示'}).click()
  await expect(page).toHaveURL(/\/tasks\//)
  await expect(page.locator('.vue-flow__node')).toHaveCount(7)
  expect(blocked).toBe(true)
  expect(creates).toBe(1)
})
