// Where everything in the app is: the areas of the navigation, their tabs,
// the pages under "Mehr" and the addresses pages had before. Which component
// a path shows stands in App.tsx.
import type { ReactNode } from "react";
import AutoAwesomeIcon from "@mui/icons-material/AutoAwesome";
import AutoFixHighIcon from "@mui/icons-material/AutoFixHigh";
import HandymanIcon from "@mui/icons-material/Handyman";
import InventoryIcon from "@mui/icons-material/Inventory2";
import MoreHorizIcon from "@mui/icons-material/MoreHoriz";
import PeopleIcon from "@mui/icons-material/People";
import PetsIcon from "@mui/icons-material/Pets";
import RestaurantIcon from "@mui/icons-material/Restaurant";
import ShoppingCartIcon from "@mui/icons-material/ShoppingCart";
import TodayIcon from "@mui/icons-material/Today";
import type { NavBadges } from "./hooks/useNavBadges";

export interface Area {
  id: "heute" | "vorrat" | "essen" | "einkauf" | "mehr";
  label: string;
  icon: ReactNode;
  path: string;
  /** Shown under the top bar; each is a page of its own. */
  tabs?: { label: string; path: string }[];
  badge?: keyof NavBadges;
}

export interface MoreItem {
  label: string;
  icon: ReactNode;
  path: string;
  /** What the page is for, on the page "Mehr". */
  text: string;
  badge?: keyof NavBadges;
  /** Used so often that the rail shows it right below the start page. */
  first?: boolean;
}

/** The targets of the navigation, in order. */
export const AREAS: Area[] = [
  { id: "heute", label: "Heute", icon: <TodayIcon />, path: "/" },
  {
    id: "vorrat",
    label: "Vorrat",
    icon: <InventoryIcon />,
    path: "/vorrat",
    tabs: [
      { label: "Bestand", path: "/vorrat" },
      { label: "Auswertung", path: "/vorrat/auswertung" },
    ],
  },
  {
    id: "essen",
    label: "Essen",
    icon: <RestaurantIcon />,
    path: "/essen",
    tabs: [
      { label: "Wochenplan", path: "/essen" },
      { label: "Gerichte", path: "/essen/gerichte" },
      { label: "Ideen", path: "/essen/ideen" },
    ],
  },
  {
    id: "einkauf",
    label: "Einkauf",
    icon: <ShoppingCartIcon />,
    path: "/einkauf",
    badge: "cart",
    tabs: [
      { label: "Bedarf", path: "/einkauf" },
      { label: "Warenkorb", path: "/einkauf/warenkorb" },
      { label: "Suchen", path: "/einkauf/suchen" },
      { label: "Angebote", path: "/einkauf/angebote" },
      { label: "Bestellungen", path: "/einkauf/bestellungen" },
      { label: "Nachkauf", path: "/einkauf/nachkauf" },
    ],
  },
  { id: "mehr", label: "Mehr", icon: <MoreHorizIcon />, path: "/mehr", badge: "groomer" },
];

/** The pages under "Mehr": listed there, and directly in the rail on wide screens. */
export const MORE_ITEMS: MoreItem[] = [
  {
    label: "Assistent",
    icon: <AutoAwesomeIcon />,
    path: "/assistent",
    text: "Fragen zu Vorrat, Plan, Picnic und Katzen",
    first: true,
  },
  { label: "Katzen", icon: <PetsIcon />, path: "/katzen", text: "Fütterungen eintragen und nachsehen" },
  { label: "Personen", icon: <PeopleIcon />, path: "/personen", text: "Wer mitisst, und was wem schmeckt" },
  {
    label: "Pflege",
    icon: <AutoFixHighIcon />,
    path: "/pflege",
    text: "Was die App von selbst aufgeräumt hat, und was zu prüfen ist",
    badge: "groomer",
  },
  { label: "Werkzeuge", icon: <HandymanIcon />, path: "/werkzeuge", text: "Export, Import, Barcode-Blatt, Nachschlagen" },
];

/** Fills the screen: no navigation, a button to close it instead. */
export const SCAN_PATH = "/scannen";

/** Addresses from before the areas; bookmarks and links may still use them. */
export const REDIRECTS: Record<string, string> = {
  "/dashboard": "/vorrat/auswertung",
  "/inventory": "/vorrat",
  "/scan": SCAN_PATH,
  "/planner": "/essen",
  "/recipes": "/essen/ideen",
  "/chat": "/assistent",
  "/essen/chat": "/assistent",
  "/persons": "/personen",
  "/cats": "/katzen",
  "/picnic": "/einkauf/warenkorb",
  "/picnic-login": "/einkauf/anmelden",
  "/tracked-products": "/einkauf/nachkauf",
};

/** "/essen/" is the page "/essen" too. */
export const samePage = (pathname: string, path: string): boolean =>
  (pathname.replace(/\/+$/, "") || "/") === path;

const isWithin = (pathname: string, path: string): boolean =>
  samePage(pathname, path) || (path !== "/" && pathname.startsWith(`${path}/`));

/** The page under "Mehr" that `pathname` belongs to. */
export const moreItemFor = (pathname: string): MoreItem | undefined =>
  MORE_ITEMS.find((item) => isWithin(pathname, item.path));

/** The area `pathname` belongs to, also for its subpages. */
export const areaFor = (pathname: string): Area | undefined =>
  AREAS.find(({ id, path }) => isWithin(pathname, path) || (id === "mehr" && !!moreItemFor(pathname)));

/** What the top bar says. */
export const titleFor = (pathname: string): string =>
  samePage(pathname, SCAN_PATH)
    ? "Scannen"
    : (moreItemFor(pathname) ?? areaFor(pathname))?.label ?? "Recipe Assistant";
