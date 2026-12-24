// Character diff for short passages (longest common subsequence on code points).
export function diffChars(a, b) {
  const A = Array.from(a || ''), B = Array.from(b || '');
  let head = 0, tail = 0;
  while (head < A.length && head < B.length && A[head] === B[head]) head += 1;
  while (tail < A.length - head && tail < B.length - head && A[A.length - 1 - tail] === B[B.length - 1 - tail]) tail += 1;
  const x = A.slice(head, A.length - tail), y = B.slice(head, B.length - tail);
  const out = [];
  const push = (op, text) => {
    if (!text) return;
    const last = out[out.length - 1];
    if (last && last.op === op) last.text += text; else out.push({ op, text });
  };
  push('same', A.slice(0, head).join(''));
  if (x.length * y.length > 250000 || !x.length || !y.length) {
    push('del', x.join('')); push('ins', y.join(''));
  } else {
    const w = y.length + 1, L = new Uint16Array((x.length + 1) * w);
    for (let i = x.length - 1; i >= 0; i -= 1) for (let j = y.length - 1; j >= 0; j -= 1) L[i * w + j] = x[i] === y[j] ? L[(i + 1) * w + j + 1] + 1 : Math.max(L[(i + 1) * w + j], L[i * w + j + 1]);
    let i = 0, j = 0;
    while (i < x.length || j < y.length) {
      if (i < x.length && j < y.length && x[i] === y[j]) { push('same', x[i]); i += 1; j += 1; }
      else if (i < x.length && (j >= y.length || L[(i + 1) * w + j] >= L[i * w + j + 1])) { push('del', x[i]); i += 1; }
      else { push('ins', y[j]); j += 1; }
    }
  }
  push('same', A.slice(A.length - tail).join(''));
  return out;
}
