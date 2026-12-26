"""Validate password changes and revoke legacy sessions in the same transaction."""
from sqlalchemy import update

from app.init_db import hash_password
from app.models import AppSetting, User

PASSWORD_CHANGED_PREFIX = "users.password_changed."


def replace_password(db, user, password):
    """Stage a password replacement; the caller must commit or roll back."""
    if len(password) < 8:
        raise ValueError("Mật khẩu mới phải có ít nhất 8 ký tự.")
    if not password.strip():
        raise ValueError("Mật khẩu mới không được chỉ gồm khoảng trắng.")

    # A concurrent password update must not be overwritten using stale credentials.
    result = db.execute(update(User).where(User.id == user.id, User.password_hash == user.password_hash)
                        .values(password_hash=hash_password(password))
                        .execution_options(synchronize_session=False))
    if result.rowcount != 1:
        raise ValueError("Tài khoản vừa thay đổi. Vui lòng tải lại trang và thử lại.")

    if db.bind.dialect.name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:
        from sqlalchemy.dialects.postgresql import insert
    db.execute(insert(AppSetting.__table__).values(key=PASSWORD_CHANGED_PREFIX + str(user.id), value="1")
               .on_conflict_do_nothing(index_elements=["key"]))
    db.expire(user, ["password_hash"])
