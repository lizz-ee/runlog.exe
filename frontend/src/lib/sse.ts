interface StreamMessage {
  text?: string
  error?: string
}

/** Read complete SSE events even when UTF-8 characters or JSON span network reads. */
export async function readTextEvents(response: Response, onText: (text: string) => void): Promise<void> {
  if (!response.ok) throw new Error(`Request failed (${response.status})`)
  if (!response.body) throw new Error('The response did not contain a stream')

  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''

  function dispatch(event: string) {
    const payload = event.split('\n')
      .filter(line => line.startsWith('data:'))
      .map(line => line.slice(5).trimStart())
      .join('\n')
    if (!payload || payload === '[DONE]') return
    const message: StreamMessage = JSON.parse(payload)
    if (message.error) throw new Error(message.error)
    if (message.text) onText(message.text)
  }

  try {
    while (true) {
      const { done, value } = await reader.read()
      buffer += decoder.decode(value, { stream: !done })
      buffer = buffer.replace(/\r\n/g, '\n')
      let boundary = buffer.indexOf('\n\n')
      while (boundary >= 0) {
        dispatch(buffer.slice(0, boundary))
        buffer = buffer.slice(boundary + 2)
        boundary = buffer.indexOf('\n\n')
      }
      if (done) break
    }
    if (buffer.trim()) dispatch(buffer)
  } finally {
    await reader.cancel().catch(() => {})
    reader.releaseLock()
  }
}
