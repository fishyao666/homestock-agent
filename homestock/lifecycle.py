"""HomeStock lifecycle services: batches/expiry, observed consumption, forecasts, memories and reminders.

This remains a single-household local prototype. Estimated demand is never written back as fact.
"""
from __future__ import annotations
import datetime as dt
import json
import uuid
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator, field_validator
from .inventory import Inventory, InventoryEvent, Conflict

UTC = dt.timezone.utc

class BatchPurchase(BaseModel):
    model_config = ConfigDict(extra='forbid')
    sku: str = Field(min_length=1, max_length=100)
    quantity: StrictInt = Field(gt=0, le=100000)
    expected_version: StrictInt = Field(ge=0)
    idempotency_key: str = Field(min_length=1, max_length=100)
    purchased_at: dt.datetime | None = None
    expires_at: dt.date | None = None
    unit_cost_cents: StrictInt | None = Field(default=None, ge=0, le=10000000)
    location: str | None = Field(default=None, max_length=100)

    @model_validator(mode='after')
    def dates_valid(self):
        if self.purchased_at and self.expires_at and self.expires_at < self.purchased_at.date():
            raise ValueError('expires_at cannot be earlier than purchased_at')
        return self

class BatchAllocation(BaseModel):
    model_config = ConfigDict(extra='forbid')
    quantity: StrictInt = Field(gt=0, le=100000)
    expires_at: dt.date | None = None
    location: str | None = Field(default=None, max_length=100)

class BatchReconcile(BaseModel):
    model_config = ConfigDict(extra='forbid')
    sku: str = Field(min_length=1, max_length=100)
    expected_version: StrictInt = Field(ge=0)
    allocations: list[BatchAllocation] = Field(max_length=50)

class InventoryStocktake(BaseModel):
    model_config = ConfigDict(extra='forbid')
    sku: str = Field(min_length=1, max_length=100)
    counted_quantity: StrictInt = Field(ge=0, le=1000000)
    expected_version: StrictInt = Field(ge=0)
    idempotency_key: str = Field(min_length=1, max_length=100)
    allocations: list[BatchAllocation] = Field(max_length=50)

    @model_validator(mode='after')
    def allocations_match_count(self):
        if sum(a.quantity for a in self.allocations) != self.counted_quantity:
            raise ValueError('batch allocation total must equal counted_quantity')
        return self

class BatchConsume(BaseModel):
    model_config = ConfigDict(extra='forbid')
    sku: str = Field(min_length=1, max_length=100)
    quantity: StrictInt = Field(gt=0, le=100000)
    expected_version: StrictInt = Field(ge=0)
    idempotency_key: str = Field(min_length=1, max_length=100)

class ConsumptionObservation(BaseModel):
    model_config = ConfigDict(extra='forbid')
    sku: str = Field(min_length=1, max_length=100)
    quantity: StrictInt = Field(ge=0, le=100000)
    observed_on: dt.date
    expected_version: StrictInt = Field(ge=0)
    idempotency_key: str = Field(min_length=1, max_length=100)

class MemoryInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    memory_key: str = Field(min_length=1, max_length=100)
    memory_type: Literal['brand_preference','budget_preference','purchase_frequency','avoid_product','household_rule']
    value: str = Field(min_length=1, max_length=500)
    confidence: float = Field(ge=0, le=1)
    expires_at: dt.datetime | None = None

    @field_validator('expires_at')
    @classmethod
    def timezone_required(cls, value):
        if value is not None and value.tzinfo is None:
            raise ValueError('expires_at must include a timezone')
        return value

class Lifecycle:
    def __init__(self, inventory: Inventory, decisions=None):
        self.inventory = inventory
        self.decisions = decisions
        with inventory.connect() as c:
            c.executescript('''
            CREATE TABLE IF NOT EXISTS product_batches (
                id TEXT PRIMARY KEY, sku TEXT NOT NULL, event_key TEXT NOT NULL UNIQUE,
                purchased_at TEXT NOT NULL, expires_at TEXT, received_quantity INTEGER NOT NULL,
                remaining_quantity INTEGER NOT NULL, unit_cost_cents INTEGER, location TEXT, source TEXT NOT NULL DEFAULT 'PURCHASE',
                created_at TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS idx_batches_sku_expiry ON product_batches(sku, expires_at);
            CREATE TABLE IF NOT EXISTS batch_reconciliations (
                id TEXT PRIMARY KEY, sku TEXT NOT NULL, inventory_version INTEGER NOT NULL,
                allocations_json TEXT NOT NULL, created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS stocktake_commands (
                event_key TEXT PRIMARY KEY, sku TEXT NOT NULL, payload TEXT NOT NULL,
                result_json TEXT NOT NULL, created_at TEXT NOT NULL);
            
            CREATE TABLE IF NOT EXISTS batch_consumptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT, event_key TEXT NOT NULL,
                batch_id TEXT NOT NULL, quantity INTEGER NOT NULL,
                created_at TEXT NOT NULL, UNIQUE(event_key,batch_id));
            CREATE TABLE IF NOT EXISTS consumption_observations (
                id INTEGER PRIMARY KEY AUTOINCREMENT, observation_key TEXT NOT NULL UNIQUE,
                sku TEXT NOT NULL, observed_on TEXT NOT NULL, quantity INTEGER NOT NULL,
                event_key TEXT, created_at TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS idx_consumption_sku_date ON consumption_observations(sku, observed_on);
            CREATE TABLE IF NOT EXISTS household_memories (
                memory_key TEXT PRIMARY KEY, memory_type TEXT NOT NULL, value TEXT NOT NULL,
                confidence REAL NOT NULL, source TEXT NOT NULL,
                updated_at TEXT NOT NULL, expires_at TEXT, status TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS reminders (
                id TEXT PRIMARY KEY, reminder_key TEXT NOT NULL UNIQUE, sku TEXT NOT NULL,
                kind TEXT NOT NULL, message TEXT NOT NULL, due_on TEXT,
                status TEXT NOT NULL, created_at TEXT NOT NULL);
            ''')
            cols={r['name'] for r in c.execute('PRAGMA table_info(product_batches)')}
            if 'source' not in cols:
                c.execute("ALTER TABLE product_batches ADD COLUMN source TEXT NOT NULL DEFAULT 'PURCHASE'")

    def purchase_batch(self, req: BatchPurchase):
        now = dt.datetime.now(UTC)
        purchased = req.purchased_at or now
        payload = req.model_dump(mode='json')
        event = InventoryEvent(sku=req.sku, kind='PURCHASE', quantity=req.quantity,
                               expected_version=req.expected_version, idempotency_key=req.idempotency_key)
        with self.inventory.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            old = c.execute('SELECT * FROM product_batches WHERE event_key=?', (req.idempotency_key,)).fetchone()
            if old:
                existing = {k: old[k] for k in ('sku','received_quantity','expires_at','unit_cost_cents','location')}
                if (existing['sku'] != req.sku or existing['received_quantity'] != req.quantity or
                    existing['expires_at'] != (req.expires_at.isoformat() if req.expires_at else None) or
                    existing['unit_cost_cents'] != req.unit_cost_cents or existing['location'] != req.location or
                    (req.purchased_at is not None and old['purchased_at'] != req.purchased_at.isoformat())):
                    raise Conflict('batch idempotency key reused with different payload')
                self.inventory._append(c, event)  # also verifies the original inventory-event payload
                return {'batch_id':old['id'],'sku':old['sku'],'remaining_quantity':old['remaining_quantity'],'duplicate':True}
            if c.execute('SELECT 1 FROM inventory_events WHERE key=?',(req.idempotency_key,)).fetchone():
                raise Conflict('idempotency key already belongs to a non-batch inventory event')
            result = self.inventory._append(c, event)
            batch_id = uuid.uuid4().hex
            c.execute('''INSERT INTO product_batches
                (id,sku,event_key,purchased_at,expires_at,received_quantity,remaining_quantity,unit_cost_cents,location,source,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
                (batch_id,req.sku,req.idempotency_key,purchased.isoformat(),
                 req.expires_at.isoformat() if req.expires_at else None,req.quantity,req.quantity,
                 req.unit_cost_cents,req.location,'PURCHASE',now.isoformat()))
            return {'batch_id':batch_id,'sku':req.sku,'remaining_quantity':req.quantity,
                    'inventory':result,'duplicate':False}

    def reconcile_batches(self, req: BatchReconcile):
        now=dt.datetime.now(UTC); total=sum(x.quantity for x in req.allocations)
        with self.inventory.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            state=self.inventory._state(c,req.sku)
            if state['version']!=req.expected_version: raise Conflict('stale version')
            if total!=state['quantity']:
                raise Conflict(f'batch allocation total {total} must equal ledger quantity {state["quantity"]}')
            rid=uuid.uuid4().hex
            c.execute('UPDATE product_batches SET remaining_quantity=0 WHERE sku=? AND remaining_quantity>0',(req.sku,))
            for idx,allocation in enumerate(req.allocations):
                bid=uuid.uuid4().hex
                c.execute('''INSERT INTO product_batches
                    (id,sku,event_key,purchased_at,expires_at,received_quantity,remaining_quantity,unit_cost_cents,location,source,created_at)
                    VALUES(?,?,?,?,?,?,?,NULL,?,?,?)''',
                    (bid,req.sku,f'batch-reconcile:{rid}:{idx}',now.isoformat(),
                     allocation.expires_at.isoformat() if allocation.expires_at else None,
                     allocation.quantity,allocation.quantity,allocation.location,'RECONCILIATION',now.isoformat()))
            c.execute('INSERT INTO batch_reconciliations VALUES(?,?,?,?,?)',
                      (rid,req.sku,state['version'],json.dumps(req.model_dump(mode='json'),sort_keys=True),now.isoformat()))
            return {'reconciliation_id':rid,'sku':req.sku,'inventory_version':state['version'],
                    'allocated_quantity':total,'batch_count':len(req.allocations),'ledger_changed':False}

    def stocktake(self, req: InventoryStocktake):
        """Atomically record a physical count and replace its batch allocation."""
        now=dt.datetime.now(UTC)
        payload=json.dumps(req.model_dump(mode='json'),sort_keys=True)
        event=InventoryEvent(sku=req.sku,kind='RECONCILE',quantity=req.counted_quantity,
                             expected_version=req.expected_version,idempotency_key=req.idempotency_key)
        with self.inventory.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            old=c.execute('SELECT * FROM stocktake_commands WHERE event_key=?',(req.idempotency_key,)).fetchone()
            if old:
                if old['payload']!=payload: raise Conflict('stocktake idempotency key reused with different payload')
                return {**json.loads(old['result_json']),'duplicate':True}
            if c.execute('SELECT 1 FROM inventory_events WHERE key=?',(req.idempotency_key,)).fetchone():
                raise Conflict('stocktake idempotency key already belongs to another inventory command')
            before=self.inventory._state(c,req.sku)
            result=self.inventory._append(c,event)
            c.execute('UPDATE product_batches SET remaining_quantity=0 WHERE sku=? AND remaining_quantity>0',(req.sku,))
            for index,allocation in enumerate(req.allocations):
                batch_id=uuid.uuid4().hex
                c.execute('''INSERT INTO product_batches
                    (id,sku,event_key,purchased_at,expires_at,received_quantity,remaining_quantity,unit_cost_cents,location,source,created_at)
                    VALUES(?,?,?,?,?,?,?,NULL,?,'STOCKTAKE',?)''',
                    (batch_id,req.sku,f'stocktake:{req.idempotency_key}:{index}',now.isoformat(),
                     allocation.expires_at.isoformat() if allocation.expires_at else None,
                     allocation.quantity,allocation.quantity,allocation.location,now.isoformat()))
            response={'sku':req.sku,'inventory':result,'allocated_quantity':req.counted_quantity,
                'batch_count':len(req.allocations),'ledger_changed':result['ledger_quantity']!=before['quantity'],'duplicate':False}
            c.execute('INSERT INTO stocktake_commands VALUES(?,?,?,?,?)',
                (req.idempotency_key,req.sku,payload,json.dumps(response),now.isoformat()))
            return response

    def consume_fefo(self, req: BatchConsume):
        now = dt.datetime.now(UTC)
        event = InventoryEvent(sku=req.sku,kind='CONSUME',quantity=req.quantity,
                               expected_version=req.expected_version,idempotency_key=req.idempotency_key)
        with self.inventory.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            old_event = c.execute('SELECT * FROM inventory_events WHERE key=?',(req.idempotency_key,)).fetchone()
            if old_event:
                allocations=[dict(r) for r in c.execute('SELECT batch_id,quantity FROM batch_consumptions WHERE event_key=?',(req.idempotency_key,))]
                if not allocations: raise Conflict('idempotency key already belongs to a non-batch consumption event')
                result = self.inventory._append(c,event)
                return {'inventory':result,'allocations':allocations,'duplicate':True}
            batches = c.execute('''SELECT * FROM product_batches WHERE sku=? AND remaining_quantity>0 AND (expires_at IS NULL OR expires_at>=?)
                ORDER BY CASE WHEN expires_at IS NULL THEN 1 ELSE 0 END, expires_at ASC, purchased_at ASC, id ASC''',(req.sku,dt.date.today().isoformat())).fetchall()
            available = sum(r['remaining_quantity'] for r in batches)
            if available < req.quantity:
                raise Conflict(f'insufficient batch-tracked stock: available {available}, requested {req.quantity}')
            result = self.inventory._append(c,event)
            remaining=req.quantity; allocations=[]
            for batch in batches:
                if remaining<=0: break
                take=min(remaining,batch['remaining_quantity'])
                c.execute('UPDATE product_batches SET remaining_quantity=remaining_quantity-? WHERE id=?',(take,batch['id']))
                c.execute('INSERT INTO batch_consumptions(event_key,batch_id,quantity,created_at) VALUES(?,?,?,?)',
                          (req.idempotency_key,batch['id'],take,now.isoformat()))
                allocations.append({'batch_id':batch['id'],'quantity':take,'expires_at':batch['expires_at']})
                remaining-=take
            return {'inventory':result,'allocations':allocations,'duplicate':False}

    def batches(self, sku: str | None = None):
        with self.inventory.connect() as c:
            if sku:
                rows=c.execute('SELECT * FROM product_batches WHERE sku=? ORDER BY expires_at,purchased_at',(sku,)).fetchall()
            else:
                rows=c.execute('SELECT * FROM product_batches ORDER BY sku,expires_at,purchased_at').fetchall()
            return [dict(r) for r in rows]

    def expiry_alerts(self, within_days: int = 7, today: dt.date | None = None):
        today=today or dt.date.today(); end=today+dt.timedelta(days=within_days)
        with self.inventory.connect() as c:
            rows=c.execute('''SELECT id,sku,expires_at,remaining_quantity,location FROM product_batches
                WHERE remaining_quantity>0 AND expires_at IS NOT NULL AND expires_at<=?
                ORDER BY expires_at,sku''',(end.isoformat(),)).fetchall()
        result=[]
        for r in rows:
            expiry=dt.date.fromisoformat(r['expires_at'])
            result.append({**dict(r),'days_until_expiry':(expiry-today).days,
                           'status':'EXPIRED' if expiry<today else 'EXPIRING'})
        return result

    def record_consumption(self, req: ConsumptionObservation):
        now=dt.datetime.now(UTC)
        event=(InventoryEvent(sku=req.sku,kind='CONSUME',quantity=req.quantity,
                             expected_version=req.expected_version,idempotency_key=req.idempotency_key) if req.quantity else None)
        with self.inventory.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            old=c.execute('SELECT * FROM consumption_observations WHERE observation_key=?',(req.idempotency_key,)).fetchone()
            if old:
                if old['sku']!=req.sku or old['observed_on']!=req.observed_on.isoformat() or old['quantity']!=req.quantity:
                    raise Conflict('observation idempotency key reused with different payload')
                result=self.inventory._append(c,event) if old['event_key'] else {'duplicate':True,'no_consumption_event':True}
                return {'observation_id':old['id'],'duplicate':True,'inventory':result}
            allocations=[]
            if req.quantity:
                # Keep the batch ledger aligned when a confirmed real-world
                # consumption is recorded through the observation workflow.
                tracked=c.execute('SELECT 1 FROM product_batches WHERE sku=? LIMIT 1',(req.sku,)).fetchone()
                if tracked:
                    batches=c.execute('''SELECT * FROM product_batches WHERE sku=? AND remaining_quantity>0
                        AND (expires_at IS NULL OR expires_at>=?)
                        ORDER BY CASE WHEN expires_at IS NULL THEN 1 ELSE 0 END,expires_at,purchased_at,id''',
                        (req.sku,dt.date.today().isoformat())).fetchall()
                    available=sum(row['remaining_quantity'] for row in batches)
                    if available<req.quantity:
                        raise Conflict(f'insufficient unexpired batch stock: available {available}, requested {req.quantity}; reconcile batches or use an explicit discard')
                    remaining=req.quantity
                    for batch in batches:
                        if not remaining: break
                        take=min(remaining,batch['remaining_quantity'])
                        c.execute('UPDATE product_batches SET remaining_quantity=remaining_quantity-? WHERE id=?',(take,batch['id']))
                        c.execute('INSERT INTO batch_consumptions(event_key,batch_id,quantity,created_at) VALUES(?,?,?,?)',
                                  (req.idempotency_key,batch['id'],take,now.isoformat()))
                        allocations.append({'batch_id':batch['id'],'quantity':take,'expires_at':batch['expires_at']})
                        remaining-=take
                result=self.inventory._append(c,event)
                event_key=req.idempotency_key
            else:
                state=self.inventory._state(c,req.sku)
                if state['version']!=req.expected_version: raise Conflict('stale version')
                result={'sku':req.sku,'version':state['version'],'ledger_quantity':state['quantity'],'duplicate':False,'no_consumption_event':True}
                event_key=None
            cur=c.execute('''INSERT INTO consumption_observations
                (observation_key,sku,observed_on,quantity,event_key,created_at) VALUES(?,?,?,?,?,?)''',
                (req.idempotency_key,req.sku,req.observed_on.isoformat(),req.quantity,event_key,now.isoformat()))
            return {'observation_id':cur.lastrowid,'duplicate':False,'inventory':result,'allocations':allocations}

    def forecast(self, sku: str, window: int = 7, horizon: int = 7, alpha: float = 0.3):
        if not 2<=window<=30 or not 1<=horizon<=30 or not 0<alpha<=1:
            raise ValueError('window 2..30, horizon 1..30, alpha (0,1] required')
        with self.inventory.connect() as c:
            rows=c.execute('''SELECT observed_on,SUM(quantity) AS quantity FROM consumption_observations
                WHERE sku=? GROUP BY observed_on ORDER BY observed_on''',(sku,)).fetchall()
        values=[int(r['quantity']) for r in rows]
        dates=[r['observed_on'] for r in rows]
        if len(values)<3:
            return {'sku':sku,'status':'INSUFFICIENT_DATA','observations':len(values),'forecast':[],
                    'message':'至少需要3个有记录的消费日期；未记录日期不会自动当作零消耗。'}
        parsed=[dt.date.fromisoformat(x) for x in dates]
        if any((parsed[i]-parsed[i-1]).days != 1 for i in range(1,len(parsed))):
            return {'sku':sku,'status':'GAPPED_DATA','observations':len(values),'observed_dates':dates,'forecast':[],
                    'message':'观测日期存在缺口。请补录缺失日期的实际消耗量；明确的零消耗可以记录为0，不能把缺失记录当作零。'}
        sma=sum(values[-window:])/len(values[-window:])
        level=float(values[0])
        for value in values[1:]: level=alpha*value+(1-alpha)*level
        ses=level
        errors=[]
        # Expanding one-step-ahead backtest; each prediction uses only earlier observations.
        for idx in range(2,len(values)):
            hist=values[:idx]; pred=hist[0]
            for v in hist[1:]: pred=alpha*v+(1-alpha)*pred
            errors.append(abs(values[idx]-pred))
        start=dt.date.fromisoformat(dates[-1])+dt.timedelta(days=1)
        forecast=[{'date':(start+dt.timedelta(days=i)).isoformat(),'sma':round(sma,3),'ses':round(ses,3)} for i in range(horizon)]
        return {'sku':sku,'status':'FORECAST_AVAILABLE','observations':len(values),'observed_dates':dates,
                'window':window,'alpha':alpha,'sma_daily':round(sma,3),'ses_daily':round(ses,3),
                'backtest_mae_ses':round(sum(errors)/len(errors),3) if errors else None,
                'forecast':forecast,'caveat':'仅使用明确记录的消费日期；没有记录不等于零消耗。MAE为小样本滚动回测，不代表未来效果保证。'}

    def put_memory(self, req: MemoryInput, now: dt.datetime | None = None):
        now=now or dt.datetime.now(UTC)
        if req.expires_at and req.expires_at<=now: raise ValueError('expires_at must be in the future')
        with self.inventory.connect() as c:
            c.execute('''INSERT INTO household_memories
                (memory_key,memory_type,value,confidence,source,updated_at,expires_at,status)
                VALUES(?,?,?,?,?,?,?,'ACTIVE') ON CONFLICT(memory_key) DO UPDATE SET
                memory_type=excluded.memory_type,value=excluded.value,confidence=excluded.confidence,
                source=excluded.source,updated_at=excluded.updated_at,expires_at=excluded.expires_at,status='ACTIVE' ''',
                (req.memory_key,req.memory_type,req.value,req.confidence,'USER_CONFIRMED',now.isoformat(),req.expires_at.isoformat() if req.expires_at else None))
        return {'memory_key':req.memory_key,'status':'ACTIVE','source':'USER_CONFIRMED'}

    def memories(self, now: dt.datetime | None = None):
        now=now or dt.datetime.now(UTC)
        with self.inventory.connect() as c:
            c.execute("UPDATE household_memories SET status='EXPIRED' WHERE status='ACTIVE' AND expires_at IS NOT NULL AND expires_at<=?",(now.isoformat(),))
            rows=c.execute("SELECT memory_key,memory_type,value,confidence,source,updated_at,expires_at,status FROM household_memories WHERE status='ACTIVE' ORDER BY updated_at DESC").fetchall()
        return [dict(r) for r in rows]

    def resolve_reminder(self, reminder_id: str, status: Literal['DONE','DISMISSED']):
        with self.inventory.connect() as c:
            cur=c.execute("UPDATE reminders SET status=? WHERE id=? AND status='OPEN'",(status,reminder_id))
            if not cur.rowcount:
                row=c.execute('SELECT status FROM reminders WHERE id=?',(reminder_id,)).fetchone()
                if not row: raise KeyError(reminder_id)
                return {'id':reminder_id,'status':row['status'],'changed':False}
            return {'id':reminder_id,'status':status,'changed':True}

    def generate_reminders(self, within_days: int = 7, today: dt.date | None = None):
        today=today or dt.date.today(); alerts=self.expiry_alerts(within_days,today); created=[]
        now=dt.datetime.now(UTC).isoformat()
        with self.inventory.connect() as c:
            active_keys={f"expiry:{row['id']}:{row['expires_at']}" for row in c.execute(
                "SELECT id,expires_at FROM product_batches WHERE remaining_quantity>0 AND expires_at IS NOT NULL")}
            # A reminder is no longer actionable after its batch is fully consumed
            # or replaced by a stocktake. Close it automatically on the next sweep.
            open_rows=c.execute("SELECT id,reminder_key FROM reminders WHERE status='OPEN' AND kind='EXPIRY'").fetchall()
            for row in open_rows:
                if row['reminder_key'] not in active_keys:
                    c.execute("UPDATE reminders SET status='AUTO_RESOLVED' WHERE id=? AND status='OPEN'",(row['id'],))
            for a in alerts:
                key=f"expiry:{a['id']}:{a['expires_at']}"
                rid=uuid.uuid4().hex
                msg=(f"商品 {a['sku']} 已过期，请检查并确认处理" if a['status']=='EXPIRED'
                     else f"商品 {a['sku']} 将于 {a['expires_at']} 到期，请检查使用计划")
                cur=c.execute('''INSERT OR IGNORE INTO reminders
                    (id,reminder_key,sku,kind,message,due_on,status,created_at) VALUES(?,?,?,?,?,?,?,?)''',
                    (rid,key,a['sku'],'EXPIRY',msg,a['expires_at'],'OPEN',now))
                if cur.rowcount: created.append({'id':rid,'sku':a['sku'],'kind':'EXPIRY','message':msg,'due_on':a['expires_at']})
            rows=c.execute("SELECT id,sku,kind,message,due_on,status,created_at FROM reminders WHERE status='OPEN' ORDER BY due_on").fetchall()
        return {'created':created,'open_reminders':[dict(r) for r in rows]}
