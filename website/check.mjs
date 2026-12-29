import { existsSync, readFileSync, readdirSync } from 'node:fs'
import config from './docmd.config.js'

const base = new URL(`${config.siteUrl}/`)
let count = 0
for (const file of readdirSync('docs').filter(name => name.endsWith('.md'))) {
  const slug = file === 'index.md' ? '' : `${file.slice(0, -3)}/`
  const page = readFileSync(`site/${slug}index.html`, 'utf8')
  for (const [, href] of page.matchAll(/(?:href|src)="([^"]+)"/g)) {
    const url = new URL(href, new URL(slug, base))
    if (url.origin !== base.origin) continue
    if (!url.pathname.startsWith(base.pathname)) throw Error(`${file}: outside project: ${href}`)
    const path = url.pathname.slice(base.pathname.length)
    // CI adds the Helm repository after building the documentation.
    if (path === 'index.yaml') continue
    const target = `site/${path}${url.pathname.endsWith('/') ? 'index.html' : ''}`
    if (!existsSync(target) || (url.hash && !readFileSync(target, 'utf8').includes(`id="${decodeURIComponent(url.hash.slice(1))}"`))) {
      throw Error(`${file}: broken link: ${href}`)
    }
    count++
  }
}
console.log(`Checked ${count} internal links, assets and section anchors`)
