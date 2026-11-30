from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    pass


# Import model modules so Base.metadata is complete for create_all and Alembic.
from backend.db import models as _models  # noqa: E402,F401
from backend.db import workflow_repository as _workflow_repository  # noqa: E402,F401
from backend.db import source_outcome_repository as _source_outcome_repository  # noqa: E402,F401
from backend.db import model_quota_models as _model_quota_models  # noqa: E402,F401
from backend.db import business_config_models as _business_config_models  # noqa: E402,F401
from backend.db import frontier_demo_models as _frontier_demo_models  # noqa: E402,F401
from backend.db import shared_key_models as _shared_key_models  # noqa: E402,F401
