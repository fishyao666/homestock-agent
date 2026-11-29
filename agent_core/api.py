from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
from .demo import make_runtime
app=FastAPI(title='Agent Core local prototype')
runtime=make_runtime()
class Request(BaseModel):
    query: str=Field(min_length=1,max_length=100)
@app.post('/runs')
def start(req:Request): return runtime.start(req.query)
@app.get('/runs/{rid}')
def get(rid:str):
    try: return runtime.store.load(rid)
    except KeyError: raise HTTPException(404,'run not found')
@app.get('/runs/{rid}/traces')
def traces(rid:str):
    get(rid); return runtime.store.traces(rid)
