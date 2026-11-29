import sqlite3, json, datetime
from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator
from typing import Literal

class InventoryEvent(BaseModel):
    model_config=ConfigDict(extra='forbid')
    sku:str=Field(min_length=1,max_length=100)
    kind:Literal['PURCHASE','CONSUME','DISCARD','RECONCILE']
    quantity:StrictInt=Field(ge=0,le=1000000)
    expected_version:StrictInt=Field(ge=0)
    idempotency_key:str=Field(min_length=1,max_length=100)
    @model_validator(mode='after')
    def positive(self):
        if self.kind!='RECONCILE' and self.quantity==0: raise ValueError('quantity must be positive')
        return self

class Conflict(ValueError): pass
class Inventory:
    """Single household, countable goods. Confirmed ledger is not observed physical stock."""
    def __init__(self,path):
        self.path=str(path)
        with self.connect() as c:
            c.executescript('''CREATE TABLE IF NOT EXISTS inventory_events (
            key TEXT PRIMARY KEY, sku TEXT NOT NULL, version INTEGER NOT NULL,
            delta INTEGER NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL,
            quantity_after INTEGER NOT NULL, created_at TEXT NOT NULL, UNIQUE(sku,version));''')
    def connect(self):
        c=sqlite3.connect(self.path,timeout=10); c.row_factory=sqlite3.Row; return c
    def _state(self,c,sku):
        row=c.execute('SELECT COALESCE(SUM(delta),0) AS quantity, COALESCE(MAX(version),0) AS version FROM inventory_events WHERE sku=?',(sku,)).fetchone()
        return dict(row)
    def get(self,sku):
        with self.connect() as c: state=self._state(c,sku)
        return {'sku':sku,'ledger_quantity':state['quantity'],'version':state['version'],'physical_stock':'UNKNOWN','unit':'piece','record_exists':state['version']>0}
    def append(self,event:InventoryEvent):
        with self.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            return self._append(c,event)
    def _append(self,c,event):
        payload=json.dumps(event.model_dump(),sort_keys=True)
        old=c.execute('SELECT * FROM inventory_events WHERE key=?',(event.idempotency_key,)).fetchone()
        if old:
            if old['payload']!=payload: raise Conflict('idempotency key reused with different payload')
            return {'sku':old['sku'],'version':old['version'],'ledger_quantity':old['quantity_after'],'duplicate':True}
        state=self._state(c,event.sku)
        if state['version']!=event.expected_version: raise Conflict('stale version')
        delta=event.quantity if event.kind=='PURCHASE' else event.quantity-state['quantity'] if event.kind=='RECONCILE' else -event.quantity
        quantity=state['quantity']+delta
        if quantity<0: raise Conflict('negative ledger quantity')
        version=state['version']+1
        c.execute('INSERT INTO inventory_events VALUES (?,?,?,?,?,?,?,?)',(event.idempotency_key,event.sku,version,delta,event.kind,payload,quantity,datetime.datetime.now(datetime.timezone.utc).isoformat()))
        return {'sku':event.sku,'version':version,'ledger_quantity':quantity,'duplicate':False}
    def history(self,sku):
        with self.connect() as c:
            return [dict(r) for r in c.execute('SELECT key,version,delta,kind,quantity_after,created_at FROM inventory_events WHERE sku=? ORDER BY version',(sku,))]
