import { useState } from "react";
import { usePicnicCart } from "../../hooks/usePicnicCart";
import type { PicnicSearchResult, TrackedProductCreate } from "../../types";
import { cartCounts } from "../../utils/cart";
import { useNotification } from "../NotificationProvider";
import TrackedProductForm from "../tracked/TrackedProductForm";
import ProductDetailModal from "./store/ProductDetailModal";

type Props = {
  /** The product to show; null closes the dialog. */
  picnicId: string | null;
  onClose: () => void;
  onCreateRule: (data: TrackedProductCreate) => Promise<unknown>;
};

/** One Picnic product up close, with the cart and a restock rule for it. */
const ProductDialogs = ({ picnicId, onClose, onCreateRule }: Props) => {
  const { cart, add, remove } = usePicnicCart();
  const { notify } = useNotification();
  const [ruleFor, setRuleFor] = useState<PicnicSearchResult | null>(null);
  /** Counts up when the open product is another one than before. */
  const [version, setVersion] = useState(0);
  return (
    <>
      <ProductDetailModal
        picnicId={picnicId}
        version={version}
        inCart={cart && picnicId !== null ? (cartCounts(cart)[picnicId] ?? 0) : undefined}
        onClose={onClose}
        onCartAdd={add}
        onCartRemove={remove}
        onSubscribe={setRuleFor}
      />
      <TrackedProductForm
        open={ruleFor !== null}
        mode="create"
        product={ruleFor ?? undefined}
        onClose={() => setRuleFor(null)}
        onSubmitCreate={async (data) => {
          await onCreateRule(data);
          notify("Nachkauf-Regel angelegt", "success");
          setVersion((n) => n + 1);
        }}
      />
    </>
  );
};

export default ProductDialogs;
