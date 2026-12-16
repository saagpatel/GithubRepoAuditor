"""Git attribute output uses the same spelling for states and driver names."""

FILTER_DRIVER_PATTERN = r"^filter\..*\.(clean|smudge|process|required)$"


def ambiguous_filter_drivers(config_names: str) -> bool:
    return any(
        key.rsplit(".", 1)[0] in {"filter.unset", "filter.unspecified"}
        for key in config_names.splitlines()
    )
