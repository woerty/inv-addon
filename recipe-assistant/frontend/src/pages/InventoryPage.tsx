import { useCallback, useDeferredValue, useEffect, useMemo, useRef, useState } from "react";
import {
  Box,
  Button,
  IconButton,
  InputAdornment,
  ListItemIcon,
  Menu,
  MenuItem,
  TextField,
  useMediaQuery,
} from "@mui/material";
import { useTheme } from "@mui/material/styles";
import AddIcon from "@mui/icons-material/Add";
import ClearIcon from "@mui/icons-material/Clear";
import HandymanIcon from "@mui/icons-material/Handyman";
import InventoryIcon from "@mui/icons-material/Inventory2";
import LocalGroceryStoreIcon from "@mui/icons-material/LocalGroceryStore";
import MoreVertIcon from "@mui/icons-material/MoreVert";
import SearchIcon from "@mui/icons-material/Search";
import SearchOffIcon from "@mui/icons-material/SearchOff";
import { Link, useSearchParams } from "react-router-dom";
import { getStorageLocations, relookupBarcode } from "../api/client";
import { useConfirm } from "../components/common/ConfirmProvider";
import EmptyState from "../components/common/EmptyState";
import ErrorState from "../components/common/ErrorState";
import LoadingState from "../components/common/LoadingState";
import CustomProductDialog, { type CustomProduct } from "../components/inventory/CustomProductDialog";
import InventoryFilters from "../components/inventory/InventoryFilters";
import InventoryList from "../components/inventory/InventoryList";
import InventoryTable from "../components/inventory/InventoryTable";
import ItemSheet, { type InventoryUpdate } from "../components/inventory/ItemSheet";
import { byText, categoriesOf, isSort, placesOf, viewOf, type RowProps, type View } from "../components/inventory/stock";
import { GuardedLink } from "../components/layout/LeaveGuard";
import PageBody from "../components/layout/PageBody";
import { useNotification } from "../components/NotificationProvider";
import { toISO } from "../components/planner/plannerUtils";
import { useRegisterRefresh } from "../components/RefreshProvider";
import TrackedProductForm from "../components/tracked/TrackedProductForm";
import { isQuantityChanged, useAmounts, useInventory } from "../hooks/useInventory";
import { usePicnicStatus } from "../hooks/usePicnic";
import { usePicnicPendingOrders } from "../hooks/usePicnicOrders";
import { useRead } from "../hooks/useRead";
import { useTrackedProducts } from "../hooks/useTrackedProducts";
import { useNow } from "../hooks/whileVisible";
import { SCAN_PATH } from "../routes";
import type { InventoryItem, TrackedProduct } from "../types";
import { errorText } from "../utils/format";

/** A longer list is shown in steps, so that typing stays quick. */
const WHOLE_LIST = 150;
const STEP = 100;
/** The address follows the search once nobody has typed for this long. */
const TYPING_MS = 300;

/** What is chosen stands in the address: going back and reloading keep it. */
const PARAMS: Record<keyof View, string> = {
  place: "ort",
  category: "kat",
  search: "q",
  sort: "sort",
  hideEmpty: "leere",
};

function useView() {
  const [params, setParams] = useSearchParams();
  const sort = params.get(PARAMS.sort);
  const place = params.get(PARAMS.place) ?? "";
  const category = params.get(PARAMS.category) ?? "";
  const search = params.get(PARAMS.search) ?? "";
  const hideEmpty = params.get(PARAMS.hideEmpty) === "aus";

  const change = useCallback(
    (part: Partial<View>) =>
      setParams(
        (before) => {
          const next = new URLSearchParams(before);
          for (const [key, value] of Object.entries(part)) {
            const text = value === true ? "aus" : value || "";
            if (text && !(key === "sort" && text === "name")) next.set(PARAMS[key as keyof View], text);
            else next.delete(PARAMS[key as keyof View]);
          }
          return next;
        },
        { replace: true }
      ),
    [setParams]
  );

  // The field is ahead of the address while somebody types.
  const [typed, setTyped] = useState(search);
  const written = useRef(search);
  useEffect(() => {
    if (search === written.current) return;
    written.current = search; // changed from elsewhere, e.g. by a tap on "Vorrat"
    setTyped(search);
  }, [search]);
  useEffect(() => {
    if (typed === written.current) return;
    const timer = window.setTimeout(() => {
      written.current = typed;
      change({ search: typed });
    }, TYPING_MS);
    return () => window.clearTimeout(timer);
  }, [typed, change]);

  const shown = useDeferredValue(typed);
  const view = useMemo<View>(
    () => ({ place, category, search: shown, sort: isSort(sort) ? sort : "name", hideEmpty }),
    [place, category, shown, sort, hideEmpty]
  );
  const reset = () => {
    written.current = "";
    setTyped("");
    change({ place: "", category: "", search: "", hideEmpty: false });
  };
  return { view, typed, setTyped, change, reset };
}

/** What is in the house: find it, count it, and everything else about an
 *  article in its sheet. */
const InventoryPage = () => {
  const theme = useTheme();
  const wide = useMediaQuery(theme.breakpoints.up("md"), { noSsr: true });
  const { notify } = useNotification();
  const confirm = useConfirm();
  const today = toISO(useNow());

  const { items, loading, error, refetch, update, delete: deleteItem, createCustom } = useInventory();
  const places = useRead(getStorageLocations);
  const rules = useTrackedProducts();
  const { status: picnic } = usePicnicStatus();
  const { quantityMap } = usePicnicPendingOrders();
  useRegisterRefresh(refetch);

  const { view, typed, setTyped, change, reset } = useView();

  // --- Amounts ---

  const amountFailed = useCallback(
    (_: string, e: unknown) => notify(errorText(e, "Die Menge ließ sich nicht speichern"), "error"),
    [notify]
  );
  const { amounts, change: changeAmount } = useAmounts(update, amountFailed);
  // Amounts from before they were changed in this view; another view, another map.
  const held = useMemo(() => ({ view, amounts: new Map<string, number>() }), [view]).amounts;
  const onAmount = useCallback(
    (item: InventoryItem, amount: number) => {
      if (!held.has(item.barcode)) held.set(item.barcode, item.quantity);
      changeAmount(item.barcode, amount, item.quantity);
    },
    [held, changeAmount]
  );

  // --- What is shown ---

  // A rule covers every barcode of its Picnic product, not just its own. Its
  // stock is counted here: the rules are not read again after each change.
  const byBarcode = useMemo(() => {
    const quantities = new Map(items.map((item) => [item.barcode, item.quantity]));
    const map = new Map<string, { rule: TrackedProduct; onOrder: number }>();
    for (const rule of rules.items) {
      const barcodes = [...new Set([rule.barcode, ...rule.inventory_barcodes])];
      const stock = barcodes.reduce((sum, barcode) => sum + (quantities.get(barcode) ?? 0), 0);
      const current =
        stock === rule.current_quantity
          ? rule
          : { ...rule, current_quantity: stock, below_threshold: stock < rule.min_quantity };
      for (const barcode of barcodes) map.set(barcode, { rule: current, onOrder: quantityMap[rule.picnic_id] ?? 0 });
    }
    return map;
  }, [items, rules.items, quantityMap]);

  const categories = useMemo(() => categoriesOf(items), [items]);
  const usedPlaces = useMemo(() => placesOf(items), [items]);
  const allPlaces = useMemo(
    () => [...new Set([...usedPlaces, ...(places.data ?? []).map(({ name }) => name)])].sort(byText),
    [usedPlaces, places.data]
  );
  const passing = useMemo(() => viewOf(items, view, held), [items, view, held]);

  // Another view starts at its beginning.
  const [steps, setSteps] = useState({ view, shown: STEP });
  const limit = passing.length <= WHOLE_LIST ? passing.length : steps.view === view ? steps.shown : STEP;

  // --- The sheet, and what it does ---

  const [sheet, setSheet] = useState({ barcode: "", opened: 0, open: false });
  const onOpen = useCallback(
    ({ barcode }: InventoryItem) => setSheet(({ opened }) => ({ barcode, opened: opened + 1, open: true })),
    []
  );
  const closeSheet = () => setSheet((before) => ({ ...before, open: false }));
  const inSheet = items.find(({ barcode }) => barcode === sheet.barcode);

  const save = async (item: InventoryItem, changes: InventoryUpdate) => {
    try {
      await update(item.barcode, changes);
      if (changes.storage_location) void places.load();
      notify(`„${changes.name ?? item.name}“ gespeichert`, "success");
      return true;
    } catch (e) {
      if (isQuantityChanged(e)) return errorText(e);
      notify(errorText(e, `„${item.name}“ ließ sich nicht speichern`), "error");
      return false;
    }
  };

  const remove = async (item: InventoryItem) => {
    const sure = await confirm({
      title: "Artikel löschen?",
      text: `„${item.name}“ wird aus dem Vorrat gelöscht. Ist er nur aufgebraucht, reicht die Menge 0.`,
      confirmLabel: "Löschen",
      danger: true,
    });
    if (!sure) return false;
    try {
      await deleteItem(item.barcode);
      notify(`„${item.name}“ gelöscht`, "success");
      return true;
    } catch (e) {
      notify(errorText(e, `„${item.name}“ ließ sich nicht löschen`), "error");
      return false;
    }
  };

  const lookUp = async (item: InventoryItem) => {
    try {
      const { message, updated } = await relookupBarcode(item.barcode);
      notify(message, updated ? "success" : "info");
      if (updated) await refetch();
    } catch (e) {
      notify(errorText(e, "Das Nachschlagen ging nicht"), "error");
    }
  };

  const [ruleForm, setRuleForm] = useState({ open: false, barcode: "" });
  const openRule = useCallback((barcode: string) => setRuleForm({ open: true, barcode }), []);
  // Without Picnic there are no rules. Until that is known they are offered.
  const onRule = picnic?.enabled === false ? undefined : openRule;
  const rule = byBarcode.get(ruleForm.barcode)?.rule;

  const [menu, setMenu] = useState<Element | null>(null);
  const [creating, setCreating] = useState(false);
  const create = async (product: CustomProduct) => {
    try {
      await createCustom(product);
      notify(`„${product.name}“ angelegt`, "success");
      return true;
    } catch (e) {
      notify(errorText(e, `„${product.name}“ ließ sich nicht anlegen`), "error");
      return false;
    }
  };

  const rows: RowProps[] = passing.slice(0, limit).map((item) => {
    const known = byBarcode.get(item.barcode);
    return {
      item,
      amount: amounts.get(item.barcode) ?? item.quantity,
      before: held.get(item.barcode) ?? item.quantity,
      tracked: known?.rule,
      onOrder: known?.onOrder ?? 0,
      today,
      onAmount,
      onOpen,
    };
  });

  return (
    <PageBody>
      <Box sx={{ display: "flex", alignItems: "center", gap: 1, mb: 1 }}>
        <TextField
          fullWidth
          size="small"
          placeholder="Name, Kategorie, Barcode"
          value={typed}
          onChange={(e) => setTyped(e.target.value)}
          slotProps={{
            htmlInput: { "aria-label": "Vorrat durchsuchen", enterKeyHint: "search" },
            input: {
              sx: { minHeight: 44, pr: 0 },
              startAdornment: (
                <InputAdornment position="start">
                  <SearchIcon fontSize="small" />
                </InputAdornment>
              ),
              endAdornment: typed && (
                <IconButton onClick={() => setTyped("")} aria-label="Suche leeren" sx={{ width: 44, height: 44 }}>
                  <ClearIcon fontSize="small" />
                </IconButton>
              ),
            },
          }}
        />
        <Button
          variant="outlined"
          onClick={() => setCreating(true)}
          aria-label="Eigenes Produkt anlegen"
          sx={{ minWidth: 44, minHeight: 44, px: { xs: 0, md: 2 }, gap: 1, flexShrink: 0 }}
        >
          <AddIcon />
          <Box component="span" sx={{ display: { xs: "none", md: "inline" } }}>
            Eigenes Produkt
          </Box>
        </Button>
        <IconButton
          aria-label="Weitere Aktionen"
          aria-haspopup="menu"
          aria-expanded={menu !== null}
          onClick={(e) => setMenu(e.currentTarget)}
          sx={{ width: 44, height: 44, mr: { xs: -1, md: 0 } }}
        >
          <MoreVertIcon />
        </IconButton>
        <Menu anchorEl={menu} open={menu !== null} onClose={() => setMenu(null)} onClick={() => setMenu(null)}>
          {picnic?.enabled && (
            <MenuItem component={GuardedLink} to="/einkauf/bestellungen" sx={{ minHeight: 48 }}>
              <ListItemIcon>
                <LocalGroceryStoreIcon fontSize="small" />
              </ListItemIcon>
              Lieferung einbuchen
            </MenuItem>
          )}
          <MenuItem component={GuardedLink} to="/werkzeuge" sx={{ minHeight: 48 }}>
            <ListItemIcon>
              <HandymanIcon fontSize="small" />
            </ListItemIcon>
            Werkzeuge
          </MenuItem>
        </Menu>
      </Box>

      {/* With articles on screen: they are older than asked for. */}
      {error && (
        <Box sx={{ my: 2 }}>
          <ErrorState message={error} onRetry={refetch} />
        </Box>
      )}
      {items.length === 0 ? (
        !error &&
        (loading ? (
          <LoadingState />
        ) : (
          <EmptyState
            icon={<InventoryIcon />}
            title="Der Vorrat ist leer"
            text="Was gescannt oder angelegt wird, steht hier."
            action={
              <Button variant="contained" component={Link} to={SCAN_PATH} sx={{ minHeight: 44 }}>
                Scannen
              </Button>
            }
          />
        ))
      ) : (
        <>
          <InventoryFilters
            view={view}
            places={usedPlaces}
            categories={categories}
            count={passing.length}
            onChange={change}
          />
          {passing.length === 0 ? (
            <EmptyState
              icon={<SearchOffIcon />}
              title="Kein Artikel passt dazu"
              action={
                <Button variant="outlined" onClick={reset} sx={{ minHeight: 44 }}>
                  Filter zurücksetzen
                </Button>
              }
            />
          ) : wide ? (
            <InventoryTable rows={rows} sort={view.sort} onSort={(sort) => change({ sort })} onRule={onRule} />
          ) : (
            <InventoryList rows={rows} />
          )}
          {limit < passing.length && (
            <Box sx={{ display: "flex", justifyContent: "center", mt: 2 }}>
              <Button
                variant="outlined"
                onClick={() => setSteps({ view, shown: limit + STEP })}
                sx={{ minHeight: 44 }}
              >
                Weitere anzeigen ({passing.length - limit})
              </Button>
            </Box>
          )}
        </>
      )}

      {inSheet && (
        <ItemSheet
          key={sheet.opened}
          open={sheet.open}
          item={inSheet}
          amount={amounts.get(inSheet.barcode) ?? inSheet.quantity}
          tracked={byBarcode.get(inSheet.barcode)?.rule}
          onOrder={byBarcode.get(inSheet.barcode)?.onOrder ?? 0}
          today={today}
          categories={categories}
          places={allPlaces}
          onClose={closeSheet}
          onSave={save}
          onDelete={remove}
          onLookUp={lookUp}
          onRule={onRule}
        />
      )}
      <CustomProductDialog
        open={creating}
        categories={categories}
        places={allPlaces}
        onClose={() => setCreating(false)}
        onCreate={create}
      />
      <TrackedProductForm
        open={ruleForm.open}
        mode={rule ? "edit" : "create"}
        initialBarcode={ruleForm.barcode}
        existing={rule}
        onClose={() => setRuleForm((before) => ({ ...before, open: false }))}
        onSubmitCreate={async (data) => {
          await rules.create(data);
          notify("Nachkauf-Regel angelegt", "success");
        }}
        onSubmitUpdate={async (barcode, data) => {
          await rules.update(barcode, data);
          notify("Nachkauf-Regel geändert", "success");
        }}
      />
    </PageBody>
  );
};

export default InventoryPage;
