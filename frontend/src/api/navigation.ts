export const isAssetError = (error:unknown) => /Failed to fetch dynamically imported module|Importing a module script failed|Unable to preload CSS|Loading chunk/i.test(String(error instanceof Error?error.message:error))
export function recoverNavigation(error:unknown, fullPath:string):boolean {
  if (!isAssetError(error)) return false
  const key='xingji:asset-recovery:'+fullPath
  const previous=Number(sessionStorage.getItem(key)||0)
  if(Date.now()-previous<60000)return false
  sessionStorage.setItem(key,String(Date.now()))
  window.location.replace(import.meta.env.BASE_URL.replace(/\/$/,'')+fullPath)
  return true
}
