class AutomationError(Exception):
    """Error controlado que puede mostrarse sin exponer secretos."""


class ConfigurationError(AutomationError):
    pass


class SecurityError(AutomationError):
    pass


class DuplicateOperationError(AutomationError):
    pass

