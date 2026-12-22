import { useEffect, useMemo, useState } from "react";
import { Box } from "@mui/material";
import { getPicnicStock } from "../../api/client";
import { usePicnicCart } from "../../hooks/usePicnicCart";
import { usePicnicPendingOrders } from "../../hooks/usePicnicOrders";
import { useTrackedProducts } from "../../hooks/useTrackedProducts";
import { cartCounts } from "../../utils/cart";
import ProductDialogs from "./ProductDialogs";
import ProductTile, { type TileProduct } from "./ProductTile";
import QuantityChips from "./QuantityChips";

/** Products to look at, with what the household has of them already; a tap
 *  opens one. Two columns on a phone. */
const ProductGrid = ({ products }: { products: TileProduct[] }) => {
  const { cart } = usePicnicCart();
  const { quantityMap: onOrder } = usePicnicPendingOrders();
  const { items: rules, create } = useTrackedProducts();
  const [openId, setOpenId] = useState<string | null>(null);
  const [stock, setStock] = useState<Record<string, number>>({});

  const inCart = useMemo(() => cartCounts(cart), [cart]);
  const withRule = useMemo(() => new Set(rules.map((rule) => rule.picnic_id)), [rules]);

  useEffect(() => {
    let stale = false;
    // Without an answer the chip is missing, nothing else.
    getPicnicStock(products.map((product) => product.picnic_id)).then(
      (known) => !stale && setStock(known),
      () => undefined
    );
    return () => {
      stale = true;
    };
  }, [products]);

  return (
    <>
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: {
            xs: "repeat(2, minmax(0, 1fr))",
            sm: "repeat(3, minmax(0, 1fr))",
            md: "repeat(4, minmax(0, 1fr))",
            lg: "repeat(5, minmax(0, 1fr))",
          },
          gap: 1.5,
        }}
      >
        {products.map((product) => (
          <ProductTile
            key={product.picnic_id}
            product={product}
            hasRule={withRule.has(product.picnic_id)}
            onClick={setOpenId}
          >
            <QuantityChips
              inCart={inCart[product.picnic_id]}
              onOrder={onOrder[product.picnic_id]}
              inInventory={stock[product.picnic_id]}
            />
          </ProductTile>
        ))}
      </Box>
      <ProductDialogs picnicId={openId} onClose={() => setOpenId(null)} onCreateRule={create} />
    </>
  );
};

export default ProductGrid;
