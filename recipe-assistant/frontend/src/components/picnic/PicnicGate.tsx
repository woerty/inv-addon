import { useState } from "react";
import { Button } from "@mui/material";
import CloudOffIcon from "@mui/icons-material/CloudOff";
import LoginIcon from "@mui/icons-material/Login";
import StorefrontIcon from "@mui/icons-material/Storefront";
import { Link, Outlet } from "react-router-dom";
import { usePicnicStatus } from "../../hooks/usePicnic";
import { usePicnicPendingOrders } from "../../hooks/usePicnicOrders";
import EmptyState from "../common/EmptyState";
import LoadingState from "../common/LoadingState";
import PageBody from "../layout/PageBody";
import { useRegisterRefresh } from "../RefreshProvider";

const Shop = () => {
  // The cart is reloaded by the frame; open orders show on most of these pages.
  const { refetch } = usePicnicPendingOrders();
  useRegisterRefresh(refetch);
  return <Outlet />;
};

/** Around the pages that need Picnic: shows them, or says what is missing. */
const PicnicGate = () => {
  const { status, failed, loading, refetch } = usePicnicStatus();
  const [trying, setTrying] = useState(false);
  const retry = async () => {
    setTrying(true);
    await refetch();
    setTrying(false);
  };
  if (loading) return <LoadingState />;
  if (status?.enabled) return <Shop />;
  return (
    <PageBody>
      {failed ? (
        <EmptyState
          icon={<CloudOffIcon />}
          title="Der Picnic-Status ließ sich nicht lesen"
          text="Ob Picnic eingerichtet und angemeldet ist, ist deshalb gerade nicht bekannt."
          action={
            <Button variant="contained" onClick={retry} disabled={trying} sx={{ minHeight: 44 }}>
              {trying ? "Einen Moment …" : "Erneut versuchen"}
            </Button>
          }
        />
      ) : status?.needs_login ? (
        <EmptyState
          icon={<LoginIcon />}
          title="Picnic ist nicht angemeldet"
          text="Warenkorb, Suche, Angebote, Bestellungen und Nachkauf brauchen die Anmeldung bei Picnic."
          action={
            <Button variant="contained" component={Link} to="/einkauf/anmelden" sx={{ minHeight: 44 }}>
              Bei Picnic anmelden
            </Button>
          }
        />
      ) : (
        <EmptyState
          icon={<StorefrontIcon />}
          title="Picnic ist nicht eingerichtet"
          text="E-Mail-Adresse und Passwort des Picnic-Kontos gehören in die Optionen des Add-ons in Home Assistant."
        />
      )}
    </PageBody>
  );
};

export default PicnicGate;
