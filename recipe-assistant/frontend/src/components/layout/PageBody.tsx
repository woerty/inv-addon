import type { ReactNode } from "react";
import { Box } from "@mui/material";

type Props = {
  children: ReactNode;
  /** Use the whole width (the week plan) instead of at most 1200 px. */
  wide?: boolean;
};

/** The frame of every page: the room around it and its greatest width. The
 *  title stands in the top bar. */
const PageBody = ({ children, wide = false }: Props) => (
  <Box sx={{ p: { xs: 2, md: 3 }, ...(!wide && { maxWidth: 1200, mx: "auto" }) }}>{children}</Box>
);

export default PageBody;
