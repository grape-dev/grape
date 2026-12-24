
export const DEFAULT_MAX_LENGTH = 140
const ELLIPSIS = '…'

const HTML_ENTITIES = {
  amp: '&',
  lt: '<',
  gt: '>',
  quot: '"',
  apos: "'",
  nbsp: ' ',
}

function decodeEntities(text) {
  return text.replace(/&(#x[0-9a-fA-F]+|#[0-9]+|[a-zA-Z]+);/g, (raw, body) => {
    if (body[0] === '#') {
      const hex = body[1] === 'x' || body[1] === 'X'
      const code = parseInt(body.slice(hex ? 2 : 1), hex ? 16 : 10)
      if (Number.isFinite(code) && code > 0 && code <= 0x10ffff) {
        try {
          return String.fromCodePoint(code)
        } catch (e) {
          return raw
        }
      }
      return raw
    }
    const key = body.toLowerCase()
    return Object.prototype.hasOwnProperty.call(HTML_ENTITIES, key) ? HTML_ENTITIES[key] : raw
  })
}

function stripCode(text) {
  let out = text.replace(/(^|\n)[ \t]*(`{3,}|~{3,})[^\n]*\n[\s\S]*?\n[ \t]*\2[ \t]*(?=\n|$)/g, '\n')
  out = out.replace(/(^|\n)[ \t]*(`{3,}|~{3,})[^\n]*\n[\s\S]*$/g, '\n')
  out = out.replace(/(`+)([^`]*?)\1/g, (raw, ticks, inner) => inner.trim())
  return out
}

function stripInlineMarkup(text) {
  let out = text
  out = out.replace(/<br\s*\/?>/gi, ' ')
  out = out.replace(/<\/(p|div|li|h[1-6]|blockquote|tr)>/gi, '\n')
  out = out.replace(/<((?:https?:\/\/|mailto:)[^>\s]+)>/gi, '$1')
  out = out.replace(/<[^>]+>/g, '')
  out = decodeEntities(out)

  out = out.replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1')
  out = out.replace(/!\[([^\]]*)\]\[[^\]]*\]/g, '$1')
  out = out.replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
  out = out.replace(/\[([^\]]+)\]\[[^\]]*\]/g, '$1')

  out = out.replace(/\*\*\*([^*\n]+)\*\*\*/g, '$1')
  out = out.replace(/\*\*([^*\n]+)\*\*/g, '$1')
  out = out.replace(/__([^_\n]+)__/g, '$1')
  out = out.replace(/~~([^~\n]+)~~/g, '$1')
  out = out.replace(/(^|[^A-Za-z0-9])_([^_\n]+)_(?=[^A-Za-z0-9]|$)/g, '$1$2')
  out = out.replace(/\*([^*\n\s](?:[^*\n]*[^*\n\s])?)\*/g, '$1')

  return out
}

function stripBlockMarkers(text) {
  return text
    .replace(/^[ \t]*(?:>[ \t]?)+/gm, '')
    .replace(/^[ \t]*#{1,6}[ \t]*/gm, '')
    .replace(/^[ \t]*(?:[-*+]|\d{1,3}[.)])[ \t]+/gm, '')
    .replace(/^\[[ xX]\][ \t]+/gm, '')
    .replace(/^[ \t]*(?:=+|-{2,}|\*{3,}|_{3,})[ \t]*$/gm, '')
}

export function stripMarkdown(input) {
  if (input === null || input === undefined) return ''
  let text = String(input).replace(/\r\n?/g, '\n')
  text = stripCode(text)
  text = stripBlockMarkers(text)
  text = stripInlineMarkup(text)
  return text
}

function normalizeParagraph(paragraph) {
  return paragraph
    .split('\n')
    .map((line) => line.replace(/\s+/g, ' ').trim())
    .filter(Boolean)
    .join(' ')
}

export function firstParagraph(input) {
  const stripped = stripMarkdown(input)
  if (!stripped.trim()) return ''
  const paragraphs = stripped.split(/\n[ \t]*\n+/)
  for (const paragraph of paragraphs) {
    const normalized = normalizeParagraph(paragraph)
    if (normalized) return normalized
  }
  return ''
}

function trimTrailingNoise(text) {
  return text.replace(/[\s*_~`#>|\-—–、，,：:；;]+$/u, '').trim()
}

export function truncateSummary(text, maxLength = DEFAULT_MAX_LENGTH) {
  if (!text) return ''
  if (!Number.isFinite(maxLength) || maxLength <= 0) return text
  const chars = Array.from(text)
  if (chars.length <= maxLength) return text

  let cut = chars.slice(0, maxLength).join('')
  const minBoundary = Math.floor(maxLength * 0.6)

  let boundary = -1
  const punct = /[。！？.!?；;]/g
  let match
  while ((match = punct.exec(cut)) !== null) {
    boundary = match.index + match[0].length
  }
  if (boundary >= minBoundary) {
    cut = cut.slice(0, boundary)
  } else {
    let space = -1
    for (let i = cut.length - 1; i >= minBoundary; i -= 1) {
      if (/\s/.test(cut[i])) {
        space = i
        break
      }
    }
    if (space > 0) cut = cut.slice(0, space)
  }

  const cleaned = trimTrailingNoise(cut)
  if (!cleaned) return chars.slice(0, maxLength).join('').trim() + ELLIPSIS
  return cleaned + ELLIPSIS
}

export function plainTextSummary(input, maxLength = DEFAULT_MAX_LENGTH) {
  const paragraph = firstParagraph(input)
  if (!paragraph) return ''
  return truncateSummary(paragraph, maxLength)
}

const CJK_RE = /[\u3400-\u9fff\uf900-\ufaff]/

const COLLOQUIAL = [
  [/你(?:可以|能够|可)/g, '可'],
  [/帮你/g, '帮助'],
  [/用来/g, '用于'],
  [/搞定|弄好/g, '完成'],
  [/一下/g, ''],
  [/[啦哦呢呀吧]+(?=[。！？.!?]?$)/gu, ''],
]

export function professionalizeSummary(input) {
  let text = firstParagraph(input)
  if (!text) return ''
  const chinese = CJK_RE.test(text)
  for (const [pattern, replacement] of COLLOQUIAL) {
    text = text.replace(pattern, replacement)
  }
  if (chinese) {
    text = text.replace(/->|=>|→/g, '，')
    text = text.replace(/[!！]+/g, '。')
    text = text.replace(/\s*([，。；：])\s*/g, '$1')
  } else {
    text = text.replace(/\s*(?:->|=>|→)\s*/g, ', ')
    text = text.replace(/！/g, '!')
  }
  text = text.replace(/\s+/g, ' ').trim()
  text = text.replace(/^[，。、；：\s]+/u, '').replace(/[，、；：,;:\s]+$/u, '')
  if (!text) return ''
  if (!/[。！？.!?]$/u.test(text)) text += chinese ? '。' : '.'
  return text
}

export function sceneSummary(input, maxLength = DEFAULT_MAX_LENGTH) {
  const text = professionalizeSummary(input)
  if (!text) return ''
  return truncateSummary(text, maxLength)
}