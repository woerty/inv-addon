import { Chip } from "@mui/material";

type Props = {
  inCart?: number;
  onOrder?: number;
  inInventory?: number;
  size?: "small" | "medium";
};

/** How much of a product is already there or on its way; nothing for zero. */
const QuantityChips = ({ inCart = 0, onOrder = 0, inInventory = 0, size = "small" }: Props) => (
  <>
    {inCart > 0 && <Chip label={`${inCart} im Warenkorb`} size={size} color="primary" />}
    {onOrder > 0 && <Chip label={`${onOrder} bestellt`} size={size} color="warning" />}
    {inInventory > 0 && <Chip label={`${inInventory} im Vorrat`} size={size} color="success" />}
  </>
);

export default QuantityChips;
