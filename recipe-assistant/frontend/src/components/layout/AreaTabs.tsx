import { Tab, Tabs } from "@mui/material";
import { useLocation } from "react-router-dom";
import { tabSearch } from "../../hooks/tabSearch";
import { samePage, type Area } from "../../routes";
import { GuardedLink } from "./LeaveGuard";

/** The pages of an area. Too many for a phone's width: they scroll sideways. */
const AreaTabs = ({ area }: { area: Area }) => {
  const { pathname } = useLocation();
  const { tabs = [] } = area;
  const kept = tabSearch.use();
  const current = tabs.find((tab) => samePage(pathname, tab.path))?.path;
  return (
    <Tabs
      component="nav"
      aria-label={`Seiten in ${area.label}`}
      // A page without a tab of its own (the Picnic login) marks none.
      value={current ?? false}
      variant="scrollable"
      scrollButtons={false}
      sx={{ px: { md: 1 }, "& .MuiTab-root:first-of-type": { ml: { xs: 0.5, md: 0 } } }}
    >
      {tabs.map(({ label, path }) => (
        <Tab
          key={path}
          value={path}
          label={label}
          component={GuardedLink}
          to={{ pathname: path, search: kept[path] }}
          aria-current={path === current ? "page" : undefined}
          // Narrow on a phone: the next tab shows at the edge, so it's clear they scroll.
          sx={{ textTransform: "none", minWidth: { xs: 44, md: 90 }, px: { xs: 1.5, md: 2 } }}
        />
      ))}
    </Tabs>
  );
};

export default AreaTabs;
