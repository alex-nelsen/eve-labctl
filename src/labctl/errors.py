"""Errors shared by modules that can't import each other."""


class SiteError(RuntimeError):
    """The site file or the EVE login is missing, unreadable or incomplete."""
