import { Box, Tooltip } from "@mui/material";

/** A person as a coloured dot with the initial. */
const PersonDot = ({ name, color, size = 18 }: { name: string; color: string; size?: number }) => (
  <Tooltip title={name}>
    <Box
      component="span"
      sx={{
        width: size,
        height: size,
        borderRadius: "50%",
        bgcolor: color,
        color: "background.default",
        fontSize: size * 0.6,
        fontWeight: 700,
        lineHeight: 1,
        display: "inline-flex",
        alignItems: "center",
        justifyContent: "center",
        flexShrink: 0,
      }}
    >
      {name.trim().charAt(0).toUpperCase()}
    </Box>
  </Tooltip>
);

export default PersonDot;
