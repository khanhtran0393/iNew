"""Account deletion that preserves editorial content and never recycles identities."""
import json

from sqlalchemy import BigInteger, MetaData, Table, Text, case, cast, func, inspect, or_, select, update


USER_ID_COUNTER = "users.id_high_watermark"


def reserve_user_id(connection, *, allocate=False, requested_id=None):
    """Serialize allocation with a durable counter, including on legacy SQLite DBs."""
    from app.models import AppSetting, User

    settings_table = AppSetting.__table__
    if connection.dialect.name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:
        from sqlalchemy.dialects.postgresql import insert
    connection.execute(insert(settings_table).values(key=USER_ID_COUNTER, value="0")
                       .on_conflict_do_nothing(index_elements=["key"]))
    maximum = connection.execute(select(func.max(User.id))).scalar_one() or 0
    current = cast(settings_table.c.value, BigInteger)
    floor = max(maximum, requested_id or 0)
    value = case((current < floor, floor), else_=current)
    statement = update(settings_table).where(settings_table.c.key == USER_ID_COUNTER)
    if allocate and requested_id is None:
        value = value + 1
    elif allocate:
        # Explicit imports must not bring a retired identity back to life either.
        statement = statement.where(current < requested_id)
        if requested_id <= maximum:
            raise ValueError("User ID has already been reserved")
    reserved = connection.execute(statement.values(value=cast(value, Text))
                                  .returning(settings_table.c.value)).scalar_one_or_none()
    if reserved is None:
        raise ValueError("User ID has already been reserved")
    return int(reserved)


def _detach_user_references(connection, user_id):
    """Clear physical aliases/legacy FKs together, retaining every dependent row."""
    inspector = inspect(connection)
    known_references = {
        "raw_posts": {"assigned_to", "assigned_user_id"},
        "raw_post_edit_history": {"user_id"},
        "raw_post_edit_histories": {"user_id"},
        "workflow_audit_logs": {"user_id"},
        "ai_usage_logs": {"user_id"},
        "action_logs": {"user_id"},
        "voice_profiles": {"created_by_id", "created_by_user_id"},
        "voice_jobs": {"user_id"},
        "lipsync_jobs": {"user_id"},
    }
    metadata = MetaData()
    for name in inspector.get_table_names():
        if name == "users":
            continue
        columns = {column["name"]: column for column in inspector.get_columns(name)}
        references = known_references.get(name, set()).intersection(columns)
        for foreign_key in inspector.get_foreign_keys(name):
            if foreign_key["referred_table"] == "users":
                references.update(column for column, referred in zip(
                    foreign_key["constrained_columns"], foreign_key["referred_columns"])
                    if referred == "id")
        if not references:
            continue
        table = Table(name, metadata, autoload_with=connection)
        for column in references:
            if not columns[column]["nullable"] and connection.execute(
                select(table.c[column]).where(table.c[column] == user_id).limit(1)
            ).first():
                raise ValueError("Tài khoản còn dữ liệu bắt buộc liên kết. Vui lòng chuyển dữ liệu trước khi xóa.")
        # A single UPDATE prevents alias-sync triggers from restoring a cleared ID.
        connection.execute(update(table).where(or_(*(table.c[column] == user_id for column in references)))
                           .values({column: case((table.c[column] == user_id, None), else_=table.c[column])
                                    for column in references}))


def delete_user_account(db, user_id, actor_id, confirmation):
    """Stage one atomic deletion; the route commits or rolls the entire change back."""
    from app.models import ActionLog, User

    connection = db.connection()
    reserve_user_id(connection)
    # Reload after the allocation lock: another administrator may have removed
    # the requesting account while its authentication dependency was running.
    actor = db.query(User).populate_existing().filter_by(id=actor_id, is_active=True).first()
    if not actor or not actor.is_admin:
        raise PermissionError("Không có quyền xóa tài khoản.")
    target = db.query(User).populate_existing().filter_by(id=user_id).first()
    if not target:
        raise ValueError("Tài khoản không tồn tại hoặc đã được xóa.")
    if target.id == actor.id:
        raise ValueError("Không thể xóa tài khoản đang đăng nhập.")
    if confirmation != target.username:
        raise ValueError("Xác nhận tài khoản chưa đúng. Vui lòng tải lại danh sách và thử lại.")
    snapshot = {"id": target.id, "username": target.username,
                "full_name": target.full_name, "role": target.role_slug}
    _detach_user_references(connection, target.id)
    db.add(ActionLog(user_id=actor.id, action="delete_user", entity_type="user", entity_id=target.id,
                     details=json.dumps(snapshot, ensure_ascii=False)))
    db.delete(target)
    return snapshot["username"]
