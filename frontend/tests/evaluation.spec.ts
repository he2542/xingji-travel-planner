import { test, expect } from '@playwright/test'

test('paired replay is read-only, restores cursor, and exposes failures',async({page})=>{
  let requests=0
  page.on('request',r=>{if(/\/api\/(?:v1\/|health)/.test(new URL(r.url()).pathname))requests++})
  await page.goto('/travel/lab')
  await expect(page.getByRole('heading',{name:'先比较，再选择架构。'})).toBeVisible()
  await page.getByRole('button',{name:'下一步',exact:true}).click()
  await expect(page.getByLabel('回放步数')).toHaveText(/^1 \/ /)
  await page.reload()
  await expect(page.getByLabel('回放步数')).toHaveText(/^1 \/ /)
  await page.getByLabel('选择评测任务').selectOption('timeout-always-11')
  const slider=page.getByLabel('评测回放进度')
  await slider.fill((await slider.getAttribute('max'))!)
  await expect(page.getByLabel('评测步骤详情')).toContainText('必要工具未返回')
  await page.getByRole('button',{name:'播放',exact:true}).click()
  await page.getByRole('button',{name:'暂停',exact:true}).click()
  const frozen=await page.getByLabel('回放步数').textContent()
  await page.waitForTimeout(650)
  await expect(page.getByLabel('回放步数')).toHaveText(frozen!)
  await page.evaluate(()=>sessionStorage.setItem('xingji:lab:replay','null'))
  await page.reload()
  await expect(page.getByLabel('回放步数')).toHaveText(/^0 \/ /)
  expect(requests).toBe(0)
})

test('mobile comparison remains within viewport',async({page})=>{
  await page.setViewportSize({width:390,height:844})
  await page.goto('/travel/lab')
  await expect(page.getByLabel('选择评测任务')).toBeVisible()
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true)
  await page.screenshot({path:'../outputs/evaluation-mobile.png',fullPage:true})
})

test('desktop experiment screenshot',async({page})=>{
  await page.goto('/travel/lab?pair=closure-11')
  await expect(page.getByLabel('选择评测任务')).toHaveValue('closure-11')
  const slider=page.getByLabel('评测回放进度')
  await slider.fill((await slider.getAttribute('max'))!)
  await expect(page.getByLabel('评测步骤详情')).toContainText('交付')
  await page.screenshot({path:'../outputs/evaluation-desktop.png',fullPage:true})
})
