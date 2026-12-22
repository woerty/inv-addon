import { useRef, useState, type ReactNode } from "react";
import { Box, Button, CircularProgress, Typography, type ButtonProps } from "@mui/material";
import FileDownloadIcon from "@mui/icons-material/FileDownload";
import FileUploadIcon from "@mui/icons-material/FileUpload";
import ImageSearchIcon from "@mui/icons-material/ImageSearch";
import PrintIcon from "@mui/icons-material/Print";
import RefreshIcon from "@mui/icons-material/Refresh";
import { backfillImages, barcodeSheetUrl, exportData, importData, relookupAllUnknown } from "../api/client";
import ErrorState from "../components/common/ErrorState";
import SectionCard from "../components/common/SectionCard";
import PageBody from "../components/layout/PageBody";
import { useNotification } from "../components/NotificationProvider";
import { useRegisterRefresh } from "../components/RefreshProvider";
import { useInventory } from "../hooks/useInventory";
import { mayFillCart } from "../hooks/usePicnicCart";
import { errorText } from "../utils/format";

type ToolId = "export" | "import" | "unknown" | "images";

const Tool = ({ title, text, children }: { title: string; text: string; children: ReactNode }) => (
  <SectionCard title={title}>
    <Typography variant="body2" sx={{ mb: 1.5 }}>
      {text}
    </Typography>
    {children}
  </SectionCard>
);

const ToolButton = ({ busy = false, startIcon, disabled, ...props }: ButtonProps & { busy?: boolean }) => (
  <Button
    variant="outlined"
    startIcon={busy ? <CircularProgress size={18} color="inherit" /> : startIcon}
    disabled={busy || disabled}
    sx={{ minHeight: 44 }}
    {...props}
  />
);

/** What is needed now and then for the whole stock. */
const ToolsPage = () => {
  const { items, loading, error, refetch } = useInventory();
  const { notify } = useNotification();
  const [busy, setBusy] = useState<ToolId | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  useRegisterRefresh(refetch);

  const unknown = items.filter((item) => item.name === "Unbekanntes Produkt").length;
  const withoutImage = items.filter((item) => !item.image_url).length;
  const known = !loading && !error;

  /** Runs a tool; its failure is told with `failure` in front. */
  const run = async (tool: ToolId, action: () => Promise<void>, failure?: string) => {
    setBusy(tool);
    try {
      await action();
    } catch (e) {
      notify(errorText(e, failure), "error");
    } finally {
      setBusy(null);
    }
  };

  const handleExport = () =>
    run(
      "export",
      async () => {
        const url = URL.createObjectURL(await exportData());
        const link = document.createElement("a");
        link.href = url;
        link.download = `inventar-backup-${new Date().toISOString().slice(0, 10)}.json`;
        link.click();
        URL.revokeObjectURL(url);
        notify("Export heruntergeladen", "success");
      },
      "Export fehlgeschlagen"
    );

  const handleImport = async (file: File | undefined) => {
    if (!file) return;
    await run(
      "import",
      async () => {
        // The backend checks the restock rule of every imported item.
        const result = await mayFillCart(importData(file));
        notify(result.message, "success");
        void refetch();
      },
      "Import fehlgeschlagen"
    );
    if (fileInputRef.current) fileInputRef.current.value = ""; // the same file may be chosen again
  };

  const handleRelookupAll = () =>
    run("unknown", async () => {
      const result = await relookupAllUnknown();
      notify(result.message, result.updated > 0 ? "success" : "info");
      if (result.updated > 0) void refetch();
    });

  const handleBackfillImages = () =>
    run("images", async () => {
      const result = await backfillImages();
      const d = result.diagnostics;
      const detail = d
        ? ` Bei Picnic gefunden: ${d.gtin_hit ?? 0} von ${d.inv_total ?? 0} Artikeln, davon ${d.search_match ?? 0} mit Bild. Bei OpenFoodFacts: ${d.off_hit ?? 0}. Fehler: ${d.gtin_err ?? 0}.`
        : "";
      notify(result.message + detail, result.updated > 0 ? "success" : "info");
      if (result.updated > 0) void refetch();
    });

  return (
    <PageBody>
      {error && (
        <Box sx={{ mb: 2 }}>
          <ErrorState message={error} onRetry={refetch} />
        </Box>
      )}
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: { xs: "minmax(0, 1fr)", md: "repeat(2, minmax(0, 1fr))" },
          gap: 2,
        }}
      >
        <Tool
          title="Export"
          text="Speichert alle Artikel mit Menge, Lagerort und Ablaufdatum sowie die Personen als Datei auf diesem Gerät."
        >
          <ToolButton startIcon={<FileDownloadIcon />} busy={busy === "export"} onClick={handleExport}>
            Export
          </ToolButton>
        </Tool>

        <Tool
          title="Import"
          text="Liest eine Export-Datei ein: Artikel und Personen, die es schon gibt, bekommen den Stand aus der Datei, neue kommen dazu, gelöscht wird nichts."
        >
          <ToolButton
            startIcon={<FileUploadIcon />}
            busy={busy === "import"}
            onClick={() => fileInputRef.current?.click()}
          >
            Import
          </ToolButton>
          <input
            ref={fileInputRef}
            type="file"
            accept=".json"
            hidden
            onChange={(e) => handleImport(e.target.files?.[0])}
          />
        </Tool>

        <Tool
          title="Barcode-Blatt"
          text="Ein PDF zum Ausdrucken und Abscannen mit den Barcodes aller Artikel, bei denen „Aufs Barcode-Blatt“ eingeschaltet ist."
        >
          <Button
            variant="outlined"
            startIcon={<PrintIcon />}
            component="a"
            href={barcodeSheetUrl()}
            target="_blank"
            rel="noopener"
            sx={{ minHeight: 44 }}
          >
            Barcode-Blatt herunterladen
          </Button>
        </Tool>

        <Tool
          title="Unbekannte nachschlagen"
          text={
            known && unknown === 0
              ? "Sucht Namen für Artikel, die „Unbekanntes Produkt“ heißen. Zurzeit gibt es keine."
              : "Sucht in den Barcode-Datenbanken noch einmal nach Namen für Artikel, die „Unbekanntes Produkt“ heißen."
          }
        >
          <ToolButton
            startIcon={<RefreshIcon />}
            busy={busy === "unknown"}
            disabled={known && unknown === 0}
            onClick={handleRelookupAll}
          >
            {unknown > 0 ? `Unbekannte nachschlagen (${unknown})` : "Unbekannte nachschlagen"}
          </ToolButton>
        </Tool>

        <Tool
          title="Bilder nachschlagen"
          text={
            known && withoutImage === 0
              ? "Sucht Bilder für den Bestand. Zurzeit hat jeder Artikel eins."
              : "Fragt jeden Artikel im Bestand einzeln bei Picnic und OpenFoodFacts nach einem Bild. Das dauert, und so viele Anfragen auf einmal mag Picnic nicht – also nur selten benutzen."
          }
        >
          <ToolButton
            startIcon={<ImageSearchIcon />}
            busy={busy === "images"}
            disabled={known && withoutImage === 0}
            onClick={handleBackfillImages}
          >
            Bilder nachschlagen
          </ToolButton>
        </Tool>
      </Box>
    </PageBody>
  );
};

export default ToolsPage;
