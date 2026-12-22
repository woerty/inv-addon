import { lazy, Suspense, type ComponentType } from "react";
import { BrowserRouter, Navigate, Route, Routes, useLocation } from "react-router-dom";
import { NotificationProvider } from "./components/NotificationProvider";
import { RefreshProvider } from "./components/RefreshProvider";
import { ConfirmProvider } from "./components/common/ConfirmProvider";
import LoadingState from "./components/common/LoadingState";
import AppShell from "./components/layout/AppShell";
import PicnicGate from "./components/picnic/PicnicGate";
import InventoryPage from "./pages/InventoryPage";
import TodayPage from "./pages/TodayPage";
import { REDIRECTS, SCAN_PATH } from "./routes";

// The start page and the stock list ship in the main bundle; every other page
// (charts, barcode decoder, markdown, Picnic) loads on first visit.
const StockAnalysisPage = lazy(() => import("./pages/StockAnalysisPage"));
const PlannerPage = lazy(() => import("./pages/PlannerPage"));
const DishesPage = lazy(() => import("./pages/DishesPage"));
const RecipesPage = lazy(() => import("./pages/RecipesPage"));
const NeedsPage = lazy(() => import("./pages/einkauf/NeedsPage"));
const CartPage = lazy(() => import("./pages/einkauf/CartPage"));
const SearchPage = lazy(() => import("./pages/einkauf/SearchPage"));
const OffersPage = lazy(() => import("./pages/einkauf/OffersPage"));
const OrdersPage = lazy(() => import("./pages/einkauf/OrdersPage"));
const RestockPage = lazy(() => import("./pages/einkauf/RestockPage"));
const PicnicLoginPage = lazy(() => import("./pages/PicnicLoginPage"));
const MorePage = lazy(() => import("./pages/MorePage"));
const AssistantPage = lazy(() => import("./pages/AssistantPage"));
const CatsPage = lazy(() => import("./pages/CatsPage"));
const PersonsPage = lazy(() => import("./pages/PersonsPage"));
const GroomerPage = lazy(() => import("./pages/GroomerPage"));
const ToolsPage = lazy(() => import("./pages/ToolsPage"));
const ScanPage = lazy(() => import("./pages/ScanPage"));

// The iPad scan station (pages/ScanStationPage.tsx) is disabled for now: no
// route. It brings its own full-screen frame, so its route belongs beside
// the AppShell, not into it.

/** A page at its path. The key makes a tap show at once, with a spinner while
 *  the page's code is on its way; without it the old page would stay. */
const page = (path: string, Page: ComponentType) => (
  <Route
    path={path}
    element={
      <Suspense key={path} fallback={<LoadingState />}>
        <Page />
      </Suspense>
    }
  />
);

/** An address from before the areas. It keeps its query and leaves no entry
 *  in the history, so "back" doesn't land on it again. */
const Moved = ({ to }: { to: string }) => {
  const { search, hash, state } = useLocation();
  // The Picnic page had one address for all its tabs; "orders" came as state.
  const orders = (state as { tab?: string } | null)?.tab === "orders";
  const pathname = orders ? "/einkauf/bestellungen" : to;
  return <Navigate to={{ pathname, search, hash }} replace />;
};

const App = () => {
  // Detect HA ingress base path from document.baseURI
  const basePath = document.baseURI
    ? new URL(document.baseURI).pathname.replace(/\/$/, "")
    : "";

  return (
    <BrowserRouter basename={basePath}>
      <NotificationProvider>
        <RefreshProvider>
          <ConfirmProvider>
            <Routes>
              <Route element={<AppShell />}>
                {page("/", TodayPage)}
                {page("/vorrat", InventoryPage)}
                {page("/vorrat/auswertung", StockAnalysisPage)}
                {page("/essen", PlannerPage)}
                {page("/essen/gerichte", DishesPage)}
                {page("/essen/ideen", RecipesPage)}
                {page("/einkauf", NeedsPage)}
                <Route element={<PicnicGate />}>
                  {page("/einkauf/warenkorb", CartPage)}
                  {page("/einkauf/suchen", SearchPage)}
                  {page("/einkauf/angebote", OffersPage)}
                  {page("/einkauf/bestellungen", OrdersPage)}
                  {page("/einkauf/nachkauf", RestockPage)}
                </Route>
                {page("/einkauf/anmelden", PicnicLoginPage)}
                {page("/mehr", MorePage)}
                {page("/assistent", AssistantPage)}
                {page("/katzen", CatsPage)}
                {page("/personen", PersonsPage)}
                {page("/pflege", GroomerPage)}
                {page("/werkzeuge", ToolsPage)}
                {page(SCAN_PATH, ScanPage)}
              </Route>
              {Object.entries(REDIRECTS).map(([from, to]) => (
                <Route key={from} path={from} element={<Moved to={to} />} />
              ))}
              <Route path="*" element={<Navigate to="/" replace />} />
            </Routes>
          </ConfirmProvider>
        </RefreshProvider>
      </NotificationProvider>
    </BrowserRouter>
  );
};

export default App;
