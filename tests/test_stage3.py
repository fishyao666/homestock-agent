import datetime as dt
import pytest
from fastapi.testclient import TestClient
from homestock.api import create_app
from homestock.inventory import Inventory,InventoryEvent,Conflict
from homestock.decision import Decisions,Product,ReceiptConfirm,ReceiptLine,normalize,ocr_image

def setup(tmp_path):
    i=Inventory(tmp_path/'db'); d=Decisions(i)
    for sku,name,price in [('milk','纯牛奶250ml',500),('large','纯牛奶1L',1200),('egg','鸡蛋',200)]:
        d.save_product(Product(sku=sku,name=name,price_cents=price,target_quantity=4))
    return i,d

def test_match(tmp_path):
    _,d=setup(tmp_path); r=d.match('纯牛奶250毫升'); assert r['exact_unique']=='milk'; assert 'large' not in [x['sku'] for x in r['candidates']]

def test_receipt_atomic_idempotent(tmp_path):
    i,d=setup(tmp_path); r=d.draft('纯牛奶250ml ×2'); assert r['suggestions'][0]['quantity']==2; assert i.get('milk')['version']==0
    bad=ReceiptConfirm(lines=[ReceiptLine(sku='milk',quantity=2,expected_version=0),ReceiptLine(sku='egg',quantity=1,expected_version=99)])
    with pytest.raises(Conflict): d.confirm(r['id'],bad)
    assert i.get('milk')['version']==0
    good=ReceiptConfirm(lines=[ReceiptLine(sku='milk',quantity=2,expected_version=0)])
    assert d.confirm(r['id'],good)==d.confirm(r['id'],good); assert i.get('milk')['ledger_quantity']==2
    with pytest.raises(Conflict): d.confirm(r['id'],ReceiptConfirm(lines=[ReceiptLine(sku='milk',quantity=3,expected_version=0)]))

def test_unknown_and_plan(tmp_path):
    i,d=setup(tmp_path); assert d.estimate('milk')['status']=='UNKNOWN'; assert not d.plan(1000)['items']
    for sku in ['milk','egg']:
        i.append(InventoryEvent(sku=sku,kind='RECONCILE',quantity=0,expected_version=0,idempotency_key=sku))
    p=d.plan(1100); assert p['total_cents']<=1100; assert p['covered_units']==4; assert p['items'][0]['sku']=='egg'; assert i.get('egg')['ledger_quantity']==0

def test_forecast(tmp_path):
    i,d=setup(tmp_path)
    for j,(kind,q) in enumerate([('PURCHASE',10),('CONSUME',2),('CONSUME',2),('RECONCILE',6)]):
        i.append(InventoryEvent(sku='milk',kind=kind,quantity=q,expected_version=j,idempotency_key=str(j)))
    start=dt.datetime(2026,1,1,tzinfo=dt.timezone.utc)
    with i.connect() as c:
        for j in range(4): c.execute('UPDATE inventory_events SET created_at=? WHERE version=?',((start+dt.timedelta(days=j*2)).isoformat(),j+1))
    e=d.estimate('milk',start+dt.timedelta(days=9)); assert e['estimated_quantity']==4; assert e['requires_confirmation']; assert i.get('milk')['ledger_quantity']==6

def test_api(tmp_path):
    with TestClient(create_app(tmp_path/'db')) as c:
        assert c.get('/').status_code==200
        assert c.post('/api/v1/products',json={'sku':'egg','name':'鸡蛋','price_cents':200,'target_quantity':4}).status_code==200
        r=c.post('/api/v1/receipts/draft',json={'query':'鸡蛋 ×2'}).json()
        assert c.post('/api/v1/receipts/'+r['id']+'/confirm',json={'lines':[{'sku':'egg','quantity':2,'expected_version':0}]}).status_code==200
        assert c.get('/api/v1/inventory/egg/estimate').json()['ledger_quantity']==2
        assert c.post('/api/v1/receipts/image',content=b'bad').status_code==422

def test_ocr():
    """OCR 管线用可注入 extractor 验证（无需 Tesseract 与系统字体）。"""
    from PIL import Image
    import io
    b=io.BytesIO(); Image.new('RGB',(600,140),'white').save(b,format='PNG')
    # 注入式 OCR：证明图片格式校验与文本透传真实工作，不依赖 Tesseract/字体文件。
    assert 'MILK' in ocr_image(b.getvalue(),extractor=lambda data:'MILK x 2').upper()
    with pytest.raises(ValueError): ocr_image(b'not-an-image',extractor=lambda data:'x')
    with pytest.raises(ValueError): ocr_image(b'x'*(5*1024*1024+1),extractor=lambda data:'x')
