"""SAMU UTGZ v2: backend API, sesiones seguras, PDF y mensajería SMTP."""
import base64, hashlib, io, json, os, re, secrets
from datetime import datetime, timezone, timedelta, date
from pathlib import Path
from email.utils import parseaddr
from typing import Any
from PIL import Image
from fastapi import FastAPI, Request, Response, HTTPException, Depends, UploadFile, File, Form
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select, func, or_, desc
from sqlalchemy.exc import IntegrityError
from pydantic import BaseModel
from dotenv import load_dotenv

load_dotenv()

from . import pdf_templates as pdf, mailer, importer
from .auth import authenticated, requires_admin, hash_password, check_password, new_login, hash_token, now, naive_utc, COOKIE, COOKIE_SECURE
from .db import SessionLocal, init_db, Nurse, LoginSession, Student, Attention, Referral, Inventory, Contact, MailLog, Audit, DownloadToken, audit, EmailOTP, StudentSession, StudentNotification, AttentionRequest, SecureMessage, RecordProblemReport, Campana, BibliotecaArticulo, StudentDocument, NurseWebAuthn, StudentPushSubscription

STATIC=Path(__file__).resolve().parent/'static'
PROD=os.getenv('APP_ENV','development')=='production'
app=FastAPI(title='SAMU UTGZ API',version='2.0.0',docs_url=None if PROD else '/docs',redoc_url=None)
app.mount('/static',StaticFiles(directory=STATIC),name='static')

GOOGLE_CLIENT_ID = os.getenv('GOOGLE_CLIENT_ID', '').strip()
GOOGLE_CLIENT_SECRET = os.getenv('GOOGLE_CLIENT_SECRET', '').strip()
GOOGLE_REDIRECT_URI = os.getenv('GOOGLE_REDIRECT_URI', 'http://127.0.0.1:8000/api/auth/google/callback').strip()
OAUTH_STATES: dict[str, dict] = {}

def cleanup_oauth_states():
    t_now = now()
    expired = [k for k, v in list(OAUTH_STATES.items()) if v.get('expires', t_now) < t_now]
    for k in expired:
        OAUTH_STATES.pop(k, None)

@app.on_event('startup')
def startup(): init_db()

@app.middleware('http')
async def security_headers(request:Request,call_next):
    if request.headers.get('content-length') and int(request.headers['content-length'])>3_000_000:
        return JSONResponse({'detail':'La solicitud supera 3 MB.'},status_code=413)
    response=await call_next(request)
    response.headers['X-Debug-Path'] = request.url.path
    response.headers['X-Debug-Matched'] = request.headers.get('x-matched-path', '')
    response.headers['X-Content-Type-Options']='nosniff'
    response.headers['X-Frame-Options']='DENY'
    response.headers['Referrer-Policy']='no-referrer'
    response.headers['Permissions-Policy']='camera=(self), microphone=(), geolocation=()'
    response.headers['Content-Security-Policy']="default-src 'self'; img-src 'self' data: blob: https://*.googleusercontent.com https://api.qrserver.com; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://cdn.lrkt-in.com https://cdn.lr-ingest.com https://cdn.logrocket.io; connect-src 'self' https://accounts.google.com https://oauth2.googleapis.com https://openidconnect.googleapis.com https://*.lrkt-in.com https://*.lr-ingest.io https://*.lr-ingest.com https://*.logrocket.io https://*.logrocket.com; worker-src 'self' blob:; object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
    if PROD: response.headers['Strict-Transport-Security']='max-age=31536000; includeSubDomains'
    if request.url.path.startswith('/api/') or request.url.path.startswith('/descargar/'):
        response.headers['Cache-Control']='no-store, private'
    return response

@app.get('/api/debug-headers')
def debug_headers(request: Request):
    return {
        'path': request.url.path,
        'headers': dict(request.headers),
        'scope_path': request.scope.get('path')
    }

@app.get('/healthz')
def health(): return {'ok':True, 'servicio':'SAMU UTGZ'}

@app.get('/manifest.webmanifest')
def manifest():return FileResponse(STATIC/'manifest.webmanifest',media_type='application/manifest+json')
@app.get('/service-worker.js')
def service_worker():return FileResponse(STATIC/'service-worker.js',media_type='application/javascript',headers={'Cache-Control':'no-cache, no-store, must-revalidate'})
@app.get('/favicon.ico')
def favicon():return FileResponse(STATIC/'assets/icon-192.png',media_type='image/png')
@app.get('/')
@app.get('/login')
@app.get('/alumno')
@app.get('/consultar-estado')
@app.get('/enfermeria')
@app.get('/alertas')
@app.get('/importar')
@app.get('/dashboard')
@app.get('/fichas')
@app.get('/bitacora')
@app.get('/canalizaciones')
@app.get('/inventario')
@app.get('/contactos')
@app.get('/solicitudes_admin')
@app.get('/reportes_admin')
@app.get('/campanas_admin')
@app.get('/portal-estudiante')
def index():return FileResponse(STATIC/'index.html',headers={'Cache-Control':'no-cache, no-store, must-revalidate'})

def db_session():
    db=SessionLocal()
    try: yield db
    finally: db.close()

def bad(text,status=400): raise HTTPException(status_code=status,detail=text)

def clean(d,key,required=False,maxlen=500):
    v=d.get(key,'')
    if v is None: v=''
    if not isinstance(v,(str,int,float)): bad('Dato inválido: '+key)
    v=str(v).strip()
    if required and not v: bad('Campo obligatorio: '+key)
    if len(v)>maxlen: bad(f'El campo {key} excede {maxlen} caracteres.')
    return v

def int_val(d,key,maximum=100000):
    try: value=int(d.get(key,0))
    except (ValueError,TypeError):bad('Número inválido: '+key)
    if value<0 or value>maximum:bad('Cantidad fuera de rango: '+key)
    return value

def valid_date(s):
    try: datetime.strptime(s,'%Y-%m-%d')
    except ValueError: bad('La fecha debe ser válida (AAAA-MM-DD).')
    return s

def valid_time(s):
    try: datetime.strptime(s,'%H:%M')
    except ValueError: bad('La hora debe ser válida (HH:MM).')
    return s

def valid_email(email):
    email=email.strip().lower()
    if len(email)>254 or not re.fullmatch(r'[^\s@<>]+@[^\s@<>]+\.[A-Za-z]{2,}',email): bad('Correo electrónico inválido.')
    return email

def signature(d,key,required=True):
    data=clean(d,key,required,400_000)
    if not data: return ''
    if not data.startswith('data:image/png;base64,'): bad('Firma inválida: debe ser PNG.')
    try:
        binary=base64.b64decode(data.split(',',1)[1],validate=True)
        if len(binary)>250_000: bad('Firma demasiado pesada (máximo 250 KB).')
        im=Image.open(io.BytesIO(binary));im.verify()
        im=Image.open(io.BytesIO(binary))
        if im.format!='PNG' or not (im.width>20 and im.height>10 and im.width<=2400 and im.height<=1000):
            bad('Tamaño de firma inválido.')
    except HTTPException: raise
    except Exception: bad('No se pudo leer la firma.')
    return data

def photograph(data):
    if not data:return None
    data=clean({'photo':data},'photo',False,1_200_000)
    if not data.startswith(('data:image/png;base64,','data:image/jpeg;base64,')):bad('La fotografía debe ser JPG o PNG.')
    try:
        raw=base64.b64decode(data.split(',',1)[1],validate=True)
        if len(raw)>800_000: bad('La foto debe pesar menos de 800 KB.')
        im=Image.open(io.BytesIO(raw));im.verify()
        im=Image.open(io.BytesIO(raw))
        if im.width>3000 or im.height>3000:bad('La foto excede 3000px.')
    except HTTPException:raise
    except Exception:bad('Fotografía inválida.')
    return {'data':data}

def db_audit(db,user,verb,table,ident):audit(db,user.id if user else None,verb,table,ident)

class LoginRequest(BaseModel): email:str; password:str
@app.post('/api/session/login')
def login(body:LoginRequest,response:Response,request:Request,db=Depends(db_session)):
    # Limite persistente por IP/correo en ventana temporal (se refuerza en proxy inverso).
    email=valid_email(body.email)
    attempts=db.scalar(select(func.count(Audit.id)).where(Audit.accion=='login_fallido',Audit.entidad==hashlib.sha256(email.encode()).hexdigest(),Audit.created>now()-timedelta(minutes=15))) or 0
    if attempts>=10:bad('Demasiados intentos. Intenta en 15 minutos.',429)
    user=db.scalar(select(Nurse).where(Nurse.email==email,Nurse.active==True))
    if not user or not check_password(user.password_hash,body.password):
        audit(db,None,'login_fallido',hashlib.sha256(email.encode()).hexdigest(),None);db.commit()
        bad('Credenciales incorrectas.',401)
    session=new_login(user,response)
    audit(db,user.id,'iniciar_sesion','personal',user.id);db.commit()
    return {'user':{'name':user.name,'email':user.email,'role':user.role},'csrf':session.csrf}

@app.get('/api/session')
def session_info(current=Depends(authenticated)):
    user,s=current
    return {'user':{'name':user.name,'email':user.email,'role':user.role},'csrf':s.csrf}

@app.post('/api/session/logout')
def logout(response:Response,current=Depends(authenticated),db=Depends(db_session)):
    user,s=current; db.execute(__import__('sqlalchemy').delete(LoginSession).where(LoginSession.id==s.id));db.commit()
    response.delete_cookie(COOKIE,path='/');return {'ok':True}

def render_oauth_success(name: str, token: str, target_url: str = '/enfermeria', btn_label: str = 'Entrar al Panel de Enfermeria') -> str:
    from html import escape
    safe_name = escape(name)
    safe_url = escape(target_url)
    safe_label = escape(btn_label)
    return f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Acceso Autorizado - SAMU UTGZ</title>
  <style>
    body {{ margin:0; padding:24px; font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,sans-serif; background:#f3f6f2; color:#17382b; display:flex; align-items:center; justify-content:center; min-height:85vh; }}
    .card {{ max-width:440px; width:100%; background:#fff; border-radius:18px; padding:36px 28px; text-align:center; box-shadow:0 10px 30px rgba(40,104,79,0.08); border:1px solid #dce5dc; }}
    .icon {{ width:64px; height:64px; border-radius:50%; background:#e8f4ed; color:#28684F; display:inline-flex; align-items:center; justify-content:center; margin-bottom:18px; }}
    h1 {{ font-size:1.35rem; margin:0 0 8px; color:#123424; }}
    p {{ font-size:0.95rem; color:#4a6356; line-height:1.5; margin:0 0 18px; }}
    .btn {{ display:inline-block; padding:12px 24px; background:#28684F; color:#fff; text-decoration:none; font-weight:600; border-radius:8px; transition:opacity .2s; }}
    .btn:hover {{ opacity:0.9; }}
    .hint {{ font-size:0.85rem; color:#789083; margin-top:20px; }}
  </style>
</head>
<body>
  <div class="card">
    <div class="icon">
      <svg width="36" height="36" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg>
    </div>
    <h1>Autenticacion exitosa</h1>
    <p>Bienvenida(o), <strong>{safe_name}</strong>. Tu cuenta de Google ha sido verificada.</p>
    <a href="{safe_url}" class="btn" id="btn-continue" onclick="event.preventDefault();window.location.replace('{safe_url}')">{safe_label}</a>
    <p class="hint">Puedes regresar a la ventana principal; tu acceso se activo automaticamente.</p>
  </div>
  <script>
    setTimeout(function() {{
      try {{ if(window.opener && !window.opener.closed) window.close(); }} catch(e) {{}}
      window.location.replace('{safe_url}');
    }}, 900);
  </script>
</body>
</html>"""

def render_oauth_unauthorized(email: str) -> str:
    from html import escape
    safe_email = escape(email)
    return f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Acceso Denegado - SAMU UTGZ</title>
  <style>
    body {{ margin:0; padding:24px; font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,sans-serif; background:#fcf7f7; color:#4d1818; display:flex; align-items:center; justify-content:center; min-height:85vh; }}
    .card {{ max-width:440px; width:100%; background:#fff; border-radius:18px; padding:36px 28px; text-align:center; box-shadow:0 10px 30px rgba(180,40,40,0.08); border:1px solid #f3d4d4; }}
    .icon {{ width:64px; height:64px; border-radius:50%; background:#fce8e8; color:#b02828; display:inline-flex; align-items:center; justify-content:center; margin-bottom:18px; }}
    h1 {{ font-size:1.35rem; margin:0 0 8px; color:#6b1515; }}
    p {{ font-size:0.95rem; color:#6b3b3b; line-height:1.5; margin:0 0 20px; }}
    .btn {{ display:inline-block; padding:12px 24px; background:#b02828; color:#fff; text-decoration:none; font-weight:600; border-radius:8px; }}
  </style>
</head>
<body>
  <div class="card">
    <div class="icon">
      <svg width="36" height="36" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="15" y1="9" x2="9" y2="15"/><line x1="9" y1="9" x2="15" y2="15"/></svg>
    </div>
    <h1>Acceso No Autorizado</h1>
    <p>La cuenta <strong>{safe_email}</strong> no está registrada como personal de enfermería autorizado en SAMU.</p>
    <p style="font-size:0.85rem;color:#855050;">Por seguridad y confidencialidad médica, únicamente el personal facultado por la UTGZ puede consultar este panel.</p>
    <a href="/login" class="btn">Volver a intentar</a>
  </div>
</body>
</html>"""

def render_oauth_error(title: str, detail: str) -> str:
    from html import escape
    safe_title = escape(title)
    safe_detail = escape(detail)
    return f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Error de Autenticacion - SAMU UTGZ</title>
  <style>
    body {{ margin:0; padding:24px; font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,sans-serif; background:#f9f9f9; color:#333; display:flex; align-items:center; justify-content:center; min-height:85vh; }}
    .card {{ max-width:440px; width:100%; background:#fff; border-radius:18px; padding:36px 28px; text-align:center; box-shadow:0 8px 24px rgba(0,0,0,0.06); border:1px solid #e0e0e0; }}
    h1 {{ font-size:1.3rem; margin:0 0 10px; color:#222; }}
    p {{ font-size:0.95rem; color:#666; margin:0 0 20px; }}
    .btn {{ display:inline-block; padding:10px 20px; background:#444; color:#fff; text-decoration:none; font-weight:600; border-radius:6px; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>{safe_title}</h1>
    <p>{safe_detail}</p>
    <a href="/login" class="btn">Regresar al inicio de sesión</a>
  </div>
</body>
</html>"""

def student_access_level(student: Student | None) -> int:
    """
    Sistema de acceso progresivo para estudiantes (4 niveles):
    0: Sin ficha medica
    1: Ficha registrada sin matricula
    2: Matricula registrada, ficha pendiente de validacion
    3: Matricula verificada y ficha validada
    """
    if not student:
        return 0
    mat = (student.matricula or '').strip()
    if not mat or mat.lower() in ('pendiente de asignacion', 'pendiente de asignación', 'sin matricula', 'sin matrícula'):
        return 1
    if student.estado != 'validada':
        return 2
    return 3

def create_student_session(db, student: Student, email: str = None) -> str:
    session_token = secrets.token_urlsafe(36)
    token_hash = hashlib.sha256(session_token.encode('ascii')).hexdigest()
    expires = now() + timedelta(days=7)
    try:
        from sqlalchemy import delete
        db.execute(delete(StudentSession).where(
            (StudentSession.student_id == student.id) & (StudentSession.expires < now())
        ))
    except Exception:
        pass
    s_sess = StudentSession(
        token_hash=token_hash,
        student_id=student.id,
        email=email or student.email_verificacion,
        expires=expires
    )
    db.add(s_sess)
    db.commit()
    return session_token

def get_student_from_session(db, token: str) -> tuple[Student | None, StudentSession | None]:
    if not token or not isinstance(token, str):
        return None, None
    token_hash = hashlib.sha256(token.strip().encode('ascii')).hexdigest()
    s_sess = db.scalar(
        select(StudentSession)
        .where(StudentSession.token_hash == token_hash, StudentSession.expires >= now())
    )
    if not s_sess:
        return None, None
    student = db.get(Student, s_sess.student_id)
    return student, s_sess

def student_session_data(student: Student, session_token: str, db) -> dict:
    level = student_access_level(student)
    notifs = db.scalars(
        select(StudentNotification)
        .where(StudentNotification.student_id == student.id)
        .order_by(desc(StudentNotification.created))
        .limit(20)
    ).all()
    if not notifs:
        if student.created:
            db.add(StudentNotification(
                student_id=student.id,
                tipo='registro',
                titulo='Ficha medica registrada',
                mensaje='Tu cuestionario clinico fue recibido con exito en el sistema SAMU.',
                leido=True,
                created=student.created
            ))
        if getattr(student, 'status_updated', None) and student.estado != 'pendiente_revision':
            t_map = {
                'en_revision': ('Expediente en revision medica', 'El personal de Enfermeria se encuentra revisando tus antecedentes de salud.'),
                'requiere_correccion': ('Indicacion de correccion requerida', getattr(student, 'observaciones_correccion', '') or 'Favor de presentarte en Enfermeria para aclarar datos de contacto.'),
                'validada': ('Ficha validada exitosamente', 'Tu expediente medico ha sido validado formalmente por Enfermeria.')
            }
            if student.estado in t_map:
                db.add(StudentNotification(
                    student_id=student.id,
                    tipo=student.estado,
                    titulo=t_map[student.estado][0],
                    mensaje=t_map[student.estado][1],
                    leido=False,
                    created=student.status_updated
                ))
        db.commit()
        notifs = db.scalars(
            select(StudentNotification)
            .where(StudentNotification.student_id == student.id)
            .order_by(desc(StudentNotification.created))
            .limit(20)
        ).all()
        
    avisos_list = [{
        'id': n.id,
        'tipo': n.tipo,
        'titulo': n.titulo,
        'mensaje': n.mensaje,
        'leido': n.leido,
        'fecha': n.created.strftime('%Y-%m-%d %H:%M') if n.created else ''
    } for n in notifs]
    
    no_leidos = sum(1 for n in notifs if not n.leido)
    
    if not getattr(student, 'qr_token', None):
        student.qr_token = secrets.token_urlsafe(24)
        db.commit()

    estado_normalizado = 'pendiente_revision' if student.estado in ('pendiente', 'pendiente_revision') else student.estado

    modulos = {
        'registro': True,
        'campanas': True,
        'biblioteca': True,
        'informacion': True,
        'estado_ficha': level >= 1,
        'datos_contacto': level >= 1,
        'avisos': level >= 1,
        'seguimiento': level >= 2,
        'credencial_qr': level >= 3
    }

    explicacion_bloqueo = {
        'credencial_qr': None if level >= 3 else (
            'Tu Credencial Digital QR oficial requiere que tu matricula este verificada y tu ficha medica sea validada por el personal de Enfermeria de la UTGZ.' if level == 2 else
            'Para desbloquear tu Credencial QR, la universidad debe asignar tu matricula institucional y Enfermeria debe validar tu expediente medico.'
        ),
        'seguimiento': None if level >= 2 else 'Requiere que tu matricula este registrada en el sistema.'
    }

    return {
        'ok': True,
        'student_id': student.id,
        'session_token': session_token,
        'folio': student.folio,
        'nombre_estudiante': student.nombre_aspirante,
        'matricula': student.matricula or 'Pendiente de asignacion',
        'programa_educativo': (student.datos or {}).get('programa_educativo', 'UTGZ'),
        'estado': estado_normalizado,
        'observaciones_correccion': getattr(student, 'observaciones_correccion', '') or '',
        'status_updated': student.status_updated.isoformat() if getattr(student, 'status_updated', None) else (student.created.isoformat() if student.created else None),
        'qr_token': student.qr_token if level >= 3 else None,
        'tiene_qr': bool(student.qr_token),
        'telefono_personal': (student.datos or {}).get('telefono_celular', '') or (student.datos or {}).get('telefono_aspirante', ''),
        'nombre_contacto_emergencia': (student.datos or {}).get('nombre_padre_tutor', ''),
        'telefono_contacto_emergencia': (student.datos or {}).get('telefono_padre_tutor', ''),
        'nivel_acceso': level,
        'nivel_nombre': {
            0: 'Sin Ficha Medica',
            1: 'Ficha Registrada (Sin Matricula)',
            2: 'Matricula Registrada (En Revision)',
            3: 'Verificado y Validado'
        }.get(level, 'Acceso Estudiantil'),
        'modulos_habilitados': modulos,
        'explicacion_bloqueo': explicacion_bloqueo,
        'avisos': avisos_list,
        'avisos_no_leidos': no_leidos,
        'created': student.created.isoformat() if student.created else None
    }

@app.get('/api/auth/google/config')
def google_auth_config():
    return {'enabled': bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)}

@app.get('/api/auth/google/url')
def google_auth_url(response: Response):
    if not (GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET):
        bad('Google OAuth 2.0 no está configurado en las variables de entorno del servidor (.env).', 400)
    cleanup_oauth_states()
    state = secrets.token_urlsafe(32)
    OAUTH_STATES[state] = {
        'created': now(),
        'expires': now() + timedelta(minutes=10),
        'status': 'pending',
        'exchange_token': None,
        'user_id': None,
        'error_msg': ''
    }
    response.set_cookie(
        key='samu_oauth_state',
        value=state,
        max_age=600,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite='lax',
        path='/'
    )
    import urllib.parse
    params = {
        'client_id': GOOGLE_CLIENT_ID,
        'redirect_uri': GOOGLE_REDIRECT_URI,
        'response_type': 'code',
        'scope': 'openid email profile',
        'state': state,
        'access_type': 'online',
        'prompt': 'select_account'
    }
    auth_url = f"https://accounts.google.com/o/oauth2/v2/auth?{urllib.parse.urlencode(params)}"
    return {'enabled': True, 'url': auth_url, 'state': state}

@app.get('/api/auth/google/callback')
async def google_auth_callback(code: str = None, state: str = None, error: str = None, request: Request = None, response: Response = None, db = Depends(db_session)):
    cleanup_oauth_states()
    if error:
        if state and state in OAUTH_STATES:
            OAUTH_STATES[state]['status'] = 'error'
            OAUTH_STATES[state]['error_msg'] = f'Google devolvió error: {error}'
        return Response(content=render_oauth_error('Inicio de sesión cancelado o denegado por Google.', error), media_type='text/html')
        
    if not state or state not in OAUTH_STATES:
        if request:
            if request.cookies.get('samu_student_token'):
                return Response(status_code=302, headers={'Location': '/portal-estudiante', 'Cache-Control': 'no-store'})
            if request.cookies.get(COOKIE):
                return Response(status_code=302, headers={'Location': '/enfermeria', 'Cache-Control': 'no-store'})
        return Response(content=render_oauth_error('Estado de seguridad inválido o solicitud expirada.', 'INVALID_STATE'), media_type='text/html', status_code=400, headers={'Cache-Control': 'no-store'})

    state_data = OAUTH_STATES[state]
    if now() > state_data['expires']:
        OAUTH_STATES.pop(state, None)
        return Response(content=render_oauth_error('La solicitud de inicio de sesión ha expirado. Vuelve a intentarlo.', 'EXPIRED_STATE'), media_type='text/html', status_code=400)

    if not code:
        state_data['status'] = 'error'
        return Response(content=render_oauth_error('Código de autorización no proporcionado por Google.', 'NO_CODE'), media_type='text/html', status_code=400)

    import httpx
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            token_resp = await client.post(
                'https://oauth2.googleapis.com/token',
                data={
                    'code': code,
                    'client_id': GOOGLE_CLIENT_ID,
                    'client_secret': GOOGLE_CLIENT_SECRET,
                    'redirect_uri': GOOGLE_REDIRECT_URI,
                    'grant_type': 'authorization_code'
                }
            )
            if token_resp.status_code != 200:
                state_data['status'] = 'error'
                state_data['error_msg'] = 'No fue posible validar el código con Google.'
                return Response(content=render_oauth_error('Error al validar con Google.', token_resp.text), media_type='text/html', status_code=400)
            
            token_json = token_resp.json()
            access_token = token_json.get('access_token')
            if not access_token:
                state_data['status'] = 'error'
                return Response(content=render_oauth_error('No se recibió token de acceso de Google.', 'NO_ACCESS_TOKEN'), media_type='text/html', status_code=400)
            
            userinfo_resp = await client.get(
                'https://openidconnect.googleapis.com/v1/userinfo',
                headers={'Authorization': f'Bearer {access_token}'}
            )
            if userinfo_resp.status_code != 200:
                state_data['status'] = 'error'
                return Response(content=render_oauth_error('No se pudo consultar el perfil verificado en Google.', userinfo_resp.text), media_type='text/html', status_code=400)
            
            userinfo = userinfo_resp.json()
    except Exception as e:
        state_data['status'] = 'error'
        state_data['error_msg'] = str(e)
        return Response(content=render_oauth_error('Error de comunicación con el servicio de Google.', str(e)), media_type='text/html', status_code=500)

    sub = str(userinfo.get('sub', '')).strip()
    email = str(userinfo.get('email', '')).strip().lower()
    email_verified = bool(userinfo.get('email_verified', False))
    user_name = userinfo.get('name', 'Personal de Enfermería')

    if not sub or not email:
        state_data['status'] = 'error'
        return Response(content=render_oauth_error('Google no entregó identificador o correo del usuario.', 'MISSING_DATA'), media_type='text/html', status_code=400)

    if not email_verified:
        state_data['status'] = 'error'
        state_data['error_msg'] = 'El correo electrónico no está verificado en Google.'
        return Response(content=render_oauth_error('Tu cuenta de Google no tiene el correo electrónico verificado.', 'EMAIL_NOT_VERIFIED'), media_type='text/html', status_code=403)

    # Verificar primero si es personal de enfermería autorizado
    nurse = db.scalar(select(Nurse).where((Nurse.google_sub == sub) | (Nurse.email == email)))
    if nurse and nurse.active:
        if not nurse.google_sub:
            nurse.google_sub = sub
            audit(db, nurse.id, 'vincular_google_sub', 'personal', nurse.id)
            db.commit()

        exchange_token = secrets.token_urlsafe(36)
        state_data['status'] = 'authenticated'
        state_data['exchange_token'] = exchange_token
        state_data['user_id'] = nurse.id
        state_data['role'] = 'nurse'
        state_data['expires'] = now() + timedelta(seconds=90)

        session = new_login(nurse, response)
        audit(db, nurse.id, 'login_google_exitoso', 'personal', nurse.id)
        db.commit()

        return Response(content=render_oauth_success(nurse.name or user_name, exchange_token), media_type='text/html')

    # Si no es enfermera, verificar si es estudiante con ficha registrada
    student = db.scalar(select(Student).where(Student.email_verificacion == email).order_by(desc(Student.id)))
    if student:
        session_token = create_student_session(db, student, email)
        student_data = student_session_data(student, session_token, db)

        exchange_token = secrets.token_urlsafe(36)
        state_data['status'] = 'authenticated'
        state_data['exchange_token'] = exchange_token
        state_data['role'] = 'student'
        state_data['student_data'] = student_data
        state_data['expires'] = now() + timedelta(seconds=90)

        audit(db, None, 'login_google_estudiante', hashlib.sha256(email.encode()).hexdigest(), student.id)
        db.commit()

        return Response(content=render_oauth_success(student.nombre_aspirante or user_name, exchange_token, '/portal-estudiante', 'Entrar a mi Portal Estudiantil'), media_type='text/html')

    # No es enfermera ni estudiante registrado
    audit(db, None, 'oauth_login_rechazado', hashlib.sha256(email.encode()).hexdigest(), None)
    db.commit()
    state_data['status'] = 'unauthorized'
    state_data['error_msg'] = f'La cuenta {email} no tiene una ficha médica ni permisos de enfermería en SAMU.'
    return Response(content=render_oauth_unauthorized(email), media_type='text/html', status_code=403)

@app.get('/api/auth/google/poll-session')
def poll_oauth_session(state: str):
    cleanup_oauth_states()
    if not state or state not in OAUTH_STATES:
        return {'status': 'not_found'}
    data = OAUTH_STATES[state]
    if data['status'] == 'authenticated':
        return {
            'status': 'authenticated',
            'exchange_token': data['exchange_token'],
            'role': data.get('role', 'nurse')
        }
    if data['status'] == 'unauthorized':
        return {
            'status': 'unauthorized',
            'detail': data.get('error_msg') or 'La cuenta seleccionada no tiene permisos en SAMU.'
        }
    if data['status'] == 'error':
        return {
            'status': 'error',
            'detail': data.get('error_msg') or 'Ocurrió un error en la autenticación con Google.'
        }
    return {'status': 'pending'}

class FinalizeSessionRequest(BaseModel):
    state: str
    exchange_token: str

@app.post('/api/auth/google/finalize-session')
def finalize_oauth_session(body: FinalizeSessionRequest, response: Response, db = Depends(db_session)):
    cleanup_oauth_states()
    state_data = OAUTH_STATES.get(body.state)
    if not state_data or state_data.get('status') != 'authenticated':
        bad('Sesión no encontrada o no autenticada.', 401)
    if not secrets.compare_digest(state_data.get('exchange_token', ''), body.exchange_token):
        bad('Token de intercambio no válido.', 403)
    if now() > state_data.get('expires', now()):
        OAUTH_STATES.pop(body.state, None)
        bad('El token de intercambio ha expirado.', 401)
    
    user_id = state_data.get('user_id')
    role = state_data.get('role', 'nurse')
    student_data = state_data.get('student_data')
    OAUTH_STATES.pop(body.state, None)

    # Sesión de estudiante: no crea sesión de servidor, devuelve datos directamente
    if role == 'student' and student_data:
        return {
            'role': 'student',
            'student': student_data
        }

    # Sesión de enfermería
    nurse = db.get(Nurse, user_id)
    if not nurse or not nurse.active:
        bad('Cuenta de enfermería deshabilitada.', 403)
    
    session = new_login(nurse, response)
    audit(db, nurse.id, 'login_google_finalizado', 'personal', nurse.id)
    db.commit()
    return {
        'role': 'nurse',
        'user': {'name': nurse.name, 'email': nurse.email, 'role': nurse.role},
        'csrf': session.csrf
    }

@app.get('/api/catalogos/ficha')
def ficha_catalogs():return {'antecedentes_familiares':pdf.FAMILIARES,'antecedentes_personales':pdf.PERSONALES}

@app.get('/api/catalogos')
def catalogs():return {'programas':PROGRAMAS_UTGZ,'generos':sorted(GENERO_OPCIONES),'tipos_sangre':sorted(TIPOS_SANGRE),'estados_civiles':sorted(ESTADOS_CIVILES),'programa_otro':PROGRAMA_OTRO}

GENERO_OPCIONES={'Hombre','Mujer','Otro','Prefiero no especificar'}
TIPOS_SANGRE={'A+','A-','B+','B-','AB+','AB-','O+','O-','No lo sé'}
ESTADOS_CIVILES={'Soltero(a)','Casado(a)','Unión libre','Divorciado(a)','Separado(a)','Viudo(a)','Prefiero no especificar'}
PROGRAMAS_UTGZ=[
    'TSU en Administración, área Capital Humano',
    'TSU en Administración, área Formulación y Evaluación de Proyectos',
    'TSU en Agricultura Sustentable y Protegida',
    'TSU en Contaduría',
    'TSU en Energías Renovables',
    'TSU en Gastronomía',
    'TSU en Mantenimiento, área Industrial',
    'TSU en Mecatrónica, área Automatización',
    'TSU en Procesos Alimentarios',
    'TSU en Tecnologías de la Información, área Desarrollo de Software Multiplataforma',
    'TSU en Tecnologías de la Información, área Infraestructura de Redes Digitales',
    'TSU en Turismo, área Hotelería',
    'Ingeniería en Agricultura Sustentable y Protegida',
    'Ingeniería en Energías Renovables',
    'Ingeniería en Mantenimiento Industrial',
    'Ingeniería en Mecatrónica',
    'Ingeniería en Procesos Bioalimentarios',
    'Ingeniería en Redes Inteligentes y Ciberseguridad',
    'Ingeniería en Desarrollo y Gestión de Software',
    'Licenciatura en Gestión del Capital Humano',
    'Licenciatura en Innovación de Negocios y Mercadotecnia',
    'Licenciatura en Gestión y Desarrollo Turístico',
]
PROGRAMA_OTRO='Personal UTGZ / externo'

def edad_a_partir_de_fecha(fecha_nacimiento: str) -> int:
    if not isinstance(fecha_nacimiento,str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}',fecha_nacimiento):
        bad('Fecha de nacimiento inválida.',422)
    try: nacimiento=date.fromisoformat(fecha_nacimiento)
    except (ValueError,TypeError): bad('Fecha de nacimiento inválida.',422)
    hoy=date.today()
    edad=hoy.year-nacimiento.year-((hoy.month,hoy.day)<(nacimiento.month,nacimiento.day))
    if edad<0 or edad>120: bad('Fecha de nacimiento fuera de rango.',422)
    return edad

def normalizar_genero(valor):
    return {'Femenino':'Mujer','Masculino':'Hombre','No binario':'Otro'}.get(valor,valor if valor in GENERO_OPCIONES else '')

FICHA_TEXT=[('nombre_aspirante',True,200),('nss',False,11),('tipo_sangre',True,20),('programa_educativo',False,180),('otro_personal',False,200),('intervenciones_quirurgicas',False,220),('traumatismos',False,180),('alergia_medicamentos',False,140),('alergia_alimentos',False,140),('alergia_plantas',False,140),('alergia_ambientales',False,140),('alergia_otros',False,140),('padecimientos',False,180),('tratamiento_medico',False,180),('control_preventivo',False,180),('medicamentos_no_administrar',False,200),('nombre_medico',False,160),('telefono_medico',False,30),('hospital_preferencia',False,170),('nombre_padre_tutor',True,200),('telefono_padre_tutor',True,30)]

@app.get('/api/csrf-public')
def csrf_public():
    token = secrets.token_urlsafe(32)
    return {'csrf': token}

class OtpRequest(BaseModel):
    email: str = ''
    correo: str = ''
    nombre_aspirante: str = ''
    nombre: str = ''
    matricula: str | None = None
    sitio_web: str = ''

@app.post('/api/alumnos/verificar-correo/solicitar')
def request_email_otp(body: OtpRequest, request: Request, db=Depends(db_session)):
    # 1. Control contra automatización: trampa honeypot
    if body.sitio_web:
        bad('Solicitud inválida.', 422)

    # 2. Límite de solicitudes por IP (máximo 6 cada 15 minutos)
    client_ip = request.client.host if request.client else 'unknown'
    ip_hash = hashlib.sha256((client_ip + os.getenv('OTP_PEPPER', 'SAMU')).encode()).hexdigest()
    since = now() - timedelta(minutes=15)
    ip_reqs = db.scalar(select(func.count(Audit.id)).where(
        Audit.accion == 'solicitar_otp_correo',
        Audit.entidad == ip_hash,
        Audit.created > since
    )) or 0
    if ip_reqs >= 6:
        bad('Límite de solicitudes alcanzado. Espera 15 minutos para volver a intentar.', 429)

    # 3. Validación estricta de formato de correo
    target_email = (body.correo or body.email or '').strip()
    if not target_email:
        bad('El correo electrónico es obligatorio.', 422)
    email = valid_email(target_email)

    # 4. Protección contra duplicados SIN revelar datos personales
    mat = (body.matricula or '').strip()
    if mat:
        exist_mat = db.scalar(select(Student).where(Student.matricula == mat))
        if exist_mat:
            audit(db, None, 'intento_duplicado_matricula', ip_hash, None)
            db.commit()
            bad('Ya existe una ficha registrada con esta matrícula o correo. Si necesitas actualizar tu expediente, acude personalmente al área de Enfermería de la UTGZ.', 409)

    exist_email = db.scalar(select(Student).where(Student.email_verificacion == email))
    if exist_email:
        audit(db, None, 'intento_duplicado_correo', ip_hash, None)
        db.commit()
        bad('Ya existe una ficha registrada con esta matrícula o correo. Si necesitas actualizar tu expediente, acude personalmente al área de Enfermería de la UTGZ.', 409)

    # 5. Generar código OTP seguro de 6 dígitos
    code = f"{secrets.randbelow(900000) + 100000}"
    code_hash = hashlib.sha256(code.encode()).hexdigest()

    # Invalidar códigos previos no consumidos para este correo
    prev_otps = db.scalars(select(EmailOTP).where(EmailOTP.email == email, EmailOTP.consumed == False)).all()
    for o in prev_otps:
        o.consumed = True

    otp_record = EmailOTP(
        email=email,
        code_hash=code_hash,
        created=now(),
        expires=now() + timedelta(minutes=15),
        attempts=0,
        consumed=False
    )
    db.add(otp_record)
    audit(db, None, 'solicitar_otp_correo', ip_hash, None)
    db.commit()

    # 6. Enviar código mediante mailer.send_mail existente
    nombre = (body.nombre_aspirante or body.nombre or '').strip() or 'Estudiante'
    cuerpo = (
        f"Hola, {nombre}.\n\n"
        f"Tu código de verificación para completar el registro de tu ficha médica en SAMU UTGZ es:\n\n"
        f"    {code}\n\n"
        f"Este código es de un solo uso y tiene una vigencia de 15 minutos.\n"
        f"Al completar tu registro, tus datos serán protegidos conforme al Aviso de Privacidad Institucional.\n\n"
        f"Si no solicitaste este código, puedes hacer caso omiso de este mensaje.\n\n"
        f"Servicio de Enfermería · Universidad Tecnológica de Gutiérrez Zamora"
    )
    try:
        mailer.send_mail(to=email, subject='SAMU UTGZ · Código de verificación para ficha médica', body=cuerpo)
    except Exception as e:
        if not mailer.has_smtp():
            bad('El servidor de correo institucional no está disponible temporalmente.', 503)
        if PROD:
            bad('No se pudo enviar el correo de verificación. Verifica que esté escrito correctamente.', 500)

    res = {
        'ok': True,
        'mensaje': 'Código de verificación enviado a tu correo. Revisa tu bandeja de entrada o carpeta de spam.',
        'expira_en_minutos': 15
    }
    if not PROD:
        res['test_code'] = code
    return res

@app.post('/api/alumnos/ficha')
def post_ficha(d:dict,request:Request,db=Depends(db_session)):
    # 1. Señal anti-bot (honeypot)
    if clean(d,'sitio_web',False,150):bad('Solicitud inválida.',422)

    # 2. Límite de envíos por IP para prevenir abusos
    client_ip=request.client.host if request.client else 'unknown'
    ident=hashlib.sha256((client_ip+os.getenv('OTP_PEPPER','SAMU')).encode()).hexdigest()
    since=now()-timedelta(minutes=15)
    count=db.scalar(select(func.count(Audit.id)).where(Audit.accion=='crear_ficha_publica',Audit.entidad==ident,Audit.created>since)) or 0
    if count>=15:bad('Se alcanzó el límite temporal de envíos desde este dispositivo. Intenta más tarde.',429)

    # 3. Validación obligatoria de correo y código de verificación OTP
    correo = valid_email(clean(d, 'correo', True, 254))
    codigo_verif = clean(d, 'codigo_verificacion', True, 10).strip()

    otp = db.scalar(select(EmailOTP).where(
        EmailOTP.email == correo,
        EmailOTP.consumed == False
    ).order_by(desc(EmailOTP.created)))

    if not otp or naive_utc(otp.expires) < now():
        bad('El código de verificación ha expirado o no es válido. Solicita un nuevo código en el paso de confirmación.', 400)

    if otp.attempts >= 5:
        bad('Demasiados intentos fallidos con este código. Solicita uno nuevo.', 429)

    expected_hash = hashlib.sha256(codigo_verif.encode()).hexdigest()
    if not secrets.compare_digest(otp.code_hash, expected_hash):
        otp.attempts += 1
        db.commit()
        bad('Código de verificación incorrecto. Revisa el correo electrónico proporcionado.', 400)

    otp.consumed = True

    # 4. Matrícula opcional (para nuevo ingreso) y protección contra duplicados
    matricula_input = clean(d, 'matricula', False, 40).strip()
    matricula_val = matricula_input if matricula_input else None
    if matricula_val:
        exist_mat = db.scalar(select(Student).where(Student.matricula == matricula_val))
        if exist_mat:
            bad('Ya existe una ficha registrada con esta matrícula. Si requieres actualizar tu expediente, acude a Enfermería.', 409)

    exist_correo = db.scalar(select(Student).where(Student.email_verificacion == correo))
    if exist_correo:
        bad('Ya existe una ficha registrada con este correo electrónico. Si requieres actualizar tu expediente, acude a Enfermería.', 409)

    # 5. Validación de datos clínicos y personales
    clinical={}
    for k,req,m in FICHA_TEXT:clinical[k]=clean(d,k,req,m)
    if clinical['nss'] and not re.fullmatch(r'\d{11}',clinical['nss']):bad('El NSS debe contener 11 dígitos.',422)
    if clinical['tipo_sangre'] not in TIPOS_SANGRE:bad('Selecciona un tipo de sangre válido.',422)
    if clinical['programa_educativo'] and clinical['programa_educativo'] not in PROGRAMAS_UTGZ:bad('Selecciona una carrera o programa UTGZ válido.',422)
    nacimiento=clean(d,'fecha_nacimiento',True,10)
    edad_a_partir_de_fecha(nacimiento)
    genero=clean(d,'sexo',True,30)
    if genero not in GENERO_OPCIONES:bad('Selecciona una opción válida de sexo/género.',422)
    clinical['fecha_nacimiento']=nacimiento
    clinical['sexo']=genero
    for key,catalogue in [('antecedentes_familiares',pdf.FAMILIARES),('antecedentes_personales',pdf.PERSONALES)]:
        items=d.get(key,[])
        if not isinstance(items,list) or len(items)>len(catalogue) or not all(isinstance(v,str) and v in catalogue for v in items):bad('Antecedente fuera de la lista original.')
        clinical[key]=sorted(set(items))
    clinical['autoriza_traslado']=d.get('autoriza_traslado') is True
    if not clinical['autoriza_traslado']:bad('Se requiere autorización expresa en este formato.',422)
    clinical['firma_padre_tutor']=signature(d,'firma_padre_tutor',required=False)
    clinical['firma_aspirante']=signature(d,'firma_aspirante',required=True)
    if matricula_val:
        clinical['matricula']=matricula_val
    clinical['correo']=correo

    # 6. Registro del estudiante con estado inicial 'pendiente_revision' y token único de QR
    qr_token = secrets.token_urlsafe(24)
    rec=Student(
        folio='PENDIENTE',
        nombre_aspirante=clinical['nombre_aspirante'],
        email_verificacion=correo,
        matricula=matricula_val,
        datos=clinical,
        estado='pendiente_revision',
        observaciones_correccion='',
        qr_token=qr_token,
        status_updated=now()
    )
    db.add(rec);db.flush();rec.folio=f'FIC-{datetime.now().year}-{rec.id:05d}'
    audit(db,None,'crear_ficha','fichas_medicas',rec.id)
    audit(db,None,'crear_ficha_publica',ident,rec.id)
    db.commit()

    # Confirmación sin exponer datos médicos confidenciales
    return {
        'ok':True,
        'folio':rec.folio,
        'qr_token':rec.qr_token,
        'estado':'pendiente_revision',
        'mensaje':'Ficha médica enviada a revisión de enfermería exitosamente.'
    }

def compute_medical_alerts(datos: dict) -> dict:
    if not datos:
        return {
            'estado': 'no_proporcionado',
            'mensaje': 'Información médica no proporcionada (pendiente de llenado de ficha médica por el estudiante).',
            'alergias': [],
            'cronicos': [],
            'contraindicados': [],
            'critico': False
        }

    # Estudiante importado que aún no llena ficha médica
    if datos.get('pre_importado') and not any(datos.get(k) for k in ['alergia_medicamentos', 'alergia_alimentos', 'padecimientos', 'antecedentes_personales', 'fecha_nacimiento']):
        return {
            'estado': 'no_proporcionado',
            'mensaje': 'Información médica no proporcionada (estudiante registrado institucionalmente, pendiente de cuestionario de salud).',
            'alergias': [],
            'cronicos': [],
            'contraindicados': [],
            'critico': False
        }

    alergias = []
    for tipo, label in [
        ('alergia_medicamentos', 'Medicamentos'),
        ('alergia_alimentos', 'Alimentos'),
        ('alergia_plantas', 'Plantas'),
        ('alergia_ambientales', 'Ambientales'),
        ('alergia_otros', 'Otros')
    ]:
        val = (datos.get(tipo) or '').strip()
        if val and val.upper() not in ('N/A', 'NA', 'NINGUNA', 'NINGUNO', 'NO', 'NO REFIERE', 'NINGUNO.', 'NINGUNA.', '-'):
            alergias.append({'tipo': label, 'detalle': val})

    cronicos = []
    for item in (datos.get('antecedentes_personales') or []):
        if isinstance(item, str) and item.strip() and item.upper() not in ('N/A', 'NA', 'NINGUNO', 'NINGUNA'):
            cronicos.append({'tipo': 'Antecedente personal', 'detalle': item.strip()})

    otro_p = (datos.get('otro_personal') or '').strip()
    if otro_p and otro_p.upper() not in ('N/A', 'NA', 'NINGUNO', 'NINGUNA', 'NO', '-'):
        cronicos.append({'tipo': 'Otro personal', 'detalle': otro_p})

    pad = (datos.get('padecimientos') or '').strip()
    if pad and pad.upper() not in ('N/A', 'NA', 'NINGUNO', 'NINGUNA', 'NO', '-'):
        cronicos.append({'tipo': 'Padecimiento actual', 'detalle': pad})

    trat = (datos.get('tratamiento_medico') or '').strip()
    if trat and trat.upper() not in ('N/A', 'NA', 'NINGUNO', 'NINGUNA', 'NO', '-'):
        cronicos.append({'tipo': 'Tratamiento activo', 'detalle': trat})

    contra = (datos.get('medicamentos_no_administrar') or '').strip()
    contraindicados = []
    if contra and contra.upper() not in ('N/A', 'NA', 'NINGUNO', 'NINGUNA', 'NO', '-'):
        contraindicados.append(contra)

    if not alergias and not cronicos and not contraindicados:
        return {
            'estado': 'sin_condiciones',
            'mensaje': 'Sin alergias, enfermedades crónicas ni restricciones médicas declaradas.',
            'alergias': [],
            'cronicos': [],
            'contraindicados': [],
            'critico': False
        }

    return {
        'estado': 'con_alertas',
        'mensaje': f'Atención: {len(alergias)} alergia(s), {len(cronicos)} antecedente(s) y {len(contraindicados)} restricción(es) registradas.',
        'alergias': alergias,
        'cronicos': cronicos,
        'contraindicados': contraindicados,
        'critico': len(alergias) > 0 or len(contraindicados) > 0
    }

@app.get('/api/resumen')
def dashboard(current=Depends(authenticated),db=Depends(db_session)):
    today_str = datetime.now().strftime('%Y-%m-%d')
    this_month_str = datetime.now().strftime('%Y-%m')

    pendientes_revision = db.scalar(select(func.count(Student.id)).where(or_(Student.estado=='pendiente', Student.estado=='pendiente_revision'))) or 0
    en_revision = db.scalar(select(func.count(Student.id)).where(Student.estado=='en_revision')) or 0
    requiere_correccion = db.scalar(select(func.count(Student.id)).where(Student.estado=='requiere_correccion')) or 0
    validadas = db.scalar(select(func.count(Student.id)).where(Student.estado=='validada')) or 0
    total_fichas = db.scalar(select(func.count(Student.id))) or 0
    total_atenciones = db.scalar(select(func.count(Attention.id))) or 0
    total_canalizaciones = db.scalar(select(func.count(Referral.id))) or 0

    atenciones_hoy = db.scalar(select(func.count(Attention.id)).where(Attention.fecha == today_str)) or 0
    atenciones_mes = db.scalar(select(func.count(Attention.id)).where(Attention.fecha.like(f"{this_month_str}-%"))) or 0

    alumnos_atendidos_total = db.scalar(select(func.count(func.distinct(Attention.matricula)))) or 0
    alumnos_atendidos_mes = db.scalar(select(func.count(func.distinct(Attention.matricula))).where(Attention.fecha.like(f"{this_month_str}-%"))) or 0
    canalizaciones_mes = db.scalar(select(func.count(Referral.id)).where(Referral.fecha.like(f"{this_month_str}-%"))) or 0

    all_inventory = db.scalars(select(Inventory)).all()
    total_insumos = len(all_inventory)

    agotados_count = 0
    stock_bajo_count = 0
    por_caducar_count = 0
    caducados_count = 0
    today_date = datetime.now().date()

    for item in all_inventory:
        stock_min = getattr(item, 'stock_minimo', 3)
        if stock_min is None: stock_min = 3
        if item.cantidad_fin <= 0:
            agotados_count += 1
        elif item.cantidad_fin <= stock_min:
            stock_bajo_count += 1

        try:
            exp_date = datetime.strptime(item.fecha_caducidad, '%Y-%m-%d').date()
            diff = (exp_date - today_date).days
            if diff < 0:
                caducados_count += 1
            elif diff <= 60:
                por_caducar_count += 1
        except Exception:
            pass

    ultimas_atenciones = [
        {
            'id': a.id,
            'fecha': a.fecha,
            'hora': a.hora,
            'nombre': a.nombre,
            'matricula': a.matricula,
            'motivo': (a.datos or {}).get('motivo_consulta', 'Consulta general')
        }
        for a in db.scalars(select(Attention).order_by(desc(Attention.fecha), desc(Attention.hora), desc(Attention.id)).limit(6)).all()
    ]

    grafica_meses = []
    meses_nombres = {'01':'Ene','02':'Feb','03':'Mar','04':'Abr','05':'May','06':'Jun','07':'Jul','08':'Ago','09':'Sep','10':'Oct','11':'Nov','12':'Dic'}
    cur_year = datetime.now().year
    cur_month = datetime.now().month
    for i in range(5, -1, -1):
        m = cur_month - i
        y = cur_year
        while m <= 0:
            m += 12
            y -= 1
        ym_str = f"{y:04d}-{m:02d}"
        count = db.scalar(select(func.count(Attention.id)).where(Attention.fecha.like(f"{ym_str}-%"))) or 0
        grafica_meses.append({
            'periodo': ym_str,
            'label': f"{meses_nombres.get(f'{m:02d}', '')} {str(y)[2:]}",
            'total': count
        })

    fichas_recientes_revision = [
        {
            'id': s.id,
            'folio': s.folio,
            'nombre': s.nombre_aspirante,
            'matricula': s.matricula or 'Pendiente',
            'estado': 'pendiente_revision' if s.estado in ('pendiente','pendiente_revision') else s.estado,
            'fecha': s.created.strftime('%Y-%m-%d') if s.created else ''
        }
        for s in db.scalars(select(Student).where(or_(Student.estado=='pendiente', Student.estado=='pendiente_revision', Student.estado=='en_revision', Student.estado=='requiere_correccion')).order_by(desc(Student.id)).limit(5)).all()
    ]

    today_obj = datetime.now().date()
    week_ago_str = (today_obj - timedelta(days=7)).strftime('%Y-%m-%d')
    atenciones_semana = db.scalar(select(func.count(Attention.id)).where(Attention.fecha >= week_ago_str)) or 0

    # Comparativa con mes anterior
    prev_month = cur_month - 1
    prev_year = cur_year
    if prev_month <= 0:
        prev_month = 12
        prev_year -= 1
    prev_month_str = f"{prev_year:04d}-{prev_month:02d}"
    atenciones_mes_anterior = db.scalar(select(func.count(Attention.id)).where(Attention.fecha.like(f"{prev_month_str}-%"))) or 0

    # Motivos frecuentes de consulta médica
    motivos_count = {}
    for att in db.scalars(select(Attention).order_by(desc(Attention.id)).limit(150)).all():
        m = ((att.datos or {}).get('motivo_consulta') or '').strip().capitalize()
        if m:
            motivos_count[m] = motivos_count.get(m, 0) + 1
    top_motivos = sorted([{'motivo': k, 'total': v} for k, v in motivos_count.items()], key=lambda x: x['total'], reverse=True)[:5]

    return {
        'pendientes': pendientes_revision,
        'en_revision': en_revision,
        'requiere_correccion': requiere_correccion,
        'validadas': validadas,
        'total_fichas': total_fichas,
        'fichas_recientes_revision': fichas_recientes_revision,
        'atenciones': total_atenciones,
        'canalizaciones': total_canalizaciones,
        'insumos': total_insumos,
        'stock_bajo': stock_bajo_count,
        'atenciones_hoy': atenciones_hoy,
        'atenciones_semana': atenciones_semana,
        'atenciones_mes': atenciones_mes,
        'atenciones_mes_anterior': atenciones_mes_anterior,
        'comparativa_mes_pct': round(((atenciones_mes - atenciones_mes_anterior) / max(1, atenciones_mes_anterior)) * 100, 1) if atenciones_mes_anterior > 0 else 0,
        'top_motivos': top_motivos,
        'alumnos_atendidos_total': alumnos_atendidos_total,
        'alumnos_atendidos_mes': alumnos_atendidos_mes,
        'canalizaciones_mes': canalizaciones_mes,
        'inventario_alertas': {
            'agotados': agotados_count,
            'stock_bajo': stock_bajo_count,
            'por_caducar': por_caducar_count,
            'caducados': caducados_count,
            'total_alertas': agotados_count + stock_bajo_count + por_caducar_count + caducados_count
        },
        'ultimas_atenciones': ultimas_atenciones,
        'grafica_mensual': grafica_meses
    }

def student_summary(a):
    # Compatibilidad retroactiva: si no tenía qr_token, se genera
    qr = getattr(a, 'qr_token', None) or f'samu_{a.folio}'
    estado_normalizado = 'pendiente_revision' if a.estado in ('pendiente', 'pendiente_revision') else a.estado
    return {
        'id': a.id,
        'folio': a.folio,
        'nombre_aspirante': a.nombre_aspirante,
        'email_verificacion': a.email_verificacion,
        'estado': estado_normalizado,
        'observaciones_correccion': getattr(a, 'observaciones_correccion', '') or '',
        'qr_token': qr,
        'matricula': a.matricula,
        'status_updated': a.status_updated.isoformat() if getattr(a, 'status_updated', None) else (a.created.isoformat() if a.created else None),
        'created': a.created.isoformat() if a.created else None
    }

@app.get('/api/fichas')
def list_fichas(estado:str='',q:str='',current=Depends(authenticated),db=Depends(db_session)):
    query=select(Student).order_by(desc(Student.id)).limit(200)
    if estado:
        if estado == 'pendiente' or estado == 'pendiente_revision':
            query=query.where(or_(Student.estado=='pendiente', Student.estado=='pendiente_revision'))
        else:
            query=query.where(Student.estado==estado)
    if q.strip():
        term='%'+q.strip()[:80]+'%';query=query.where(or_(Student.nombre_aspirante.ilike(term),Student.matricula.ilike(term),Student.folio.ilike(term),Student.qr_token.ilike(term)))
    return [student_summary(a) for a in db.scalars(query)]

@app.get('/api/fichas/{ident}')
def get_ficha(ident:int,current=Depends(authenticated),db=Depends(db_session)):
    a=db.get(Student,ident)
    if not a:bad('Ficha inexistente.',404)
    audit(db,current[0].id,'consultar_ficha','fichas_medicas',ident);db.commit()
    datos=a.datos or {}
    edad=edad_a_partir_de_fecha(datos['fecha_nacimiento']) if datos.get('fecha_nacimiento') else None
    alerts=compute_medical_alerts(datos)
    return {**student_summary(a),'edad_actual':edad,'datos':datos,'foto':(a.foto or {}).get('data',''),'alertas_medicas':alerts}

@app.get('/api/fichas/{ident}/historial')
def student_history(ident:int,anio:str='',mes:str='',current=Depends(authenticated),db=Depends(db_session)):
    a=db.get(Student,ident)
    if not a:bad('Ficha inexistente.',404)

    cond_att = [Attention.student_id == a.id]
    if a.matricula:
        cond_att.append(Attention.matricula == a.matricula)
    att_query = select(Attention).where(or_(*cond_att))
    if anio:
        att_query = att_query.where(Attention.fecha.like(f"{anio}-%"))
    if mes:
        att_query = att_query.where(Attention.fecha.like(f"{mes}-%"))
    attentions = db.scalars(att_query.order_by(desc(Attention.fecha), desc(Attention.hora))).all()

    cond_ref = [Referral.student_id == a.id]
    if a.nombre_aspirante:
        cond_ref.append(Referral.nombre == a.nombre_aspirante)
    ref_query = select(Referral).where(or_(*cond_ref))
    if anio:
        ref_query = ref_query.where(Referral.fecha.like(f"{anio}-%"))
    if mes:
        ref_query = ref_query.where(Referral.fecha.like(f"{mes}-%"))
    referrals_all = db.scalars(ref_query.order_by(desc(Referral.fecha), desc(Referral.created))).all()
    referrals = [r for r in referrals_all if r.student_id == a.id or (r.datos or {}).get('matricula_empleado') == a.matricula or r.nombre == a.nombre_aspirante]

    items = []
    for att in attentions:
        d = att.datos or {}
        items.append({
            'tipo': 'atencion',
            'id': att.id,
            'fecha': att.fecha,
            'hora': att.hora,
            'motivo': d.get('motivo_consulta', 'Atención médica en enfermería'),
            'detalles': {
                'toma_ta': d.get('toma_ta', ''),
                'otro_procedimiento': d.get('otro_procedimiento', ''),
                'suministro_medicamento': d.get('suministro_medicamento', ''),
                'material_curacion': d.get('material_curacion', ''),
                'programa_educativo': d.get('programa_educativo', ''),
                'grupo': d.get('grupo', '')
            }
        })

    for ref in referrals:
        d = ref.datos or {}
        items.append({
            'tipo': 'canalizacion',
            'id': ref.id,
            'fecha': ref.fecha,
            'hora': d.get('hora', ''),
            'motivo': d.get('motivo_canalizacion', 'Canalización externa a servicios de salud'),
            'detalles': {
                'ta': d.get('ta', ''),
                'fc': d.get('fc', ''),
                'sato2': d.get('sato2', ''),
                'fr': d.get('fr', ''),
                'temperatura': d.get('temperatura', ''),
                'elaboro': d.get('elaboro', ''),
                'domicilio': d.get('domicilio', '')
            }
        })

    items.sort(key=lambda x: (x.get('fecha', ''), x.get('hora', '')), reverse=True)

    return {
        'student': {
            'id': a.id,
            'nombre': a.nombre_aspirante,
            'matricula': a.matricula or '',
            'folio': a.folio,
            'programa_educativo': (a.datos or {}).get('programa_educativo', ''),
            'grupo': (a.datos or {}).get('grupo', '')
        },
        'total_atenciones': len(attentions),
        'total_canalizaciones': len(referrals),
        'total_eventos': len(items),
        'items': items
    }

@app.post('/api/fichas/{ident}/estado')
def update_ficha_estado(ident:int,d:dict,current=Depends(authenticated),db=Depends(db_session)):
    a=db.get(Student,ident)
    if not a:bad('Ficha inexistente.',404)
    nuevo_estado=clean(d,'estado',True,30)
    estados_validos=['pendiente_revision','en_revision','requiere_correccion','validada']
    if nuevo_estado not in estados_validos:
        bad(f'Estado no válido. Opciones: {", ".join(estados_validos)}',422)
    observaciones=clean(d,'observaciones_correccion',False,500) if nuevo_estado=='requiere_correccion' else ''
    a.estado=nuevo_estado
    a.observaciones_correccion=observaciones
    a.status_updated=now()
    if nuevo_estado=='validada':
        a.validated=now()
        a.validated_by=current[0].id
    audit(db,current[0].id,f'cambio_estado_{nuevo_estado}','fichas_medicas',a.id)

    titulos = {
        'en_revision': 'Expediente en revision medica',
        'requiere_correccion': 'Indicacion de correccion requerida',
        'validada': 'Ficha validada exitosamente',
        'pendiente_revision': 'Ficha medica en espera'
    }
    mensajes = {
        'en_revision': 'El personal de Enfermeria se encuentra revisando tus antecedentes de salud.',
        'requiere_correccion': observaciones or 'Favor de presentarte en Enfermeria para aclarar datos de contacto.',
        'validada': 'Tu expediente medico ha sido validado formalmente por Enfermeria.',
        'pendiente_revision': 'Tu ficha medica esta registrada y pendiente de revision.'
    }
    db.add(StudentNotification(
        student_id=a.id,
        tipo=nuevo_estado,
        titulo=titulos.get(nuevo_estado, 'Actualizacion de estado'),
        mensaje=mensajes.get(nuevo_estado, 'El estado de tu ficha medica ha cambiado.'),
        leido=False
    ))
    db.commit()
    return {'ok':True,'estado':a.estado,'observaciones':a.observaciones_correccion,'status_updated':a.status_updated.isoformat()}

@app.post('/api/fichas/{ident}/regenerar-qr')
def regenerate_student_qr(ident:int,current=Depends(authenticated),db=Depends(db_session)):
    a=db.get(Student,ident)
    if not a:bad('Ficha inexistente.',404)
    a.qr_token=secrets.token_urlsafe(24)
    audit(db,current[0].id,'regenerar_qr_ficha','fichas_medicas',a.id)
    db.commit()
    return {'ok':True,'qr_token':a.qr_token}

@app.get('/api/qr/scan/{token}')
def scan_qr_token(token:str,current=Depends(authenticated),db=Depends(db_session)):
    clean_token = token.strip()
    if not clean_token: bad('Código QR vacío o inválido.',400)
    # Buscar por token de QR exacto o por folio directo
    a = db.scalar(select(Student).where(or_(Student.qr_token == clean_token, Student.folio == clean_token)))
    if not a:
        bad('Código QR no registrado, revocado o inválido en SAMU.',404)
    audit(db,current[0].id,'escanear_qr_exitoso','fichas_medicas',a.id)
    db.commit()
    datos=a.datos or {}
    edad=edad_a_partir_de_fecha(datos['fecha_nacimiento']) if datos.get('fecha_nacimiento') else None
    alerts=compute_medical_alerts(datos)
    return {
        'ok': True,
        'student': {
            **student_summary(a),
            'edad_actual': edad,
            'datos': datos,
            'foto': (a.foto or {}).get('data',''),
            'alertas_medicas': alerts
        }
    }

def student_auth_dependency(request: Request, db=Depends(db_session)) -> tuple[Student, StudentSession]:
    auth = request.headers.get('Authorization', '')
    token = ''
    if auth.startswith('Bearer '):
        token = auth[7:].strip()
    if not token:
        token = request.query_params.get('token', '').strip()
    if not token:
        token = request.cookies.get('samu_student_token', '').strip()
    student, s_sess = get_student_from_session(db, token)
    if not student or not s_sess:
        bad('Sesion de estudiante no valida o expirada. Por favor ingresa nuevamente.', 401)
    return student, s_sess

@app.post('/api/estudiante/otp/enviar')
def student_otp_enviar(d: dict, request: Request, db=Depends(db_session)):
    correo = valid_email(clean(d, 'correo', True, 254))
    
    recent_otps = db.scalar(select(func.count(EmailOTP.id)).where(
        EmailOTP.email == correo,
        EmailOTP.created >= now() - timedelta(minutes=15)
    )) or 0
    if recent_otps >= 5:
        bad('Demasiados codigos solicitados. Por favor espera 15 minutos.', 429)
        
    student = db.scalar(select(Student).where(Student.email_verificacion == correo).order_by(desc(Student.id)))
    
    codigo = f"{secrets.randbelow(900000) + 100000}"
    code_hash = hashlib.sha256(codigo.encode()).hexdigest()
    expires = now() + timedelta(minutes=15)
    
    db.add(EmailOTP(
        email=correo,
        code_hash=code_hash,
        expires=expires,
        attempts=0,
        consumed=False
    ))
    db.commit()
    
    nombre = student.nombre_aspirante if student else 'Estudiante'
    cuerpo = f"""Hola {nombre},

Tu codigo temporal de acceso al Portal Estudiantil SAMU UTGZ es:

{codigo}

Este codigo es valido durante 15 minutos. No lo compartas con nadie.

Sistema de Atencion Medica Universitaria - UTGZ"""

    try:
        mailer.send_mail(to=correo, subject=f"Codigo de acceso SAMU UTGZ: {codigo}", body=cuerpo)
    except Exception:
        if PROD:
            bad('No se pudo enviar el correo de verificacion. Contacta a Soporte o Enfermeria.', 500)
            
    return {
        'ok': True,
        'mensaje': 'Codigo de verificacion enviado a tu correo institucional.',
        'tiene_ficha': bool(student),
        'correo': correo
    }

@app.post('/api/estudiante/otp/verificar')
def student_otp_verificar(d: dict, response: Response, db=Depends(db_session)):
    correo = valid_email(clean(d, 'correo', True, 254))
    codigo = clean(d, 'codigo', True, 10).strip()
    
    otp = db.scalar(select(EmailOTP).where(
        EmailOTP.email == correo,
        EmailOTP.consumed == False
    ).order_by(desc(EmailOTP.created)))
    
    if not otp or naive_utc(otp.expires) < now():
        bad('El codigo de verificacion ha expirado o no es valido.', 400)
    if otp.attempts >= 5:
        bad('Demasiados intentos fallidos. Solicita un nuevo codigo.', 429)
        
    expected_hash = hashlib.sha256(codigo.encode()).hexdigest()
    if not secrets.compare_digest(otp.code_hash, expected_hash):
        otp.attempts += 1
        db.commit()
        bad('Codigo de verificacion incorrecto.', 400)
        
    otp.consumed = True
    db.commit()
    
    student = db.scalar(select(Student).where(Student.email_verificacion == correo).order_by(desc(Student.id)))
    if not student:
        return {
            'ok': True,
            'nivel_acceso': 0,
            'nivel_nombre': 'Sin Ficha Medica',
            'correo': correo,
            'mensaje': 'No se encontro una ficha medica con este correo. Puedes registrar tu nueva ficha medica.',
            'modulos_habilitados': {
                'registro': True,
                'campanas': True,
                'biblioteca': True,
                'informacion': True,
                'estado_ficha': False,
                'datos_contacto': False,
                'avisos': False,
                'seguimiento': False,
                'credencial_qr': False
            }
        }
        
    session_token = create_student_session(db, student, correo)
    response.set_cookie(
        key='samu_student_token',
        value=session_token,
        max_age=7*24*3600,
        httponly=True,
        samesite='lax',
        secure=COOKIE_SECURE
    )
    return student_session_data(student, session_token, db)

@app.get('/api/estudiante/perfil')
def student_perfil(request: Request, auth: tuple[Student, StudentSession] = Depends(student_auth_dependency), db=Depends(db_session)):
    student, s_sess = auth
    token = request.headers.get('Authorization', '').replace('Bearer ', '').strip() or request.cookies.get('samu_student_token', '')
    return student_session_data(student, token, db)

@app.post('/api/estudiante/avisos/{aviso_id}/leer')
def student_aviso_leer(aviso_id: int, auth: tuple[Student, StudentSession] = Depends(student_auth_dependency), db=Depends(db_session)):
    student, _ = auth
    aviso = db.scalar(select(StudentNotification).where(
        StudentNotification.id == aviso_id,
        StudentNotification.student_id == student.id
    ))
    if not aviso:
        bad('Aviso no encontrado.', 404)
    aviso.leido = True
    db.commit()
    return {'ok': True}

@app.post('/api/estudiante/avisos/leer-todos')
def student_avisos_leer_todos(auth: tuple[Student, StudentSession] = Depends(student_auth_dependency), db=Depends(db_session)):
    student, _ = auth
    from sqlalchemy import update
    db.execute(
        update(StudentNotification)
        .where(StudentNotification.student_id == student.id, StudentNotification.leido == False)
        .values(leido=True)
    )
    db.commit()
    return {'ok': True}

@app.post('/api/estudiante/datos-contacto/solicitar-otp')
def student_solicitar_otp_contacto(auth: tuple[Student, StudentSession] = Depends(student_auth_dependency), db=Depends(db_session)):
    student, _ = auth
    level = student_access_level(student)
    if level < 1:
        bad('Se requiere una ficha medica registrada.', 403)
    email = student.email_verificacion
    if not email:
        bad('No hay correo electronico asociado a tu cuenta de estudiante.', 400)
    db.query(EmailOTP).filter(EmailOTP.email == email, EmailOTP.consumed == False).update({'consumed': True})
    codigo = f"{secrets.randbelow(900000) + 100000}"
    code_hash = hashlib.sha256(codigo.encode()).hexdigest()
    db.add(EmailOTP(
        email=email,
        code_hash=code_hash,
        expires=now() + timedelta(minutes=15),
        attempts=0,
        consumed=False
    ))
    db.commit()
    cuerpo = f"""Hola {student.nombre_aspirante or "Estudiante"},

Tu codigo de verificacion para actualizar tus datos de contacto de emergencia en SAMU es:

  {codigo}

Este codigo es valido por 15 minutos. No lo compartas con nadie.
Si no solicitaste este cambio, ignora este correo.

SAMU - Sistema de Atencion Medica Universitaria"""
    try:
        mailer.send_mail(to=email, subject='Codigo de verificacion SAMU', body=cuerpo)
    except Exception as ex:
        if PROD:
            bad(f'No se pudo enviar el correo de verificacion: {ex}', 500)
    return {'ok': True, 'mensaje': f'Codigo enviado a {email[:3]}***{email[email.find("@"):]}'}

@app.put('/api/estudiante/datos-contacto-verificado')
def student_actualizar_contacto_verificado(d: dict, auth: tuple[Student, StudentSession] = Depends(student_auth_dependency), db=Depends(db_session)):
    student, _ = auth
    level = student_access_level(student)
    if level < 1:
        bad('Se requiere una ficha medica registrada para actualizar contactos.', 403)
    otp_code = (d.get('otp') or '').strip()
    if not otp_code:
        bad('El codigo de verificacion es obligatorio.', 400)
    email = student.email_verificacion
    otp_row = db.scalar(select(EmailOTP).where(
        EmailOTP.email == email,
        EmailOTP.consumed == False
    ).order_by(desc(EmailOTP.created)))
    if not otp_row or naive_utc(otp_row.expires) < now():
        bad('El codigo de verificacion ha expirado o no es valido.', 400)
    if otp_row.attempts >= 5:
        bad('Demasiados intentos fallidos. Solicita un nuevo codigo.', 429)
    if hashlib.sha256(otp_code.encode()).hexdigest() != otp_row.code_hash:
        otp_row.attempts += 1
        db.commit()
        bad('Codigo de verificacion invalido.', 400)
    otp_row.consumed = True
    tel_personal = clean(d, 'telefono_personal', False, 40)
    nombre_contacto = clean(d, 'nombre_contacto_emergencia', True, 200)
    tel_contacto = clean(d, 'telefono_contacto_emergencia', True, 40)
    datos = dict(student.datos or {})
    datos['telefono_celular'] = tel_personal
    datos['telefono_aspirante'] = tel_personal
    datos['nombre_padre_tutor'] = nombre_contacto
    datos['telefono_padre_tutor'] = tel_contacto
    student.datos = datos
    audit(db, None, 'estudiante_actualizo_contacto_verificado', 'fichas_medicas', student.id)
    db.commit()
    return {'ok': True, 'mensaje': 'Datos de contacto actualizados y verificados correctamente.'}

@app.put('/api/estudiante/datos-contacto')
def student_actualizar_contacto(d: dict, auth: tuple[Student, StudentSession] = Depends(student_auth_dependency), db=Depends(db_session)):
    student, _ = auth
    level = student_access_level(student)
    if level < 1:
        bad('Se requiere una ficha medica registrada para actualizar contactos.', 403)
        
    tel_personal = clean(d, 'telefono_personal', False, 40)
    nombre_contacto = clean(d, 'nombre_contacto_emergencia', True, 200)
    tel_contacto = clean(d, 'telefono_contacto_emergencia', True, 40)
    
    datos = dict(student.datos or {})
    datos['telefono_celular'] = tel_personal
    datos['telefono_aspirante'] = tel_personal
    datos['nombre_padre_tutor'] = nombre_contacto
    datos['telefono_padre_tutor'] = tel_contacto
    student.datos = datos
    audit(db, None, 'estudiante_actualizo_contacto', 'fichas_medicas', student.id)
    db.commit()
    return {'ok': True, 'mensaje': 'Datos de contacto de emergencia actualizados con exito.'}

@app.get('/api/estudiante/nivel-acceso')
def student_nivel_acceso(auth: tuple[Student, StudentSession] = Depends(student_auth_dependency)):
    student, _ = auth
    level = student_access_level(student)
    return {
        'nivel': level,
        'nombre': {
            0: 'Sin Ficha Medica',
            1: 'Ficha Registrada (Sin Matricula)',
            2: 'Matricula Registrada (En Revision)',
            3: 'Verificado y Validado'
        }.get(level, 'Acceso Estudiantil')
    }

@app.post('/api/estudiante/logout')
def student_logout(response: Response, auth: tuple[Student, StudentSession] = Depends(student_auth_dependency), db=Depends(db_session)):
    student, s_sess = auth
    db.delete(s_sess)
    db.commit()
    response.delete_cookie('samu_student_token')
    return {'ok': True}

@app.get('/api/estudiante/perfil-salud')
def student_perfil_salud(auth: tuple[Student, StudentSession] = Depends(student_auth_dependency), db=Depends(db_session)):
    student, _ = auth
    level = student_access_level(student)
    if level < 1:
        bad('Se requiere una ficha medica registrada.', 403)

    datos = dict(student.datos or {})

    secciones = {
        'Datos Personales': ['fecha_nacimiento', 'sexo', 'programa_educativo', 'grupo'],
        'Contacto Personal': ['telefono_celular', 'telefono_aspirante'],
        'Contacto de Emergencia': ['nombre_padre_tutor', 'telefono_padre_tutor'],
        'Medico de Cabecera': ['nombre_medico', 'telefono_medico'],
    }

    campos_clinicos_ocultos = [
        'antecedentes_familiares', 'antecedentes_personales',
        'alergia_medicamentos', 'alergia_alimentos', 'alergia_plantas',
        'padecimientos', 'tratamiento_medico', 'control_preventivo'
    ]

    def campo_completado(val):
        if val is None or val == '':
            return False
        if isinstance(val, list):
            return len(val) > 0
        return True

    resultado_secciones = {}
    total_campos = 0
    campos_completados = 0

    for nombre_seccion, campos in secciones.items():
        completados_sec = []
        pendientes_sec = []
        for campo in campos:
            val = datos.get(campo)
            if campo_completado(val):
                completados_sec.append(campo)
                campos_completados += 1
            else:
                pendientes_sec.append(campo)
            total_campos += 1
        resultado_secciones[nombre_seccion] = {
            'completados': len(completados_sec),
            'total': len(campos),
            'pendientes': pendientes_sec,
            'porcentaje': round(len(completados_sec) / len(campos) * 100) if campos else 100
        }

    for campo in campos_clinicos_ocultos:
        val = datos.get(campo)
        total_campos += 1
        if campo_completado(val):
            campos_completados += 1

    porcentaje_global = round(campos_completados / total_campos * 100) if total_campos > 0 else 0
    fecha_act = student.status_updated or student.created

    return {
        'ok': True,
        'porcentaje_completitud': porcentaje_global,
        'secciones': resultado_secciones,
        'fecha_actualizacion': fecha_act.strftime('%d/%m/%Y %H:%M') if fecha_act else 'No disponible',
        'nombre_estudiante': student.nombre_aspirante,
        'nivel_acceso': level,
        'telefono_personal': datos.get('telefono_celular', '') or datos.get('telefono_aspirante', ''),
        'nombre_contacto_emergencia': datos.get('nombre_padre_tutor', ''),
        'telefono_contacto_emergencia': datos.get('telefono_padre_tutor', ''),
        'nombre_medico': datos.get('nombre_medico', ''),
        'telefono_medico': datos.get('telefono_medico', ''),
        'hospital_preferencia': datos.get('hospital_preferencia', ''),
        'fecha_nacimiento': datos.get('fecha_nacimiento', ''),
        'sexo': datos.get('sexo', ''),
        'programa_educativo': datos.get('programa_educativo', ''),
        'grupo': datos.get('grupo', ''),
    }

def _parse_hist(raw: str) -> list:
    try:
        data = json.loads(raw or '[]')
        return data if isinstance(data, list) else []
    except Exception:
        return []

def _serialize_solicitud(r: AttentionRequest, student: Student | None = None) -> dict:
    item = {
        'id': r.id,
        'folio': r.folio,
        'student_id': r.student_id,
        'motivo': r.motivo,
        'detalles': r.detalles or '',
        'estado': r.estado,
        'observaciones_enfermeria': r.observaciones_enfermeria or '',
        'historial': _parse_hist(r.historial),
        'created': r.created.strftime('%d/%m/%Y %H:%M') if r.created else '',
        'updated': r.updated.strftime('%d/%m/%Y %H:%M') if r.updated else '',
    }
    if student:
        item['nombre_estudiante'] = student.nombre_aspirante
        item['matricula'] = student.matricula or 'Sin matricula'
        item['folio_ficha'] = student.folio
    return item

def _serialize_reporte(r: RecordProblemReport, student: Student | None = None) -> dict:
    item = {
        'id': r.id,
        'folio': r.folio,
        'student_id': r.student_id,
        'tipo': r.tipo,
        'descripcion': r.descripcion,
        'estado': r.estado,
        'resolucion_nota': r.resolucion_nota or '',
        'historial': _parse_hist(r.historial),
        'created': r.created.strftime('%d/%m/%Y %H:%M') if r.created else '',
        'updated': r.updated.strftime('%d/%m/%Y %H:%M') if r.updated else '',
    }
    if student:
        item['nombre_estudiante'] = student.nombre_aspirante
        item['matricula'] = student.matricula or 'Sin matricula'
        item['folio_ficha'] = student.folio
    return item

# --- FASE 3: SOLICITUDES DE ATENCION (ESTUDIANTE Y ENFERMERIA) ---

@app.get('/api/estudiante/solicitudes')
def student_list_solicitudes(auth: tuple[Student, StudentSession] = Depends(student_auth_dependency), db=Depends(db_session)):
    student, _ = auth
    if student_access_level(student) < 1:
        bad('Se requiere una ficha medica registrada.', 403)
    rows = db.scalars(select(AttentionRequest).where(AttentionRequest.student_id == student.id).order_by(desc(AttentionRequest.created))).all()
    return {'ok': True, 'solicitudes': [_serialize_solicitud(r) for r in rows]}

@app.post('/api/estudiante/solicitudes')
def student_create_solicitud(d: dict, auth: tuple[Student, StudentSession] = Depends(student_auth_dependency), db=Depends(db_session)):
    student, _ = auth
    if student_access_level(student) < 1:
        bad('Se requiere una ficha medica registrada.', 403)
    motivo = clean(d, 'motivo', True, 240)
    detalles = clean(d, 'detalles', False, 580)
    activa = db.scalar(select(AttentionRequest).where(
        AttentionRequest.student_id == student.id,
        AttentionRequest.estado.in_(['pendiente', 'aceptada'])
    ))
    if activa:
        bad(f'Ya tienes una solicitud activa ({activa.folio}) en estado {activa.estado}. Espera a que sea atendida o cancelala antes de crear otra.', 409)
    t_now = now()
    folio = f'SOL-{t_now.year}-{secrets.token_hex(3).upper()}'
    hist = [{'estado': 'pendiente', 'fecha': t_now.strftime('%d/%m/%Y %H:%M'), 'actor': 'Estudiante', 'nota': 'Solicitud registrada desde el portal'}]
    req = AttentionRequest(
        folio=folio,
        student_id=student.id,
        motivo=motivo,
        detalles=detalles,
        estado='pendiente',
        historial=json.dumps(hist, ensure_ascii=False),
        created=t_now,
        updated=t_now
    )
    db.add(req)
    db.commit()
    db.refresh(req)
    return {'ok': True, 'solicitud': _serialize_solicitud(req)}

@app.post('/api/estudiante/solicitudes/{req_id}/cancelar')
def student_cancel_solicitud(req_id: int, auth: tuple[Student, StudentSession] = Depends(student_auth_dependency), db=Depends(db_session)):
    student, _ = auth
    if student_access_level(student) < 1:
        bad('Se requiere una ficha medica registrada.', 403)
    req = db.scalar(select(AttentionRequest).where(AttentionRequest.id == req_id, AttentionRequest.student_id == student.id))
    if not req:
        bad('Solicitud no encontrada.', 404)
    if req.estado not in ('pendiente', 'aceptada'):
        bad('Solo puedes cancelar solicitudes en estado pendiente o aceptada.', 400)
    t_now = now()
    req.estado = 'cancelada'
    req.updated = t_now
    hist = _parse_hist(req.historial)
    hist.append({'estado': 'cancelada', 'fecha': t_now.strftime('%d/%m/%Y %H:%M'), 'actor': 'Estudiante', 'nota': 'Cancelada por el estudiante'})
    req.historial = json.dumps(hist, ensure_ascii=False)
    db.commit()
    return {'ok': True, 'solicitud': _serialize_solicitud(req)}

@app.get('/api/enfermeria/solicitudes')
def nurse_list_solicitudes(estado: str = '', current=Depends(authenticated), db=Depends(db_session)):
    q = select(AttentionRequest, Student).join(Student, AttentionRequest.student_id == Student.id)
    if estado:
        q = q.where(AttentionRequest.estado == estado)
    q = q.order_by(desc(AttentionRequest.created))
    rows = db.execute(q).all()
    return {'ok': True, 'solicitudes': [_serialize_solicitud(r, s) for r, s in rows]}

@app.put('/api/enfermeria/solicitudes/{req_id}')
def nurse_update_solicitud(req_id: int, d: dict, current=Depends(authenticated), db=Depends(db_session)):
    req = db.get(AttentionRequest, req_id)
    if not req:
        bad('Solicitud no encontrada.', 404)
    nuevo_estado = clean(d, 'estado', True, 30)
    if nuevo_estado not in ('pendiente', 'aceptada', 'atendida', 'rechazada', 'cancelada'):
        bad('Estado invalido.', 400)
    nota = clean(d, 'observaciones_enfermeria', False, 480)
    t_now = now()
    req.estado = nuevo_estado
    if nota:
        req.observaciones_enfermeria = nota
    req.updated = t_now
    hist = _parse_hist(req.historial)
    hist.append({
        'estado': nuevo_estado,
        'fecha': t_now.strftime('%d/%m/%Y %H:%M'),
        'actor': current[0].name or 'Enfermeria',
        'nota': nota or f'Estado actualizado a {nuevo_estado}'
    })
    req.historial = json.dumps(hist, ensure_ascii=False)
    db.add(StudentNotification(
        student_id=req.student_id,
        tipo='solicitud_atencion',
        titulo=f'Actualizacion de solicitud {req.folio}',
        mensaje=f'Tu solicitud de atencion paso a estado: {nuevo_estado}.' + (f' Nota: {nota}' if nota else '')
    ))
    audit(db, current[0].id, f'solicitud_{nuevo_estado}', 'solicitudes_atencion', req.id)
    db.commit()
    send_push_to_student(req.student_id, f'Solicitud {req.folio}', f'Tu solicitud paso a estado: {nuevo_estado}.', db)
    student = db.get(Student, req.student_id)
    return {'ok': True, 'solicitud': _serialize_solicitud(req, student)}

# --- FASE 3: REPORTE DE PROBLEMAS CON LA FICHA ---

@app.get('/api/estudiante/reportes')
def student_list_reportes(auth: tuple[Student, StudentSession] = Depends(student_auth_dependency), db=Depends(db_session)):
    student, _ = auth
    if student_access_level(student) < 1:
        bad('Se requiere una ficha medica registrada.', 403)
    rows = db.scalars(select(RecordProblemReport).where(RecordProblemReport.student_id == student.id).order_by(desc(RecordProblemReport.created))).all()
    return {'ok': True, 'reportes': [_serialize_reporte(r) for r in rows]}

@app.post('/api/estudiante/reportes')
def student_create_reporte(d: dict, auth: tuple[Student, StudentSession] = Depends(student_auth_dependency), db=Depends(db_session)):
    student, _ = auth
    if student_access_level(student) < 1:
        bad('Se requiere una ficha medica registrada.', 403)
    tipo = clean(d, 'tipo', True, 60)
    if tipo not in ('error_nombre', 'informacion_incorrecta', 'posible_duplicado', 'problema_qr', 'otro'):
        bad('Tipo de incidencia invalido.', 400)
    descripcion = clean(d, 'descripcion', True, 950)
    t_now = now()
    folio = f'REP-{t_now.year}-{secrets.token_hex(3).upper()}'
    hist = [{'estado': 'recibido', 'fecha': t_now.strftime('%d/%m/%Y %H:%M'), 'actor': 'Estudiante', 'nota': 'Reporte registrado en espera de revision'}]
    rep = RecordProblemReport(
        folio=folio,
        student_id=student.id,
        tipo=tipo,
        descripcion=descripcion,
        estado='recibido',
        historial=json.dumps(hist, ensure_ascii=False),
        created=t_now,
        updated=t_now
    )
    db.add(rep)
    db.commit()
    db.refresh(rep)
    return {'ok': True, 'reporte': _serialize_reporte(rep)}

@app.get('/api/enfermeria/reportes')
def nurse_list_reportes(estado: str = '', current=Depends(authenticated), db=Depends(db_session)):
    q = select(RecordProblemReport, Student).join(Student, RecordProblemReport.student_id == Student.id)
    if estado:
        q = q.where(RecordProblemReport.estado == estado)
    q = q.order_by(desc(RecordProblemReport.created))
    rows = db.execute(q).all()
    return {'ok': True, 'reportes': [_serialize_reporte(r, s) for r, s in rows]}

@app.put('/api/enfermeria/reportes/{rep_id}')
def nurse_update_reporte(rep_id: int, d: dict, current=Depends(authenticated), db=Depends(db_session)):
    rep = db.get(RecordProblemReport, rep_id)
    if not rep:
        bad('Reporte no encontrado.', 404)
    nuevo_estado = clean(d, 'estado', True, 30)
    if nuevo_estado not in ('recibido', 'en_revision', 'resuelto'):
        bad('Estado invalido.', 400)
    nota = clean(d, 'resolucion_nota', False, 480)
    t_now = now()
    rep.estado = nuevo_estado
    if nota:
        rep.resolucion_nota = nota
    rep.updated = t_now
    hist = _parse_hist(rep.historial)
    hist.append({
        'estado': nuevo_estado,
        'fecha': t_now.strftime('%d/%m/%Y %H:%M'),
        'actor': current[0].name or 'Enfermeria',
        'nota': nota or f'Estado cambiado a {nuevo_estado}'
    })
    rep.historial = json.dumps(hist, ensure_ascii=False)
    db.add(StudentNotification(
        student_id=rep.student_id,
        tipo='reporte_ficha',
        titulo=f'Seguimiento de reporte {rep.folio}',
        mensaje=f'Tu reporte de ficha medica cambio a estado: {nuevo_estado}.' + (f' Nota: {nota}' if nota else '')
    ))
    audit(db, current[0].id, f'reporte_{nuevo_estado}', 'reportes_ficha', rep.id)
    db.commit()
    student = db.get(Student, rep.student_id)
    return {'ok': True, 'reporte': _serialize_reporte(rep, student)}

# --- FASE 4: CAMPANAS DE SALUD ---

def _validate_campana_img(raw: str) -> str:
    raw = str(raw or '').strip()
    if not raw:
        return ''
    allowed = ('data:image/jpeg;base64,', 'data:image/png;base64,', 'data:image/webp;base64,')
    if not raw.startswith(allowed):
        bad('Formato de imagen no permitido. Usa JPG, PNG o WebP.', 400)
    b64_part = raw.split(',', 1)[1]
    try:
        decoded = base64.b64decode(b64_part, validate=True)
    except Exception:
        bad('La imagen no es valida.', 400)
    if len(decoded) > 1_500_000:
        bad('La imagen supera el limite de 1.5 MB.', 413)
    if raw.startswith('data:image/jpeg') and not decoded.startswith(b'\xff\xd8\xff'):
        bad('El contenido no corresponde a una imagen JPG valida.', 400)
    if raw.startswith('data:image/png') and not decoded.startswith(b'\x89PNG'):
        bad('El contenido no corresponde a una imagen PNG valida.', 400)
    if raw.startswith('data:image/webp') and not (decoded.startswith(b'RIFF') and decoded[8:12] == b'WEBP'):
        bad('El contenido no corresponde a una imagen WebP valida.', 400)
    return raw

def _serialize_campana(c: Campana) -> dict:
    return {
        'id': c.id,
        'titulo': c.titulo,
        'descripcion': c.descripcion,
        'fecha_inicio': c.fecha_inicio or '',
        'fecha_fin': c.fecha_fin or '',
        'lugar': c.lugar or '',
        'requisitos': c.requisitos or '',
        'categoria': c.categoria or 'General',
        'estado': c.estado,
        'imagen_data': getattr(c, 'imagen_data', '') or '',
        'created': c.created.strftime('%d/%m/%Y') if c.created else '',
        'updated': c.updated.strftime('%d/%m/%Y %H:%M') if c.updated else '',
    }

def _serialize_articulo(a: BibliotecaArticulo) -> dict:
    return {
        'id': a.id,
        'titulo': a.titulo,
        'categoria': a.categoria,
        'contenido': a.contenido,
        'tags': [t.strip() for t in (a.tags or '').split(',') if t.strip()],
        'publicado': a.publicado,
        'created': a.created.strftime('%d/%m/%Y') if a.created else '',
        'updated': a.updated.strftime('%d/%m/%Y %H:%M') if a.updated else '',
    }

@app.get('/api/campanas')
def list_campanas_public(db=Depends(db_session)):
    rows = db.scalars(select(Campana).where(Campana.estado.in_(['activa', 'proxima', 'finalizada'])).order_by(desc(Campana.updated))).all()
    return {'ok': True, 'campanas': [_serialize_campana(c) for c in rows]}

@app.get('/api/enfermeria/campanas')
def nurse_list_campanas(current=Depends(authenticated), db=Depends(db_session)):
    rows = db.scalars(select(Campana).order_by(desc(Campana.created))).all()
    return {'ok': True, 'campanas': [_serialize_campana(c) for c in rows]}

@app.post('/api/enfermeria/campanas')
def nurse_create_campana(d: dict, current=Depends(authenticated), db=Depends(db_session)):
    t_now = now()
    c = Campana(
        titulo=clean(d, 'titulo', True, 180),
        descripcion=clean(d, 'descripcion', True, 2000),
        fecha_inicio=clean(d, 'fecha_inicio', False, 10),
        fecha_fin=clean(d, 'fecha_fin', False, 10),
        lugar=clean(d, 'lugar', False, 190),
        requisitos=clean(d, 'requisitos', False, 490),
        categoria=clean(d, 'categoria', False, 75) or 'General',
        estado=clean(d, 'estado', False, 20) or 'activa',
        imagen_data=_validate_campana_img(d.get('imagen_data', '')),
        autor_id=current[0].id,
        created=t_now,
        updated=t_now
    )
    db.add(c)
    audit(db, current[0].id, 'crear_campana', 'campanas_salud')
    db.commit()
    db.refresh(c)
    return {'ok': True, 'campana': _serialize_campana(c)}

@app.put('/api/enfermeria/campanas/{camp_id}')
def nurse_update_campana(camp_id: int, d: dict, current=Depends(authenticated), db=Depends(db_session)):
    c = db.get(Campana, camp_id)
    if not c:
        bad('Campaña no encontrada.', 404)
    t_now = now()
    c.titulo = clean(d, 'titulo', True, 180)
    c.descripcion = clean(d, 'descripcion', True, 2000)
    c.fecha_inicio = clean(d, 'fecha_inicio', False, 10)
    c.fecha_fin = clean(d, 'fecha_fin', False, 10)
    c.lugar = clean(d, 'lugar', False, 190)
    c.requisitos = clean(d, 'requisitos', False, 490)
    c.categoria = clean(d, 'categoria', False, 75) or 'General'
    nuevo_estado = clean(d, 'estado', False, 20)
    if nuevo_estado in ('activa', 'proxima', 'finalizada', 'archivada'):
        c.estado = nuevo_estado
    if d.get('quitar_imagen'):
        c.imagen_data = ''
    elif d.get('imagen_data'):
        c.imagen_data = _validate_campana_img(d.get('imagen_data', ''))
    c.updated = t_now
    audit(db, current[0].id, 'editar_campana', 'campanas_salud', camp_id)
    db.commit()
    return {'ok': True, 'campana': _serialize_campana(c)}

@app.delete('/api/enfermeria/campanas/{camp_id}')
def nurse_delete_campana(camp_id: int, current=Depends(authenticated), db=Depends(db_session)):
    c = db.get(Campana, camp_id)
    if not c:
        bad('Campaña no encontrada.', 404)
    c.estado = 'archivada'
    c.updated = now()
    audit(db, current[0].id, 'archivar_campana', 'campanas_salud', camp_id)
    db.commit()
    return {'ok': True}

@app.post('/api/alumnos/consultar-estado')
def consultar_estado_alumno(d:dict,response:Response,db=Depends(db_session)):
    correo = valid_email(clean(d, 'correo', True, 254))
    codigo_verif = clean(d, 'codigo_verificacion', True, 10).strip()
    
    otp = db.scalar(select(EmailOTP).where(
        EmailOTP.email == correo,
        EmailOTP.consumed == False
    ).order_by(desc(EmailOTP.created)))
    
    if not otp or naive_utc(otp.expires) < now():
        bad('El código de verificación ha expirado o no es válido.', 400)
    if otp.attempts >= 5:
        bad('Demasiados intentos fallidos. Solicita un código nuevo.', 429)
        
    expected_hash = hashlib.sha256(codigo_verif.encode()).hexdigest()
    if not secrets.compare_digest(otp.code_hash, expected_hash):
        otp.attempts += 1
        db.commit()
        bad('Código de verificación incorrecto.', 400)
        
    otp.consumed = True
    db.commit()
    
    student = db.scalar(select(Student).where(Student.email_verificacion == correo).order_by(desc(Student.id)))
    if not student:
        bad('No se encontró ninguna ficha médica registrada con este correo electrónico.', 404)
        
    session_token = create_student_session(db, student, correo)
    response.set_cookie(
        key='samu_student_token',
        value=session_token,
        max_age=7*24*3600,
        httponly=True,
        samesite='lax',
        secure=COOKIE_SECURE
    )
    return student_session_data(student, session_token, db)

@app.post('/api/alumnos/actualizar-datos')
def actualizar_datos_estudiante(d:dict,db=Depends(db_session)):
    student_id = int(d.get('student_id', 0))
    token = clean(d, 'session_token', True, 64)
    student = db.get(Student, student_id)
    if not student: bad('Ficha de estudiante inexistente.', 404)
    
    # Validar token de sesión del estudiante
    expected_hash = hashlib.sha256(token.encode()).hexdigest()
    recent = now() - timedelta(minutes=30)
    audit_rec = db.scalar(select(Audit).where(
        Audit.accion == f'student_session_{student.id}',
        Audit.entidad == expected_hash,
        Audit.created >= recent
    ))
    if not audit_rec:
        bad('Tu sesión de consulta ha expirado. Por favor solicita un nuevo código de verificación.', 401)
        
    tel_personal = clean(d, 'telefono_personal', False, 40)
    nombre_contacto = clean(d, 'nombre_contacto_emergencia', True, 200)
    tel_contacto = clean(d, 'telefono_contacto_emergencia', True, 40)
    
    # Actualizar únicamente datos de contacto de emergencia permitidos (sin tocar datos clínicos ni académicos)
    datos = dict(student.datos or {})
    datos['telefono_celular'] = tel_personal
    datos['telefono_aspirante'] = tel_personal
    datos['nombre_padre_tutor'] = nombre_contacto
    datos['telefono_padre_tutor'] = tel_contacto
    
    student.datos = datos
    audit(db, None, 'estudiante_actualizo_contacto', 'fichas_medicas', student.id)
    db.commit()
    return {'ok': True, 'mensaje': 'Datos de contacto de emergencia actualizados con éxito.'}

@app.post('/api/fichas/{ident}/validar')
def validate_ficha(ident:int,d:dict,current=Depends(authenticated),db=Depends(db_session)):
    a=db.get(Student,ident)
    if not a:bad('Ficha inexistente.',404)
    matricula=clean(d,'matricula',True,40)
    correo=valid_email(clean(d,'correo',True,254))
    if a.estado=='validada':bad('La ficha ya está validada.',409)
    a.matricula=matricula
    a.email_verificacion=correo
    a.foto=photograph(d.get('foto',''))
    a.estado='validada';a.validated=now();a.validated_by=current[0].id
    audit(db,current[0].id,'validar_ficha','fichas_medicas',a.id)
    db.add(StudentNotification(
        student_id=a.id,
        tipo='validada',
        titulo='Ficha validada exitosamente',
        mensaje='Tu expediente medico ha sido validado formalmente por Enfermeria. Tu Credencial QR institucional esta activa.',
        leido=False
    ))
    try:db.commit()
    except IntegrityError:db.rollback();bad('Matrícula ya utilizada en otra ficha.',409)
    return {'ok':True}

@app.put('/api/fichas/{ident}/correo')
def update_student_email(ident:int,d:dict,current=Depends(authenticated),db=Depends(db_session)):
    a=db.get(Student,ident)
    if not a:bad('Ficha inexistente.',404)
    a.email_verificacion=valid_email(clean(d,'correo',True,254))
    audit(db,current[0].id,'actualizar_correo_alumno','fichas_medicas',ident)
    db.commit()
    return {'ok':True}

@app.put('/api/fichas/{ident}')
def update_ficha_completa(ident:int,d:dict,current=Depends(authenticated),db=Depends(db_session)):
    a=db.get(Student,ident)
    if not a:bad('Ficha inexistente.',404)

    # 1. Nombre completo
    if 'nombre_aspirante' in d and str(d['nombre_aspirante']).strip():
        a.nombre_aspirante=clean(d,'nombre_aspirante',True,200)

    # 2. Matrícula
    if 'matricula' in d:
        nueva_mat=(d.get('matricula') or '').strip()
        if nueva_mat:
            nueva_mat=nueva_mat[:40]
            otro=db.scalar(select(Student).where(Student.matricula==nueva_mat,Student.id!=a.id))
            if otro:bad(f'La matrícula {nueva_mat} ya está registrada en otra ficha.',409)
            if not a.matricula and nueva_mat:
                db.add(StudentNotification(
                    student_id=a.id,
                    tipo='matricula_vinculada',
                    titulo='Matricula vinculada',
                    mensaje=f'Se ha vinculado tu matricula institucional {nueva_mat} a tu ficha medica en SAMU.',
                    leido=False
                ))
            a.matricula=nueva_mat
        else:
            if a.estado=='validada':bad('Un expediente validado debe conservar su matrícula.',400)
            a.matricula=None

    # 3. Correo institucional
    if 'correo' in d and d.get('correo'):
        a.email_verificacion=valid_email(clean(d,'correo',True,254))
    elif 'email_verificacion' in d and d.get('email_verificacion'):
        a.email_verificacion=valid_email(clean(d,'email_verificacion',True,254))

    # 4. Fotografía
    if 'foto' in d and d.get('foto'):
        a.foto=photograph(d['foto'])

    # 5. Estado
    if d.get('validar_ahora') and a.matricula and a.email_verificacion:
        a.estado='validada'
        if not a.validated:
            a.validated=now()
            a.validated_by=current[0].id

    # 6. Datos clínicos, académicos y personales
    curr_datos=dict(a.datos or {})
    campos_texto=[
        'fecha_nacimiento','sexo','nss','tipo_sangre','programa_educativo','grupo',
        'otro_personal','intervenciones_quirurgicas','traumatismos',
        'alergia_medicamentos','alergia_alimentos','alergia_plantas','alergia_ambientales','alergia_otros',
        'padecimientos','tratamiento_medico','control_preventivo','medicamentos_no_administrar',
        'nombre_medico','telefono_medico','hospital_preferencia',
        'nombre_padre_tutor','telefono_padre_tutor'
    ]
    for k in campos_texto:
        if k in d:
            val=d.get(k)
            curr_datos[k]=(str(val).strip() if val is not None else '')

    if 'autoriza_traslado' in d:
        curr_datos['autoriza_traslado']=bool(d.get('autoriza_traslado'))

    for k in ['antecedentes_familiares','antecedentes_personales']:
        if k in d:
            val=d.get(k)
            if isinstance(val,list):
                curr_datos[k]=[str(x).strip() for x in val if str(x).strip()]
            elif isinstance(val,str) and val.strip():
                curr_datos[k]=[x.strip() for x in val.split(',') if x.strip()]
            else:
                curr_datos[k]=[]

    curr_datos['nombre_aspirante']=a.nombre_aspirante
    if a.matricula:curr_datos['matricula']=a.matricula
    if a.email_verificacion:curr_datos['email_verificacion']=a.email_verificacion
    if 'pre_importado' in curr_datos:curr_datos['pre_importado']=False

    a.datos=curr_datos
    audit(db,current[0].id,'editar_ficha_medica','fichas_medicas',a.id)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        bad('Error de integridad: matrícula duplicada.',409)

    return {'ok':True,'mensaje':'Expediente actualizado exitosamente'}

@app.get('/api/estudiantes/plantilla')
def download_student_template(formato:str='csv',current=Depends(authenticated)):
    if formato == 'xlsx':
        content = importer.generate_template_excel()
        return Response(
            content=content,
            media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            headers={'Content-Disposition': 'attachment; filename="plantilla_estudiantes_utgz.xlsx"'}
        )
    content = importer.generate_template_csv()
    return Response(
        content=content,
        media_type='text/csv; charset=utf-8',
        headers={'Content-Disposition': 'attachment; filename="plantilla_estudiantes_utgz.csv"'}
    )

@app.post('/api/estudiantes/importar/preview')
async def preview_import_students(file:UploadFile=File(...),current=Depends(authenticated),db=Depends(db_session)):
    content = await file.read()
    if len(content) > 10_000_000:
        bad('El archivo supera el límite de 10 MB.', 413)
    rows = importer.parse_student_file(content, file.filename or '')
    if not rows:
        bad('No se encontraron registros en el archivo o el formato no es compatible.', 400)

    # Detect duplicates by matricula in DB
    matriculas = [r['matricula'] for r in rows if r.get('matricula')]
    existing_students = {}
    if matriculas:
        found = db.scalars(select(Student).where(Student.matricula.in_(matriculas))).all()
        for s in found:
            existing_students[s.matricula] = s

    nuevos = []
    duplicados = []
    errores = []

    seen_mats = set()
    for r in rows:
        if r.get('error'):
            errores.append(r)
            continue

        mat = r['matricula']
        if mat in seen_mats:
            errores.append({**r, 'error': f"Matrícula duplicada en el archivo: {mat}"})
            continue
        seen_mats.add(mat)

        if mat in existing_students:
            curr = existing_students[mat]
            curr_datos = curr.datos or {}
            duplicados.append({
                'fila': r['fila'],
                'matricula': mat,
                'nombre_archivo': r['nombre_completo'],
                'nombre_actual': curr.nombre_aspirante,
                'carrera_archivo': r['carrera'],
                'carrera_actual': curr_datos.get('programa_educativo', ''),
                'grupo_archivo': r['grupo'],
                'grupo_actual': curr_datos.get('grupo', ''),
                'correo_archivo': r['correo'],
                'correo_actual': curr.email_verificacion or '',
                'accion': 'actualizar'
            })
        else:
            nuevos.append({
                'fila': r['fila'],
                'matricula': mat,
                'nombre_completo': r['nombre_completo'],
                'carrera': r['carrera'],
                'grupo': r['grupo'],
                'correo': r['correo'],
                'accion': 'crear'
            })

    return {
        'ok': True,
        'total': len(rows),
        'nuevos_count': len(nuevos),
        'duplicados_count': len(duplicados),
        'errores_count': len(errores),
        'nuevos': nuevos,
        'duplicados': duplicados,
        'errores': errores
    }

@app.post('/api/estudiantes/importar')
async def execute_import_students(file:UploadFile=File(...),actualizar_duplicados:bool=Form(True),current=Depends(authenticated),db=Depends(db_session)):
    content = await file.read()
    rows = importer.parse_student_file(content, file.filename or '')
    if not rows:
        bad('No se encontraron registros para importar.', 400)

    creados = 0
    actualizados = 0
    errores = []

    seen_mats = set()
    cur_year = datetime.now().year

    for r in rows:
        if r.get('error'):
            errores.append(r)
            continue

        mat = r['matricula']
        if mat in seen_mats:
            errores.append({**r, 'error': f"Matrícula duplicada dentro del archivo ({mat})"})
            continue
        seen_mats.add(mat)

        existing = db.scalar(select(Student).where(Student.matricula == mat))
        if existing:
            if actualizar_duplicados:
                existing.nombre_aspirante = r['nombre_completo']
                if r.get('correo'):
                    existing.email_verificacion = r['correo']
                curr_datos = dict(existing.datos or {})
                if r.get('carrera'):
                    curr_datos['programa_educativo'] = r['carrera']
                if r.get('grupo'):
                    curr_datos['grupo'] = r['grupo']
                # Preservar datos médicos originales intactos
                existing.datos = curr_datos
                actualizados += 1
        else:
            new_student = Student(
                folio='PENDIENTE',
                nombre_aspirante=r['nombre_completo'],
                email_verificacion=r.get('correo', ''),
                estado='validada',
                matricula=mat,
                datos={
                    'nombre_aspirante': r['nombre_completo'],
                    'programa_educativo': r.get('carrera', ''),
                    'grupo': r.get('grupo', ''),
                    'nss': '',
                    'tipo_sangre': '',
                    'fecha_nacimiento': '',
                    'sexo': '',
                    'antecedentes_familiares': [],
                    'antecedentes_personales': [],
                    'pre_importado': True
                }
            )
            db.add(new_student)
            db.flush()
            new_student.folio = f'FIC-{cur_year}-{new_student.id:05d}'
            creados += 1

    audit(db, current[0].id, 'importar_estudiantes', 'fichas_medicas')
    db.commit()

    return {
        'ok': True,
        'creados': creados,
        'actualizados': actualizados,
        'errores_count': len(errores),
        'errores': errores
    }

@app.get('/api/estudiantes')
def students_for_select(current=Depends(authenticated),db=Depends(db_session)):
    result=[]
    for a in db.scalars(select(Student).where(Student.estado=='validada').order_by(Student.nombre_aspirante).limit(500)):
        d=a.datos or {}
        alerts = compute_medical_alerts(d)
        result.append({'id':a.id,'nombre':a.nombre_aspirante,'matricula':a.matricula,'correo':a.email_verificacion,
            'edad':edad_a_partir_de_fecha(d['fecha_nacimiento']) if d.get('fecha_nacimiento') else None,
            'sexo':normalizar_genero(d.get('sexo','')),'nss':d.get('nss',''),'tipo_sangre':d.get('tipo_sangre',''),
            'programa_educativo':d.get('programa_educativo',''),'grupo':d.get('grupo',''),
            'contacto_emergencia':d.get('nombre_padre_tutor',''),
            'telefono_emergencia':d.get('telefono_padre_tutor',''),
            'alertas_medicas': alerts})
    return result

ATTENTION_FIELDS=[('fecha',True,10),('hora',True,5),('nombre',True,200),('matricula',True,60),('edad',False,3),('sexo',False,30),('programa_educativo',False,160),('grupo',False,40),('motivo_consulta',True,450),('toma_ta',False,70),('otro_procedimiento',False,450),('suministro_medicamento',False,220),('material_curacion',False,220)]
@app.post('/api/bitacora')
def post_attention(d:dict,current=Depends(authenticated),db=Depends(db_session)):
    values={k:clean(d,k,required,n) for k,required,n in ATTENTION_FIELDS}
    if values['sexo'] and values['sexo'] not in GENERO_OPCIONES:bad('Selecciona una opción válida de sexo/género.',422)
    if values['programa_educativo'] and values['programa_educativo'] not in PROGRAMAS_UTGZ:bad('Selecciona una carrera o programa UTGZ válido.',422)
    valid_date(values['fecha']);valid_time(values['hora'])
    values['firma_usuario']=signature(d,'firma_usuario')
    values['firma_enfermeria']=signature(d,'firma_enfermeria')
    student_id=d.get('student_id') or None
    if student_id:
        a=db.get(Student,int(student_id))
        if not a or a.estado!='validada':bad('La ficha del alumno no está validada.',422)
        if a.matricula!=values['matricula']:bad('La matrícula no coincide con el alumno.',422)
    a=Attention(student_id=student_id,nombre=values['nombre'],matricula=values['matricula'],fecha=values['fecha'],hora=values['hora'],datos=values,creator_id=current[0].id)
    db.add(a);db.flush();audit(db,current[0].id,'crear_atencion','bitacora',a.id);db.commit()
    return {'ok':True,'id':a.id}

@app.get('/api/bitacora')
def list_attention(mes:str='',current=Depends(authenticated),db=Depends(db_session)):
    query=select(Attention).order_by(desc(Attention.fecha),desc(Attention.hora),desc(Attention.id)).limit(1000 if mes else 200)
    if mes:
        if not re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])',mes):bad('El mes debe tener formato AAAA-MM.')
        query=query.where(Attention.fecha.like(mes+'-%'))
    items=db.scalars(query).all()
    return [{'id':a.id,'fecha':a.fecha,'hora':a.hora,'nombre':a.nombre,'matricula':a.matricula,'datos':a.datos} for a in items]

REFERRAL_FIELDS=[('nombre_completo',True,200),('nss',False,25),('sexo',True,30),('edad',True,3),('estado_civil',True,60),('programa_puesto',True,180),('matricula_empleado',True,60),('telefono_celular',True,40),('contacto_emergencia',True,200),('telefono_emergencia',True,40),('domicilio',True,260),('correo_electronico',True,254),('motivo_canalizacion',True,800),('ta',False,30),('fc',False,30),('sato2',False,30),('fr',False,30),('temperatura',False,30),('fecha',True,10),('hora',True,5),('elaboro',True,200)]
@app.post('/api/canalizaciones')
def post_referral(d:dict,current=Depends(authenticated),db=Depends(db_session)):
    values={k:clean(d,k,req,m) for k,req,m in REFERRAL_FIELDS}
    valid_date(values['fecha']);valid_time(values['hora']);valid_email(values['correo_electronico'])
    if values['sexo'] not in GENERO_OPCIONES:bad('Selecciona una opción válida de sexo/género.',422)
    if values['estado_civil'] not in ESTADOS_CIVILES:bad('Selecciona un estado civil válido.',422)
    if values['programa_puesto'] not in (*PROGRAMAS_UTGZ,PROGRAMA_OTRO):bad('Selecciona una carrera, programa o puesto válido.',422)
    if values['nss'] and not re.fullmatch(r'\d{11}',values['nss']):bad('El NSS debe contener 11 dígitos.',422)
    values['consentimiento_informado']=d.get('consentimiento_informado') is True
    if not values['consentimiento_informado']:bad('Debe constar el consentimiento antes de generar la canalización.',422)
    values['firma_responsable']=signature(d,'firma_responsable')
    values['firma_consentimiento']=signature(d,'firma_consentimiento')
    student_id=d.get('student_id') or None
    if student_id:
        a=db.get(Student,int(student_id))
        if not a or a.estado!='validada':bad('Selecciona una ficha validada.',422)
        if values['nombre_completo']!=a.nombre_aspirante:bad('El nombre no coincide con la ficha seleccionada.',422)
    r=Referral(student_id=student_id,nombre=values['nombre_completo'],fecha=values['fecha'],datos=values,creator_id=current[0].id)
    db.add(r);db.flush();audit(db,current[0].id,'crear_canalizacion','canalizaciones',r.id);db.commit()
    return {'ok':True,'id':r.id}

@app.get('/api/canalizaciones')
def list_referrals(current=Depends(authenticated),db=Depends(db_session)):
    items=db.scalars(select(Referral).order_by(desc(Referral.id)).limit(200)).all()
    return [{'id':a.id,'fecha':a.fecha,'nombre':a.nombre,'datos':a.datos} for a in items]

def inventory_status(fecha_caducidad: str, cantidad_fin: int, stock_minimo: int):
    dias_restantes = None
    try:
        exp_date = datetime.strptime(fecha_caducidad, '%Y-%m-%d').date()
        today_date = datetime.now().date()
        dias_restantes = (exp_date - today_date).days
    except Exception:
        pass

    if cantidad_fin <= 0:
        return {'estado': 'agotado', 'color': 'rojo', 'nivel': 3, 'etiqueta': 'Agotado (0 existencias)', 'dias_caducidad': dias_restantes}
    if dias_restantes is not None and dias_restantes < 0:
        return {'estado': 'caducado', 'color': 'rojo', 'nivel': 3, 'etiqueta': f'Caducado hace {abs(dias_restantes)} días', 'dias_caducidad': dias_restantes}
    if cantidad_fin <= stock_minimo:
        return {'estado': 'stock_bajo', 'color': 'amarillo', 'nivel': 2, 'etiqueta': f'Stock bajo ({cantidad_fin} de {stock_minimo} mín.)', 'dias_caducidad': dias_restantes}
    if dias_restantes is not None and dias_restantes <= 60:
        return {'estado': 'por_caducar', 'color': 'amarillo', 'nivel': 2, 'etiqueta': f'Por caducar en {dias_restantes} días', 'dias_caducidad': dias_restantes}
    return {'estado': 'optimo', 'color': 'verde', 'nivel': 1, 'etiqueta': 'Existencias óptimas', 'dias_caducidad': dias_restantes}

def inventory_dict(a):
    stock_min = getattr(a, 'stock_minimo', 3)
    if stock_min is None: stock_min = 3
    status = inventory_status(a.fecha_caducidad, a.cantidad_fin, stock_min)
    return {
        'id': a.id,
        'medicamento_material': a.medicamento_material,
        'descripcion': a.descripcion,
        'fecha_caducidad': a.fecha_caducidad,
        'cantidad_inicio': a.cantidad_inicio,
        'cantidad_fin': a.cantidad_fin,
        'stock_minimo': stock_min,
        'cuatrimestre': a.cuatrimestre,
        'estado_stock': status
    }

@app.get('/api/inventario')
def list_inventory(cuatrimestre:str='',filtro_estado:str='',current=Depends(authenticated),db=Depends(db_session)):
    query=select(Inventory).order_by(Inventory.medicamento_material)
    if cuatrimestre:query=query.where(Inventory.cuatrimestre==cuatrimestre)
    items = [inventory_dict(a) for a in db.scalars(query)]
    if filtro_estado == 'agotados':
        items = [i for i in items if i['estado_stock']['estado'] in ('agotado', 'caducado')]
    elif filtro_estado == 'stock_bajo':
        items = [i for i in items if i['estado_stock']['estado'] == 'stock_bajo']
    elif filtro_estado == 'por_caducar':
        items = [i for i in items if i['estado_stock']['estado'] in ('por_caducar', 'caducado')]
    elif filtro_estado == 'optimo':
        items = [i for i in items if i['estado_stock']['estado'] == 'optimo']
    elif filtro_estado == 'criticos':
        items = [i for i in items if i['estado_stock']['estado'] != 'optimo']
    return items

@app.post('/api/inventario')
def post_inventory(d:dict,current=Depends(authenticated),db=Depends(db_session)):
    values={k:clean(d,k,req,m) for k,req,m in [('medicamento_material',True,240),('descripcion',False,500),('fecha_caducidad',True,10),('cuatrimestre',True,120)]}
    valid_date(values['fecha_caducidad'])
    values['cantidad_inicio']=int_val(d,'cantidad_inicio');values['cantidad_fin']=int_val(d,'cantidad_fin')
    stock_min = int_val(d, 'stock_minimo') if 'stock_minimo' in d and str(d.get('stock_minimo')).strip() else 3
    if stock_min < 0: stock_min = 0
    values['stock_minimo'] = stock_min
    a=Inventory(**values);db.add(a);db.flush();audit(db,current[0].id,'crear_insumo','inventario',a.id);db.commit()
    return {'ok':True,'id':a.id}

@app.put('/api/inventario/{ident}')
def update_inventory(ident:int,d:dict,current=Depends(authenticated),db=Depends(db_session)):
    a=db.get(Inventory,ident)
    if not a:bad('Insumo inexistente.',404)
    for k,req,m in [('medicamento_material',True,240),('descripcion',False,500),('fecha_caducidad',True,10),('cuatrimestre',True,120)]:setattr(a,k,clean(d,k,req,m))
    valid_date(a.fecha_caducidad)
    a.cantidad_inicio=int_val(d,'cantidad_inicio');a.cantidad_fin=int_val(d,'cantidad_fin')
    if 'stock_minimo' in d and str(d.get('stock_minimo')).strip():
        a.stock_minimo = max(0, int_val(d, 'stock_minimo'))
    a.updated=now()
    audit(db,current[0].id,'editar_insumo','inventario',a.id);db.commit()
    return {'ok':True}

@app.get('/api/contactos')
def list_contacts(current=Depends(authenticated),db=Depends(db_session)):
    return [{'id':a.id,'nombre':a.nombre,'correo':a.correo,'area':a.area,'activo':a.activo} for a in db.scalars(select(Contact).order_by(Contact.nombre))]

@app.post('/api/contactos')
def post_contact(d:dict,current=Depends(requires_admin),db=Depends(db_session)):
    c=Contact(nombre=clean(d,'nombre',True,200),correo=valid_email(clean(d,'correo',True,254)),area=clean(d,'area',False,200))
    db.add(c)
    try:db.flush()
    except IntegrityError:db.rollback();bad('Ese correo ya está registrado.',409)
    audit(db,current[0].id,'agregar_contacto','destinatarios',c.id);db.commit()
    return {'ok':True,'id':c.id}

@app.put('/api/contactos/{ident}')
def put_contact(ident:int,d:dict,current=Depends(requires_admin),db=Depends(db_session)):
    a=db.get(Contact,ident)
    if not a:bad('Contacto no encontrado.',404)
    a.nombre=clean(d,'nombre',True,200);a.correo=valid_email(clean(d,'correo',True,254));a.area=clean(d,'area',False,200)
    a.activo=bool(d.get('activo',True));audit(db,current[0].id,'editar_contacto','destinatarios',a.id)
    try:db.commit()
    except IntegrityError:db.rollback();bad('El correo ya pertenece a otro contacto.',409)
    return {'ok':True}

@app.delete('/api/contactos/{ident}')
def delete_contact(ident:int,current=Depends(requires_admin),db=Depends(db_session)):
    a=db.get(Contact,ident)
    if not a:bad('Contacto no encontrado.',404)
    # Si tiene registros vinculados en bitácora de envíos, lo desactivamos para preservar integridad
    has_logs = db.scalars(select(MailLog).where(MailLog.contact_id==ident)).first()
    if has_logs:
        a.activo = False
        audit(db,current[0].id,'desactivar_contacto','destinatarios',a.id)
        db.commit()
        return {'ok':True,'message':'El contacto cuenta con historial de envíos de canalizaciones y fue desactivado para preservar la bitácora.'}
    db.delete(a)
    audit(db,current[0].id,'eliminar_contacto','destinatarios',ident)
    db.commit()
    return {'ok':True}

@app.post('/api/canalizaciones/{ident}/enviar')
def send_referral(ident:int,d:dict,current=Depends(authenticated),db=Depends(db_session)):
    if not mailer.has_smtp():bad('Configura SMTP_HOST y SMTP_FROM para enviar correos reales.',503)
    ref=db.get(Referral,ident)
    if not ref:bad('Canalización inexistente.',404)
    ids=d.get('contact_ids',[])
    if not isinstance(ids,list) or not ids or len(ids)>15 or any(not isinstance(n,int) for n in ids):bad('Selecciona de 1 a 15 destinatarios guardados.')
    ids=list(dict.fromkeys(ids))
    contacts=db.scalars(select(Contact).where(Contact.id.in_(ids),Contact.activo==True)).all()
    if len(contacts)!=len(ids):bad('Algún correo no está registrado o está desactivado.',422)
    attachment=pdf.referral_pdf(ref)
    sent=[];failed=[]
    for contact in contacts:
        try:
            mailer.send_mail(contact.correo,'Canalización externa - Enfermería UTGZ',
                'Se adjunta canalización externa emitida por el área de Enfermería de la UTGZ.\nEste documento contiene información personal sensible. Trátelo de forma confidencial.\n',
                attachment,f'canalizacion_{ident}.pdf')
            status='enviado';reason='';sent.append(contact.correo)
        except Exception:
            status='error';reason='Error de entrega SMTP. Revisa las credenciales y el servicio.';failed.append(contact.correo)
        db.add(MailLog(referral_id=ident,contact_id=contact.id,sent_by=current[0].id,estado=status,error=reason))
    audit(db,current[0].id,'enviar_canalizacion','canalizaciones',ident);db.commit()
    return {'ok':not failed,'enviados':sent,'fallidos':failed,'mensaje':'SMTP aceptó el envío; no implica lectura ni entrega final al buzón.'}

@app.get('/api/canalizaciones/{ident}/envios')
def referral_logs(ident:int,current=Depends(authenticated),db=Depends(db_session)):
    records=db.scalars(select(MailLog).where(MailLog.referral_id==ident).order_by(desc(MailLog.id))).all()
    return [{'id':r.id,'contact_id':r.contact_id,'estado':r.estado,'fecha':r.sent_at.isoformat()} for r in records]

# Descargas de un único uso: así el APK Flutter puede abrir PDF en el navegador del sistema
# sin compartir cookies de sesión ni exponer archivos públicos.
@app.post('/api/descargas')
def prepare_download(d:dict,current=Depends(authenticated),db=Depends(db_session)):
    tipo=clean(d,'tipo',True,30)
    if tipo not in ('ficha','canalizacion','bitacora','inventario'):bad('Tipo de documento no permitido.')
    ident=d.get('id') or None
    if tipo in ('ficha','canalizacion'):
        try: ident=int(ident)
        except (ValueError,TypeError):bad('ID de documento inválido.')
        entity=Student if tipo=='ficha' else Referral
        if not db.get(entity,ident):bad('Documento inexistente.',404)
    else:ident=None
    filtro=clean(d,'cuatrimestre',False,120) if tipo=='inventario' else ''
    if tipo=='bitacora':
        filtro=clean(d,'mes',False,7)
        if filtro and not re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])',filtro):bad('El mes debe tener formato AAAA-MM.')
    raw=secrets.token_urlsafe(40)
    db.add(DownloadToken(token_hash=hash_token(raw),user_id=current[0].id,tipo=tipo,entidad_id=ident,filtro=filtro,expires=now()+timedelta(seconds=90)))
    db.commit()
    return {'url':f'/descargar/{raw}','vence_en_segundos':90}

@app.get('/descargar/{token}')
def download(token:str,db=Depends(db_session)):
    if len(token)>100:bad('Enlace inválido.',404)
    row=db.scalar(select(DownloadToken).where(DownloadToken.token_hash==hash_token(token)))
    if not row or row.used or naive_utc(row.expires)<now():bad('Enlace vencido o utilizado.',410)
    user=db.get(Nurse,row.user_id)
    if not user or not user.active:bad('Acceso revocado.',403)
    row.used=True
    kind,ident,filtro=row.tipo,row.entidad_id,row.filtro
    if kind=='ficha':
        rec=db.get(Student,ident);payload=pdf.ficha_pdf(rec);name=f'ficha_{rec.folio}.pdf'
    elif kind=='canalizacion':
        rec=db.get(Referral,ident);payload=pdf.referral_pdf(rec);name=f'canalizacion_{ident}.pdf'
    elif kind=='bitacora':
        q=select(Attention).order_by(Attention.fecha,Attention.hora,Attention.id).limit(1000)
        if filtro:q=q.where(Attention.fecha.like(filtro+'-%'))
        rec=db.scalars(q).all();payload=pdf.bitacora_pdf(rec,filtro);name=f'bitacora_{filtro}.pdf' if filtro else 'bitacora_enfermeria.pdf'
    else:
        q=select(Inventory).order_by(Inventory.medicamento_material).limit(1000)
        if filtro:q=q.where(Inventory.cuatrimestre==filtro)
        rec=db.scalars(q).all();payload=pdf.inventory_pdf(rec,filtro);name='inventario_enfermeria.pdf'
    audit(db,user.id,'descargar_pdf',kind,ident);db.commit()
    return Response(payload,media_type='application/pdf',headers={'Content-Disposition':f'attachment; filename="{name}"','Cache-Control':'no-store, private','X-Content-Type-Options':'nosniff'})


# ─── F18: Web Push (Notificaciones push para estudiantes) ────────────────────

_VAPID_PUBLIC_KEY = os.environ.get('VAPID_PUBLIC_KEY', '')
_VAPID_PRIVATE_KEY = os.environ.get('VAPID_PRIVATE_KEY', '')
_VAPID_CLAIMS_EMAIL = os.environ.get('VAPID_CLAIMS_EMAIL', 'mailto:samu@utgz.edu.mx')

@app.get('/api/push/vapid-public-key')
def push_vapid_key():
    if not _VAPID_PUBLIC_KEY:
        return {'ok': False, 'key': None, 'mensaje': 'Notificaciones push no configuradas.'}
    return {'ok': True, 'key': _VAPID_PUBLIC_KEY}

@app.post('/api/estudiante/push/suscribir')
def student_push_suscribir(d: dict, auth=Depends(student_auth_dependency), db=Depends(db_session)):
    student, _ = auth
    endpoint = (d.get('endpoint') or '').strip()
    p256dh = (d.get('p256dh') or '').strip()
    auth_key = (d.get('auth') or '').strip()
    if not endpoint or not p256dh or not auth_key:
        bad('Datos de suscripcion incompletos.', 400)
    existing = db.query(StudentPushSubscription).filter(StudentPushSubscription.endpoint == endpoint).first()
    if existing:
        existing.student_id = student.id
        existing.p256dh = p256dh
        existing.auth_key = auth_key
        existing.active = True
    else:
        sub = StudentPushSubscription(student_id=student.id, endpoint=endpoint, p256dh=p256dh, auth_key=auth_key)
        db.add(sub)
    db.commit()
    return {'ok': True, 'mensaje': 'Suscripcion a notificaciones registrada.'}

@app.delete('/api/estudiante/push/cancelar')
def student_push_cancelar(d: dict, auth=Depends(student_auth_dependency), db=Depends(db_session)):
    student, _ = auth
    endpoint = (d.get('endpoint') or '').strip()
    if endpoint:
        sub = db.query(StudentPushSubscription).filter(StudentPushSubscription.endpoint == endpoint, StudentPushSubscription.student_id == student.id).first()
        if sub:
            sub.active = False
            db.commit()
    return {'ok': True}

def send_push_to_student(student_id: int, titulo: str, mensaje: str, db):
    if not _VAPID_PUBLIC_KEY or not _VAPID_PRIVATE_KEY:
        return
    try:
        from pywebpush import webpush, WebPushException
        import json as _json
        subs = db.query(StudentPushSubscription).filter(StudentPushSubscription.student_id == student_id, StudentPushSubscription.active == True).all()
        payload = _json.dumps({'title': titulo, 'body': mensaje, 'icon': '/static/assets/icon-192.png', 'badge': '/static/assets/icon-192.png'})
        for sub in subs:
            try:
                webpush(subscription_info={'endpoint': sub.endpoint, 'keys': {'p256dh': sub.p256dh, 'auth': sub.auth_key}}, data=payload, vapid_private_key=_VAPID_PRIVATE_KEY, vapid_claims={'sub': _VAPID_CLAIMS_EMAIL})
            except WebPushException as e:
                if '410' in str(e) or '404' in str(e):
                    sub.active = False
            except Exception:
                pass
        db.commit()
    except ImportError:
        pass


# ─── CARGA DE DATOS DE PRUEBA (PARA DEMOSTRAR GRAFICAS Y MODULOS) ────────────

@app.post('/api/enfermeria/cargar-demo')
def nurse_cargar_demo(current=Depends(authenticated), db=Depends(db_session)):
    import random, secrets as _secrets, io as _io
    from datetime import date, timedelta, datetime, timezone
    from PIL import Image, ImageDraw

    nurse_id = current[0].id
    nurse_name = current[0].name or 'Enfermeria'
    today = date.today()
    t_now = datetime.now(timezone.utc)

    def ago(days):
        return t_now - timedelta(days=days)

    nombres = [
        "Ana Garcia Lopez", "Carlos Ramirez Torres", "Maria Hernandez Cruz",
        "Luis Martinez Perez", "Sofia Jimenez Ruiz", "Diego Morales Vega",
        "Valentina Reyes Soto", "Andres Flores Castro", "Isabella Romero Diaz",
        "Sebastian Guerrero Nunez", "Camila Ortega Mendoza", "Mateo Vargas Rios",
        "Fernanda Silva Navarro", "Alejandro Castro Ortiz", "Daniela Mendoza Luna",
        "Emiliano Vargas Pena", "Lucia Herrera Campos", "Gabriel Rojas Paredes",
        "Valeria Guzman Salazar", "Santiago Ibarra Medina", "Renata Aguilar Fuentes",
        "Nicolas Delgado Carrillo", "Mariana Ponce Cabrera", "Tomas Cabrera Chavez",
        "Paula Dominguez Leon", "Hector Serrano Maldonado", "Natalia Espinoza Cruz",
        "Javier Molina Bautista", "Andrea Sandoval Cortes", "Ricardo Luna Figueroa",
        "Elena Navarro Vazquez", "Oscar Paredes Reyes", "Jimena Salazar Franco",
        "Eduardo Medina Morales", "Ximena Fuentes Gutierrez", "Mauricio Carrillo Rios",
        "Regina Chavez Estrada", "Ivan Leon Marquez", "Abril Maldonado Torres",
        "Bruno Bautista Vega"
    ]
    matriculas = [f"UTGZ{2024000+i}" for i in range(1, 41)]
    motivos = [
        "Dolor de cabeza", "Malestar estomacal", "Mareo", "Dolor muscular",
        "Fiebre", "Corte o herida leve", "Presion arterial alta", "Reaccion alergica",
        "Golpe o contusion", "Consulta general", "Dolor de garganta", "Cansancio extremo",
        "Nauseas", "Crisis de ansiedad", "Curacion menor", "Control de signos vitales"
    ]
    programas = [
        "Lic. en Enfermeria", "T.S.U. en Administracion",
        "Ing. en Tecnologias de la Informacion", "T.S.U. en Contaduria",
        "Ing. en Mecatronica", "T.S.U. en Turismo"
    ]

    # 1. Fichas medicas (40 registros)
    student_ids = []
    created_fichas = 0
    estados_f = ["pendiente_revision", "pendiente_revision", "en_revision", "validada", "validada", "requiere_correccion"]
    for i, (nom, mat) in enumerate(zip(nombres, matriculas)):
        ex = db.scalar(select(Student).where(Student.matricula == mat))
        if ex:
            student_ids.append(ex.id)
            continue
        s = Student(
            folio=f"FM-DEMO-{i+1:04d}",
            nombre_aspirante=nom,
            email_verificacion=f"demo{i+1}@ejemplo.edu.mx",
            matricula=mat,
            qr_token=_secrets.token_urlsafe(32),
            estado=estados_f[i % len(estados_f)],
            datos={
                "nombre_aspirante": nom,
                "fecha_nacimiento": f"200{(i%9)+1}-0{(i%9)+1}-{(i%25)+1:02d}",
                "sexo": "Hombre" if i % 2 == 0 else "Mujer",
                "programa_educativo": programas[i % len(programas)],
                "cuatrimestre": str((i % 9) + 1),
                "telefono_celular": f"766555{1000+i}",
                "nombre_padre_tutor": f"Tutor Demo {i+1}",
                "telefono_padre_tutor": f"766444{2000+i}",
                "tipo_sangre": ["O+", "A+", "B+", "AB+", "O-", "A-"][i % 6],
                "alergia_medicamentos": "Ninguna conocida" if i % 4 != 0 else "Penicilina",
                "padecimientos": "Ninguno" if i % 5 != 0 else "Asma leve",
                "autoriza_traslado": True,
            },
            created=ago(random.randint(3, 220)),
            status_updated=ago(random.randint(1, 30)),
        )
        db.add(s)
        db.flush()
        student_ids.append(s.id)
        created_fichas += 1

    # 2. Atenciones (~320 registros en ultimos 8 meses + esta semana + hoy)
    att_count = db.scalar(select(func.count(Attention.id))) or 0
    created_att = 0
    if att_count < 300 and student_ids:
        faltan = 300 - att_count
        for _ in range(faltan):
            dias = random.randint(1, 240)
            si = random.randint(0, len(student_ids) - 1)
            mot = random.choice(motivos)
            db.add(Attention(
                student_id=student_ids[si],
                nombre=nombres[si],
                matricula=matriculas[si],
                fecha=(today - timedelta(days=dias)).isoformat(),
                hora=f"{random.randint(7,18):02d}:{random.choice(['00','15','30','45'])}",
                creator_id=nurse_id,
                datos={"motivo_consulta": mot, "observaciones": f"Atencion de rutina ({mot.lower()}).", "temperatura": f"{random.uniform(36.1, 38.7):.1f}", "presion_arterial": f"{random.randint(108,136)}/{random.randint(68,88)}", "tratamiento": "Valoracion y medicamento"},
                created=ago(dias),
            ))
            created_att += 1
        for k in range(10):
            si = (k * 3) % len(student_ids)
            mot = motivos[k % len(motivos)]
            db.add(Attention(
                student_id=student_ids[si],
                nombre=nombres[si],
                matricula=matriculas[si],
                fecha=today.isoformat(),
                hora=f"{8+(k%9):02d}:{(k*5)%60:02d}",
                creator_id=nurse_id,
                datos={"motivo_consulta": mot, "observaciones": "Atencion registrada hoy.", "temperatura": "36.6", "presion_arterial": "120/80", "tratamiento": "Reposo y seguimiento"},
                created=t_now,
            ))
            created_att += 1

    # 3. Canalizaciones (hasta 24 registros)
    ref_count = db.scalar(select(func.count(Referral.id))) or 0
    created_ref = 0
    if ref_count < 24 and student_ids:
        instancias = ["Hospital General", "IMSS Clinica 42", "ISSSTE Regional", "Cruz Roja", "Centro de Salud UTGZ"]
        motivos_c = [
            "Seguimiento medico", "Estudio de rayos X", "Reaccion alergica",
            "Control de presion arterial", "Valoracion especializada", "Fiebre persistente",
            "Posible esguince", "Dolor abdominal agudo", "Valoracion oftalmologica", "Control metabolico"
        ]
        for i in range(24 - ref_count):
            si = (i * 2) % len(student_ids)
            dias = random.randint(2, 160)
            db.add(Referral(
                student_id=student_ids[si],
                nombre=nombres[si],
                fecha=(today - timedelta(days=dias)).isoformat(),
                creator_id=nurse_id,
                datos={"motivo_canalizacion": motivos_c[i % len(motivos_c)], "instancia_externa": instancias[i % len(instancias)], "estado": ["pendiente", "pendiente", "enviada", "archivada"][i % 4], "observaciones": "Canalizado por Enfermeria UTGZ.", "matricula": matriculas[si]},
                created=ago(dias),
            ))
            created_ref += 1

    # 4. Inventario cuatrimestre actual + anteriores (20 items variados)
    q_actual = "septiembre 2026 - diciembre 2026"
    q_prev = "mayo 2026 - agosto 2026"
    inv_items = [
        ("Paracetamol 500mg", "Analgesico y antipiretico", (today + timedelta(days=360)).isoformat(), 40, 2, 5, q_actual),
        ("Ibuprofeno 400mg", "Antiinflamatorio", (today + timedelta(days=25)).isoformat(), 20, 12, 5, q_actual),
        ("Alcohol 96 grados", "Antiseptico", (today + timedelta(days=180)).isoformat(), 15, 0, 3, q_actual),
        ("Suero Vida Oral", "Rehidratacion oral", (today - timedelta(days=15)).isoformat(), 30, 8, 5, q_actual),
        ("Gasas esteriles 10x10", "Material de curacion", (today + timedelta(days=400)).isoformat(), 50, 35, 10, q_actual),
        ("Vendas elasticas 5cm", "Inmovilizacion", (today + timedelta(days=500)).isoformat(), 25, 18, 5, q_actual),
        ("Loratadina 10mg", "Antihistaminico", (today + timedelta(days=240)).isoformat(), 30, 3, 5, q_actual),
        ("Ketorolaco 10mg", "Analgesico potente", (today + timedelta(days=40)).isoformat(), 20, 10, 5, q_actual),
        ("Omeprazol 20mg", "Protector gastrico", (today + timedelta(days=300)).isoformat(), 30, 22, 6, q_actual),
        ("Metoclopramida 10mg", "Antiemetico", (today + timedelta(days=190)).isoformat(), 24, 15, 5, q_actual),
        ("Guantes latex M", "Proteccion personal", (today + timedelta(days=600)).isoformat(), 100, 65, 20, q_actual),
        ("Cubrebocas tricapa", "Proteccion respiratoria", (today + timedelta(days=500)).isoformat(), 100, 4, 15, q_actual),
        ("Agua oxigenada", "Antiseptico topico", (today + timedelta(days=210)).isoformat(), 10, 0, 2, q_actual),
        ("Butilhioscina 10mg", "Antiespasmodico", (today + timedelta(days=280)).isoformat(), 20, 14, 4, q_actual),
        ("Curitas adhesivas", "Material de curacion", (today + timedelta(days=700)).isoformat(), 120, 80, 20, q_actual),
        ("Termometro digital", "Equipo de medicion", (today + timedelta(days=900)).isoformat(), 6, 5, 2, q_actual),
        ("Oximetro de pulso", "Medicion saturacion", (today + timedelta(days=900)).isoformat(), 4, 3, 1, q_actual),
        ("Paracetamol 500mg", "Analgesico", (today + timedelta(days=180)).isoformat(), 50, 10, 5, q_prev),
        ("Gasas esteriles", "Material curacion", (today + timedelta(days=200)).isoformat(), 80, 12, 10, q_prev),
        ("Suero oral", "Rehidratacion", (today + timedelta(days=90)).isoformat(), 40, 5, 5, q_prev),
    ]
    created_inv = 0
    for nom, desc, cad, qi, qf, sm, cuat in inv_items:
        if not db.scalar(select(Inventory).where(Inventory.medicamento_material == nom, Inventory.cuatrimestre == cuat)):
            db.add(Inventory(medicamento_material=nom, descripcion=desc, fecha_caducidad=cad, cantidad_inicio=qi, cantidad_fin=qf, stock_minimo=sm, cuatrimestre=cuat))
            created_inv += 1

    # 5. Contactos (6 contactos)
    created_cont = 0
    contactos_demo = [
        ("Dr. Roberto Sanchez", "r.sanchez@hospital.gob.mx", "IMSS - Medicina Interna"),
        ("Lic. Patricia Leal", "p.leal@utgz.edu.mx", "Coordinacion Academica UTGZ"),
        ("Enf. Carmen Bravo", "c.bravo@saludver.gob.mx", "Jurisdiccion Sanitaria"),
        ("Dr. Javier Mendoza", "j.mendoza@cruzroja.org.mx", "Cruz Roja Mexicana"),
        ("Psic. Laura Mendez", "l.mendez@utgz.edu.mx", "Orientacion Psicopedagogica UTGZ"),
        ("Lic. Mario Cruz", "m.cruz@utgz.edu.mx", "Servicios Escolares UTGZ"),
    ]
    for nom, cor, ar in contactos_demo:
        if not db.scalar(select(Contact).where(Contact.correo == cor)):
            db.add(Contact(nombre=nom, correo=cor, area=ar, activo=True))
            created_cont += 1

    # 6. Campanas de Salud con foto PNG generada (6 campanas)
    def _make_banner(rgb, title_t, sub_t):
        img = Image.new("RGB", (720, 320), rgb)
        draw = ImageDraw.Draw(img)
        draw.rectangle([24, 24, 696, 296], outline=(255, 255, 255), width=3)
        draw.text((48, 100), title_t, fill=(255, 255, 255))
        draw.text((48, 150), sub_t, fill=(230, 245, 238))
        draw.text((48, 220), "SAMU - Enfermeria UTGZ", fill=(210, 235, 225))
        buf = _io.BytesIO()
        img.save(buf, format="PNG")
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()

    camp_defs = [
        ("Jornada de Vacunacion Estacional", "Vacunacion", "activa", "Aplicacion gratuita de vacuna contra influenza y refuerzo tetanos para la comunidad estudiantil.", "Explanada Central UTGZ", "Presentar credencial escolar o folio SAMU", (32, 92, 69)),
        ("Semana de Prevencion Cardiovascular", "Prevencion", "activa", "Toma gratuita de presion arterial, glucosa capilar y orientacion nutricional.", "Modulo de Enfermeria", "Acudir en ayuno ligero para toma de glucosa", (24, 68, 102)),
        ("Campana de Salud Visual y Optometria", "Prevencion", "activa", "Examen de agudeza visual gratuito y orientacion para toda la comunidad universitaria.", "Edificio B - Planta Baja", "Credencial vigente UTGZ", (74, 58, 112)),
        ("Taller de Primeros Auxilios Basicos", "Bienestar Integral", "proxima", "Aprende maniobra de Heimlich, RCP basico y atencion de heridas leves.", "Auditorio UTGZ", "Registro previo en modulo de Enfermeria", (45, 106, 79)),
        ("Jornada de Salud Mental y Manejo de Estres", "Bienestar Integral", "proxima", "Platicas y dinamicas para manejo de ansiedad academica y habitos de sueno.", "Sala Audiovisual", "Entrada libre", (110, 72, 48)),
        ("Campana de Hidratacion Saludable", "Nutricion", "finalizada", "Entrega de sobres de hidratacion y platicas sobre golpe de calor.", "Canchas UTGZ", "Abierta a todo el alumnado", (90, 105, 120)),
    ]
    created_camp = 0
    for tit, cat, est, d_c, lug, r_c, rgb in camp_defs:
        if not db.scalar(select(Campana).where(Campana.titulo == tit)):
            db.add(Campana(
                titulo=tit, categoria=cat, estado=est, descripcion=d_c,
                fecha_inicio=today.isoformat(), fecha_fin=(today + timedelta(days=14)).isoformat(),
                lugar=lug, requisitos=r_c, imagen_data=_make_banner(rgb, tit[:42], f"{cat} | {lug}"),
                autor_id=nurse_id, created=t_now, updated=t_now
            ))
            created_camp += 1

    # 7. Solicitudes (15 registros) y Reportes (10 registros)
    created_sol = 0
    sol_defs = [
        ("SOL-DEMO-001", "Valoracion por dolor de cabeza frecuente", "pendiente", ""),
        ("SOL-DEMO-002", "Revision de presion arterial", "aceptada", "Acudir hoy a las 11:00 hrs al consultorio."),
        ("SOL-DEMO-003", "Curacion de raspadura leve en brazo", "atendida", "Curacion realizada y material entregado."),
        ("SOL-DEMO-004", "Orientacion sobre certificado medico", "pendiente", ""),
        ("SOL-DEMO-005", "Seguimiento por malestar estomacal", "aceptada", "Te esperamos en horario matutino."),
        ("SOL-DEMO-006", "Toma de temperatura y valoracion", "atendida", "Signos estables, se indica reposo."),
        ("SOL-DEMO-007", "Revision por dolor muscular en hombro", "pendiente", ""),
        ("SOL-DEMO-008", "Entrega de justificante por consulta externa", "aceptada", "Pasar a ventanilla de enfermeria."),
        ("SOL-DEMO-009", "Control de glucosa capilar en ayuno", "atendida", "Resultado dentro de rango normal."),
        ("SOL-DEMO-010", "Solicitud de cambio de vendaje", "pendiente", ""),
        ("SOL-DEMO-011", "Orientacion sobre alergia estacional", "atendida", "Se brindaron recomendaciones preventivas."),
        ("SOL-DEMO-012", "Valoracion por mareo leve", "rechazada", "Para urgencias acudir directamente al consultorio sin cita."),
        ("SOL-DEMO-013", "Revision de botiquin para practica de campo", "aceptada", "Material listo para recoleccion."),
        ("SOL-DEMO-014", "Toma de peso y talla para tramite", "atendida", "Registro actualizado."),
        ("SOL-DEMO-015", "Consulta sobre vacunacion vigente", "pendiente", ""),
    ]
    for idx, (fol, mot, est, obs) in enumerate(sol_defs):
        if student_ids and not db.scalar(select(AttentionRequest).where(AttentionRequest.folio == fol)):
            sid = student_ids[idx % len(student_ids)]
            db.add(AttentionRequest(
                student_id=sid, folio=fol, motivo=mot, detalles=f"Solicitud de prueba: {mot.lower()}.",
                estado=est, observaciones_enfermeria=obs,
                historial=json.dumps([{"estado": est, "fecha": today.strftime("%d/%m/%Y 09:00"), "actor": nurse_name, "nota": obs or "Registro inicial"}]),
                created=ago(idx + 1), updated=t_now
            ))
            created_sol += 1

    created_rep = 0
    rep_defs = [
        ("REP-DEMO-001", "error_nombre", "Falta mi segundo apellido en la ficha.", "recibido", ""),
        ("REP-DEMO-002", "datos_incorrectos", "Mi numero de telefono cambio recientemente.", "en_revision", "Se esta verificando en sistema."),
        ("REP-DEMO-003", "problema_qr", "No se visualizaba mi credencial QR.", "resuelto", "Credencial regenerada correctamente."),
        ("REP-DEMO-004", "matricula_incorrecta", "Aparece un digito mal en mi matricula.", "recibido", ""),
        ("REP-DEMO-005", "error_carrera", "Cambie de programa educativo este cuatrimestre.", "en_revision", "Pendiente validar con Servicios Escolares."),
        ("REP-DEMO-006", "contacto_emergencia", "Deseo corregir el nombre de mi tutor.", "resuelto", "Actualizado por enfermeria."),
        ("REP-DEMO-007", "problema_qr", "Mi QR no escanea en el lector.", "recibido", ""),
        ("REP-DEMO-008", "datos_incorrectos", "Fecha de nacimiento capturada incorrectamente.", "en_revision", "En revision documental."),
        ("REP-DEMO-009", "error_nombre", "Acento o letra incorrecta en mi apellido.", "resuelto", "Nombre corregido en expediente."),
        ("REP-DEMO-010", "otro", "Duda sobre vigencia de mi ficha medica.", "resuelto", "Se confirmo vigencia activa."),
    ]
    for idx, (fol, tipo, desc_r, est, res_n) in enumerate(rep_defs):
        if student_ids and not db.scalar(select(RecordProblemReport).where(RecordProblemReport.folio == fol)):
            sid = student_ids[idx % len(student_ids)]
            db.add(RecordProblemReport(
                student_id=sid, folio=fol, tipo=tipo, descripcion=desc_r,
                estado=est, resolucion_nota=res_n,
                historial=json.dumps([{"estado": est, "fecha": today.strftime("%d/%m/%Y 10:00"), "actor": nurse_name, "nota": res_n or "Recibido"}]),
                created=ago(idx + 2), updated=t_now
            ))
            created_rep += 1

    audit(db, nurse_id, 'cargar_demo', 'sistema', nurse_id)
    db.commit()
    return {
        'ok': True,
        'mensaje': f'Datos de prueba listos: {created_fichas} fichas, {created_att} atenciones, {created_ref} canalizaciones, {created_inv} insumos, {created_camp} campañas con foto, {created_sol} solicitudes, {created_rep} reportes.'
    }
