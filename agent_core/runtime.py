import json, sqlite3, time, uuid
from dataclasses import dataclass
from typing import Callable
from pydantic import BaseModel, ValidationError

@dataclass
class Tool:
    name: str
    schema: type[BaseModel]
    execute: Callable
    requires_approval: bool = False
    description: str = ""  # OpenAI function-calling 描述；为空时网关回退到 name

class Store:
    def __init__(self, path):
        self.path = str(path)
        with self.connect() as c:
            c.executescript('''CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, state TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS spans(id TEXT PRIMARY KEY, run_id TEXT, name TEXT, status TEXT, duration REAL, created REAL);''')
    def connect(self):
        return sqlite3.connect(self.path, timeout=10)
    def save(self, run_id, state):
        with self.connect() as c:
            c.execute('INSERT INTO runs VALUES (?,?) ON CONFLICT(id) DO UPDATE SET state=excluded.state',(run_id,json.dumps(state,ensure_ascii=False)))
    def load(self, run_id):
        with self.connect() as c:
            row=c.execute('SELECT state FROM runs WHERE id=?',(run_id,)).fetchone()
        if row is None: raise KeyError(run_id)
        return json.loads(row[0])
    def span(self, run_id, name, status, duration):
        with self.connect() as c:
            c.execute('INSERT INTO spans VALUES (?,?,?,?,?,?)',(uuid.uuid4().hex,run_id,name,status,duration,time.time()))
    def traces(self, run_id):
        with self.connect() as c:
            c.row_factory=sqlite3.Row
            return [dict(r) for r in c.execute('SELECT * FROM spans WHERE run_id=? ORDER BY created',(run_id,))]

class Runtime:
    """Single-worker prototype. Only register trusted, read-only tools.
    Approval is bound to a particular pending call, not a whole session.
    """
    def __init__(self, store, tools, planner, max_steps=6):
        self.store=store; self.tools={t.name:t for t in tools}; self.planner=planner; self.max_steps=max_steps
    def start(self, query):
        rid=uuid.uuid4().hex
        self.store.save(rid,dict(query=query,history=[],steps=0,status='READY',pending=None))
        return self.advance(rid)
    def advance(self, rid, approval=None, single_step=False):
        """推进一次运行；``single_step=True`` 时执行完一个工具立即返回（供 GraphRuntime 用）。"""
        s=self.store.load(rid)
        if s['status'] in ('DONE','FAILED','DENIED','BUDGET_EXHAUSTED'): return dict(run_id=rid,**s)
        if s['status']=='EXECUTING':
            s['status']='FAILED'; s['error']='interrupted execution; manual review required'; self.store.save(rid,s); return dict(run_id=rid,**s)
        if s['status']=='WAITING_APPROVAL' and approval is None: return dict(run_id=rid,**s)
        if s['status']=='WAITING_APPROVAL' and approval is False:
            s['status']='DENIED'; self.store.save(rid,s); return dict(run_id=rid,**s)
        while s['steps']<self.max_steps or s['pending'] is not None:
            if s['pending'] is None:
                try: action=self.planner(s, list(self.tools.values()))
                except Exception:
                    s['status']='FAILED'; s['error']='planner failure'; break
                s['steps']+=1
                if action.get('type')=='final':
                    s['status']='DONE'; s['answer']=str(action.get('answer','')); break
                if action.get('type')!='tool' or action.get('name') not in self.tools:
                    s['history'].append({'error':'unknown action or tool'}); self.store.save(rid,s); continue
                tool=self.tools[action['name']]
                try: args=tool.schema.model_validate(action.get('arguments',{})).model_dump(mode='json')
                except ValidationError:
                    s['history'].append({'tool':tool.name,'error':'invalid arguments'}); self.store.save(rid,s); continue
                s['pending']={'name':tool.name,'arguments':args}
                if tool.requires_approval:
                    s['status']='WAITING_APPROVAL'; self.store.save(rid,s); return dict(run_id=rid,**s)
            call=s['pending']; tool=self.tools[call['name']]
            s['status']='EXECUTING'; self.store.save(rid,s)
            started=time.monotonic()
            try:
                result=tool.execute(**call['arguments']); json.dumps(result); record={'tool':tool.name,'arguments':call['arguments'],'result':result}; status='OK'
            except Exception as exc:
                # Domain conflicts are safe and useful feedback for the planner
                # and user. Keep unexpected implementation details private.
                message=str(exc) if isinstance(exc,ValueError) else 'tool execution failed'
                record={'tool':tool.name,'arguments':call['arguments'],'error':message}; status='ERROR'
            self.store.span(rid,tool.name,status,time.monotonic()-started)
            s['history'].append(record); s['pending']=None; s['status']='READY'; self.store.save(rid,s)
            if single_step:
                return dict(run_id=rid, **s)
        else: s['status']='BUDGET_EXHAUSTED'
        self.store.save(rid,s); return dict(run_id=rid,**s)
