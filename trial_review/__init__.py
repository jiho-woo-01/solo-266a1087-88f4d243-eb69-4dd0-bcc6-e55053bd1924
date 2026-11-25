"""Trial weight-comparison review application."""

__all__ = ["create_app"]


def create_app(*args, **kwargs):
    from .app import create_app as factory

    return factory(*args, **kwargs)
