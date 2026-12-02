"""Persistencia con campos clínicos cifrados y sesiones en servidor."""
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, Integer, String, DateTime, Boolean, Text, ForeignKey, Index
from sqlalchemy.orm import DeclarativeBase, mapped_column, Mapped, sessionmaker
from sqlalchemy.types import TypeDecorator

ROOT = Path(__file__).resolve().parent.parent
default_private = '/tmp/private' if os.getenv('VERCEL') else str(ROOT / 'private')
PRIVATE = Path(os.getenv('SAMU_PRIVATE_DIR', default_private))
try:
    PRIVATE.mkdir(parents=True, exist_ok=True)
except Exception:
    pass
DB_URL = os.getenv('DATABASE_URL') or os.getenv('POSTGRES_URL') or os.getenv('STORAGE_URL') or os.getenv('POSTGRES_URL_NON_POOLING') or os.getenv('POSTGRES_PRISMA_URL') or f'sqlite:///{PRIVATE / "samu.sqlite3"}'
if DB_URL.startswith('postgres://'):
    DB_URL = DB_URL.replace('postgres://', 'postgresql+psycopg://', 1)
elif DB_URL.startswith('postgresql://'):
    DB_URL = DB_URL.replace('postgresql://', 'postgresql+psycopg://', 1)

if 'pgbouncer=true' in DB_URL:
    DB_URL = DB_URL.replace('&pgbouncer=true', '').replace('?pgbouncer=true&', '?').replace('?pgbouncer=true', '')
from cryptography.fernet import Fernet, MultiFernet
FERNET_KEY = os.getenv('DATA_ENCRYPTION_KEY', '')
ciphers = []
if FERNET_KEY:
    ciphers.append(Fernet(FERNET_KEY.encode('ascii')))
key_path = PRIVATE / 'development-fernet.key'
if key_path.exists():
    try:
        dev_k = key_path.read_text().strip()
        if dev_k and dev_k != FERNET_KEY:
            ciphers.append(Fernet(dev_k.encode('ascii')))
    except Exception:
        pass
if not ciphers:
    if os.getenv('APP_ENV') == 'production':
        raise RuntimeError('En producción debes definir DATA_ENCRYPTION_KEY y conservarla en lugar seguro.')
    if not key_path.exists():
        key_path.write_bytes(Fernet.generate_key())
        os.chmod(key_path, 0o600)
    ciphers.append(Fernet(key_path.read_text().strip().encode('ascii')))

CIPHER = MultiFernet(ciphers) if len(ciphers) > 1 else ciphers[0]

class EncryptedJSON(TypeDecorator):
    impl = Text
    cache_ok = True
    def process_bind_param(self, value, dialect):
        if value is None: return None
        return CIPHER.encrypt(json.dumps(value, ensure_ascii=False).encode('utf-8')).decode('ascii')
    def process_result_value(self, value, dialect):
        if value is None: return None
        return json.loads(CIPHER.decrypt(value.encode('ascii')).decode('utf-8'))

class Base(DeclarativeBase):
    pass

class Nurse(Base):
    __tablename__ = 'personal'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(180))
    email: Mapped[str] = mapped_column(String(250), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(30), default='enfermeria')
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    google_sub: Mapped[str | None] = mapped_column(String(100), unique=True, nullable=True)

class LoginSession(Base):
    __tablename__ = 'sesiones'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    csrf: Mapped[str] = mapped_column(String(90))
    user_id: Mapped[int] = mapped_column(ForeignKey('personal.id'))
    expires: Mapped[datetime] = mapped_column(DateTime(timezone=True))

class Student(Base):
    __tablename__ = 'fichas_medicas'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    folio: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    nombre_aspirante: Mapped[str] = mapped_column(String(200), index=True)
    email_verificacion: Mapped[str] = mapped_column(String(250), index=True)
    datos: Mapped[dict] = mapped_column(EncryptedJSON)
    estado: Mapped[str] = mapped_column(String(30), default='pendiente_revision', index=True)
    observaciones_correccion: Mapped[str] = mapped_column(String(500), default='')
    qr_token: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True, index=True)
    matricula: Mapped[str | None] = mapped_column(String(40), unique=True, nullable=True)
    foto: Mapped[dict | None] = mapped_column(EncryptedJSON, nullable=True)
    created: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    status_updated: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    validated: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    validated_by: Mapped[int | None] = mapped_column(ForeignKey('personal.id'), nullable=True)

class EmailOTP(Base):
    __tablename__ = 'verificaciones_correo'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(250), index=True)
    code_hash: Mapped[str] = mapped_column(String(64))
    created: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    expires: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    consumed: Mapped[bool] = mapped_column(Boolean, default=False)

class Attention(Base):
    __tablename__ = 'bitacora_atencion'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    student_id: Mapped[int | None] = mapped_column(ForeignKey('fichas_medicas.id'), nullable=True)
    nombre: Mapped[str] = mapped_column(String(200), index=True)
    matricula: Mapped[str] = mapped_column(String(60), index=True)
    fecha: Mapped[str] = mapped_column(String(10), index=True)
    hora: Mapped[str] = mapped_column(String(5))
    datos: Mapped[dict] = mapped_column(EncryptedJSON)
    creator_id: Mapped[int] = mapped_column(ForeignKey('personal.id'))
    created: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class Referral(Base):
    __tablename__ = 'canalizaciones_externas'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    student_id: Mapped[int | None] = mapped_column(ForeignKey('fichas_medicas.id'), nullable=True)
    nombre: Mapped[str] = mapped_column(String(200), index=True)
    fecha: Mapped[str] = mapped_column(String(10), index=True)
    datos: Mapped[dict] = mapped_column(EncryptedJSON)
    creator_id: Mapped[int] = mapped_column(ForeignKey('personal.id'))
    created: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class Inventory(Base):
    __tablename__ = 'inventario_medicamentos_material'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    medicamento_material: Mapped[str] = mapped_column(String(240))
    descripcion: Mapped[str] = mapped_column(String(500), default='')
    fecha_caducidad: Mapped[str] = mapped_column(String(10), default='')
    cantidad_inicio: Mapped[int] = mapped_column(Integer, default=0)
    cantidad_fin: Mapped[int] = mapped_column(Integer, default=0)
    stock_minimo: Mapped[int] = mapped_column(Integer, default=3)
    cuatrimestre: Mapped[str] = mapped_column(String(120), index=True)
    updated: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class Contact(Base):
    __tablename__ = 'destinatarios_correo'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    nombre: Mapped[str] = mapped_column(String(200))
    correo: Mapped[str] = mapped_column(String(250), unique=True)
    area: Mapped[str] = mapped_column(String(200), default='')
    activo: Mapped[bool] = mapped_column(Boolean, default=True)

class MailLog(Base):
    __tablename__ = 'envios_canalizaciones'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    referral_id: Mapped[int] = mapped_column(ForeignKey('canalizaciones_externas.id'))
    contact_id: Mapped[int] = mapped_column(ForeignKey('destinatarios_correo.id'))
    sent_by: Mapped[int] = mapped_column(ForeignKey('personal.id'))
    estado: Mapped[str] = mapped_column(String(25))
    error: Mapped[str] = mapped_column(String(250), default='')
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class Audit(Base):
    __tablename__ = 'auditoria'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    accion: Mapped[str] = mapped_column(String(70))
    entidad: Mapped[str] = mapped_column(String(70))
    entidad_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class DownloadToken(Base):
    __tablename__ = 'enlaces_descarga'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('personal.id'))
    tipo: Mapped[str] = mapped_column(String(30))
    entidad_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    filtro: Mapped[str] = mapped_column(String(120), default='')
    expires: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used: Mapped[bool] = mapped_column(Boolean, default=False)

class StudentSession(Base):
    __tablename__ = 'sesiones_estudiante'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    student_id: Mapped[int] = mapped_column(ForeignKey('fichas_medicas.id'), index=True)
    email: Mapped[str] = mapped_column(String(250))
    expires: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class StudentNotification(Base):
    __tablename__ = 'avisos_estudiante'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey('fichas_medicas.id'), index=True)
    tipo: Mapped[str] = mapped_column(String(40), index=True)
    titulo: Mapped[str] = mapped_column(String(200))
    mensaje: Mapped[str] = mapped_column(String(800))
    leido: Mapped[bool] = mapped_column(Boolean, default=False)
    created: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class AttentionRequest(Base):
    __tablename__ = 'solicitudes_atencion'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    folio: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    student_id: Mapped[int] = mapped_column(ForeignKey('fichas_medicas.id'), index=True)
    motivo: Mapped[str] = mapped_column(String(250))
    detalles: Mapped[str] = mapped_column(String(600), default='')
    estado: Mapped[str] = mapped_column(String(30), default='pendiente', index=True)
    observaciones_enfermeria: Mapped[str] = mapped_column(String(500), default='')
    historial: Mapped[str] = mapped_column(Text, default='[]')
    created: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class SecureMessage(Base):
    __tablename__ = 'mensajes_seguros'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey('fichas_medicas.id'), index=True)
    sender_role: Mapped[str] = mapped_column(String(20), index=True)
    sender_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mensaje: Mapped[str] = mapped_column(Text)
    estado: Mapped[str] = mapped_column(String(20), default='enviado')
    created: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

class RecordProblemReport(Base):
    __tablename__ = 'reportes_ficha'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    folio: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    student_id: Mapped[int] = mapped_column(ForeignKey('fichas_medicas.id'), index=True)
    tipo: Mapped[str] = mapped_column(String(60), index=True)
    descripcion: Mapped[str] = mapped_column(String(1000))
    estado: Mapped[str] = mapped_column(String(30), default='recibido', index=True)
    resolucion_nota: Mapped[str] = mapped_column(String(500), default='')
    historial: Mapped[str] = mapped_column(Text, default='[]')
    created: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class Campana(Base):
    __tablename__ = 'campanas_salud'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    titulo: Mapped[str] = mapped_column(String(200))
    descripcion: Mapped[str] = mapped_column(Text)
    fecha_inicio: Mapped[str] = mapped_column(String(10), default='')
    fecha_fin: Mapped[str] = mapped_column(String(10), default='')
    lugar: Mapped[str] = mapped_column(String(200), default='')
    requisitos: Mapped[str] = mapped_column(String(500), default='')
    categoria: Mapped[str] = mapped_column(String(80), default='General', index=True)
    estado: Mapped[str] = mapped_column(String(20), default='activa', index=True)
    imagen_data: Mapped[str] = mapped_column(Text, default='')
    autor_id: Mapped[int | None] = mapped_column(ForeignKey('personal.id'), nullable=True)
    created: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class BibliotecaArticulo(Base):
    __tablename__ = 'biblioteca_articulos'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    titulo: Mapped[str] = mapped_column(String(200), index=True)
    categoria: Mapped[str] = mapped_column(String(80), index=True)
    contenido: Mapped[str] = mapped_column(Text)
    tags: Mapped[str] = mapped_column(String(300), default='')
    publicado: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    autor_id: Mapped[int | None] = mapped_column(ForeignKey('personal.id'), nullable=True)
    created: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class StudentDocument(Base):
    __tablename__ = 'documentos_estudiante'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey('fichas_medicas.id'), index=True)
    nombre_requisito: Mapped[str] = mapped_column(String(180))
    estado: Mapped[str] = mapped_column(String(30), default='pendiente', index=True)
    archivo_nombre: Mapped[str] = mapped_column(String(200), default='')
    archivo_tipo: Mapped[str] = mapped_column(String(80), default='')
    archivo_data: Mapped[str] = mapped_column(Text, default='')
    observaciones: Mapped[str] = mapped_column(String(500), default='')
    solicitado_por: Mapped[int | None] = mapped_column(ForeignKey('personal.id'), nullable=True)
    created: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class NurseWebAuthn(Base):
    __tablename__ = 'nurse_webauthn'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    nurse_id: Mapped[int] = mapped_column(ForeignKey('personal.id'), index=True)
    credential_id: Mapped[str] = mapped_column(String(512), unique=True, index=True)
    public_key: Mapped[str] = mapped_column(Text)
    sign_count: Mapped[int] = mapped_column(Integer, default=0)
    device_name: Mapped[str] = mapped_column(String(200), default='Dispositivo')
    created: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class StudentPushSubscription(Base):
    __tablename__ = 'student_push_subscriptions'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey('fichas_medicas.id'), index=True)
    endpoint: Mapped[str] = mapped_column(Text, unique=True)
    p256dh: Mapped[str] = mapped_column(Text)
    auth_key: Mapped[str] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

engine = create_engine(DB_URL, connect_args={'check_same_thread':False} if DB_URL.startswith('sqlite') else {}, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)

def init_db():
    Base.metadata.create_all(engine)
    from sqlalchemy import text
    if DB_URL.startswith('sqlite'):
        with engine.begin() as conn:
            conn.execute(text('PRAGMA journal_mode=WAL'))
            cols = [r[1] for r in conn.execute(text('PRAGMA table_info(inventario_medicamentos_material)')).fetchall()]
            if 'stock_minimo' not in cols:
                conn.execute(text('ALTER TABLE inventario_medicamentos_material ADD COLUMN stock_minimo INTEGER DEFAULT 3'))
            nurse_cols = [r[1] for r in conn.execute(text('PRAGMA table_info(personal)')).fetchall()]
            if 'google_sub' not in nurse_cols:
                conn.execute(text('ALTER TABLE personal ADD COLUMN google_sub VARCHAR(100)'))
            student_cols = [r[1] for r in conn.execute(text('PRAGMA table_info(fichas_medicas)')).fetchall()]
            if 'qr_token' not in student_cols:
                conn.execute(text('ALTER TABLE fichas_medicas ADD COLUMN qr_token VARCHAR(64)'))
            if 'observaciones_correccion' not in student_cols:
                conn.execute(text('ALTER TABLE fichas_medicas ADD COLUMN observaciones_correccion VARCHAR(500) DEFAULT ""'))
            if 'status_updated' not in student_cols:
                conn.execute(text('ALTER TABLE fichas_medicas ADD COLUMN status_updated TIMESTAMP'))
            camp_cols = [r[1] for r in conn.execute(text('PRAGMA table_info(campanas_salud)')).fetchall()]
            if camp_cols and 'imagen_data' not in camp_cols:
                conn.execute(text('ALTER TABLE campanas_salud ADD COLUMN imagen_data TEXT DEFAULT ""'))
    else:
        with engine.begin() as conn:
            try:
                conn.execute(text('ALTER TABLE inventario_medicamentos_material ADD COLUMN IF NOT EXISTS stock_minimo INTEGER DEFAULT 3'))
            except Exception:
                pass
            try:
                conn.execute(text('ALTER TABLE personal ADD COLUMN IF NOT EXISTS google_sub VARCHAR(100)'))
            except Exception:
                pass
            try:
                conn.execute(text('ALTER TABLE fichas_medicas ADD COLUMN IF NOT EXISTS qr_token VARCHAR(64)'))
                conn.execute(text('ALTER TABLE fichas_medicas ADD COLUMN IF NOT EXISTS observaciones_correccion VARCHAR(500) DEFAULT \'\''))
                conn.execute(text('ALTER TABLE fichas_medicas ADD COLUMN IF NOT EXISTS status_updated TIMESTAMP WITH TIME ZONE'))
                conn.execute(text('ALTER TABLE campanas_salud ADD COLUMN IF NOT EXISTS imagen_data TEXT DEFAULT \'\''))
            except Exception:
                pass

    with SessionLocal() as s_db:
        from sqlalchemy import select, func
        nurse_count = s_db.scalar(select(func.count(Nurse.id)))
        if nurse_count == 0:
            from .auth import hash_password
            s_db.add(Nurse(
                name='Enfermería UTGZ',
                email='enfermeriautgz@gmail.com',
                password_hash=hash_password.hash(os.getenv('DEFAULT_ADMIN_PASSWORD', 'Enfermeria2026!')),
                role='admin',
                active=True
            ))
            s_db.commit()

def audit(db, user_id, action, entity, entity_id=None):
    db.add(Audit(user_id=user_id, accion=action, entidad=entity, entidad_id=entity_id))
