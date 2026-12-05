import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import ActivityReportChart from "./ActivityReportChart";
import type { Stats } from "./types";
const plugins = [remarkGfm];
export default function MarkdownReport({
  text,
  statistics,
}: {
  text: string;
  statistics?: Stats;
}) {
  return (
    <div className="markdown-report">
      <Markdown
        remarkPlugins={plugins}
        skipHtml
        components={{
          a: ({ href, children }) => (
            <a href={href} target="_blank" rel="noreferrer">
              {children}
            </a>
          ),
          img: () => null,
          pre: ({ node, children }) => {
            const code = node?.children[0];
            if (
              statistics &&
              code?.type === "element" &&
              code.tagName === "code" &&
              Array.isArray(code.properties.className) &&
              code.properties.className.includes("language-seismicx-chart")
            ) {
              const content = code.children[0];
              const kind = content?.type === "text" ? content.value.trim() : "";
              if (kind === "timeline" || kind === "magnitude" || kind === "sources") {
                return <ActivityReportChart kind={kind} stats={statistics} />;
              }
            }
            return <pre>{children}</pre>;
          },
        }}
      >
        {text}
      </Markdown>
    </div>
  );
}
