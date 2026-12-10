// 轻量安全 Markdown 渲染：先转义再还原结构，避免 XSS；支持代码头栏 + 复制按钮、引用、表格、列表与标题。

export function esc(s: string): string {
  return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
}

function renderInline(s: string): string {
  const inlineCodes: string[] = []
  let out = s.replace(/`([^`\n]+)`/g, (_m, code: string) => {
    const idx = inlineCodes.push(`<code>${code}</code>`) - 1
    return `\u0001IC${idx}\u0001`
  })
  out = out.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
  out = out.replace(/(?<!\*)\*([^*\n]+)\*(?!\*)/g, '<em>$1</em>')
  out = out.replace(/\u0001IC(\d+)\u0001/g, (_m, i: string) => inlineCodes[Number(i)] || '')
  return out
}

function renderTable(block: string): string | null {
  const lines = block
    .trim()
    .split('\n')
    .map((l) => l.trim())
  if (lines.length < 2) return null
  if (!lines[0].includes('|') || !/^\|?[\s:-]+\|[\s|:-]*$/.test(lines[1])) return null
  const splitRow = (row: string) =>
    row
      .replace(/^\|/, '')
      .replace(/\|$/, '')
      .split('|')
      .map((c) => renderInline(c.trim()))
  const headers = splitRow(lines[0])
  const rows = lines.slice(2).map(splitRow)
  const thead = `<thead><tr>${headers.map((h) => `<th>${h}</th>`).join('')}</tr></thead>`
  const tbody = `<tbody>${rows
    .map((r) => `<tr>${r.map((c) => `<td>${c}</td>`).join('')}</tr>`)
    .join('')}</tbody>`
  return `<div class="md-table-wrap"><table>${thead}${tbody}</table></div>`
}

export function renderMd(text: string): string {
  const codeBlocks: string[] = []
  let src = esc(text)

  // 提取围栏代码块，避免内部 Markdown 符号被二次转换
  src = src.replace(/```([a-zA-Z0-9_+-]*)\n([\s\S]*?)```/g, (_m, lang: string, code: string) => {
    const label = lang ? lang.toLowerCase() : 'code'
    const clean = code.replace(/\n$/, '')
    const html =
      `<div class="code-block">` +
      `<div class="code-head"><span class="code-lang">${label}</span>` +
      `<button type="button" class="code-copy">复制代码</button></div>` +
      `<pre><code>${clean}</code></pre></div>`
    const idx = codeBlocks.push(html) - 1
    return `\n\n\u0000CB${idx}\u0000\n\n`
  })

  const blocks = src.split(/\n{2,}/)
  const rendered = blocks
    .map((raw) => {
      const block = raw.trim()
      if (!block) return ''
      if (/^\u0000CB\d+\u0000$/.test(block)) return block
      if (/^---+$/.test(block)) return '<hr />'

      const tableHtml = renderTable(block)
      if (tableHtml) return tableHtml

      // 引用块（整段以 &gt; 开头）
      const lines = block.split('\n')
      if (lines.every((l) => /^&gt;\s?/.test(l.trim()))) {
        const inner = lines.map((l) => renderInline(l.trim().replace(/^&gt;\s?/, ''))).join('<br>')
        return `<blockquote>${inner}</blockquote>`
      }

      // 标题（单行或块首）
      if (lines.length === 1) {
        if (/^### /.test(block)) return `<h3>${renderInline(block.slice(4))}</h3>`
        if (/^## /.test(block)) return `<h2>${renderInline(block.slice(3))}</h2>`
        if (/^# /.test(block)) return `<h1>${renderInline(block.slice(2))}</h1>`
      }

      // 无序列表 / 有序列表
      if (lines.every((l) => /^\s*[-*]\s+/.test(l))) {
        const lis = lines
          .map((l) => `<li>${renderInline(l.replace(/^\s*[-*]\s+/, ''))}</li>`)
          .join('')
        return `<ul>${lis}</ul>`
      }
      if (lines.every((l) => /^\s*\d+\.\s+/.test(l))) {
        const lis = lines
          .map((l) => `<li>${renderInline(l.replace(/^\s*\d+\.\s+/, ''))}</li>`)
          .join('')
        return `<ol>${lis}</ol>`
      }

      // 混合行内标题 + 段落
      const mixed = lines
        .map((line) => {
          const t = line.trim()
          if (/^### /.test(t)) return `<h3>${renderInline(t.slice(4))}</h3>`
          if (/^## /.test(t)) return `<h2>${renderInline(t.slice(3))}</h2>`
          if (/^# /.test(t)) return `<h1>${renderInline(t.slice(2))}</h1>`
          return renderInline(line)
        })
        .join('<br>')
      return `<p>${mixed}</p>`
    })
    .join('')

  return rendered.replace(/\u0000CB(\d+)\u0000/g, (_m, i: string) => codeBlocks[Number(i)] || '')
}
