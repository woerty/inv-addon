import { useState, type ReactNode } from "react";
import {
  Box,
  Button,
  Chip,
  CircularProgress,
  Paper,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import AutoFixHighIcon from "@mui/icons-material/AutoFixHigh";
import PowerSettingsNewIcon from "@mui/icons-material/PowerSettingsNew";
import RefreshIcon from "@mui/icons-material/Refresh";
import WarningAmberIcon from "@mui/icons-material/WarningAmber";
import GroomLogList from "../components/groomer/GroomLogList";
import { useRegisterRefresh } from "../components/RefreshProvider";
import { useGroomer } from "../hooks/useGroomer";
import type { GroomerStatus } from "../types";
import { timeAgo } from "../utils/format";

/** Backlog keys (identifiers) in run order, with what waits there. */
const BACKLOG: { key: string; one: string; many: string }[] = [
  // Rows still called „Unbekanntes Produkt“: named from the catalog or a barcode lookup.
  { key: "unknown", one: "Artikel noch ohne Namen", many: "Artikel noch ohne Namen" },
  // Plan entries that are only a title: they get a saved or a new dish.
  { key: "entries", one: "Eintrag noch ohne Gericht", many: "Einträge noch ohne Gericht" },
  // Ingredient names still "new": they get a Picnic product and packs.
  { key: "ingredients", one: "Zutat noch nicht zugeordnet", many: "Zutaten noch nicht zugeordnet" },
  // Stock that counts towards no Picnic product and was never checked for an equal one.
  { key: "equivalents", one: "Artikel noch ohne Picnic-Abgleich", many: "Artikel noch ohne Picnic-Abgleich" },
  // Rows the tidy step has not seen: category and, where unusable, name.
  { key: "inventory", one: "Artikel noch nicht durchgesehen", many: "Artikel noch nicht durchgesehen" },
];

/** Where the head sentence starts: icon column (24 px) plus gap (10 px). */
const TEXT_INDENT = "34px";

/** A small line under the head sentence, with an icon in front. */
const Note = ({ icon, children }: { icon: ReactNode; children: ReactNode }) => (
  <Box sx={{ display: "flex", gap: 0.75, alignItems: "flex-start", mt: 0.75 }}>
    <Box sx={{ display: "flex", pt: "1px", flexShrink: 0 }}>{icon}</Box>
    <Typography variant="body2" sx={{ overflowWrap: "anywhere" }}>
      {children}
    </Typography>
  </Box>
);

/** Where the groomer stands, in one sentence, and what is left for it to do. */
const StatusCard = ({
  status: known,
  error,
  starting,
  onRun,
  onRetry,
}: {
  status: GroomerStatus | null;
  /** The newest status read failed: the card says so instead of an old state. */
  error: string | null;
  starting: boolean;
  onRun: () => void;
  onRetry: () => Promise<void>;
}) => {
  const [retrying, setRetrying] = useState(false);
  const status = error ? null : known;
  const last = status?.last_run ?? null;
  const running = !!status && status.enabled && (status.running || (last !== null && last.finished_at === null));
  const finished = !!status?.enabled && !running && last?.finished_at ? last : null;

  let icon: ReactNode = <AutoFixHighIcon color="primary" />;
  let headline = "";
  let since = "";
  if (error) {
    icon = <WarningAmberIcon color="warning" />;
    headline = "Der Stand der Pflege ließ sich nicht lesen.";
    since = error;
  } else if (!status) {
    icon = <CircularProgress size={22} />;
  } else if (!status.enabled) {
    icon = <PowerSettingsNewIcon sx={{ color: "text.secondary" }} />;
    headline = "In den Add-on-Optionen abgeschaltet";
  } else if (running) {
    icon = <CircularProgress size={22} />;
    headline = "Pflege läuft …";
  } else if (!finished?.finished_at) {
    headline = "Seit dem Start des Add-ons noch nicht gepflegt";
  } else if (finished.error) {
    // The sentence already says what to do (e.g. the missing key).
    icon = <WarningAmberIcon color="warning" />;
    headline = finished.error;
    since = `Letzter Lauf: ${timeAgo(finished.finished_at)}`;
  } else {
    headline = `Zuletzt gepflegt ${timeAgo(finished.finished_at)}`;
  }

  // Task errors are information: the groomer goes on by itself.
  const taskErrors = finished
    ? [...new Set(Object.values(finished.tasks).map((t) => t.error))].filter(
        (error): error is string => !!error && error !== finished.error
      )
    : [];
  const backlog = status?.backlog ?? {};
  // A run leaves Picnic alone after many searches, also one started by hand.
  const sparingPicnic =
    !!finished?.picnic_waiting && (backlog.ingredients ?? 0) + (backlog.equivalents ?? 0) > 0;
  const chips = BACKLOG.flatMap(({ key, one, many }) => {
    const count = backlog[key] ?? 0;
    return count > 0 ? [`${count} ${count === 1 ? one : many}`] : [];
  });

  return (
    <Paper variant="outlined" sx={{ p: 2, mb: 2.5 }}>
      <Box sx={{ display: "flex", gap: 1.5, alignItems: "flex-start", flexWrap: "wrap" }}>
        <Box sx={{ display: "flex", gap: 1.25, flex: "1 1 260px", minWidth: 0 }}>
          <Box sx={{ display: "flex", width: 24, justifyContent: "center", pt: 0.25, flexShrink: 0 }}>
            {icon}
          </Box>
          <Box sx={{ minWidth: 0 }}>
            <Typography variant="subtitle1" sx={{ fontWeight: 600, lineHeight: 1.4, overflowWrap: "anywhere" }}>
              {headline}
            </Typography>
            {since && (
              <Typography variant="body2" color="text.secondary" sx={{ overflowWrap: "anywhere" }}>
                {since}
              </Typography>
            )}
          </Box>
        </Box>
        {error ? (
          <Button
            variant="outlined"
            onClick={async () => {
              setRetrying(true);
              await onRetry();
              setRetrying(false);
            }}
            disabled={retrying}
            startIcon={retrying ? <CircularProgress size={16} color="inherit" /> : <RefreshIcon />}
            sx={{ flexShrink: 0, ml: { xs: TEXT_INDENT, sm: 0 } }}
          >
            Erneut versuchen
          </Button>
        ) : (
          <Button
            variant="contained"
            onClick={onRun}
            disabled={!status?.enabled || running || starting}
            startIcon={running || starting ? <CircularProgress size={16} color="inherit" /> : <AutoFixHighIcon />}
            sx={{ flexShrink: 0, ml: { xs: TEXT_INDENT, sm: 0 } }}
          >
            {running ? "Läuft …" : "Jetzt pflegen"}
          </Button>
        )}
      </Box>

      {(chips.length > 0 || taskErrors.length > 0 || sparingPicnic) && (
        <Box sx={{ pl: TEXT_INDENT, mt: 1.25 }}>
          {chips.length > 0 && (
            <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.75, alignItems: "center" }}>
              {chips.map((label) => (
                <Chip key={label} size="small" variant="outlined" label={label} />
              ))}
            </Box>
          )}
          {sparingPicnic && (
            <Typography variant="body2" color="text.secondary" sx={{ mt: 0.75 }}>
              Picnic wird geschont, der Rest folgt von selbst.
            </Typography>
          )}
          {taskErrors.map((error) => (
            <Note key={error} icon={<WarningAmberIcon color="warning" sx={{ fontSize: 18 }} />}>
              {error}
            </Note>
          ))}
        </Box>
      )}
    </Paper>
  );
};

/** What the groomer did by itself, what it asks to check, and taking it back. */
const GroomerPage = () => {
  const groomer = useGroomer();
  const { status, view } = groomer;
  useRegisterRefresh(groomer.refresh);

  return (
    <Box sx={{ p: { xs: 1, sm: 2 } }}>
      <Paper sx={{ p: { xs: 1.5, sm: 2.5 }, maxWidth: 960, mx: "auto" }}>
        <Typography variant="h4" gutterBottom>
          Pflege
        </Typography>
        <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
          Die Pflege sucht von selbst Picnic-Produkte zu Zutaten, macht aus Einträgen im Wochenplan
          Gerichte und räumt das Inventar auf. Was sie getan hat, lässt sich hier prüfen und
          zurücknehmen.
        </Typography>

        <StatusCard
          status={status}
          error={groomer.statusError}
          starting={groomer.starting}
          onRun={groomer.runNow}
          onRetry={groomer.retryStatus}
        />

        <ToggleButtonGroup
          exclusive
          size="small"
          value={view}
          onChange={(_, next) => next !== null && groomer.setView(next)}
          sx={{ mb: 0.5 }}
        >
          <ToggleButton value="open">
            {status ? `Zu prüfen (${status.open})` : "Zu prüfen"}
          </ToggleButton>
          <ToggleButton value="all">Alles</ToggleButton>
        </ToggleButtonGroup>

        <GroomLogList
          entries={groomer.entries}
          loading={groomer.loading}
          emptyText={view === "open" ? "Nichts zu prüfen." : "Noch keine Einträge."}
          error={groomer.listError}
          onRetry={groomer.retryList}
          busy={groomer.busy}
          onAction={groomer.act}
          hasMore={groomer.hasMore}
          loadingMore={groomer.loadingMore}
          onLoadMore={groomer.loadMore}
        />
      </Paper>
    </Box>
  );
};

export default GroomerPage;
