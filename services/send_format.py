"""Versioned send formats shared by settings and the preparation worker."""
FORMAT_KEY = 'static_send_format'
LEGACY_KEY = 'convert_static_to_gif'
MODES = ('original', 'gif', 'webp')


def send_format(value, legacy=True):
    if isinstance(value, str) and value in MODES:
        return value
    # A malformed legacy value must not silently select the new format.
    return 'original' if legacy is False else 'gif'


def send_format_changes(values):
    if FORMAT_KEY not in values and LEGACY_KEY not in values:
        return {}
    mode = send_format(values.get(FORMAT_KEY), values.get(LEGACY_KEY, True))
    # An older build cannot send WebP as a derivative. Fall back to original.
    return {FORMAT_KEY: mode, LEGACY_KEY: mode == 'gif'}


def configured_send_format(config):
    return send_format(config.get(FORMAT_KEY), config.get(LEGACY_KEY, True)) if config is not None else 'gif'
