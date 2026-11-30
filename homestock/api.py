import os, threading, asyncio, datetime as dt
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from pathlib import Path
import hashlib
from .decision import Decisions, Product, ReceiptConfirm, PlanArgs, ShoppingListInput, SKUArgs, MatchArgs, ocr_image
from pydantic import BaseModel, ConfigDict, Field, model_validator
from agent_core.runtime import Runtime, Store, Tool
from agent_core.llm import ChatPlanner
from .inventory import Inventory, InventoryEvent, Conflict
from .lifecycle import Lifecycle, BatchPurchase, BatchReconcile, BatchConsume, BatchAllocation, InventoryStocktake, ConsumptionObservation, MemoryInput

class Query(BaseModel):
    query:str=Field(min_length=1,max_length=2000)
class StockArgs(BaseModel):
    model_config=ConfigDict(extra='forbid')
    sku:str=Field(min_length=1,max_length=100)
class EmptyArgs(BaseModel):
    model_config=ConfigDict(extra='forbid')
class ConsumeArgs(BaseModel):
    model_config=ConfigDict(extra='forbid')
    sku:str=Field(min_length=1,max_length=100)
    quantity:int=Field(gt=0,le=100000)
class ReconcileArgs(BaseModel):
    model_config=ConfigDict(extra='forbid')
    sku:str=Field(min_length=1,max_length=100)
    allocations:list[BatchAllocation]=Field(min_length=1,max_length=50)
class AgentStocktakeArgs(BaseModel):
    model_config=ConfigDict(extra='forbid')
    sku:str=Field(min_length=1,max_length=100)
    counted_quantity:int=Field(ge=0,le=1000000)
    allocations:list[BatchAllocation]=Field(max_length=50)

    @model_validator(mode='after')
    def allocations_match_count(self):
        if sum(item.quantity for item in self.allocations)!=self.counted_quantity:
            raise ValueError('batch allocation total must equal counted_quantity')
        return self
class PurchaseArgs(BaseModel):
    model_config=ConfigDict(extra='forbid')
    sku:str=Field(min_length=1,max_length=100)
    quantity:int=Field(gt=0,le=100000)
    expires_at:dt.date|None=None
    unit_cost_cents:int|None=Field(default=None,ge=0,le=10000000)
    location:str|None=Field(default=None,max_length=100)
class Approval(BaseModel):
    approved:bool

def create_app(db_path='homestock.db',planner=None,reminder_interval_seconds=None,*,
               ocr_extractor=None,recognition_service=None,auth_users=None,
               inspection=None,runtime_class=None,inventory=None,**_ignored):
    """构建 HomeStock API。

    ``ocr_extractor``：可注入 ``(bytes)->str`` 的 OCR，取代本地 Tesseract（离线测试/云端 OCR）。
    ``recognition_service``：可注入 ``recognize(data,mime)->{name,barcode}`` 的多模态识别服务。
    ``auth_users``：注入 :class:`homestock.auth.Users` 后，API 写接口要求 Bearer 令牌。
    ``inspection``：注入 :class:`homestock.inspection.StockInspection`，纳入生命周期调度。
    ``runtime_class``：替换 Agent 运行时（如 ``GraphRuntime``）。
    ``**_ignored``：容忍旧版调用方传入的兼容参数（如 ``inspection_seconds``）。
    """
    inventory=inventory or Inventory(db_path)
    lock=threading.Lock(); decisions=Decisions(inventory); lifecycle=Lifecycle(inventory, decisions)
    interval=float(reminder_interval_seconds if reminder_interval_seconds is not None else os.environ.get('HOMESTOCK_REMINDER_INTERVAL_SECONDS','3600'))
    if interval<1: raise ValueError('reminder interval must be at least 1 second')
    scheduler={'running':False,'last_run_at':None,'last_error':None,'interval_seconds':interval}
    async def reminder_loop():
        while True:
            try:
                await asyncio.to_thread(lifecycle.generate_reminders,7)
                scheduler.update(running=True,last_run_at=dt.datetime.now(dt.timezone.utc).isoformat(),last_error=None)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                scheduler.update(running=True,last_error=type(exc).__name__)
            await asyncio.sleep(interval)
    @asynccontextmanager
    async def lifespan(app):
        app.state.reminder_task=asyncio.create_task(reminder_loop())
        stop=threading.Event()
        insp_task=None
        if inspection is not None:
            async def inspection_loop():
                while not stop.is_set():
                    try: await asyncio.to_thread(inspection.check)
                    except Exception: pass
                    await asyncio.wait_for(asyncio.to_thread(stop.wait,interval),timeout=interval+1)
            insp_task=asyncio.create_task(inspection_loop())
        try:
            yield
        finally:
            stop.set()
            app.state.reminder_task.cancel()
            try: await app.state.reminder_task
            except asyncio.CancelledError: pass
            if insp_task is not None:
                insp_task.cancel()
                try: await insp_task
                except asyncio.CancelledError: pass
            scheduler['running']=False
    app=FastAPI(title='HomeStock local household inventory',lifespan=lifespan)

    # ---- 可选 Bearer 令牌鉴权：写操作要求有效令牌 ----
    if auth_users is not None:
        import hmac
        @app.middleware('http')
        async def token_guard(request,call_next):
            if request.method in ('POST','PUT','PATCH','DELETE') and request.url.path.startswith('/api/'):
                header=request.headers.get('authorization','')
                token=header[7:] if header.lower().startswith('bearer ') else ''
                if not auth_users.authenticate(token):
                    from starlette.responses import JSONResponse
                    return JSONResponse({'detail':'invalid or missing bearer token'},status_code=401)
            return await call_next(request)
    def query_stock(sku):
        """Query confirmed ledger for an exact SKU; physical quantity may be unknown."""
        return inventory.get(sku)
    def consume_stock(sku,quantity):
        state=inventory.get(sku)
        return lifecycle.consume_fefo(BatchConsume(sku=sku,quantity=quantity,expected_version=state['version'],idempotency_key='agent:'+__import__('uuid').uuid4().hex))
    def reconcile_stock(sku,allocations):
        state=inventory.get(sku)
        return lifecycle.reconcile_batches(BatchReconcile(sku=sku,expected_version=state['version'],allocations=allocations))
    def stocktake_inventory(sku,counted_quantity,allocations):
        state=inventory.get(sku)
        return lifecycle.stocktake(InventoryStocktake(sku=sku,counted_quantity=counted_quantity,
            expected_version=state['version'],idempotency_key='agent-stocktake:'+__import__('uuid').uuid4().hex,
            allocations=allocations))
    def record_purchase(sku,quantity,expires_at=None,unit_cost_cents=None,location=None):
        if not any(product.sku==sku for product in decisions.products()):
            raise ValueError('unknown SKU; create the product first')
        state=inventory.get(sku)
        return lifecycle.purchase_batch(BatchPurchase(sku=sku,quantity=quantity,expected_version=state['version'],
            idempotency_key='agent-purchase:'+__import__('uuid').uuid4().hex,expires_at=expires_at,
            unit_cost_cents=unit_cost_cents,location=location))
    def forecast_stock(sku,lookback_days=60,horizon_days=7):
        return lifecycle.forecast(sku,lookback_days,horizon_days)
    def household_preferences(): return lifecycle.memories()
    def purchase_memory(sku,recent_days=10):
        """Summarize a SKU's confirmed purchase history (long-term habit memory)."""
        from .memory import purchase_memory as summarize
        return summarize(inventory.history(sku),recent_days)
    def stock_alerts(warning_days=7):
        """Active inventory reminders within ``warning_days``."""
        return lifecycle.generate_reminders(warning_days)
    class ForecastArgs(BaseModel):
        model_config=ConfigDict(extra='forbid')
        sku:str=Field(min_length=1,max_length=100)
        lookback_days:int=Field(default=60,ge=1,le=365)
        horizon_days:int=Field(default=7,ge=1,le=90)
    class MemoryArgs(BaseModel):
        model_config=ConfigDict(extra='forbid')
        sku:str=Field(min_length=1,max_length=100)
        recent_days:int=Field(default=10,ge=1,le=365)
    class AlertsArgs(BaseModel):
        model_config=ConfigDict(extra='forbid')
        warning_days:int=Field(default=7,ge=0,le=365)
    def agent_tools(p):
        return [Tool('query_inventory',StockArgs,query_stock),Tool('estimate_inventory',SKUArgs,decisions.estimate),
            Tool('forecast_consumption',ForecastArgs,forecast_stock),Tool('get_household_preferences',EmptyArgs,household_preferences),
            Tool('query_purchase_memory',MemoryArgs,purchase_memory),Tool('query_stock_alerts',AlertsArgs,stock_alerts),
            Tool('match_product',MatchArgs,decisions.match),Tool('plan_shopping',PlanArgs,decisions.plan),
            Tool('consume_inventory',ConsumeArgs,consume_stock,True),Tool('reconcile_inventory',ReconcileArgs,reconcile_stock,True),
            Tool('stocktake_inventory',AgentStocktakeArgs,stocktake_inventory,True),
            Tool('record_received_purchase',PurchaseArgs,record_purchase,True)]
    @app.get('/')
    def page(): return FileResponse(Path(__file__).with_name('index.html'))
    @app.get('/api/v1/dashboard')
    def dashboard():
        catalog=decisions.products()
        stock=[]
        for product in catalog:
            state=inventory.get(product.sku)
            batches=lifecycle.batches(product.sku)
            stock.append({**product.model_dump(),**state,
                          'tracked_batch_quantity':sum(b['remaining_quantity'] for b in batches),
                          'batch_count':sum(1 for b in batches if b['remaining_quantity']>0)})
        reminders=lifecycle.generate_reminders(7)
        expiry=lifecycle.expiry_alerts(7)
        return {'products':stock,'summary':{'product_count':len(stock),
                'known_ledger_skus':sum(1 for x in stock if x['record_exists']),
                'open_reminders':len(reminders['open_reminders']),
                'expiring_batches':len(expiry)},
                'reminders':reminders['open_reminders'],'expiry_alerts':expiry}
    @app.get('/api/v1/reminders/scheduler')
    def reminder_scheduler(): return dict(scheduler)
    @app.get('/api/v1/alerts/inspection')
    def inspection_status():
        if inspection is None: return {'enabled':False,'interval_seconds':0,'latest':None}
        return inspection.latest()
    @app.get('/api/v1/agent/status')
    def agent_status():
        base_url=os.environ.get('LLM_BASE_URL','https://api.deepseek.com')
        return {'configured':bool(os.environ.get('LLM_API_KEY')),'provider':'DeepSeek' if 'deepseek.com' in base_url else 'OpenAI-compatible','base_url':base_url,
                'model':os.environ.get('LLM_MODEL','deepseek-flash'),'api_key_present':bool(os.environ.get('LLM_API_KEY'))}
    @app.get('/api/v1/products')
    def products(): return [p.model_dump() for p in decisions.products()]
    @app.post('/api/v1/products')
    def product(p:Product): return decisions.save_product(p)
    @app.post('/api/v1/products/match')
    def match(p:MatchArgs): return decisions.match(p.text)
    @app.post('/api/v1/receipts/draft')
    def draft(p:Query): return decisions.draft(p.query)
    @app.post('/api/v1/receipts/image')
    async def image(req:Request):
        data=bytearray()
        async for chunk in req.stream():
            data.extend(chunk)
            if len(data)>5*1024*1024: raise HTTPException(413,'image too large')
        try:
            text=await asyncio.to_thread(ocr_image,bytes(data),ocr_extractor)
            return decisions.draft(text,hashlib.sha256(data).hexdigest())
        except ValueError as e: raise HTTPException(422,str(e))
        except Exception: raise HTTPException(503,'OCR unavailable or failed')
    @app.post('/api/v1/products/recognize')
    async def recognize(req:Request):
        """多模态商品识别：图片 → 商品名/条码 → 目录匹配（实体消歧）。

        优先用注入的视觉服务；未注入时依据图片 OCR 文本做目录匹配。
        识别结果不直接入库，返回候选供人工确认。
        """
        data=bytearray()
        async for chunk in req.stream():
            data.extend(chunk)
            if len(data)>5*1024*1024: raise HTTPException(413,'image too large')
        mime=req.headers.get('content-type','image/png').split(';')[0].strip() or 'image/png'
        if not mime.startswith('image/'): raise HTTPException(422,'image content type required')
        try:
            if recognition_service is not None:
                recognized=await asyncio.to_thread(recognition_service.recognize,bytes(data),mime)
                name=str(recognized.get('name') or '')
                if recognized.get('barcode'):
                    match=decisions.match(str(recognized['barcode']))
                else:
                    match=decisions.match(name) if name else {'candidates':[],'exact_unique':None}
                return {'source':'vision','name':name,'barcode':recognized.get('barcode'),
                        'match':match,'requires_confirmation':True}
            # 无视觉服务：用 OCR 文本走同一匹配链路
            text=await asyncio.to_thread(ocr_image,bytes(data),ocr_extractor)
            first=next((l.strip() for l in text.splitlines() if l.strip()),'')
            return {'source':'ocr','name':first,'barcode':None,
                    'match':decisions.match(first) if first else {'candidates':[],'exact_unique':None},
                    'requires_confirmation':True}
        except ValueError as e: raise HTTPException(422,str(e))
        except Exception: raise HTTPException(503,'recognition unavailable or failed')
    @app.post('/api/v1/receipts/{rid}/confirm')
    def confirm(rid:str,p:ReceiptConfirm):
        try: return decisions.confirm(rid,p)
        except Conflict as e: raise HTTPException(409,str(e))
        except KeyError: raise HTTPException(404,'receipt not found')
    @app.get('/api/v1/inventory/{sku}/estimate')
    def estimate(sku:str): return decisions.estimate(sku)
    @app.post('/api/v1/shopping/plan')
    def plan(p:PlanArgs):
        try: return decisions.plan(p.budget_cents)
        except ValueError as e: raise HTTPException(422,str(e))
    @app.post('/api/v1/shopping/lists')
    def save_shopping_list(p:ShoppingListInput):
        try: return decisions.save_shopping_list(p)
        except ValueError as e: raise HTTPException(422,str(e))
    @app.get('/api/v1/shopping/lists/active')
    def active_shopping_list(): return decisions.shopping_list()
    @app.post('/api/v1/shopping/lists/{list_id}/close')
    def close_shopping_list(list_id:str,status:str='COMPLETED'):
        try: return decisions.close_shopping_list(list_id,status)
        except ValueError as e: raise HTTPException(422,str(e))
        except KeyError: raise HTTPException(404,'shopping list not found')
    @app.post('/api/v1/inventory/batches')
    def batch_purchase(p:BatchPurchase):
        if not any(x.sku==p.sku for x in decisions.products()): raise HTTPException(404,'unknown SKU')
        try: return lifecycle.purchase_batch(p)
        except Conflict as e: raise HTTPException(409,str(e))
    @app.post('/api/v1/inventory/batches/reconcile')
    def batch_reconcile(p:BatchReconcile):
        try: return lifecycle.reconcile_batches(p)
        except Conflict as e: raise HTTPException(409,str(e))
    @app.post('/api/v1/inventory/stocktake')
    def stocktake(p:InventoryStocktake):
        try: return lifecycle.stocktake(p)
        except Conflict as e: raise HTTPException(409,str(e))
    @app.post('/api/v1/inventory/batches/consume')
    def batch_consume(p:BatchConsume):
        try: return lifecycle.consume_fefo(p)
        except Conflict as e: raise HTTPException(409,str(e))
    @app.get('/api/v1/inventory/batches')
    def batches(sku:str|None=None): return lifecycle.batches(sku)
    @app.get('/api/v1/inventory/expiry-alerts')
    def expiry_alerts(within_days:int=7):
        if not 0<=within_days<=365: raise HTTPException(422,'within_days must be 0..365')
        return lifecycle.expiry_alerts(within_days)
    @app.post('/api/v1/consumption/observations')
    def consumption_observation(p:ConsumptionObservation):
        try: return lifecycle.record_consumption(p)
        except Conflict as e: raise HTTPException(409,str(e))
    @app.get('/api/v1/consumption/{sku}/forecast')
    def consumption_forecast(sku:str,window:int=7,horizon:int=7,alpha:float=0.3):
        try: return lifecycle.forecast(sku,window,horizon,alpha)
        except ValueError as e: raise HTTPException(422,str(e))
    @app.post('/api/v1/memories')
    def put_memory(p:MemoryInput):
        try: return lifecycle.put_memory(p)
        except ValueError as e: raise HTTPException(422,str(e))
    @app.get('/api/v1/memories')
    def memories(): return lifecycle.memories()
    @app.post('/api/v1/reminders/refresh')
    def refresh_reminders(within_days:int=7):
        if not 0<=within_days<=365: raise HTTPException(422,'within_days must be 0..365')
        return lifecycle.generate_reminders(within_days)
    @app.get('/api/v1/reminders')
    def reminders(): return lifecycle.generate_reminders(0)['open_reminders']
    @app.post('/api/v1/reminders/{reminder_id}/resolve')
    def resolve_reminder(reminder_id:str,status:str='DONE'):
        if status not in ('DONE','DISMISSED'): raise HTTPException(422,'status must be DONE or DISMISSED')
        try: return lifecycle.resolve_reminder(reminder_id,status)
        except KeyError: raise HTTPException(404,'reminder not found')
    @app.post('/api/v1/inventory/events')
    def append(event:InventoryEvent):
        if lifecycle.batches(event.sku) and event.kind in ('PURCHASE','CONSUME','DISCARD','RECONCILE'):
            raise HTTPException(409,'this SKU is batch-tracked; use batch purchase, FEFO consume, or atomic stocktake commands')
        try: return inventory.append(event)
        except Conflict as e: raise HTTPException(409,str(e))
    @app.get('/api/v1/inventory/{sku}')
    def stock(sku:str): return inventory.get(sku)
    @app.get('/api/v1/inventory/{sku}/history')
    def history(sku:str): return inventory.history(sku)
    @app.post('/api/v1/agent/runs')
    def run(req:Query):
        try: p=planner if planner is not None else ChatPlanner.from_env()
        except KeyError: raise HTTPException(503,'Set LLM_API_KEY in the local environment; DeepSeek endpoint and model have defaults')
        rt_class=runtime_class or Runtime
        with lock:
            try: return rt_class(Store(db_path),agent_tools(p),p).start(req.query)
            finally:
                if planner is None: p.client.close()
    @app.post('/api/v1/agent/runs/{rid}/approval')
    def approve(rid:str,req:Approval):
        try: p=planner if planner is not None else ChatPlanner.from_env()
        except KeyError: raise HTTPException(503,'Set LLM_API_KEY in the local environment; DeepSeek endpoint and model have defaults')
        rt_class=runtime_class or Runtime
        with lock:
            try:
                return rt_class(Store(db_path),agent_tools(p),p).advance(rid,req.approved)
            except KeyError: raise HTTPException(404,'run not found')
            finally:
                if planner is None: p.client.close()
    @app.get('/api/v1/agent/runs/{rid}')
    def get(rid:str):
        try: return Store(db_path).load(rid)
        except KeyError: raise HTTPException(404,'run not found')
    @app.get('/api/v1/agent/runs/{rid}/traces')
    def traces(rid:str):
        get(rid); return Store(db_path).traces(rid)
    return app
def configured_app(db_path='homestock.db',planner=None,**kwargs):
    """按环境变量装配完整服务：PostgreSQL DSN、用户令牌、库存巡检。

    - ``HOMESTOCK_POSTGRES_DSN`` / ``DB_DSN``：非空时用 :class:`PostgresInventory`
      替代 SQLite；需安装 ``psycopg[binary]``。
    - ``HOMESTOCK_REQUIRE_AUTH=1``：创建 ``Users`` 并启用 Bearer 令牌鉴权。
    - ``HOMESTOCK_REDIS_URL``：用 Redis 租约协调多副本巡检（需 ``redis``）。
    - ``inspection_seconds``：巡检周期（0 表示关闭）。
    """
    dsn=os.environ.get('HOMESTOCK_POSTGRES_DSN') or os.environ.get('DB_DSN')
    inv=None
    if dsn:
        try:
            from .postgres import PostgresInventory
        except ImportError as e:
            raise RuntimeError('PostgreSQL backend needs psycopg[binary]') from e
        inv=PostgresInventory(dsn)
        kwargs['inventory']=inv
    if os.environ.get('HOMESTOCK_REQUIRE_AUTH','').lower() in ('1','true','yes'):
        from .auth import Users
        import sqlite3 as _sqlite
        if inv is not None:
            conn=inv.connect
        else:
            def conn():
                c=_sqlite.connect(str(db_path)); c.row_factory=_sqlite.Row; return c
        kwargs['auth_users']=Users(conn)
    interval=kwargs.pop('inspection_seconds',None)
    if interval is not None and float(interval)>0:
        from .inspection import StockInspection
        from .decision import Decisions
        target=inv or Inventory(db_path)
        lease=None
        redis_url=os.environ.get('HOMESTOCK_REDIS_URL')
        if redis_url:
            from .inspection import RedisInspectionLease
            lease=RedisInspectionLease(redis_url,'homestock')
        kwargs['inspection']=StockInspection(target,Decisions(target),float(interval),
                                              warning_days=7,lease=lease)
    return create_app(db_path,planner,**kwargs)

app=create_app(os.environ.get('HOMESTOCK_DB','homestock.db'))
