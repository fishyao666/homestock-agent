"""Local household decision services. Estimates are not confirmed facts."""
import re, unicodedata, datetime as dt, hashlib, json, shutil, subprocess, tempfile, math
from pathlib import Path
from difflib import SequenceMatcher
from pydantic import BaseModel, Field, ConfigDict, StrictInt
from .inventory import InventoryEvent, Conflict
from .search import bm25

class Product(BaseModel):
    model_config=ConfigDict(extra='forbid')
    sku:str=Field(min_length=1,max_length=100,pattern=r'^[a-zA-Z0-9_-]+$')
    name:str=Field(min_length=1,max_length=120)
    aliases:list[str]=Field(default_factory=list,max_length=20)
    price_cents:StrictInt=Field(gt=0,le=1000000)
    target_quantity:StrictInt=Field(ge=0,le=20)
    barcode:str|None=Field(default=None,max_length=40)

class ReceiptLine(BaseModel):
    sku:str
    quantity:StrictInt=Field(gt=0,le=1000)
    expected_version:StrictInt=Field(ge=0)

class ReceiptConfirm(BaseModel):
    lines:list[ReceiptLine]=Field(min_length=1,max_length=50)

class PlanArgs(BaseModel):
    budget_cents:StrictInt=Field(ge=0,le=100000)

class ShoppingLineInput(BaseModel):
    model_config=ConfigDict(extra='forbid')
    sku:str=Field(min_length=1,max_length=100)
    quantity:StrictInt=Field(gt=0,le=100000)

class ShoppingListInput(BaseModel):
    model_config=ConfigDict(extra='forbid')
    budget_cents:StrictInt=Field(ge=0,le=100000)
    items:list[ShoppingLineInput]=Field(min_length=1,max_length=100)

class SKUArgs(BaseModel):
    sku:str=Field(min_length=1,max_length=100)

class MatchArgs(BaseModel):
    text:str=Field(min_length=1,max_length=120)


def normalize(text):
    text=unicodedata.normalize('NFKC',text).lower().replace('毫升','ml').replace('千克','kg').replace('克','g').replace('升','l')
    return re.sub(r'\s+','',text)

def spec(text):
    return set(re.findall(r'\d+(?:\.\d+)?(?:ml|kg|g|l|片|盒|瓶)',normalize(text)))

class Decisions:
    def __init__(self, inventory):
        self.inventory=inventory
        with inventory.connect() as c:
            c.executescript('''CREATE TABLE IF NOT EXISTS products(sku TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS receipt_drafts(id TEXT PRIMARY KEY, text TEXT NOT NULL, status TEXT NOT NULL, confirmation TEXT, result TEXT);
            CREATE TABLE IF NOT EXISTS shopping_lists(id TEXT PRIMARY KEY, status TEXT NOT NULL, budget_cents INTEGER NOT NULL, total_cents INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_one_open_shopping_list ON shopping_lists(status) WHERE status='OPEN';
            CREATE TABLE IF NOT EXISTS shopping_list_items(id TEXT PRIMARY KEY, list_id TEXT NOT NULL, sku TEXT NOT NULL, name TEXT NOT NULL, quantity INTEGER NOT NULL, unit_price_cents INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'OPEN', UNIQUE(list_id,sku));''')
    def save_product(self,p):
        with self.inventory.connect() as c:
            c.execute('INSERT INTO products VALUES(?,?) ON CONFLICT(sku) DO UPDATE SET payload=excluded.payload',(p.sku,p.model_dump_json()))
        return p.model_dump()
    def products(self):
        with self.inventory.connect() as c:
            return [Product.model_validate_json(r[0]) for r in c.execute('SELECT payload FROM products ORDER BY sku')]
    def match(self,text):
        """商品匹配 + 实体消歧。

        综合三路信号：规范化别名的最长公共子串相似度、BM25 词汇检索分数、
        条码/规格的强约束。条码精确命中直接判为唯一实体（无需人工确认），
        规格冲突（250ml vs 1L）直接排除候选。
        """
        needle=normalize(text); products=self.products()
        docs=[' '.join([p.name,*p.aliases]) for p in products]
        lexical=bm25(text,docs) if products else []
        max_lex=max(lexical) if lexical and max(lexical)>0 else 1.0
        barcode_hits=[]
        results=[]
        for idx,p in enumerate(products):
            names=[normalize(x) for x in [p.name,*p.aliases]]
            # 实体消歧 1：条码精确匹配（EAN/UPC 等，去空格与非数字）
            digits=re.sub(r'\D','',text)
            barcode_match=bool(digits and p.barcode and re.sub(r'\D','',p.barcode)==digits)
            if barcode_match: barcode_hits.append(p.sku)
            # 实体消歧 2：规格冲突排除
            if spec(text) and spec(p.name) and spec(text).isdisjoint(spec(p.name)): continue
            seq=max(SequenceMatcher(None,needle,n).ratio() for n in names)
            lex=lexical[idx]/max_lex if lexical else 0.0
            score=max(seq,lex)
            results.append({'sku':p.sku,'name':p.name,'score':round(score,4),
                            'barcode_match':barcode_match})
        if barcode_hits:
            results.sort(key=lambda x:(-int(x['barcode_match']),-x['score'],x['sku']))
            unique=barcode_hits[0] if len(barcode_hits)==1 else None
            return {'candidates':results[:5],'exact_unique':unique,
                    'requires_confirmation':unique is None,'matched_by':'barcode'}
        results.sort(key=lambda x:(-x['score'],x['sku']))
        exact=[r for r in results if r['score']>=1]
        return {'candidates':results[:5],'exact_unique':exact[0]['sku'] if len(exact)==1 else None,
                'requires_confirmation':True,'matched_by':'name'}
    def draft(self,text,identity=None):
        rid=identity or hashlib.sha256(text.encode()).hexdigest()
        with self.inventory.connect() as c:
            c.execute('INSERT OR IGNORE INTO receipt_drafts(id,text,status) VALUES(?,?,?)',(rid,text,'DRAFT'))
            row=c.execute('SELECT * FROM receipt_drafts WHERE id=?',(rid,)).fetchone()
        suggestions=[]
        for line in row['text'].splitlines()[:100]:
            if not line.strip(): continue
            # Only explicit xN/×N quantity; no inference from prices.
            m=re.search(r'\s*[x×]\s*(\d+)\s*$',line,re.I)
            name=line[:m.start()].strip() if m else line.strip()
            suggestions.append({'raw':line,'quantity':int(m.group(1)) if m else None,'match':self.match(name)})
        return {'id':rid,'status':row['status'],'text':row['text'],'suggestions':suggestions}
    def confirm(self,rid,req):
        payload=json.dumps(req.model_dump(),sort_keys=True)
        with self.inventory.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            row=c.execute('SELECT * FROM receipt_drafts WHERE id=?',(rid,)).fetchone()
            if not row: raise KeyError(rid)
            if row['status']=='CONFIRMED':
                if row['confirmation']!=payload: raise Conflict('receipt already confirmed with different lines')
                return json.loads(row['result'])
            if len({l.sku for l in req.lines})!=len(req.lines): raise Conflict('merge duplicate SKU lines first')
            result=[]
            for n,line in enumerate(req.lines):
                if not c.execute('SELECT 1 FROM products WHERE sku=?',(line.sku,)).fetchone(): raise Conflict('unknown SKU')
                e=InventoryEvent(sku=line.sku,kind='PURCHASE',quantity=line.quantity,expected_version=line.expected_version,idempotency_key='receipt:'+rid+':'+str(n))
                result.append(self.inventory._append(c,e))
            c.execute('UPDATE receipt_drafts SET status=?,confirmation=?,result=? WHERE id=?',('CONFIRMED',payload,json.dumps(result),rid))
            return result
    def estimate(self,sku,now=None):
        now=now or dt.datetime.now(dt.timezone.utc)
        history=self.inventory.history(sku)
        ledger=sum(r['delta'] for r in history)
        anchor=next((r for r in reversed(history) if r['kind']=='RECONCILE'),None)
        base={'sku':sku,'ledger_quantity':ledger,'version':len(history),'estimated_quantity':None,'daily_rate':None,'status':'UNKNOWN','requires_confirmation':True,'model':'observed_daily_mean_v1'}
        if not anchor: return base
        start=dt.datetime.fromisoformat(anchor['created_at']); days=(now-start).total_seconds()/86400
        if days<0: return base
        after=[r for r in history if r['version']>anchor['version']]
        if days<1/24:
            return dict(base,estimated_quantity=ledger,status='RECENT_COUNT',requires_confirmation=False)
        # Historical recorded consumption before latest count. Missing records bias estimates.
        prior=[r for r in history if r['version']<=anchor['version'] and r['kind']=='CONSUME']
        if len(prior)<2: return base
        window=(start-dt.datetime.fromisoformat(history[0]['created_at'])).total_seconds()/86400
        if window<2: return base
        rate=sum(-r['delta'] for r in prior)/window
        observed=sum(-r['delta'] for r in after if r['kind']=='CONSUME')
        missing=max(0,rate*days-observed)
        return dict(base,estimated_quantity=round(max(0,ledger-missing),2),daily_rate=round(rate,4),status='ESTIMATED',requires_confirmation=True,assumption='historical recorded consumption is representative; estimate is not a confidence interval')
    def plan(self,budget_cents):
        # Exact bounded integer optimization: maximize total target-gap units covered,
        # then minimize cost. Only recently reconciled inventory can generate proposals.
        from .lifecycle import Lifecycle
        lifecycle=Lifecycle(self.inventory,self)
        memories=lifecycle.memories()
        effective_budget=budget_cents
        applied_preferences=[]
        for memory in memories:
            if memory['memory_type']!='budget_preference': continue
            match=re.search(r'(?:[¥￥]\s*(\d+(?:\.\d+)?)|\b(\d+(?:\.\d+)?)\s*(?:元|块))',memory['value'])
            if match:
                cap=int(float(match.group(1) or match.group(2))*100)
                if cap<effective_budget:
                    effective_budget=cap
                    applied_preferences.append({'memory_key':memory['memory_key'],'type':'budget_cap','budget_cents':cap})
        candidates=[]; review=[]; signals=[]; exclusions=[]
        for p in self.products():
            s=self.estimate(p.sku)
            forecast=lifecycle.forecast(p.sku)
            expiring=[b for b in lifecycle.expiry_alerts(7) if b['sku']==p.sku]
            forecast_target=math.ceil(forecast['sma_daily']*7) if forecast.get('sma_daily') is not None else 0
            reorder_target=max(p.target_quantity,forecast_target)
            projected_expiry_loss=None
            if forecast.get('sma_daily') is not None:
                batches=[b for b in lifecycle.batches(p.sku) if b['remaining_quantity']>0]
                batches.sort(key=lambda b:(b['expires_at'] is None,b['expires_at'] or '9999-12-31',b['purchased_at']))
                remaining=[float(b['remaining_quantity']) for b in batches]
                today=dt.date.today()
                daily=max(0.0,float(forecast['sma_daily']))
                for day_offset in range(7):
                    current_day=today+dt.timedelta(days=day_offset)
                    demand=daily
                    for index,batch in enumerate(batches):
                        expiry=dt.date.fromisoformat(batch['expires_at']) if batch['expires_at'] else None
                        if expiry is not None and expiry<current_day: continue
                        used=min(remaining[index],demand)
                        remaining[index]-=used; demand-=used
                        if demand<=0: break
                    for index,batch in enumerate(batches):
                        expiry=dt.date.fromisoformat(batch['expires_at']) if batch['expires_at'] else None
                        if expiry is not None and expiry<=current_day and remaining[index]>0:
                            remaining[index]=0
                projected_expiry_loss=round(sum(b['remaining_quantity'] for b in batches)-sum(remaining),3)
            signals.append({'sku':p.sku,'forecast_status':forecast['status'],
                'forecast_daily':forecast.get('sma_daily'),'expiring_quantity':sum(b['remaining_quantity'] for b in expiring),
                'expiring_batches':len(expiring),'forecast_seven_day_target':reorder_target,
                'projected_expiry_loss_7d':projected_expiry_loss})
            if s['requires_confirmation']:
                review.append({'sku':p.sku,'reason':'inventory needs confirmation'}); continue
            avoid=next((m for m in memories if m['memory_type']=='avoid_product' and
                normalize(m['value']) in [normalize(p.sku),normalize(p.name),*[normalize(a) for a in p.aliases]]),None)
            if avoid:
                exclusions.append({'sku':p.sku,'reason':'用户确认的避免购买偏好','memory_key':avoid['memory_key']})
                continue
            effective_stock=s['ledger_quantity']-(projected_expiry_loss or 0)
            gap=max(0,math.ceil(reorder_target-effective_stock))
            if gap: candidates.append((p,gap))
        # Pareto DP keyed by attainable covered units; minimal cost for each count.
        if len(candidates)>100: raise ValueError('at most 100 purchase candidates supported in local prototype')
        states={0:(0,[])}
        for p,gap in candidates:
            nxt={}
            for units,(cost,lines) in states.items():
                for q in range(gap+1):
                    nc=cost+p.price_cents*q; nu=units+q
                    if nc>effective_budget: continue
                    if nu not in nxt or nc<nxt[nu][0]: nxt[nu]=(nc,lines+([{'sku':p.sku,'name':p.name,'quantity':q,'unit_price_cents':p.price_cents}] if q else []))
            states=nxt
        units=max(states); cost,lines=states[units]
        duplicates=[]; products=self.products()
        for i,p in enumerate(products):
            for other in products[i+1:]:
                if normalize(p.name)==normalize(other.name) or set(normalize(x) for x in p.aliases+[p.name]) & set(normalize(x) for x in other.aliases+[other.name]):
                    duplicates.append({'skus':[p.sku,other.sku],'names':[p.name,other.name],'reason':'商品名称或别名重复，请确认是否为同一商品'})
        return {'budget_cents':budget_cents,'effective_budget_cents':effective_budget,'total_cents':cost,'items':lines,'needs_confirmation':review,'excluded_by_preferences':exclusions,'applied_preferences':applied_preferences,'covered_units':units,'signals':signals,'possible_duplicates':duplicates,'requires_approval':True,'objective':'maximize target-gap units, then minimize cost within the user budget and any parseable confirmed budget cap; confirmed avoid-product memories are excluded'}

    def save_shopping_list(self,req:ShoppingListInput,now=None):
        import datetime as dt, uuid
        now=now or dt.datetime.now(dt.timezone.utc).isoformat()
        recommendation=self.plan(req.budget_cents)
        allowed={item['sku']:item for item in recommendation['items']}
        products={p.sku:p for p in self.products()}
        if len({item.sku for item in req.items})!=len(req.items): raise ValueError('duplicate SKU lines must be merged')
        for item in req.items:
            if item.sku not in allowed or item.quantity>allowed[item.sku]['quantity']:
                raise ValueError(f'{item.sku} is not in the current purchase recommendation or exceeds its suggested quantity')
        with self.inventory.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            row=c.execute("SELECT * FROM shopping_lists WHERE status='OPEN'").fetchone()
            if row is None:
                list_id=uuid.uuid4().hex
                c.execute("INSERT INTO shopping_lists(id,status,budget_cents,total_cents,created_at,updated_at) VALUES(?,'OPEN',?,0,?,?)",
                          (list_id,recommendation['effective_budget_cents'],now,now))
            else: list_id=row['id']
            existing={r['sku'] for r in c.execute("SELECT sku FROM shopping_list_items WHERE list_id=? AND status='OPEN'",(list_id,))}
            added=[]; already=[]
            for item in req.items:
                if item.sku in existing:
                    already.append(item.sku); continue
                product=products[item.sku]
                item_id=uuid.uuid4().hex
                c.execute("INSERT INTO shopping_list_items(id,list_id,sku,name,quantity,unit_price_cents,status) VALUES(?,?,?,?,?,?,'OPEN')",
                          (item_id,list_id,item.sku,product.name,item.quantity,product.price_cents))
                added.append({'sku':item.sku,'quantity':item.quantity})
            total=c.execute("SELECT COALESCE(SUM(quantity*unit_price_cents),0) FROM shopping_list_items WHERE list_id=? AND status='OPEN'",(list_id,)).fetchone()[0]
            budget=c.execute('SELECT budget_cents FROM shopping_lists WHERE id=?',(list_id,)).fetchone()[0]
            if total>budget: raise ValueError('combined shopping list exceeds the confirmed budget')
            c.execute('UPDATE shopping_lists SET total_cents=?,updated_at=? WHERE id=?',(total,now,list_id))
            return {'id':list_id,'status':'OPEN','budget_cents':budget,'total_cents':total,
                    'added':added,'already_listed':already,'items':[dict(r) for r in c.execute("SELECT * FROM shopping_list_items WHERE list_id=? AND status='OPEN' ORDER BY sku",(list_id,))]}

    def shopping_list(self):
        with self.inventory.connect() as c:
            row=c.execute("SELECT * FROM shopping_lists WHERE status='OPEN'").fetchone()
            if not row:return None
            return {**dict(row),'items':[dict(r) for r in c.execute("SELECT * FROM shopping_list_items WHERE list_id=? AND status='OPEN' ORDER BY sku",(row['id'],))]}

    def close_shopping_list(self,list_id,status):
        if status not in ('COMPLETED','CANCELLED'): raise ValueError('status must be COMPLETED or CANCELLED')
        with self.inventory.connect() as c:
            cur=c.execute("UPDATE shopping_lists SET status=?,updated_at=? WHERE id=? AND status='OPEN'",(status,__import__('datetime').datetime.now(__import__('datetime').timezone.utc).isoformat(),list_id))
            if not cur.rowcount:
                row=c.execute('SELECT status FROM shopping_lists WHERE id=?',(list_id,)).fetchone()
                if not row: raise KeyError(list_id)
                return {'id':list_id,'status':row['status'],'changed':False}
            return {'id':list_id,'status':status,'changed':True}

def ocr_image(data, extractor=None):
    """Extract receipt text from an image.

    ``extractor`` 是可注入的 OCR 实现 ``(bytes) -> str``，便于无需 Tesseract 的
    离线测试与替换云端 OCR；未注入时走本地 Tesseract。
    """
    if len(data)>5*1024*1024: raise ValueError('image exceeds 5 MB')
    if not (data.startswith(b'\x89PNG\r\n\x1a\n') or data.startswith(b'\xff\xd8\xff')): raise ValueError('PNG or JPEG required')
    if extractor is not None:
        text=extractor(data)
        if not isinstance(text,str): raise ValueError('OCR extractor must return text')
        return text[:12000]
    if not shutil.which('tesseract'): raise RuntimeError('install Tesseract with eng and chi_sim language packs')
    from PIL import Image
    from io import BytesIO
    try:
        with Image.open(BytesIO(data)) as im:
            if im.width*im.height>12000000: raise ValueError('image pixel limit exceeded')
            im.verify()
    except Exception as exc: raise ValueError('invalid or oversized image') from exc
    with tempfile.TemporaryDirectory() as d:
        path=Path(d)/'image'; path.write_bytes(data)
        proc=subprocess.run(['tesseract',str(path),'stdout','-l','chi_sim+eng','--psm','6'],capture_output=True,timeout=20,check=True)
        return proc.stdout.decode('utf-8')[:12000]
