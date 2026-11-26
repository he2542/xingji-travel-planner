import { test, expect } from '@playwright/test'
test('HTML provides a visible fallback while every script is stalled',async({page})=>{
  await page.route('**/*',async route=>{
    if(route.request().resourceType()==='script')await route.abort('connectionclosed')
    else await route.continue()
  })
  await page.goto('/travel/',{waitUntil:'domcontentloaded'})
  await expect(page.getByText('正在打开旅行工作台…')).toBeVisible()
})
test('homepage history requests summaries without result payloads',async({page})=>{
  const response=page.waitForResponse(r=>r.url().includes('/api/v1/tasks?summary=true'))
  await page.goto('/travel/')
  await expect(page.getByRole('heading',{name:'想去哪里走走？'})).toBeVisible()
  const data=await (await response).json()
  for(const task of data.items){expect(task).not.toHaveProperty('result');expect(task).not.toHaveProperty('nodes')}
})
