"""Read a bounded, visible progress row, never infer attendance from playback."""
from __future__ import annotations

import re
import unicodedata


# Run on a DOM element containing the visible '학습 진행 상태' label. Text
# nodes are separated so CSS-spaced siblings don't become '완료출석'. Stop at
# the refresh control, before any guidance text. No styling class is required.
READ_PROGRESS_REGION = r"""
element => {
  const compact = text => (text || '').replace(/\s+/g, '');
  const visible = node => {
    if (!node || node.nodeType !== Node.ELEMENT_NODE) return false;
    if (node.closest('[hidden], [aria-hidden="true"]')) return false;
    for (let parent = node; parent; parent = parent.parentElement) {
      if (getComputedStyle(parent).opacity === '0') return false;
    }
    const style = getComputedStyle(node);
    return style.display !== 'none' && style.visibility !== 'hidden'
      && style.visibility !== 'collapse' && style.opacity !== '0'
      && Array.from(node.getClientRects()).some(rect => rect.width > 0 && rect.height > 0);
  };
  if (!visible(element)) return '';
  const read = root => {
    const tokens = [];
    let stopped = false, visited = 0;
    const visit = node => {
      if (stopped || ++visited > 600) return;
      if (node.nodeType === Node.TEXT_NODE) {
        if (visible(node.parentElement)) tokens.push(node.textContent || '');
        return;
      }
      if (node.nodeType !== Node.ELEMENT_NODE || !visible(node)) return;
      if (node.matches('script, style, template, svg, nav, [role="navigation"]')) return;
      if (node.matches('button, a, [role="button"], [role="link"]')
          && /학습상태확인/.test(compact(node.innerText))) {
        tokens.push('학습 상태 확인');
        stopped = true;
        return;
      }
      // Icon-font glyphs are decoration, not an attendance value.
      if (node.tagName === 'I') return;
      for (const child of node.childNodes) visit(child);
    };
    visit(root);
    return visited > 600 ? '' : tokens.join(' ').replace(/\s+/g, ' ').trim();
  };
  let best = '';
  for (let node = element, depth = 0; node && depth < 9; node = node.parentElement, depth++) {
    if (node === document.body || node === document.documentElement) break;
    // Never grow from one status row into a list or another lesson's row.
    const full = compact(node.innerText);
    if ((full.match(/학습진행상태/g) || []).length > 1) break;
    const text = read(node);
    const marker = /학습\s*진행\s*상태/.exec(text);
    if (!marker) continue;
    const tail = text.slice(marker.index);
    // Ignore long help siblings AFTER the button, not the actual value.
    if (tail.length > 700) break;
    best = tail;
    if (/학습\s*상태\s*확인/.test(tail)) return tail;
  }
  return best;
}
"""


def attendance_value(text: str) -> str:
    """Return only fixed status labels suitable for credential-free logging."""
    text = unicodedata.normalize("NFKC", text)
    text = "".join(char for char in text
                   if not char.isspace() and unicodedata.category(char) not in {"Cf", "Co"})
    marker = "학습진행상태"
    if marker not in text:
        return "상태 영역 미확인"
    status = text.split(marker, 1)[1]
    for boundary in ("학습상태확인", "학습완료후", "완료후", "출석확인",
                     "출결현황", "확인하시기"):
        status = status.split(boundary, 1)[0]
    # Negative values win; completion or 100% alone never proves attendance.
    for value in ("미출석", "미인정", "불인정", "미완료", "미수강", "미결", "결석", "지각", "출석예정"):
        if value in status:
            return value
    if status.endswith("출석"):
        prefix = status[:-2]
        prefix = re.sub(r"시간|분|초|완료|진행중|학습중", "", prefix)
        prefix = re.sub(r"[\d\s:：.,()%/\-–—✓✔]", "", prefix)
        if not prefix:
            return "출석"
    if "완료" in status:
        return "완료 표시만 있음(출석 미확인)"
    return "출석 값 판독 불가"
