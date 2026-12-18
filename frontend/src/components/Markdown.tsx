import { lazy, Suspense } from "react";

// react-markdown + KaTeX are most of the bundle: load them in their own chunk so the shell paints first.
const MarkdownImpl = lazy(() => import("./MarkdownImpl"));

interface Props {
  children: string | null | undefined;
  className?: string;
  inline?: boolean;
}

/** Markdown with GFM and $…$ / $$…$$ math. Shows the plain text until the renderer has loaded. */
export function Markdown(props: Props) {
  if (!props.children) return null;
  const cls = `md${props.inline ? " md-inline" : ""}${props.className ? ` ${props.className}` : ""}`;
  return (
    <Suspense fallback={<div className={`${cls} md-loading`}>{props.children}</div>}>
      <MarkdownImpl {...props} />
    </Suspense>
  );
}
