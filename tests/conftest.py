import custom_components  # noqa: F401
import pytest


@pytest.fixture(autouse=True)
def _custom(enable_custom_integrations):
    yield


@pytest.fixture
def mock_bluetooth_adapters():
    """The test kit's own version clashes with its bluetooth library; unused here."""
