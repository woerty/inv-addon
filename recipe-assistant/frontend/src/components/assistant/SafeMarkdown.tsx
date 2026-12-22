import { memo } from "react";
import { Box } from "@mui/material";
import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";

const PLUGINS = [remarkGfm];
const NOT_SHOWN = ["img"];

const components: Components = {
  a: ({ children }) => <span>{children}</span>,
  // Wider than a phone: the table scrolls, not the page.
  table: ({ children }) => (
    <Box sx={{ overflowX: "auto", my: 1.5 }}>
      <table>{children}</table>
    </Box>
  ),
};

/** What Claude writes. It may have read a stranger's words (a product, a recipe), so
 *  nothing in it loads anything or leads anywhere: no pictures, and links are only text. */
const SafeMarkdown = memo(({ text }: { text: string }) => (
  <Box
    sx={{
      lineHeight: 1.55,
      overflowWrap: "anywhere",
      "& > :first-of-type": { mt: 0 },
      "& > :last-child": { mb: 0 },
      "& p": { my: 1.25 },
      "& ul, & ol": { my: 1.25, pl: 3 },
      "& li": { my: 0.5 },
      "& h1, & h2, & h3, & h4": { fontSize: "1.05rem", fontWeight: 700, mt: 2, mb: 0.75 },
      "& table": { borderCollapse: "collapse", fontSize: "0.9rem", overflowWrap: "normal" },
      "& th, & td": { textAlign: "left", verticalAlign: "top", py: 0.75, pr: 2, borderBottom: 1, borderColor: "divider" },
      "& code": { bgcolor: "background.tile", borderRadius: 0.5, px: 0.5, fontSize: "0.9em" },
      "& pre": { bgcolor: "background.tile", borderRadius: 1, p: 1.5, overflowX: "auto" },
      "& pre code": { p: 0 },
      "& hr": { border: 0, borderTop: 1, borderColor: "divider", my: 2 },
      "& blockquote": { m: 0, pl: 1.5, borderLeft: 3, borderColor: "divider", color: "text.secondary" },
    }}
  >
    <ReactMarkdown remarkPlugins={PLUGINS} disallowedElements={NOT_SHOWN} unwrapDisallowed components={components}>
      {text}
    </ReactMarkdown>
  </Box>
));

export default SafeMarkdown;
