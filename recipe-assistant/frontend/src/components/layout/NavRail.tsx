import { Box, Divider } from "@mui/material";
import { useLocation } from "react-router-dom";
import { useNavBadges } from "../../hooks/useNavBadges";
import { AREAS, areaFor, MORE_ITEMS, moreItemFor, type Area, type MoreItem } from "../../routes";
import NavTarget from "./NavTarget";

/** From `md`: the areas at the left edge, below them the pages of "Mehr". */
const NavRail = () => {
  const { pathname } = useLocation();
  const badges = useNavBadges();
  const area = areaFor(pathname);
  const moreItem = moreItemFor(pathname);
  const areaTarget = ({ id, label, icon, path, badge }: Area) => (
    <NavTarget
      key={id}
      to={path}
      label={label}
      icon={icon}
      // A page of "Mehr" has its own target, with its own counter.
      active={id === area?.id && !moreItem}
      badge={id === "mehr" ? undefined : badge}
      badges={badges}
    />
  );
  const moreTarget = ({ label, icon, path, badge }: MoreItem) => (
    <NavTarget
      key={path}
      to={path}
      label={label}
      icon={icon}
      active={path === moreItem?.path}
      badge={badge}
      badges={badges}
    />
  );
  return (
    <Box
      component="nav"
      aria-label="Hauptnavigation"
      sx={{
        display: { xs: "none", md: "flex" },
        flexDirection: "column",
        gap: 0.5,
        flexShrink: 0,
        width: 88,
        height: "100vh",
        position: "sticky",
        top: 0,
        overflowY: "auto",
        // The page reaches under the status bar and the home strip (index.html).
        pt: "calc(env(safe-area-inset-top, 0px) + 8px)",
        pb: "calc(env(safe-area-inset-bottom, 0px) + 8px)",
        bgcolor: "background.paper",
        borderRight: 1,
        borderColor: "divider",
        "& > *": { flexShrink: 0 },
      }}
    >
      {AREAS.slice(0, 1).map(areaTarget)}
      {MORE_ITEMS.filter(({ first }) => first).map(moreTarget)}
      {AREAS.slice(1).map(areaTarget)}
      <Divider sx={{ my: 0.5, mx: 2 }} />
      {MORE_ITEMS.filter(({ first }) => !first).map(moreTarget)}
    </Box>
  );
};

export default NavRail;
