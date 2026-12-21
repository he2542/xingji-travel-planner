import { expect, test, type Page } from '@playwright/test'
import type { AdminUserView, UserView } from '../src/api/client'
import { member, readiness } from './session'

async function mockSession(page:Page,user:UserView|null){
  await page.route('**/api/v1/auth/me',route=>route.fulfill({json:{authenticated:!!user,user}}))
  await page.route('**/api/v1/readiness',route=>route.fulfill({json:readiness}))
  await page.route('**/api/v1/tasks?*',route=>route.fulfill({json:{items:[],total:0}}))
}

async function authenticate(page:Page,email:string,password:string,register=false){
  const modal=page.getByRole('dialog')
  await expect(modal.getByRole('button',{name:'验证码登录'})).toHaveCount(0)
  if(register)await modal.getByText(/去注册/).click()
  await expect(modal.getByLabel('邮箱验证码')).toHaveCount(0)
  await modal.getByLabel('邮箱').fill(email)
  await modal.getByLabel('密码').fill(password)
  if(register)await modal.getByLabel(/名字|昵称/).fill(member.username)
  await modal.getByRole('button',{name:register?'注册':'登录',exact:true}).click()
}

async function enableCodes(page:Page){
  await page.route('**/api/v1/readiness',route=>route.fulfill({json:{...readiness,email_code_enabled:true}}))
  await page.goto('/travel/')
  await expect(page.locator('.history-login')).toBeAttached()
  return page.getByRole('dialog')
}

test('email verification resumes the draft once after registration',async({page})=>{
  const email=crypto.randomUUID()+'@example.test', password=crypto.randomUUID()
  const devCode='012345'
  const sends:unknown[]=[], registrations:unknown[]=[], destinations:string[]=[]
  await page.route('**/api/v1/auth/send-code',route=>{
    sends.push(route.request().postDataJSON())
    return route.fulfill({json:{ok:true,cooldown_seconds:60,expires_in_seconds:600,dev_code:devCode}})
  })
  // Check the verification payload here, retaining the local backend's session and task creation.
  await page.route('**/api/v1/auth/register',route=>{
    const body=route.request().postDataJSON()
    registrations.push(body)
    if(body.verification_code!==devCode)return route.fulfill({status:400,json:{detail:'验证码不正确'}})
    return route.continue()
  })
  page.on('request',request=>{
    if(request.method()==='POST' && request.url().endsWith('/api/v1/tasks'))
      destinations.push(request.postDataJSON().destination)
  })
  const modal=await enableCodes(page)
  await page.getByLabel('目的地').fill('苏州')
  await page.getByRole('button',{name:'开启协作演示'}).click()
  await modal.getByLabel('邮箱',{exact:true}).fill(email)
  await modal.getByText(/去注册/).click()
  const input=modal.getByLabel('邮箱验证码')
  await expect(input).toBeVisible()
  await modal.getByRole('button',{name:'获取验证码'}).click()
  await expect(modal.getByRole('button',{name:/^\d+s 后重发$/})).toBeDisabled()
  await expect(modal.getByRole('status')).toHaveText('本地开发测试验证码：012345（仅开发模式回显）')
  expect(sends).toEqual([{email,purpose:'register'}])
  await modal.getByLabel('密码').fill(password)
  await modal.getByLabel('名字').fill('苏州旅人')
  const submit=modal.getByRole('button',{name:'注册',exact:true})
  await input.fill('12345')
  await submit.click()
  expect(registrations).toHaveLength(0)
  await input.fill('111111')
  await submit.click()
  await expect(modal.getByRole('alert')).toHaveText('验证码不正确')
  await input.fill(devCode)
  await submit.click()
  await expect(page.locator('.task-heading')).toContainText('苏州')
  await expect(page.locator('.history-item')).toContainText('苏州的旅程')
  expect(registrations.at(-1)).toEqual({email,password,username:'苏州旅人',invite_code:'',verification_code:devCode})
  expect(destinations).toEqual(['苏州'])
})

test('switch to email code login and load the signed-in archive',async({page})=>{
  await mockSession(page,null)
  const calls:unknown[]=[]
  await page.route('**/api/v1/auth/send-code',route=>{
    calls.push(route.request().postDataJSON())
    return route.fulfill({json:{ok:true,cooldown_seconds:30,expires_in_seconds:600,dev_code:null}})
  })
  await page.route('**/api/v1/auth/login-code',route=>{
    const body=route.request().postDataJSON()
    calls.push(body)
    if(body.verification_code!=='654321')return route.fulfill({status:401,json:{detail:'验证码无效、不正确或已过期'}})
    return route.fulfill({json:member})
  })
  await page.route('**/api/v1/tasks?*',route=>{
    calls.push('archive')
    return route.fulfill({json:{items:[{id:'trip',status:'completed',request:{destination:'杭州',start_date:'2027-01-01'}}],total:1}})
  })
  const modal=await enableCodes(page)
  await page.locator('.topbar-user').getByText('登录').click()
  await expect(modal.getByRole('button',{name:'密码登录'})).toHaveAttribute('aria-pressed','true')
  await expect(modal.getByLabel('密码')).toBeVisible()
  await modal.getByLabel('邮箱').fill(member.email)
  await modal.getByRole('button',{name:'验证码登录'}).click()
  await expect(modal.getByLabel('密码')).toHaveCount(0)
  await expect(modal.getByLabel('邮箱',{exact:true})).toHaveValue(member.email)
  await modal.getByRole('button',{name:'获取验证码'}).click()
  await expect(modal.getByRole('status')).toHaveText('验证码已发送，请查收邮件。')
  await expect(modal.getByRole('button',{name:/^(30|29)s 后重发$/})).toBeDisabled()
  const input=modal.getByLabel('邮箱验证码'), login=modal.getByRole('button',{name:'登录',exact:true})
  await input.fill('123456')
  await login.click()
  await expect(modal.getByRole('alert')).toContainText('验证码无效')
  await input.fill('654321')
  await login.click()
  await expect(modal).toHaveCount(0)
  await expect(page.locator('.history-item')).toContainText('杭州的旅程')
  expect(calls).toEqual([{email:member.email,purpose:'login'},{email:member.email,verification_code:'123456'},
    {email:member.email,verification_code:'654321'},'archive'])
})

test('mobile code delivery errors, Retry-After and switching methods or purposes',async({page})=>{
  await mockSession(page,null)
  await page.setViewportSize({width:320,height:720})
  await page.clock.install({time:new Date('2026-12-21T08:00:00Z')})
  await page.clock.pauseAt(new Date('2026-12-21T08:01:00Z'))
  let sends=0
  await page.route('**/api/v1/auth/send-code',route=>{
    sends++
    if(sends===1)return route.fulfill({status:502,json:{detail:'验证码邮件发送失败，请稍后重试'}})
    if(sends===2)return route.fulfill({status:429,headers:{'Retry-After':'7'},json:{detail:'验证码发送过于频繁，请稍后重试'}})
    return route.fulfill({json:{ok:true,cooldown_seconds:60,expires_in_seconds:600,dev_code:'123456'}})
  })
  const modal=await enableCodes(page)
  await page.locator('.topbar-user').getByText('登录').click()
  const codeLogin=modal.getByRole('button',{name:'验证码登录'})
  await codeLogin.click()
  const email=modal.getByLabel('邮箱',{exact:true}), send=modal.getByRole('button',{name:'获取验证码'})
  await email.fill(member.email)
  await send.click()
  await expect(modal.getByRole('alert')).toContainText('验证码邮件发送失败')
  await send.click()
  await expect(modal.getByRole('alert')).toContainText('验证码发送过于频繁')
  await expect(modal.getByRole('button',{name:'7s 后重发'})).toBeDisabled()
  await page.clock.fastForward(2000)
  await expect(modal.getByRole('button',{name:'5s 后重发'})).toBeDisabled()
  await page.clock.fastForward(5000)
  await expect(send).toBeEnabled()
  await modal.getByRole('button',{name:'密码登录'}).click()
  await expect(modal.getByRole('alert')).toHaveCount(0)
  await codeLogin.click()
  await send.click()
  await expect(modal.getByRole('status')).toContainText('123456')
  expect(await modal.evaluate(el=>el.scrollWidth<=el.clientWidth)).toBe(true)
  const field=await modal.getByLabel('邮箱验证码').boundingBox()
  const button=await modal.getByRole('button',{name:/后重发/}).boundingBox()
  expect(field!.y).toBe(button!.y)
  expect(field!.x+field!.width).toBeLessThan(button!.x)
  await modal.getByText(/去注册/).click()
  await expect(modal.getByRole('status')).toHaveCount(0)
  await expect(email).toHaveValue(member.email)
  await expect(send).toBeEnabled()
  await send.click()
  await expect(modal.getByRole('status')).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(modal).toHaveCount(0)
  await page.locator('.topbar-user').getByText('注册').click()
  await expect(modal.getByRole('status')).toHaveCount(0)
  await expect(send).toBeEnabled()
})

test('a late login code cannot overwrite the registration code',async({page})=>{
  await mockSession(page,null)
  let releaseLogin!:()=>void
  const pending=new Promise<void>(resolve=>{releaseLogin=resolve})
  await page.route('**/api/v1/auth/send-code',async route=>{
    const login=route.request().postDataJSON().purpose==='login'
    if(login)await pending
    await route.fulfill({json:{ok:true,cooldown_seconds:60,expires_in_seconds:600,dev_code:login?'111111':'222222'}})
  })
  const modal=await enableCodes(page)
  await page.locator('.topbar-user').getByText('登录').click()
  await modal.getByRole('button',{name:'验证码登录'}).click()
  await modal.getByLabel('邮箱',{exact:true}).fill(member.email)
  const send=modal.getByRole('button',{name:'获取验证码'})
  await send.click()
  await expect(modal.getByRole('button',{name:'发送中…'})).toBeDisabled()
  await modal.getByText(/去注册/).click()
  await send.click()
  await expect(modal.getByRole('status')).toContainText('222222')
  const finished=page.waitForEvent('requestfinished',r=>r.url().endsWith('/auth/send-code') && r.postDataJSON().purpose==='login')
  releaseLogin()
  await finished
  await expect(modal.getByRole('status')).toContainText('222222')
})

test('guest draft survives cancellation, registration resumes creation and logout clears the archive',async({page})=>{
  const email=crypto.randomUUID()+'@example.test', password=crypto.randomUUID()
  const calls:string[]=[]
  page.on('request',request=>{
    if(new URL(request.url()).pathname.endsWith('/api/v1/tasks'))calls.push(request.method())
  })
  await page.goto('/travel/')
  await expect(page.locator('.workflow-preview')).toBeVisible()
  await expect(page.locator('.history-login')).toContainText('登录后查看并保存你的旅程档案')
  await page.getByLabel('目的地').fill('南京')
  const create=page.getByRole('button',{name:'开启协作演示'})
  await create.click()
  await expect(page.getByRole('dialog',{name:'登录'})).toContainText('请先登录或注册后再创建旅程')
  await page.keyboard.press('Escape')
  await expect(page.getByLabel('目的地')).toHaveValue('南京')
  expect(calls).toEqual([])
  await create.click()
  await authenticate(page,email,password,true)
  await expect(page.locator('.task-heading')).toContainText('南京')
  await expect(page.locator('.history-item')).toContainText('南京的旅程')
  expect(calls.slice(0,3)).toEqual(['GET','POST','GET'])
  expect(calls.filter(method=>method==='POST')).toHaveLength(1)
  const taskURL=page.url()
  await page.getByRole('button',{name:'退出'}).click()
  await expect(page).toHaveURL(/\/travel\/$/)
  await expect(page.locator('.history-item')).toHaveCount(0)
  await expect(page.locator('.history-login')).toBeVisible()
  await page.goto(taskURL)
  await expect(page.getByRole('alert')).toContainText('请先登录后查看你的旅程档案')
  await page.getByRole('alert').getByText('立即登录').click()
  await authenticate(page,email,password)
  await expect(page.locator('.task-heading')).toContainText('南京')
  await expect(page).toHaveURL(taskURL)
  await page.getByRole('button',{name:'退出'}).click()
  await expect(page).toHaveURL(/\/travel\/$/)
  await page.goto(taskURL)
  await page.getByRole('alert').getByText('立即登录').click()
  await authenticate(page,crypto.randomUUID()+'@example.test',crypto.randomUUID(),true)
  await expect(page.getByRole('alert')).toContainText('未找到该旅程档案')
  await expect(page.locator('.history-item')).toHaveCount(0)
  await page.getByRole('link',{name:'返回工作台'}).click()
  await expect(page).toHaveURL(/\/travel\/$/)
})

test('guest parse resumes after login and a 401 renews the session before retry',async({page})=>{
  await mockSession(page,null)
  await page.route('**/api/v1/auth/login',route=>route.fulfill({json:member}))
  let parses=0
  await page.route('**/api/v1/requirements/parse',route=>{
    parses++
    if(parses===2)return route.fulfill({status:401,json:{detail:'请先登录'}})
    return route.fulfill({json:{extracted:{destination:parses===1?'北京':'苏州'},missing:[],message:'已整理'}})
  })
  await page.goto('/travel/')
  await page.locator('.natural-input summary').click()
  const parse=page.getByRole('button',{name:'整理到表单'})
  await page.getByLabel('自然语言需求').fill('去北京')
  await parse.click()
  await expect(page.getByRole('dialog')).toBeVisible()
  await page.mouse.click(5,5)
  await expect(page.getByRole('dialog')).toHaveCount(0)
  expect(parses).toBe(0)
  await parse.click()
  await authenticate(page,member.email,crypto.randomUUID())
  await expect(page.getByLabel('目的地')).toHaveValue('北京')
  await page.getByLabel('自然语言需求').fill('去苏州')
  await parse.click()
  await expect(page.getByRole('dialog')).toContainText('会话已失效')
  await expect(page.locator('.history-item')).toHaveCount(0)
  await authenticate(page,member.email,crypto.randomUUID())
  await expect(page.getByLabel('目的地')).toHaveValue('苏州')
  expect(parses).toBe(3)
})

test('live permission, invitation errors, revocation and daily limit',async({page})=>{
  await mockSession(page,member)
  await page.route('**/api/v1/auth/activate-live',route=>{
    if(route.request().postDataJSON().invite_code!=='test-code')return route.fulfill({status:400,json:{detail:'邀请码无效'}})
    return route.fulfill({json:{...member,can_live:true}})
  })
  let creates=0
  await page.route('**/api/v1/tasks',route=>{
    if(++creates===1)return route.fulfill({status:403,json:{detail:'请联系管理员开通'}})
    return route.fulfill({status:429,json:{detail:'今日真实生成任务已达上限'}})
  })
  await page.goto('/travel/')
  await expect(page.getByRole('button',{name:'用户管理'})).toHaveCount(0)
  await page.getByRole('button',{name:'真实生成'}).click()
  await expect(page.locator('.permission-note')).toContainText('真实生成需邀请码或管理员开通')
  const create=page.getByRole('button',{name:'开始规划旅程'})
  await create.click()
  const alert=page.getByRole('alert')
  await alert.getByText('邀请码激活').click()
  expect(creates).toBe(0)
  const modal=page.getByRole('dialog',{name:'激活真实生成'})
  await modal.getByLabel('邀请码').fill('wrong')
  await modal.getByRole('button',{name:'激活真实生成'}).click()
  await expect(modal.getByRole('alert')).toContainText('邀请码无效')
  for(const expected of ['真实生成需邀请码或管理员开通','今日真实生成任务已达上限']){
    await modal.getByLabel('邀请码').fill('test-code')
    await modal.getByRole('button',{name:'激活真实生成'}).click()
    await expect(page.locator('.topbar-user .role-pill')).toHaveText('真实生成')
    await create.click()
    await expect(alert).toContainText(expected)
    if(creates===1)await alert.getByText('邀请码激活').click()
  }
  expect(creates).toBe(2)
})

test('admin can change both flags, refresh, and cannot disable self on desktop or mobile',async({page})=>{
  const admin:AdminUserView={...member,id:'admin',email:'admin@example.test',role:'admin',username:'管理员',can_live:true,task_count:2,live_today_count:1}
  const other:AdminUserView={...member,email:'long'.repeat(14)+'@example.test',task_count:23,live_today_count:3}
  await mockSession(page,admin)
  let reads=0
  const patches:unknown[]=[]
  await page.route('**/api/v1/admin/users',route=>{
    reads++
    return route.fulfill({json:{items:[admin,other],total:2}})
  })
  await page.route('**/api/v1/admin/users/user-1',route=>{
    const body=route.request().postDataJSON()
    patches.push([route.request().method(),body])
    return route.fulfill({json:Object.assign(other,body)})
  })
  await page.goto('/travel/')
  await page.getByRole('button',{name:'用户管理'}).click()
  const modal=page.getByRole('dialog',{name:'用户管理'})
  const self=modal.getByRole('article',{name:admin.email}), row=modal.getByRole('article',{name:other.email})
  await expect(self.getByRole('switch',{name:'账号启用'})).toBeDisabled()
  await expect(row).toContainText('历史任务23')
  await expect(row).toContainText('今日真实生成3')
  const live=row.getByRole('switch',{name:'真实生成'}), active=row.getByRole('switch',{name:'账号启用'})
  await live.click()
  await expect(live).toBeChecked()
  await page.setViewportSize({width:360,height:800})
  await expect(self.getByRole('switch',{name:'账号启用'})).toBeDisabled()
  await active.click()
  await expect(active).not.toBeChecked()
  await modal.getByRole('button',{name:'刷新'}).click()
  await expect.poll(()=>reads).toBe(2)
  await expect(live).toBeChecked()
  await expect(active).not.toBeChecked()
  expect(patches).toEqual([['PATCH',{can_live:true}],['PATCH',{is_active:false}]])
  expect(await modal.evaluate(el=>el.scrollWidth<=el.clientWidth && el.getBoundingClientRect().right<=innerWidth)).toBe(true)
  await page.keyboard.press('Escape')
  await expect(modal).toHaveCount(0)
})

test('expired task requests clear the local session and login reloads the same task',async({page})=>{
  await mockSession(page,member)
  const id=crypto.randomUUID()
  let expired=true
  await page.route('**/api/v1/auth/login',route=>{
    expired=false
    return route.fulfill({json:member})
  })
  await page.route('**/api/v1/workflow',route=>route.fulfill({json:{nodes:[]}}))
  await page.route('**/api/v1/tasks/'+id+'/**',route=>route.fulfill({json:{items:[],next_after:0}}))
  await page.route('**/api/v1/tasks/'+id,route=>expired?
    route.fulfill({status:401,json:{detail:'请先登录'}}):
    route.fulfill({json:{id,status:'completed',created_at:member.created_at,request:{
      destination:'青岛',start_date:'2027-01-10',end_date:'2027-01-11',budget_total:2000,group_size:2,mode:'demo',
    },nodes:{},stats:{},sources:[]}}))
  await page.goto('tasks/'+id)
  await expect(page.getByRole('alert')).toContainText('请先登录后查看你的旅程档案')
  await expect(page.locator('.history-login')).toBeVisible()
  await page.getByRole('alert').getByText('立即登录').click()
  await authenticate(page,member.email,crypto.randomUUID())
  await expect(page.locator('.task-heading')).toContainText('青岛')
  expect(page.url()).toContain('tasks/'+id)
})

test('login and registration keep validation errors inside the modal',async({page})=>{
  await mockSession(page,null)
  await page.route('**/api/v1/readiness',route=>route.fulfill({json:{...readiness,invite_code_enabled:false}}))
  let status=401
  await page.route('**/api/v1/auth/{login,register}',route=>route.fulfill({status,json:{detail:'error'}}))
  await page.setViewportSize({width:360,height:720})
  await page.goto('/travel/')
  await page.locator('.topbar-user').getByText('登录').click()
  const modal=page.getByRole('dialog')
  await authenticate(page,member.email,crypto.randomUUID())
  await expect(modal.getByRole('alert')).toContainText('邮箱或密码错误')
  await modal.getByText(/去注册/).click()
  await expect(modal.getByLabel(/邀请码/)).toHaveCount(0)
  await modal.getByText('我有邀请码').click()
  await expect(modal.getByLabel(/邀请码/)).toBeVisible()
  await modal.getByLabel('密码').fill('short')
  expect(await modal.getByLabel('密码').evaluate((el:HTMLInputElement)=>el.validity.tooShort)).toBe(true)
  await modal.getByLabel('密码').fill(crypto.randomUUID())
  expect(await modal.getByLabel('名字').evaluate((el:HTMLInputElement)=>el.validity.valueMissing)).toBe(true)
  await modal.getByLabel('名字').fill('测试旅人')
  for(const [code,message] of [[409,'该邮箱已注册'],[422,'请检查邮箱、名字和密码格式'],[429,'操作过于频繁']] as const){
    status=code
    await modal.getByRole('button',{name:'注册',exact:true}).click()
    await expect(modal.getByRole('alert')).toContainText(message)
  }
  expect(await modal.evaluate(el=>el.scrollWidth<=el.clientWidth)).toBe(true)
})
