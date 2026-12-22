import { useState } from "react";
import { Box } from "@mui/material";
import { useNavigate } from "react-router-dom";
import { FULL_PAGE } from "../../components/common/ActionBar";
import PageBody from "../../components/layout/PageBody";
import CartTab from "../../components/picnic/cart/CartTab";
import ProductDialogs from "../../components/picnic/ProductDialogs";
import { usePicnicCart } from "../../hooks/usePicnicCart";
import { useTrackedProducts } from "../../hooks/useTrackedProducts";

/** The Picnic cart: look over, choose the delivery, order. */
const CartPage = () => {
  const { cart, loading, error, changing, filling, revision, refetch, add, remove, clear } = usePicnicCart();
  const { create } = useTrackedProducts();
  const navigate = useNavigate();
  const [detailId, setDetailId] = useState<string | null>(null);

  return (
    <PageBody>
      <Box sx={FULL_PAGE}>
        <CartTab
          cart={cart}
          loading={loading}
          loadError={error}
          changing={changing}
          filling={filling}
          revision={revision}
          onReload={refetch}
          onAdd={add}
          onRemove={remove}
          onClear={clear}
          onProductClick={setDetailId}
          onOrderPlaced={() => navigate("/einkauf/bestellungen")}
        />
      </Box>
      <ProductDialogs picnicId={detailId} onClose={() => setDetailId(null)} onCreateRule={create} />
    </PageBody>
  );
};

export default CartPage;
