import type { ReactNode } from "react";
import { Badge, Box, ButtonBase, Typography } from "@mui/material";
import { alpha } from "@mui/material/styles";
import type { NavBadges } from "../../hooks/useNavBadges";
import { GuardedLink } from "./LeaveGuard";

/** What a counter means, read out after the target's name. */
const BADGE_TEXTS: Record<keyof NavBadges, (count: number) => string> = {
  cart: (count) => `${count} Artikel im Warenkorb`,
  groomer: (count) => (count === 1 ? "1 offener Pflege-Punkt" : `${count} offene Pflege-Punkte`),
};

type Props = {
  to: string;
  label: string;
  icon: ReactNode;
  active: boolean;
  badge?: keyof NavBadges;
  badges: NavBadges;
};

/** One target of the navigation, icon over name: the same in the bar at the
 *  bottom and in the rail. */
const NavTarget = ({ to, label, icon, active, badge, badges }: Props) => {
  const count = badge ? badges[badge] : 0;
  return (
    <ButtonBase
      component={GuardedLink}
      to={to}
      aria-current={active ? "page" : undefined}
      aria-label={badge && count > 0 ? `${label}, ${BADGE_TEXTS[badge](count)}` : undefined}
      sx={{
        flexDirection: "column",
        width: "100%",
        minWidth: 0,
        minHeight: 56,
        color: active ? "primary.main" : "text.secondary",
        "&:hover": { color: active ? "primary.main" : "text.primary" },
        "&.Mui-focusVisible": { outline: "2px solid", outlineColor: "primary.main", outlineOffset: -2 },
      }}
    >
      <Box
        sx={{
          px: 2,
          py: 0.25,
          borderRadius: 4,
          lineHeight: 0,
          bgcolor: (theme) => (active ? alpha(theme.palette.primary.main, 0.16) : "transparent"),
        }}
      >
        {/* Beside the icon, not over it, and inside the bar. */}
        <Badge
          badgeContent={count || null} // a hidden 0 would still be read out
          max={99}
          color={badge === "groomer" ? "warning" : "primary"}
          sx={{ "& .MuiBadge-badge": { top: 4, right: -8 } }}
        >
          {icon}
        </Badge>
      </Box>
      <Typography variant="caption" noWrap sx={{ maxWidth: "100%", mt: 0.25, fontWeight: active ? 700 : 500, lineHeight: 1.4 }}>
        {label}
      </Typography>
    </ButtonBase>
  );
};

export default NavTarget;
