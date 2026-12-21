"""API endpoint tests."""

import pytest
from httpx import AsyncClient



@pytest.mark.asyncio
async def test_root(client: AsyncClient) -> None:
    """Test root endpoint."""
    response = await client.get("/")
    assert response.status_code == 200
    data = response.json()
    assert data["name"] == "py-lazer-server"
    assert data["status"] == "running"


@pytest.mark.asyncio
async def test_health(client: AsyncClient) -> None:
    """Test health endpoint."""
    response = await client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "healthy"


@pytest.mark.asyncio
async def test_get_user_not_found(client: AsyncClient, fake_data: list) -> None:
    """Test user endpoint with non-existent user."""
    response = await client.get("/api/v2/users/99999")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_beatmapset_search_empty(client: AsyncClient) -> None:
    """Test beatmapset search with no results."""
    response = await client.get("/api/v2/beatmapsets/search")
    assert response.status_code == 200
    data = response.json()
    assert "beatmapsets" in data
    assert isinstance(data["beatmapsets"], list)


@pytest.mark.asyncio
async def test_builds_endpoint(client: AsyncClient) -> None:
    """Test builds endpoint required for client startup."""
    response = await client.get("/api/v2/changelog/builds")
    assert response.status_code == 200
    data = response.json()
    assert "builds" in data
