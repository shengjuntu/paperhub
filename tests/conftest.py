import pytest
from fastapi.testclient import TestClient
from litreview_runtime.db import LitReviewDB

from paperhub.cli import main
from paperhub.server import create_app


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "ws"
    main(["workspace", str(root)])
    db = LitReviewDB(root / "litreview.sqlite3")
    client = TestClient(create_app(str(root / "paperhub.yaml")))
    # Test request handlers without launching a second worker. Each claim is explicit.
    return db, client
