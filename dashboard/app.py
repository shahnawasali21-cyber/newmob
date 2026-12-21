from __future__ import annotations
import csv, io, os, secrets, sqlite3
from pathlib import Path
from typing import Optional
from fastapi import FastAPI, Request, Form, UploadFile, File, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

BASE = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get('DASHBOARD_DB', BASE / 'dashboard.sqlite3'))
PASSWORD = os.environ.get('DASHBOARD_PASSWORD', '')
SECRET = os.environ.get('DASHBOARD_SECRET', '')
app = FastAPI(title='NewMob Admin', docs_url=None, redoc_url=None)
app.mount('/static', StaticFiles(directory=BASE / 'static'), name='static')

FIELDS = ['username','status','device','assigned_album','session_backup_remote','default_media_remote','notes']

def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute('''CREATE TABLE IF NOT EXISTS accounts (
      id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE, status TEXT DEFAULT '', device TEXT DEFAULT '',
      assigned_album TEXT DEFAULT '', session_backup_remote TEXT DEFAULT '', default_media_remote TEXT DEFAULT '',
      notes TEXT DEFAULT '', updated_at TEXT DEFAULT CURRENT_TIMESTAMP)''')
    con.execute('''CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT DEFAULT CURRENT_TIMESTAMP)''')
    con.execute('''CREATE TABLE IF NOT EXISTS jobs (id INTEGER PRIMARY KEY, title TEXT NOT NULL, kind TEXT DEFAULT 'content',
      status TEXT DEFAULT 'queued', account TEXT DEFAULT '', details TEXT DEFAULT '', created_at TEXT DEFAULT CURRENT_TIMESTAMP)''')
    con.commit()
    return con

def auth(request: Request):
    if not PASSWORD or not SECRET:
        raise HTTPException(503, 'Set DASHBOARD_PASSWORD and DASHBOARD_SECRET before starting the dashboard.')
    token = request.cookies.get('newmob_admin')
    expected = secrets.token_hex(0) + SECRET
    if not token or not secrets.compare_digest(token, expected):
        raise HTTPException(401, 'Login required')

def page(request: Request, body: str, title='NewMob Admin'):
    if request.cookies.get('newmob_admin') != SECRET:
        return HTMLResponse(f'''<!doctype html><html><head><meta name="viewport" content="width=device-width"><title>Login · NewMob</title><link rel="stylesheet" href="/static/style.css"></head><body><main class="login"><h1>NewMob Admin</h1><p>Private account and configuration dashboard</p><form method="post" action="/login"><label>Admin password</label><input name="password" type="password" required autofocus><button>Sign in</button></form></main></body></html>''')
    return HTMLResponse(f'''<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>{title}</title><link rel="stylesheet" href="/static/style.css"></head><body><aside><h2>NewMob</h2><nav><a href="/">Overview</a><a href="/accounts">Accounts</a><a href="/settings">Settings</a><a href="/jobs">Queue & History</a><a href="/logout">Log out</a></nav><small>Private admin</small></aside><main>{body}</main></body></html>''')

@app.get('/login')
def login_page(): return RedirectResponse('/')

@app.post('/login')
def login(password: str = Form(...)):
    if not PASSWORD or not secrets.compare_digest(password, PASSWORD):
        return HTMLResponse('Invalid password', status_code=401)
    r=RedirectResponse('/',status_code=303); r.set_cookie('newmob_admin',SECRET,httponly=True,samesite='strict',secure=os.environ.get('COOKIE_SECURE','0')=='1'); return r

@app.get('/logout')
def logout():
    r=RedirectResponse('/',status_code=303); r.delete_cookie('newmob_admin'); return r

@app.get('/', response_class=HTMLResponse)
def home(request: Request):
    if request.cookies.get('newmob_admin') != SECRET: return page(request,'')
    con=db(); total=con.execute('select count(*) from accounts').fetchone()[0]; active=con.execute("select count(*) from accounts where lower(status) in ('active','loggedin','ready')").fetchone()[0]; queued=con.execute("select count(*) from jobs where status='queued'").fetchone()[0]; failed=con.execute("select count(*) from jobs where status='failed'").fetchone()[0]; con.close()
    body=f'''<header><div><h1>Overview</h1><p>Manage account metadata and configuration in one place.</p></div></header><section class="stats"><article><span>Accounts</span><b>{total:,}</b></article><article><span>Active / ready</span><b>{active:,}</b></article><article><span>Queued records</span><b>{queued:,}</b></article><article><span>Failed records</span><b>{failed:,}</b></article></section><section class="panel"><h3>Getting started</h3><p>Import a CSV of account metadata, review account statuses, then configure your app settings. The dashboard deliberately does not store account passwords, session tokens, or remote credentials.</p><p><a class="button" href="/accounts">Open Account Manager</a> <a class="button secondary" href="/settings">Manage Settings</a></p></section><section class="panel warning"><h3>Before production use</h3><p>Keep this dashboard private behind HTTPS/access controls. This starter app is not yet wired into ops.py or GitHub Actions, and it does not execute mass-posting jobs.</p></section>'''
    return page(request,body)

@app.get('/accounts',response_class=HTMLResponse)
def accounts(request: Request, q: str='', status: str='', page_num: int=1):
    if request.cookies.get('newmob_admin') != SECRET: return page(request,'')
    page_num=max(1,page_num); size=50; where=[]; args=[]
    if q: where.append('(username like ? or device like ? or assigned_album like ?)'); args += [f'%{q}%']*3
    if status: where.append('status=?'); args.append(status)
    clause=(' where '+' and '.join(where)) if where else ''
    con=db(); total=con.execute('select count(*) from accounts'+clause,args).fetchone()[0]; rows=con.execute('select * from accounts'+clause+' order by id desc limit ? offset ?',args+[size,(page_num-1)*size]).fetchall(); statuses=[x[0] for x in con.execute("select distinct status from accounts where status!='' order by status")]; con.close()
    trs=''.join(f"<tr><td>{r['id']}</td><td>{esc(r['username'])}</td><td><span class='pill'>{esc(r['status'])}</span></td><td>{esc(r['device'])}</td><td>{esc(r['assigned_album'])}</td><td>{esc(r['session_backup_remote'])}</td><td>{esc(r['default_media_remote'])}</td><td>{esc(r['notes'])}</td></tr>" for r in rows)
    opts=''.join(f'<option>{esc(s)}</option>' for s in statuses)
    body=f'''<header><div><h1>Accounts</h1><p>{total:,} records · page {page_num} · 50 per page</p></div><a class="button" href="/accounts/export">Export CSV</a></header><section class="panel"><form class="inline" method="get"><input name="q" placeholder="Search username, device, album" value="{esc(q)}"><select name="status"><option value="">All statuses</option>{opts}</select><button>Filter</button></form><form method="post" action="/accounts/import" enctype="multipart/form-data" class="inline"><input type="file" name="file" accept=".csv" required><button>Import CSV</button></form><p class="hint">CSV metadata only. Passwords and session tokens are intentionally excluded.</p></section><section class="panel tablewrap"><table><thead><tr><th>ID</th><th>Username</th><th>Status</th><th>Device</th><th>Album</th><th>Session remote</th><th>Media remote</th><th>Notes</th></tr></thead><tbody>{trs or '<tr><td colspan="8">No accounts found. Import CSV to begin.</td></tr>'}</tbody></table></section><footer><a href="/accounts?q={esc(q)}&status={esc(status)}&page_num={max(1,page_num-1)}">← Previous</a> <a href="/accounts?q={esc(q)}&status={esc(status)}&page_num={page_num+1}">Next →</a></footer>'''
    return page(request,body)

def esc(x):
    import html
    return html.escape(str(x or ''),quote=True)

@app.post('/accounts/import')
async def import_csv(request: Request,file: UploadFile=File(...)):
    if request.cookies.get('newmob_admin') != SECRET: return RedirectResponse('/',303)
    raw=(await file.read()).decode('utf-8-sig'); reader=csv.DictReader(io.StringIO(raw)); headers={h.strip().lower() for h in (reader.fieldnames or [])}; missing={'username'}-headers
    if missing: raise HTTPException(400,'CSV requires a username column')
    con=db(); count=0
    for row in reader:
        d={k:(row.get(k,'') or '').strip() for k in FIELDS}; d['username']=d['username'].lstrip('@')
        if not d['username']: continue
        con.execute('''INSERT INTO accounts(username,status,device,assigned_album,session_backup_remote,default_media_remote,notes,updated_at)
          VALUES(?,?,?,?,?,?,?,CURRENT_TIMESTAMP) ON CONFLICT(username) DO UPDATE SET status=excluded.status,device=excluded.device,
          assigned_album=excluded.assigned_album,session_backup_remote=excluded.session_backup_remote,default_media_remote=excluded.default_media_remote,
          notes=excluded.notes,updated_at=CURRENT_TIMESTAMP''',[d[k] for k in FIELDS]); count+=1
    con.commit(); con.close(); return RedirectResponse(f'/accounts?imported={count}',303)

@app.get('/accounts/export')
def export_csv(request: Request):
    if request.cookies.get('newmob_admin') != SECRET: return RedirectResponse('/',303)
    con=db(); rows=con.execute('select '+','.join(FIELDS)+' from accounts order by username').fetchall(); con.close(); out=io.StringIO(); w=csv.writer(out); w.writerow(FIELDS); w.writerows([r[k] for k in FIELDS] for r in rows); out.seek(0); return StreamingResponse(iter([out.getvalue()]),media_type='text/csv',headers={'Content-Disposition':'attachment; filename=accounts_metadata.csv'})

@app.get('/settings',response_class=HTMLResponse)
def settings_page(request: Request):
    if request.cookies.get('newmob_admin') != SECRET: return page(request,'')
    con=db(); rows=con.execute('select key,value from settings order by key').fetchall(); con.close(); trs=''.join(f"<tr><td>{esc(r['key'])}</td><td>{esc(r['value'])}</td><td><form method='post' action='/settings/delete'><input type='hidden' name='key' value='{esc(r['key'])}'><button class='danger'>Delete</button></form></td></tr>" for r in rows)
    body=f'''<header><div><h1>Settings</h1><p>Store non-secret configuration values.</p></div></header><section class="panel"><form method="post" action="/settings/save"><label>Setting key</label><input name="key" required placeholder="posts_per_account"><label>Value</label><input name="value" required placeholder="5"><button>Save setting</button></form></section><section class="panel tablewrap"><table><thead><tr><th>Key</th><th>Value</th><th>Action</th></tr></thead><tbody>{trs or '<tr><td colspan="3">No settings saved.</td></tr>'}</tbody></table></section><p class="hint">Do not store passwords, API keys, app passwords, or rclone config here.</p>'''; return page(request,body)

@app.post('/settings/save')
def save_setting(request: Request,key: str=Form(...),value: str=Form(...)):
    if request.cookies.get('newmob_admin') != SECRET: return RedirectResponse('/',303)
    if len(key)>100 or len(value)>2000: raise HTTPException(400,'Setting is too long')
    con=db(); con.execute('insert into settings(key,value) values(?,?) on conflict(key) do update set value=excluded.value,updated_at=CURRENT_TIMESTAMP',(key.strip(),value.strip())); con.commit(); con.close(); return RedirectResponse('/settings',303)

@app.post('/settings/delete')
def delete_setting(request: Request,key: str=Form(...)):
    if request.cookies.get('newmob_admin') != SECRET: return RedirectResponse('/',303)
    con=db(); con.execute('delete from settings where key=?',(key,)); con.commit(); con.close(); return RedirectResponse('/settings',303)

@app.get('/jobs',response_class=HTMLResponse)
def jobs_page(request: Request):
    if request.cookies.get('newmob_admin') != SECRET: return page(request,'')
    con=db(); rows=con.execute('select * from jobs order by id desc limit 250').fetchall(); con.close(); trs=''.join(f"<tr><td>{r['id']}</td><td>{esc(r['title'])}</td><td>{esc(r['kind'])}</td><td><span class='pill'>{esc(r['status'])}</span></td><td>{esc(r['account'])}</td><td>{esc(r['details'])}</td><td>{esc(r['created_at'])}</td></tr>" for r in rows)
    body=f'''<header><div><h1>Queue & History</h1><p>Recent job records (up to 250).</p></div></header><section class="panel"><form method="post" action="/jobs/add"><label>Record title</label><input name="title" required><label>Type</label><select name="kind"><option>content</option><option>maintenance</option><option>import</option></select><label>Account label (optional)</label><input name="account"><label>Details</label><textarea name="details"></textarea><button>Add queued record</button></form></section><section class="panel tablewrap"><table><thead><tr><th>ID</th><th>Title</th><th>Type</th><th>Status</th><th>Account</th><th>Details</th><th>Created</th></tr></thead><tbody>{trs or '<tr><td colspan="7">No records yet.</td></tr>'}</tbody></table></section>'''; return page(request,body)

@app.post('/jobs/add')
def add_job(request: Request,title: str=Form(...),kind: str=Form('content'),account: str=Form(''),details: str=Form('')):
    if request.cookies.get('newmob_admin') != SECRET: return RedirectResponse('/',303)
    con=db(); con.execute('insert into jobs(title,kind,status,account,details) values(?,?,\'queued\',?,?)',(title[:250],kind[:40],account[:200],details[:2000])); con.commit(); con.close(); return RedirectResponse('/jobs',303)

@app.get('/health')
def health(): return {'ok':True,'service':'newmob-dashboard'}
