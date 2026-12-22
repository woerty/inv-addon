from unittest.mock import AsyncMock, MagicMock, patch


async def test_recipe_service_returns_recipes():
    from app.services.ai_recipes import get_recipe_suggestions

    mock_response = MagicMock()
    mock_response.content = [
        MagicMock(
            type="tool_use",
            input={
                "recipes": [
                    {
                        "name": "Pfannkuchen",
                        "short_description": "Einfache Pfannkuchen",
                        "ingredients": ["Mehl", "Milch", "Eier"],
                        "instructions": "Alles verrühren und braten.",
                    }
                ]
            },
        )
    ]

    with patch("app.services.ai_recipes.client") as mock_client:
        mock_client.messages.create = AsyncMock(return_value=mock_response)
        result = await get_recipe_suggestions(["Mehl", "Milch", "Eier"])

    assert len(result) == 1
    assert result[0].name == "Pfannkuchen"


async def test_image_service_returns_url():
    from app.services.ai_images import generate_recipe_image

    mock_image = MagicMock()
    mock_image.data = [MagicMock(url="https://example.com/image.png")]

    with patch("app.services.ai_images.openai_client") as mock_client:
        mock_client.images.generate = AsyncMock(return_value=mock_image)
        result = await generate_recipe_image("Pfannkuchen")

    assert result == "https://example.com/image.png"


async def test_recipes_take_the_preferences_of_the_persons(client):
    await client.post("/api/inventory/custom", json={"name": "Reis", "quantity": 2})
    sam = (await client.post("/api/persons/", json={"name": "Sam", "preferences": "kein Koriander"})).json()
    await client.post("/api/persons/", json={"name": "Jonas", "preferences": "scharf"})
    with patch("app.routers.assistant.get_recipe_suggestions", AsyncMock(return_value=[])) as asked:
        response = await client.post("/api/assistant/recipes", json={"person_ids": [sam["id"]]})
    assert (response.status_code, response.json()) == (200, {"recipes": []})
    asked.assert_awaited_once_with(["Reis"], ["Sam: kein Koriander"])
