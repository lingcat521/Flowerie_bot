"""参考实现网关夹具包（[FIXTURE] 证据等级）。

⚠️ 本包仅用于本地回环验收，不是真机协议端。真机验收必须等待管理员提供协议端。
唯一导出：`ReferenceGateway`（见 gateway.py 模块 docstring）。
"""
from tests.fixtures.reference_gateway.gateway import ReferenceGateway

__all__ = ["ReferenceGateway"]
