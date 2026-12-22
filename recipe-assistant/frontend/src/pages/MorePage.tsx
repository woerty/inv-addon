import { Badge, List, ListItem, ListItemButton, ListItemIcon, ListItemText, Paper } from "@mui/material";
import ChevronRightIcon from "@mui/icons-material/ChevronRight";
import { Link } from "react-router-dom";
import PageBody from "../components/layout/PageBody";
import { useNavBadges } from "../hooks/useNavBadges";
import { MORE_ITEMS } from "../routes";

/** The pages that have no target of their own at the bottom of a phone. */
const MorePage = () => {
  const badges = useNavBadges();
  return (
    <PageBody>
      <Paper variant="outlined" sx={{ borderRadius: 2, overflow: "hidden" }}>
        <List disablePadding>
          {MORE_ITEMS.map(({ label, icon, path, text, badge }, index) => (
            <ListItem key={path} disablePadding divider={index < MORE_ITEMS.length - 1}>
              <ListItemButton component={Link} to={path} sx={{ py: 1.25 }}>
                <ListItemIcon sx={{ minWidth: 48 }}>
                  <Badge badgeContent={(badge && badges[badge]) || null} max={99} color="warning">
                    {icon}
                  </Badge>
                </ListItemIcon>
                <ListItemText primary={label} secondary={text} />
                <ChevronRightIcon sx={{ ml: 1, color: "text.secondary" }} />
              </ListItemButton>
            </ListItem>
          ))}
        </List>
      </Paper>
    </PageBody>
  );
};

export default MorePage;
