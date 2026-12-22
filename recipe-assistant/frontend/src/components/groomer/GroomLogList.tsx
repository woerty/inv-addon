import type { ReactElement } from "react";
import { Box, Button, Chip, CircularProgress, Typography } from "@mui/material";
import AutoFixHighIcon from "@mui/icons-material/AutoFixHigh";
import CategoryIcon from "@mui/icons-material/Category";
import CompareArrowsIcon from "@mui/icons-material/CompareArrows";
import DriveFileRenameOutlineIcon from "@mui/icons-material/DriveFileRenameOutline";
import LinkIcon from "@mui/icons-material/Link";
import RefreshIcon from "@mui/icons-material/Refresh";
import RestaurantMenuIcon from "@mui/icons-material/RestaurantMenu";
import WarningAmberIcon from "@mui/icons-material/WarningAmber";
import type { GroomLogAction, GroomLogEntry } from "../../types";
import { timeAgo } from "../../utils/format";

/** One icon per kind of change; an unknown kind gets the groomer's own. */
const KIND_ICONS: Record<string, ReactElement> = {
  entry_dish: <RestaurantMenuIcon fontSize="small" />,
  ingredient_link: <LinkIcon fontSize="small" />,
  equivalent: <CompareArrowsIcon fontSize="small" />,
  inventory_name: <DriveFileRenameOutlineIcon fontSize="small" />,
  inventory_categories: <CategoryIcon fontSize="small" />,
};

const statusChip = (entry: GroomLogEntry) => {
  switch (entry.status) {
    case "suggested":
      return <Chip size="small" variant="outlined" color="info" label="Vorschlag" />;
    case "applied":
      return entry.unsure ? (
        <Chip size="small" variant="outlined" color="warning" label="bitte prüfen" />
      ) : null;
    case "undone":
      return <Chip size="small" variant="outlined" label="zurückgenommen" />;
    case "dismissed":
      return <Chip size="small" variant="outlined" label="verworfen" />;
    default:
      return null;
  }
};

/** The buttons an entry offers, the confirming one last. */
const actionsFor = (entry: GroomLogEntry): { action: GroomLogAction; label: string; main?: boolean }[] => {
  if (entry.status === "suggested") {
    return [
      { action: "dismiss", label: "Verwerfen" },
      ...(entry.can_accept ? [{ action: "accept" as const, label: "Übernehmen", main: true }] : []),
    ];
  }
  return [
    ...(entry.can_undo ? [{ action: "undo" as const, label: "Rückgängig" }] : []),
    ...(entry.status === "applied" && entry.can_accept
      ? [{ action: "accept" as const, label: "Passt", main: true }]
      : []),
  ];
};

const LogRow = ({
  entry,
  busy,
  onAction,
}: {
  entry: GroomLogEntry;
  busy: boolean;
  onAction: (action: GroomLogAction) => void;
}) => {
  // Undone and dismissed entries changed nothing (any more): drawn quieter.
  const settled = entry.status === "undone" || entry.status === "dismissed";
  const actions = actionsFor(entry);
  return (
    <Box sx={{ display: "flex", gap: 1.5, py: 1.5, borderBottom: 1, borderColor: "divider" }}>
      <Box
        sx={{
          width: 34,
          height: 34,
          mt: 0.25,
          borderRadius: "50%",
          bgcolor: "action.hover",
          color: settled ? "text.disabled" : "primary.main",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          flexShrink: 0,
        }}
        aria-hidden
      >
        {KIND_ICONS[entry.kind] ?? <AutoFixHighIcon fontSize="small" />}
      </Box>
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Typography
          variant="body2"
          color={settled ? "text.secondary" : "text.primary"}
          sx={{ fontWeight: 600, overflowWrap: "anywhere" }}
        >
          {entry.summary}
        </Typography>
        {entry.reason && (
          <Typography
            variant="caption"
            color="text.secondary"
            component="div"
            sx={{ overflowWrap: "anywhere", mt: 0.25 }}
          >
            {entry.reason}
          </Typography>
        )}
        <Box sx={{ display: "flex", alignItems: "center", flexWrap: "wrap", columnGap: 1, rowGap: 0.5, mt: 0.75 }}>
          <Typography
            variant="caption"
            color="text.secondary"
            title={new Date(entry.created_at).toLocaleString("de-DE")}
          >
            {timeAgo(entry.created_at)}
          </Typography>
          {statusChip(entry)}
          {actions.length > 0 && (
            <Box sx={{ display: "flex", gap: 0.5, ml: "auto" }}>
              {actions.map(({ action, label, main }) => (
                <Button
                  key={action}
                  size="small"
                  variant={main ? "outlined" : "text"}
                  color={main ? "success" : "inherit"}
                  disabled={busy}
                  onClick={() => onAction(action)}
                >
                  {label}
                </Button>
              ))}
            </Box>
          )}
        </Box>
      </Box>
    </Box>
  );
};

/** The groomer's log, newest first, with undo / accept / dismiss per entry. */
const GroomLogList = ({
  entries,
  loading,
  emptyText,
  error,
  onRetry,
  busy,
  onAction,
  hasMore,
  loadingMore,
  onLoadMore,
}: {
  entries: GroomLogEntry[];
  loading: boolean;
  emptyText: string;
  /** The newest read failed: said instead of the empty text, above older rows. */
  error: string | null;
  onRetry: () => void;
  /** Entries with an action under way. */
  busy: ReadonlySet<number>;
  onAction: (entry: GroomLogEntry, action: GroomLogAction) => void;
  hasMore: boolean;
  loadingMore: boolean;
  onLoadMore: () => void;
}) => {
  if (loading) {
    return (
      <Box sx={{ display: "flex", justifyContent: "center", py: 4 }}>
        <CircularProgress size={28} />
      </Box>
    );
  }
  const failed = error ? (
    <Box sx={{ display: "flex", gap: 1.25, alignItems: "flex-start", flexWrap: "wrap", py: 1.5 }}>
      <WarningAmberIcon color="warning" sx={{ mt: 0.25 }} />
      <Box sx={{ flex: "1 1 200px", minWidth: 0 }}>
        <Typography variant="body2" sx={{ fontWeight: 600 }}>
          {entries.length > 0
            ? "Die Liste ließ sich nicht neu laden, hier steht der letzte Stand."
            : "Die Liste ließ sich nicht laden."}
        </Typography>
        <Typography variant="caption" color="text.secondary" component="div" sx={{ overflowWrap: "anywhere" }}>
          {error}
        </Typography>
      </Box>
      <Button size="small" variant="outlined" onClick={onRetry} startIcon={<RefreshIcon />}>
        Erneut versuchen
      </Button>
    </Box>
  ) : null;
  if (entries.length === 0) {
    return (
      failed ?? (
        <Typography color="text.secondary" sx={{ py: 3, textAlign: "center" }}>
          {emptyText}
        </Typography>
      )
    );
  }
  return (
    <Box>
      {failed}
      {entries.map((entry) => (
        <LogRow
          key={entry.id}
          entry={entry}
          busy={busy.has(entry.id)}
          onAction={(action) => onAction(entry, action)}
        />
      ))}
      {hasMore && (
        <Box sx={{ display: "flex", justifyContent: "center", pt: 1.5 }}>
          <Button
            onClick={onLoadMore}
            disabled={loadingMore}
            startIcon={loadingMore ? <CircularProgress size={16} /> : undefined}
          >
            Mehr laden
          </Button>
        </Box>
      )}
    </Box>
  );
};

export default GroomLogList;
