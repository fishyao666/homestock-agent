"""本地用户令牌。仅保存 SHA-256 摘要，原始令牌只在创建时返回一次。"""
import datetime, hashlib, secrets, uuid


class Users:
    def __init__(self,connect,placeholder='?'):
        self.connect=connect; self.placeholder=placeholder
        with self.connect() as c:
            c.execute('CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL)')
    @staticmethod
    def _hash(token):
        return hashlib.sha256(token.encode('utf-8')).hexdigest()
    def create(self):
        user_id=uuid.uuid4().hex; token=secrets.token_urlsafe(32)
        with self.connect() as c:
            values=','.join([self.placeholder]*3)
            c.execute(f'INSERT INTO users (id,token_hash,created_at) VALUES ({values})',(user_id,self._hash(token),datetime.datetime.now(datetime.timezone.utc).isoformat()))
        return {'user_id':user_id,'token':token}
    def authenticate(self,token):
        if not token: return None
        with self.connect() as c:
            row=c.execute(f'SELECT id FROM users WHERE token_hash={self.placeholder}',(self._hash(token),)).fetchone()
        return row['id'] if row else None
