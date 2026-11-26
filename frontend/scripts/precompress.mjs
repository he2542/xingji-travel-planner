import { readdir, readFile, writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import { gzipSync } from 'node:zlib'
async function compress(dir){for(const entry of await readdir(dir,{withFileTypes:true})){const file=join(dir,entry.name);if(entry.isDirectory())await compress(file);else if(/\.(js|css|html|svg)$/.test(file))await writeFile(file+'.gz',gzipSync(await readFile(file),{level:9}))}}
await compress(new URL('../dist/',import.meta.url).pathname.replace(/^\/(.:\/)/,'$1'))
