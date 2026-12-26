import pytest

from knowledge_page import store


@pytest.fixture
def db(tmp_path):
    connection = store.connect(tmp_path / "data" / "knowledge.db")
    yield connection
    connection.close()
