r"""
seed_demo.py – Inserta datos de prueba en SAMU para demostrar graficas y vistas.
Ejecutar desde la raiz del proyecto:
    .venv\Scripts\python seed_demo.py

Inserta (omite duplicados automaticamente):
  - 10 fichas medicas de estudiantes de prueba (varios estados)
  - ~90 atenciones distribuidas en los ultimos 7 meses con motivos variados
  - 8 canalizaciones externas (algunas pendientes)
  - 15 items de inventario con distintos niveles de stock y fechas de caducidad
  - 3 contactos de correo de ejemplo
"""

import os, sys, secrets, random
from datetime import datetime, timezone, date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

# Cargar .env local si existe
env_path = ROOT / '.env'
if env_path.exists():
    for line in env_path.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if line and not line.startswith('#') and '=' in line:
            k, _, v = line.partition('=')
            os.environ.setdefault(k.strip(), v.strip())

from app.db import SessionLocal, init_db, Student, Attention, Referral, Inventory, Contact, Nurse, Campana, AttentionRequest, RecordProblemReport, StudentNotification
from sqlalchemy import select, func
import json, base64, io
from PIL import Image, ImageDraw

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def rand_date_in_month(year, month, day_range=(1, 28)):
    d = random.randint(*day_range)
    return date(year, month, min(d, 28)).isoformat()

def now_aware():
    return datetime.now(timezone.utc)

def ago(days):
    return datetime.now(timezone.utc) - timedelta(days=days)

# ---------------------------------------------------------------------------
# Datos de prueba
# ---------------------------------------------------------------------------

NOMBRES = [
    "Ana Garcia Lopez", "Carlos Ramirez Torres", "Maria Hernandez Cruz",
    "Luis Martinez Perez", "Sofia Jimenez Ruiz", "Diego Morales Vega",
    "Valentina Reyes Soto", "Andres Flores Castro", "Isabella Romero Diaz",
    "Sebastian Guerrero Nunez", "Camila Ortega Mendoza", "Mateo Vargas Rios",
]

MATRICULAS = [f"UTGZ{2024000+i}" for i in range(1, 13)]

MOTIVOS = [
    "Dolor de cabeza", "Dolor de cabeza", "Dolor de cabeza",
    "Malestar estomacal", "Malestar estomacal",
    "Mareo", "Mareo",
    "Dolor muscular",
    "Fiebre", "Fiebre",
    "Corte o herida leve",
    "Presion arterial alta",
    "Reaccion alergica",
    "Golpe o contusion",
    "Consulta general", "Consulta general",
    "Dolor de garganta",
    "Cansancio extremo",
    "Nauseas",
    "Crisis de ansiedad",
]

INSTANCIAS_CANALIZ = [
    "Hospital General UTGZ",
    "IMSS Clinica 42",
    "Medico particular",
    "ISSSTE Regional",
    "Cruz Roja",
]

MOTIVOS_CANALIZ = [
    "Seguimiento a condicion cronica",
    "Lesion que requiere rayos X",
    "Reaccion alergica severa",
    "Presion arterial no controlada",
    "Crisis de panico recurrente",
    "Fractura posible",
    "Fiebre persistente mas de 48h",
    "Canalizado por sospecha de apendicitis",
]

MEDICAMENTOS = [
    ("Paracetamol 500mg", "Analgesico y antipiretico", 50, 10, 5),
    ("Ibuprofeno 400mg", "Antiinflamatorio y analgesico", 30, 5, 5),
    ("Suero oral sobres", "Rehidratacion oral", 20, 2, 5),
    ("Alcohol 96 grados", "Antiseptico para curaciones", 10, 3, 2),
    ("Gasas esteriles", "Material de curacion", 100, 20, 10),
    ("Vendas elasticas", "Inmovilizacion y compresion", 15, 2, 3),
    ("Termometro digital", "Equipo de medicion", 5, 1, 1),
    ("Oximetro de pulso", "Medicion de saturacion", 3, 1, 1),
    ("Guantes latex M", "Proteccion personal", 80, 10, 10),
    ("Cubrebocas desechables", "Proteccion respiratoria", 60, 5, 10),
    ("Pomada antibiotica", "Tratamiento de heridas menores", 8, 1, 2),
    ("Ampolletas B12", "Vitamina B12 inyectable", 12, 2, 3),
    ("Metoclopramida 10mg", "Antinausea", 25, 4, 5),
    ("Loratadina 10mg", "Antihistaminico", 18, 3, 5),
    ("Bicarbonato de sodio", "Antiácido", 5, 1, 2),
]

ESTADOS_INVENTARIO = [
    "mayo 2025 - agosto 2025",
    "septiembre 2025 - diciembre 2025",
    "enero 2026 - abril 2026",
]

FECHAS_CAD = [
    "2025-06-30",   # caducado
    "2025-12-01",   # caducado
    "2026-01-15",   # por caducar (menos de 60 dias)
    "2026-02-28",
    "2026-06-30",
    "2026-12-31",
    "2027-03-15",
    "2027-08-20",
    "2027-11-01",
    "2028-05-10",
    "2028-09-30",
    "2026-01-20",   # por caducar
    "2027-04-01",
    "2026-01-10",   # por caducar
    "2027-07-15",
]

# ---------------------------------------------------------------------------
# Seed principal
# ---------------------------------------------------------------------------

def seed():
    init_db()
    db = SessionLocal()
    try:
        # Buscar la primera enfermera para asignar como creator
        nurse = db.scalar(select(Nurse).limit(1))
        if not nurse:
            print("[ADVERTENCIA] No hay ninguna enfermera registrada. Las atenciones y canalizaciones")
            print("              necesitan un creator_id. Crea una cuenta de enfermeria primero en")
            print("              https://samu-utgz.vercel.app/login y luego vuelve a ejecutar este script.")
            return

        nurse_id = nurse.id
        print(f"[OK] Usando enfermera: {nurse.name} (id={nurse_id})")

        # -----------------------------------------------------------------------
        # 1. Fichas medicas (estudiantes)
        # -----------------------------------------------------------------------
        student_ids = []
        created_fichas = 0
        for i, (nombre, mat) in enumerate(zip(NOMBRES, MATRICULAS)):
            existing = db.scalar(select(Student).where(Student.matricula == mat))
            if existing:
                student_ids.append(existing.id)
                continue
            estado_opts = ["pendiente_revision", "pendiente_revision", "en_revision", "validada", "requiere_correccion"]
            estado = estado_opts[i % len(estado_opts)]
            s = Student(
                folio=f"FM-DEMO-{i+1:04d}",
                nombre_aspirante=nombre,
                email_verificacion=f"demo{i+1}@ejemplo.edu.mx",
                matricula=mat,
                qr_token=secrets.token_urlsafe(32),
                estado=estado,
                datos={
                    "nombre_aspirante": nombre,
                    "fecha_nacimiento": f"200{(i%9)+1}-0{(i%9)+1}-15",
                    "sexo": "Masculino" if i % 2 == 0 else "Femenino",
                    "programa_educativo": ["Lic. en Enfermeria", "T.S.U. en Administracion", "Ing. en Tecnologias de la Informacion", "T.S.U. en Contaduria"][i % 4],
                    "carrera": ["Enfermeria", "Administracion", "Informatica", "Contabilidad"][i % 4],
                    "cuatrimestre": str((i % 9) + 1),
                    "telefono_celular": f"312555{1000+i}",
                    "nombre_padre_tutor": f"Tutor Demo {i+1}",
                    "telefono_padre_tutor": f"312444{2000+i}",
                    "tipo_sangre": ["O+", "A+", "B+", "AB+", "O-"][i % 5],
                    "alergias_medicamentos": "Ninguna conocida",
                    "enfermedades_cronicas": "Ninguna",
                    "autoriza_traslado": True,
                },
                created=ago(random.randint(5, 180)),
                status_updated=ago(random.randint(1, 30)),
            )
            db.add(s)
            db.flush()
            student_ids.append(s.id)
            created_fichas += 1
        db.commit()
        print(f"[OK] Fichas medicas: {created_fichas} nuevas, {len(NOMBRES)-created_fichas} ya existian")

        # -----------------------------------------------------------------------
        # 2. Atenciones (bitacora) – distribuidas en los ultimos 7 meses
        # -----------------------------------------------------------------------
        # Genera ~90 registros entre julio 2025 y enero 2026 (hoy ~diciembre 2025)
        created_att = 0
        today = date.today()
        for _ in range(90):
            dias_atras = random.randint(0, 210)
            fecha_att = (today - timedelta(days=dias_atras)).isoformat()
            hora_att = f"{random.randint(7,16):02d}:{random.choice(['00','15','30','45'])}"
            si = random.randint(0, len(student_ids)-1)
            sid = student_ids[si]
            mat = MATRICULAS[si]
            nom = NOMBRES[si]
            motivo = random.choice(MOTIVOS)
            a = Attention(
                student_id=sid,
                nombre=nom,
                matricula=mat,
                fecha=fecha_att,
                hora=hora_att,
                creator_id=nurse_id,
                datos={
                    "motivo_consulta": motivo,
                    "observaciones": f"Atencion de rutina. Motivo: {motivo.lower()}. Se tomo tension arterial y temperatura. Estable.",
                    "temperatura": f"{random.uniform(36.1, 38.9):.1f}",
                    "presion_arterial": f"{random.randint(110,135)}/{random.randint(70,89)}",
                    "peso": f"{random.randint(50,90)}",
                    "tratamiento": "Se proporciono medicamento y reposo.",
                    "cuatrimestre": str(random.randint(1,9)),
                    "carrera": random.choice(["Enfermeria","Administracion","Informatica"]),
                },
                created=ago(dias_atras),
            )
            db.add(a)
            created_att += 1
        db.commit()
        print(f"[OK] Atenciones: {created_att} registros insertados")

        # -----------------------------------------------------------------------
        # 3. Canalizaciones
        # -----------------------------------------------------------------------
        created_ref = 0
        for i in range(8):
            si = i % len(student_ids)
            sid = student_ids[si]
            nom = NOMBRES[si]
            dias_atras = random.randint(5, 150)
            fecha_ref = (today - timedelta(days=dias_atras)).isoformat()
            estado_ref = random.choice(["pendiente", "pendiente", "enviada", "enviada", "archivada"])
            r = Referral(
                student_id=sid,
                nombre=nom,
                fecha=fecha_ref,
                creator_id=nurse_id,
                datos={
                    "motivo_canalizacion": MOTIVOS_CANALIZ[i],
                    "instancia_externa": INSTANCIAS_CANALIZ[i % len(INSTANCIAS_CANALIZ)],
                    "estado": estado_ref,
                    "observaciones": "Canalizado por enfermeria UTGZ.",
                    "matricula": MATRICULAS[si],
                    "carrera": "Enfermeria",
                    "cuatrimestre": "3",
                },
                created=ago(dias_atras),
            )
            db.add(r)
            created_ref += 1
        db.commit()
        print(f"[OK] Canalizaciones: {created_ref} registros insertados")

        # -----------------------------------------------------------------------
        # 4. Inventario
        # -----------------------------------------------------------------------
        created_inv = 0
        for i, (nombre, desc, qty_ini, qty_fin, stock_min) in enumerate(MEDICAMENTOS):
            existing = db.scalar(
                select(Inventory).where(
                    Inventory.medicamento_material == nombre,
                    Inventory.cuatrimestre == ESTADOS_INVENTARIO[i % 3]
                )
            )
            if existing:
                continue
            inv = Inventory(
                medicamento_material=nombre,
                descripcion=desc,
                fecha_caducidad=FECHAS_CAD[i % len(FECHAS_CAD)],
                cantidad_inicio=qty_ini,
                cantidad_fin=qty_fin,
                stock_minimo=stock_min,
                cuatrimestre=ESTADOS_INVENTARIO[i % 3],
            )
            db.add(inv)
            created_inv += 1
        db.commit()
        print(f"[OK] Inventario: {created_inv} items insertados")

        # -----------------------------------------------------------------------
        # 5. Contactos de correo
        # -----------------------------------------------------------------------
        CONTACTOS = [
            ("Dr. Roberto Sanchez", "r.sanchez@hospital.gob.mx", "IMSS - Medicina Interna"),
            ("Lic. Patricia Leal", "p.leal@utgz.edu.mx", "Coordinacion Academica UTGZ"),
            ("Enf. Carmen Bravo", "c.bravo@saludgto.gob.mx", "Secretaria de Salud Guanajuato"),
        ]
        created_cont = 0
        for nom, correo, area in CONTACTOS:
            existing = db.scalar(select(Contact).where(Contact.correo == correo))
            if existing:
                continue
            db.add(Contact(nombre=nom, correo=correo, area=area, activo=True))
            created_cont += 1
        db.commit()
        print(f"[OK] Contactos: {created_cont} insertados")

        # -----------------------------------------------------------------------
        # 6. Inventario cuatrimestre actual + alertas reales
        # -----------------------------------------------------------------------
        q_actual = "septiembre 2026 - diciembre 2026"
        inv_actual = [
            ("Paracetamol 500mg (Actual)", "Analgesico de uso frecuente", (today + timedelta(days=360)).isoformat(), 40, 2, 5),
            ("Ibuprofeno 400mg (Actual)", "Antiinflamatorio", (today + timedelta(days=25)).isoformat(), 20, 12, 5),
            ("Alcohol 96 grados (Actual)", "Antiseptico", (today + timedelta(days=180)).isoformat(), 15, 0, 3),
            ("Suero Vida Oral (Actual)", "Rehidratacion", (today - timedelta(days=15)).isoformat(), 30, 8, 5),
            ("Gasas esteriles 10x10", "Material de curacion", (today + timedelta(days=400)).isoformat(), 50, 35, 10),
        ]
        created_inv_act = 0
        for nom, desc, cad, qi, qf, sm in inv_actual:
            if not db.scalar(select(Inventory).where(Inventory.medicamento_material == nom, Inventory.cuatrimestre == q_actual)):
                db.add(Inventory(medicamento_material=nom, descripcion=desc, fecha_caducidad=cad, cantidad_inicio=qi, cantidad_fin=qf, stock_minimo=sm, cuatrimestre=q_actual))
                created_inv_act += 1
        db.commit()
        print(f"[OK] Inventario cuatrimestre actual: {created_inv_act} items insertados")

        # -----------------------------------------------------------------------
        # 7. Atenciones recientes (hoy y esta semana) para tarjetas del dashboard
        # -----------------------------------------------------------------------
        for k in range(3):
            si = k % len(student_ids)
            db.add(Attention(
                student_id=student_ids[si],
                nombre=NOMBRES[si],
                matricula=MATRICULAS[si],
                fecha=today.isoformat(),
                hora=f"{8+k:02d}:15",
                creator_id=nurse_id,
                datos={"motivo_consulta": MOTIVOS[k], "observaciones": "Atencion del dia de hoy.", "temperatura": "36.6", "presion_arterial": "120/80", "tratamiento": "Valoracion general"},
                created=now_aware(),
            ))
        db.commit()
        print("[OK] Atenciones del dia agregadas")

        # -----------------------------------------------------------------------
        # 8. Campanas de Salud (con imagen PNG generada)
        # -----------------------------------------------------------------------
        def make_banner(bg_rgb, title_txt, sub_txt):
            img = Image.new("RGB", (720, 320), bg_rgb)
            draw = ImageDraw.Draw(img)
            draw.rectangle([24, 24, 696, 296], outline=(255, 255, 255), width=3)
            draw.text((48, 100), title_txt, fill=(255, 255, 255))
            draw.text((48, 150), sub_txt, fill=(230, 245, 238))
            draw.text((48, 220), "SAMU - Enfermeria UTGZ", fill=(210, 235, 225))
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()

        camp_defs = [
            ("Jornada de Vacunacion Estacional", "Vacunacion", "activa", "Aplicacion gratuita de vacuna contra influenza y refuerzo tetanos para la comunidad estudiantil.", "Explanada Central UTGZ", "Presentar credencial escolar o folio SAMU", (32, 92, 69)),
            ("Semana de Prevencion Cardiovascular", "Prevencion", "activa", "Toma gratuita de presion arterial, glucosa capilar y orientacion nutricional.", "Modulo de Enfermeria", "Acudir en ayuno ligero para toma de glucosa", (24, 68, 102)),
            ("Taller de Primeros Auxilios Basicos", "Bienestar Integral", "proxima", "Aprende maniobra de Heimlich, RCP basico y atencion de heridas leves.", "Auditorio UTGZ", "Registro previo en modulo de Enfermeria", (45, 106, 79)),
            ("Campana de Hidratacion Saludable", "Nutricion", "finalizada", "Entrega de sobres de hidratacion y platicas sobre golpe de calor.", "Canchas UTGZ", "Abierta a todo el alumnado", (90, 105, 120)),
        ]
        created_camp = 0
        for tit, cat, est, desc_c, lug, req_c, rgb in camp_defs:
            if not db.scalar(select(Campana).where(Campana.titulo == tit)):
                db.add(Campana(
                    titulo=tit,
                    categoria=cat,
                    estado=est,
                    descripcion=desc_c,
                    fecha_inicio=today.isoformat(),
                    fecha_fin=(today + timedelta(days=14)).isoformat(),
                    lugar=lug,
                    requisitos=req_c,
                    imagen_data=make_banner(rgb, tit[:42], f"{cat} | {lug}"),
                    autor_id=nurse_id,
                    created=now_aware(),
                    updated=now_aware(),
                ))
                created_camp += 1
        db.commit()
        print(f"[OK] Campanas de salud: {created_camp} insertadas")

        # -----------------------------------------------------------------------
        # 9. Solicitudes de atencion (AttentionRequest)
        # -----------------------------------------------------------------------
        sol_defs = [
            ("SOL-DEMO-001", "Valoracion por dolor de cabeza frecuente", "pendiente", ""),
            ("SOL-DEMO-002", "Revision de presion arterial", "aceptada", "Acudir hoy a las 11:00 hrs al consultorio."),
            ("SOL-DEMO-003", "Curacion de raspadura leve en brazo", "atendida", "Curacion realizada y material entregado."),
            ("SOL-DEMO-004", "Orientacion sobre certificado medico", "pendiente", ""),
            ("SOL-DEMO-005", "Seguimiento por malestar estomacal", "aceptada", "Te esperamos en horario de atencion matutino."),
        ]
        created_sol = 0
        for idx, (fol, mot, est, obs) in enumerate(sol_defs):
            if not db.scalar(select(AttentionRequest).where(AttentionRequest.folio == fol)):
                sid = student_ids[idx % len(student_ids)]
                hist = json.dumps([{"estado": est, "fecha": today.strftime("%d/%m/%Y 09:00"), "actor": nurse.name or "Enfermeria", "nota": obs or "Registro inicial"}])
                db.add(AttentionRequest(
                    student_id=sid,
                    folio=fol,
                    motivo=mot,
                    detalles=f"Detalle de solicitud de prueba: {mot.lower()}.",
                    estado=est,
                    observaciones_enfermeria=obs,
                    historial=hist,
                    created=ago(idx + 1),
                    updated=now_aware(),
                ))
                created_sol += 1
        db.commit()
        print(f"[OK] Solicitudes de atencion: {created_sol} insertadas")

        # -----------------------------------------------------------------------
        # 10. Reportes de ficha (RecordProblemReport) y Avisos (StudentNotification)
        # -----------------------------------------------------------------------
        rep_defs = [
            ("REP-DEMO-001", "error_nombre", "Falta mi segundo apellido en la ficha.", "recibido", ""),
            ("REP-DEMO-002", "datos_incorrectos", "Mi numero de telefono cambio recientemente.", "en_revision", "Se verificando en sistema."),
            ("REP-DEMO-003", "problema_qr", "No se visualizaba mi credencial QR.", "resuelto", "Credencial regenerada correctamente."),
        ]
        created_rep = 0
        for idx, (fol, tipo, desc_r, est, res_n) in enumerate(rep_defs):
            if not db.scalar(select(RecordProblemReport).where(RecordProblemReport.folio == fol)):
                sid = student_ids[idx % len(student_ids)]
                hist = json.dumps([{"estado": est, "fecha": today.strftime("%d/%m/%Y 10:00"), "actor": nurse.name or "Enfermeria", "nota": res_n or "Recibido"}])
                db.add(RecordProblemReport(
                    student_id=sid,
                    folio=fol,
                    tipo=tipo,
                    descripcion=desc_r,
                    estado=est,
                    resolucion_nota=res_n,
                    historial=hist,
                    created=ago(idx + 2),
                    updated=now_aware(),
                ))
                created_rep += 1
        db.commit()
        print(f"[OK] Reportes de ficha: {created_rep} insertados")

        if (db.scalar(select(func.count(StudentNotification.id))) or 0) == 0:
            for idx in range(min(4, len(student_ids))):
                db.add(StudentNotification(
                    student_id=student_ids[idx],
                    tipo="aviso_general",
                    titulo="Bienvenido al Portal SAMU UTGZ",
                    mensaje="Recuerda mantener actualizados tus telefonos de contacto de emergencia.",
                    leido=False,
                    created=now_aware(),
                ))
            db.commit()
            print("[OK] Avisos de ejemplo insertados")

        print()
        print("=" * 55)
        print("SEED COMPLETADO EXITOSAMENTE")
        print("Recarga el dashboard de enfermeria para ver las graficas.")
        print("=" * 55)

    except Exception as e:
        db.rollback()
        print(f"[ERROR] {e}")
        raise
    finally:
        db.close()


if __name__ == "__main__":
    seed()
