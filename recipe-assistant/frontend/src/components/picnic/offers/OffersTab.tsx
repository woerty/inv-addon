import { useMemo, useState } from "react";
import { Box, InputAdornment, TextField, Typography } from "@mui/material";
import SearchIcon from "@mui/icons-material/Search";
import { usePicnicOffers } from "../../../hooks/usePicnicOffers";
import { useRegisterRefresh } from "../../RefreshProvider";
import EmptyState from "../../common/EmptyState";
import ErrorState from "../../common/ErrorState";
import LoadingState from "../../common/LoadingState";
import ProductGrid from "../ProductGrid";

/** Picnic's current offers. */
export default function OffersTab() {
  const { offers, loading, error, refetch } = usePicnicOffers();
  const [filter, setFilter] = useState("");
  useRegisterRefresh(refetch);

  const visible = useMemo(() => {
    const q = filter.trim().toLowerCase();
    return q ? offers.filter(o => o.name.toLowerCase().includes(q)) : offers;
  }, [offers, filter]);

  if (loading) return <LoadingState />;
  if (error) return <ErrorState message={error} onRetry={refetch} />;
  if (offers.length === 0) return <EmptyState title="Gerade gibt es keine Angebote" />;

  return (
    <>
      <Box sx={{ display: "flex", alignItems: "center", gap: 2, mb: 2 }}>
        <TextField
          type="search"
          placeholder="Angebote filtern"
          value={filter}
          onChange={e => setFilter(e.target.value)}
          sx={{ flex: 1, maxWidth: 480, "& .MuiInputBase-root": { height: 48 } }}
          slotProps={{
            htmlInput: { "aria-label": "Angebote filtern" },
            input: { startAdornment: <InputAdornment position="start"><SearchIcon /></InputAdornment> },
          }}
        />
        <Typography variant="body2" color="text.secondary" sx={{ flexShrink: 0 }}>
          {visible.length === 1 ? "1 Angebot" : `${visible.length} Angebote`}
        </Typography>
      </Box>
      {visible.length > 0 ? <ProductGrid products={visible} /> : <EmptyState title="Kein Angebot passt dazu" />}
    </>
  );
}
