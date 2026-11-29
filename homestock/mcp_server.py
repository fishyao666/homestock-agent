"""HomeStock MCP stdio 服务，启动命令：python -m homestock.mcp_server。"""
import os
from typing import Literal
from mcp.server.fastmcp import FastMCP
from .inventory import Inventory, InventoryEvent


def _open_inventory():
    database_url=os.environ.get('HOMESTOCK_DATABASE_URL')
    if database_url:
        from .postgres import PostgresInventory
        return PostgresInventory(database_url)
    return Inventory(os.environ.get('HOMESTOCK_DB','homestock.db'))


inventory=_open_inventory()
mcp=FastMCP('HomeStock')


@mcp.tool()
def query_inventory(sku:str)->dict:
    """查询已确认的账面库存，物理库存仍明确标记为未知。"""
    return inventory.get(sku)


@mcp.tool()
def inventory_history(sku:str)->list[dict]:
    """按版本顺序查询指定 SKU 的库存事件。"""
    return inventory.history(sku)


@mcp.tool()
def record_inventory_event(
    sku:str,
    kind:Literal['PURCHASE','CONSUME','DISCARD','RECONCILE'],
    quantity:int,
    expected_version:int,
    idempotency_key:str,
    batch:str|None=None,
    expiry:str|None=None,
)->dict:
    """通过幂等键和乐观版本校验追加库存事件；可选批次与保质期（YYYY-MM-DD）。"""
    return inventory.append(InventoryEvent(
        sku=sku,kind=kind,quantity=quantity,expected_version=expected_version,
        idempotency_key=idempotency_key,batch=batch,expiry=expiry,
    ))


@mcp.tool()
def expiring_inventory(days:int=7)->list[dict]:
    """查询未来指定天数内到期或已过期且仍有库存的批次。"""
    return inventory.expiring(days)


if __name__=='__main__':
    mcp.run(transport='stdio')
