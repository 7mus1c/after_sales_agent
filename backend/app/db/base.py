from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """
    所有 SQLAlchemy ORM 模型的基础类。

    所有继承 Base 的模型都会被 SQLAlchemy
    收集到统一的 MetaData 中。
    """
