from alembic import context
from sqlalchemy import URL, create_engine

from mailagent_desktop.assistant import models as assistant_models
from mailagent_desktop.config import database_path
from mailagent_desktop.emails.models import Recipients
from mailagent_desktop.memory import models as memory_models
from mailagent_desktop.storage.database import Base, UTCText, configure_sqlite


def render_item(kind, obj, autogen_context):
    # 迁移只依赖实际列类型，历史版本不导入随业务变化的 ORM 类型。
    if kind == "type" and isinstance(obj, (UTCText, Recipients)):
        return "sa.Text()"
    return False


options = dict(target_metadata=Base.metadata, render_item=render_item, render_as_batch=True)
if context.is_offline_mode():
    context.configure(url="sqlite://", literal_binds=True, **options)
    with context.begin_transaction():
        context.run_migrations()
else:
    path = context.config.attributes.get("database_path") or database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(URL.create("sqlite", database=str(path)), hide_parameters=True)
    configure_sqlite(engine, migrating=True)
    try:
        with engine.begin() as connection:
            context.configure(connection=connection, **options)
            context.run_migrations()
    finally:
        engine.dispose()
