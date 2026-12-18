const ROOT = '/api/v1';

function headers(token, write) {
  return {
    Authorization: `Bearer ${token}`,
    ...(write && { 'Content-Type': 'application/json', 'X-Request-ID': crypto.randomUUID() }),
  };
}

async function checked(response) {
  if (response.ok) return response;
  const payload = await response.json().catch(() => ({}));
  throw new Error(payload.error?.message || `请求失败（${response.status}）`);
}

export async function request(token, path, body) {
  const response = await checked(await fetch(`${ROOT}${path}`, {
    method: body ? 'POST' : 'GET', headers: headers(token, Boolean(body)),
    body: body ? JSON.stringify(body) : undefined,
  }));
  return response.json();
}

export async function stream(token, path, body, receive, signal) {
  const response = await checked(await fetch(`${ROOT}${path}`, {
    method: 'POST', headers: headers(token, true), body: JSON.stringify(body), signal,
  }));
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = '';
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += value;
      const frames = buffer.split('\n\n');
      buffer = frames.pop();
      for (const frame of frames) {
        const name = frame.match(/^event: (.+)$/m)?.[1];
        const data = frame.match(/^data: (.+)$/m)?.[1];
        if (name && data) receive(name, JSON.parse(data));
      }
    }
  } finally {
    reader.releaseLock();
  }
}

export function tokenRole(token) {
  try { return JSON.parse(atob(token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/'))).role; }
  catch { return null; }
}
