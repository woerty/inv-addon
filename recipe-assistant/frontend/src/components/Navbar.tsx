import { useState, type ReactNode } from "react";
import {
  AppBar,
  Badge,
  Box,
  Drawer,
  IconButton,
  List,
  ListItemButton,
  ListItemIcon,
  ListItemText,
  Toolbar,
  Typography,
} from "@mui/material";
import MenuIcon from "@mui/icons-material/Menu";
import RefreshIcon from "@mui/icons-material/Refresh";
import DashboardIcon from "@mui/icons-material/Dashboard";
import InventoryIcon from "@mui/icons-material/Inventory2";
import QrCodeScannerIcon from "@mui/icons-material/QrCodeScanner";
import RestaurantIcon from "@mui/icons-material/Restaurant";
import CalendarMonthIcon from "@mui/icons-material/CalendarMonth";
import ChatIcon from "@mui/icons-material/Chat";
import PeopleIcon from "@mui/icons-material/People";
import PetsIcon from "@mui/icons-material/Pets";
import StorefrontIcon from "@mui/icons-material/Storefront";
import LoginIcon from "@mui/icons-material/Login";
import AutoFixHighIcon from "@mui/icons-material/AutoFixHigh";
import { useNavigate, useLocation } from "react-router-dom";
import { usePicnicStatus } from "../hooks/usePicnic";
import { useGroomerBadge } from "../hooks/useGroomer";
import { useRefresh } from "./RefreshProvider";

interface NavItem {
  path: string;
  label: string;
  icon: ReactNode;
  /** Count shown on the icon; 0 or none hides it. */
  badge?: number;
}

const NAV_ITEMS: NavItem[] = [
  { path: "/", label: "Inventar", icon: <InventoryIcon /> },
  { path: "/dashboard", label: "Dashboard", icon: <DashboardIcon /> },
  { path: "/scan", label: "Scannen", icon: <QrCodeScannerIcon /> },
  { path: "/planner", label: "Wochenplan", icon: <CalendarMonthIcon /> },
  { path: "/recipes", label: "Rezepte", icon: <RestaurantIcon /> },
  { path: "/pflege", label: "Pflege", icon: <AutoFixHighIcon /> },
  { path: "/chat", label: "Chat", icon: <ChatIcon /> },
  { path: "/persons", label: "Personen", icon: <PeopleIcon /> },
  { path: "/cats", label: "Katzen", icon: <PetsIcon /> },
];

const Navbar = () => {
  const [drawerOpen, setDrawerOpen] = useState(false);
  const navigate = useNavigate();
  const location = useLocation();
  const { status } = usePicnicStatus();
  const { refreshAll, refreshing, canRefresh } = useRefresh();
  // Groomer entries that wait for a person.
  const groomer = useGroomerBadge();

  const navItems: NavItem[] = [
    ...NAV_ITEMS.map((item) => (item.path === "/pflege" ? { ...item, badge: groomer.open } : item)),
    ...(status?.enabled
      ? [
          { path: "/picnic", label: "Picnic", icon: <StorefrontIcon /> },
        ]
      : status?.needs_login
      ? [
          { path: "/picnic-login", label: "Picnic Login", icon: <LoginIcon /> },
        ]
      : []),
  ];

  const handleNav = (path: string) => {
    navigate(path);
    setDrawerOpen(false);
  };

  return (
    <>
      <AppBar
        position="static"
        elevation={0}
        sx={{ bgcolor: "background.paper", color: "text.primary", borderBottom: 1, borderColor: "divider" }}
      >
        <Toolbar>
          <IconButton
            color="inherit"
            edge="start"
            onClick={() => {
              setDrawerOpen(true);
              groomer.refresh();
            }}
            sx={{ mr: 2 }}
          >
            <MenuIcon />
          </IconButton>
          <InventoryIcon sx={{ mr: 1, color: "primary.main" }} />
          <Typography variant="h6" sx={{ flexGrow: 1, fontWeight: 700 }}>
            Recipe Assistant
          </Typography>
          <IconButton
            color="inherit"
            edge="end"
            onClick={() => refreshAll()}
            disabled={!canRefresh || refreshing}
            title="Daten aktualisieren"
            sx={{
              "@keyframes navbar-spin": {
                from: { transform: "rotate(0deg)" },
                to: { transform: "rotate(360deg)" },
              },
              ...(refreshing && {
                "& svg": { animation: "navbar-spin 0.8s linear infinite" },
              }),
            }}
          >
            <RefreshIcon />
          </IconButton>
        </Toolbar>
      </AppBar>

      <Drawer
        anchor="left"
        open={drawerOpen}
        onClose={() => setDrawerOpen(false)}
      >
        <Box sx={{ width: 260, bgcolor: "background.default", height: "100%" }}>
          <Box sx={(theme) => ({ p: 2, background: `linear-gradient(135deg, ${theme.palette.primary.dark} 0%, ${theme.palette.primary.main} 100%)` })}>
            <Typography variant="h6" sx={{ color: "white", fontWeight: 700 }}>
              Recipe Assistant
            </Typography>
          </Box>
          <List sx={{ pt: 1 }}>
            {navItems.map((item) => (
              <ListItemButton
                key={item.path}
                selected={location.pathname === item.path}
                onClick={() => handleNav(item.path)}
                sx={{
                  mx: 1,
                  borderRadius: 2,
                  mb: 0.5,
                  "&.Mui-selected": {
                    bgcolor: "action.selected",
                    color: "primary.main",
                    "& .MuiListItemIcon-root": { color: "primary.main" },
                  },
                }}
              >
                <ListItemIcon>
                  <Badge badgeContent={item.badge} color="warning" max={99}>
                    {item.icon}
                  </Badge>
                </ListItemIcon>
                <ListItemText primary={item.label} />
              </ListItemButton>
            ))}
          </List>
        </Box>
      </Drawer>
    </>
  );
};

export default Navbar;
