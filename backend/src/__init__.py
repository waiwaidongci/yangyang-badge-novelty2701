try:  # pragma: no cover - compatibility loader must never break app startup
    from src._oracle_compat import install as _install_oracle_compat

    _install_oracle_compat()
except Exception:
    pass
