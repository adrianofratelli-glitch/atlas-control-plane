// Identifica esta aba do navegador para as ações que esperam aprovação.
export function sessionId() {
  try {
    const previous = sessionStorage.getItem('torre.assistantSession')
    if (previous) return previous
    const value = crypto.randomUUID().replaceAll('-', '')
    sessionStorage.setItem('torre.assistantSession', value)
    return value
  } catch { return crypto.randomUUID().replaceAll('-', '') }
}
