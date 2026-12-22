from app.models.inventory import InventoryItem, StorageLocation
from app.models.assistant import (
    AssistantMessage,
    AssistantProposal,
    AssistantThread,
    AssistantTurn,
)
from app.models.cat import CatFeeding, CatFood
from app.models.chat import ChatMessage
from app.models.groom import GroomLog
from app.models.link import LinkOperation
from app.models.log import InventoryLog
from app.models.meal_plan import Dish, DishIngredient, MealPlanEntry
from app.models.person import Person
from app.models.picnic import (
    PicnicDelivery,
    PicnicDeliveryImport,
    PicnicDeliveryLine,
    PicnicEanLink,
    PicnicProduct,
)
from app.models.tracked_product import TrackedProduct
from app.models import views  # noqa: F401  (registers the v_* views on Base.metadata)

__all__ = [
    "InventoryItem",
    "StorageLocation",
    "AssistantMessage",
    "AssistantProposal",
    "AssistantThread",
    "AssistantTurn",
    "ChatMessage",
    "CatFood",
    "CatFeeding",
    "Dish",
    "DishIngredient",
    "MealPlanEntry",
    "GroomLog",
    "InventoryLog",
    "LinkOperation",
    "Person",
    "PicnicProduct",
    "PicnicDelivery",
    "PicnicDeliveryImport",
    "PicnicDeliveryLine",
    "PicnicEanLink",
    "TrackedProduct",
]
