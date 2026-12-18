import { Fragment, type ReactNode } from "react";

const ENTITIES: Record<string, string> = { amp: "&", lt: "<", gt: ">", quot: '"', apos: "'", nbsp: " " };

/** Decode the HTML entities an escaped server string may contain (text only, no markup). */
export function decodeEntities(s: string): string {
  return s.replace(/&(#x[0-9a-f]+|#\d+|[a-z]+);/gi, (m, code: string) => {
    if (code[0] === "#") {
      const n = code[1] === "x" || code[1] === "X" ? parseInt(code.slice(2), 16) : parseInt(code.slice(1), 10);
      return Number.isFinite(n) && n > 0 && n < 0x110000 ? String.fromCodePoint(n) : m;
    }
    return ENTITIES[code.toLowerCase()] ?? m;
  });
}

/**
 * Parse a search snippet into text + <mark> segments. The server escapes everything except
 * <mark>…</mark>; we still never inject HTML — anything that isn't a mark tag renders as text.
 */
export function parseSnippet(snippet: string): { text: string; mark: boolean }[] {
  const out: { text: string; mark: boolean }[] = [];
  const re = /<mark>([\s\S]*?)<\/mark>/gi;
  let last = 0;
  let m: RegExpExecArray | null;
  while ((m = re.exec(snippet))) {
    if (m.index > last) out.push({ text: decodeEntities(snippet.slice(last, m.index)), mark: false });
    out.push({ text: decodeEntities(m[1]), mark: true });
    last = m.index + m[0].length;
  }
  if (last < snippet.length) out.push({ text: decodeEntities(snippet.slice(last)), mark: false });
  // Stray tags (shouldn't happen) are shown literally, never interpreted.
  return out.filter((s) => s.text);
}

export function Snippet({ html, className }: { html: string; className?: string }): ReactNode {
  return (
    <p className={className ?? "snippet"}>
      {parseSnippet(html).map((seg, i) =>
        seg.mark ? <mark key={i}>{seg.text}</mark> : <Fragment key={i}>{seg.text}</Fragment>,
      )}
    </p>
  );
}
