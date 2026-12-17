import os
import uuid

import pytest

from rustic_ai.core.guild.metastore.database import Metastore
from rustic_ai.core.utils.gemstone_id import GemstoneGenerator


@pytest.fixture
def generator():
    return GemstoneGenerator(1)


@pytest.fixture
def database(request):
    test_name = request.node.name.replace(":", "_").replace("[", "_").replace("]", "_").replace("/", "_")
    db_file = f"test_router_{test_name}_{uuid.uuid4().hex[:8]}.db"
    Metastore.initialize_engine(f"sqlite:///{db_file}")
    Metastore.get_engine(f"sqlite:///{db_file}")
    Metastore.create_db()
    yield f"sqlite:///{db_file}"
    try:
        Metastore.drop_db()
    finally:
        if os.path.exists(db_file):
            os.remove(db_file)
