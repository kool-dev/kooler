import { mkdirSync, rmSync, copyFileSync, readdirSync, readFileSync, writeFileSync } from 'node:fs'

// The chart and operations guides also ship separately. Keep one source for each.
const shared = { 'deploy/kooler/README.md': 'cluster', 'OPERATIONS.md': 'operations', 'COMPATIBILITY.md': 'compatibility' }
rmSync('docs', { recursive: true, force: true })
mkdirSync('docs/assets', { recursive: true })
for (const logo of ['kooler.svg', 'kooler-dark.svg', 'kooler-mark.svg']) {
  copyFileSync(`../brand/${logo}`, `docs/assets/${logo}`)
}
copyFileSync('../launch/objects.png', 'docs/assets/objects.png')
copyFileSync('kooler.css', 'docs/assets/kooler.css')
function page(file, slug) {
  const text = readFileSync(file, 'utf8').replace(/\]\(([^:#)]+)(#[^)]*)?\)/g, (link, path, anchor = '') => {
    if (path.startsWith('/')) return link.replace('/kooler/', 'https://kool-dev.github.io/kooler/')
    const url = shared[path] ? `https://kool-dev.github.io/kooler/${shared[path]}/` : `https://github.com/kool-dev/kooler/blob/main/${path}`
    return `](${url}${anchor})`
  })
  writeFileSync(`docs/${slug}.md`, text)
}
for (const [file, slug] of Object.entries(shared)) page(`../${file}`, slug)
for (const file of readdirSync('guides')) page(`guides/${file}`, file.slice(0, -3))
