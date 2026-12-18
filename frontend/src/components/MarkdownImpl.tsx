import "katex/dist/katex.min.css";
import { memo } from "react";
import ReactMarkdown, { type Components } from "react-markdown";
import rehypeKatex from "rehype-katex";
import remarkGfm from "remark-gfm";
import remarkMath from "remark-math";

const remarkPlugins = [remarkGfm, remarkMath];
const rehypePlugins: Parameters<typeof ReactMarkdown>[0]["rehypePlugins"] = [
  [rehypeKatex, { throwOnError: false, strict: "ignore", output: "htmlAndMathml" }],
];

const components: Components = {
  // External links open in a new tab; raw HTML in the source is never rendered (react-markdown default).
  a: ({ href, children, node: _node, ...rest }) => {
    const external = !!href && /^https?:\/\//.test(href);
    return (
      <a href={href} {...rest} {...(external ? { target: "_blank", rel: "noopener noreferrer" } : {})}>
        {children}
      </a>
    );
  },
  img: ({ src, alt }) => (
    // Images from model output are shown as links rather than loaded inline.
    <a href={typeof src === "string" ? src : undefined} target="_blank" rel="noopener noreferrer">
      {alt || "image"}
    </a>
  ),
};

/** Markdown with GFM tables/lists and $…$ / $$…$$ math (KaTeX). Loaded lazily via ./Markdown. */
const MarkdownImpl = memo(function MarkdownImpl({
  children,
  className,
  inline = false,
}: {
  children: string | null | undefined;
  className?: string;
  inline?: boolean;
}) {
  if (!children) return null;
  const cls = `md${inline ? " md-inline" : ""}${className ? ` ${className}` : ""}`;
  return (
    <div className={cls}>
      <ReactMarkdown remarkPlugins={remarkPlugins} rehypePlugins={rehypePlugins} components={components}>
        {children}
      </ReactMarkdown>
    </div>
  );
});

export default MarkdownImpl;
