const url = new URL(process.argv[2] || 'about:blank');
if (url.protocol !== 'https:' || url.username || url.password) {
  console.error('Передайте публичный HTTPS-адрес статического index.html.');
  process.exitCode = 1;
} else {
  const href = url.href.replaceAll('&', '&amp;').replaceAll('"', '&quot;').replaceAll('<', '&lt;');
  console.log(`<div style="background:#e9ebe4;color:#17191c">
  <a href="${href}" target="_blank" rel="noopener" style="display:inline-block;margin:.75rem">Открыть на весь экран</a>
  <iframe title="GaugeVision AI — журнал измерений" src="${href}" loading="lazy"
    allow="fullscreen" allowfullscreen style="width:100%;height:85svh;min-height:40rem;border:0"></iframe>
</div>`);
}
