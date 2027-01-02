module.exports = {
  siteTitle: 'Kooler',
  logo: { light: 'assets/kooler.svg', dark: 'assets/kooler-dark.svg', alt: 'Kooler', height: '32px' },
  favicon: 'assets/kooler-mark.svg',
  markdown: { headingIds: 'github' },
  siteUrl: 'https://kool-dev.github.io/kooler',
  theme: { name: 'default', defaultMode: 'system', customCss: ['assets/kooler.css'] },
  layout: { spa: false, footer: { style: 'minimal', copyright: 'Kooler · kool.dev' } },
  plugins: { search: {} },
  navigation: [
    { title: 'Start here', path: '/', icon: 'box' },
    { title: 'Architecture', path: '/architecture', icon: 'network' },
    { title: 'Docker & Compose', path: '/docker', icon: 'container' },
    { title: 'S3 clients', path: '/clients', icon: 'terminal' },
    { title: 'Bucket notifications', path: '/notifications', icon: 'bell' },
    { title: 'Bucket replication', path: '/replication', icon: 'copy' },
    { title: 'Static websites', path: '/hosting', icon: 'globe' },
    { title: 'Helm repository', path: '/helm', icon: 'ship' },
    { title: 'Administration', children: [
      { title: 'Access keys', path: '/keys', icon: 'key' },
      { title: 'Configuration', path: '/configuration' },
      { title: 'Storage & recovery', path: '/operations' },
      { title: 'Kubernetes & HA', path: '/cluster' },
    ] },
    { title: 'Reference', children: [
      { title: 'S3 API coverage', path: '/compatibility' },
      { title: 'Behavior & limits', path: '/limits' },
      { title: 'Build & test', path: '/development' },
    ] },
    { title: 'GitHub', path: 'https://github.com/kool-dev/kooler', external: true, icon: 'github' }
  ]
}
