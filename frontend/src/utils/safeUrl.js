/**
 * Allow only http: and https: URLs for external links to prevent javascript: XSS.
 * Returns the validated URL string or null when unsafe/invalid.
 */
export function safeExternalUrl(raw) {
  if (typeof raw !== 'string') return null
  const trimmed = raw.trim()
  if (!trimmed) return null
  try {
    const parsed = new URL(trimmed)
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
      return parsed.href
    }
    return null
  } catch {
    return null
  }
}
