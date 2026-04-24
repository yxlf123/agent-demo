"""modules/auth - 权限系统 (RBAC)"""
from .manager import PermissionManager, PermissionError, ROLE_PERMISSIONS

__all__ = ["PermissionManager", "PermissionError", "ROLE_PERMISSIONS"]
